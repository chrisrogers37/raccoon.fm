"""Local-only capture of routine commands after each route's public parsing."""

import secrets
from contextlib import ExitStack
from datetime import datetime, timezone
from hmac import compare_digest

from flask import jsonify, request, session
from pydantic import ValidationError
from sqlalchemy import select

from shuffify.models.db import JobExecution, Schedule
from shuffify.routes.proof_scope import spotify_grant_scope
from shuffify.routes.queue import AdmissionRejected, enqueue_command
from shuffify.services.agent_read import ToolError, utc_text
from shuffify.services.agent_reorder_preview import ReorderRejected
from shuffify.services.api_response import error_payload
from shuffify.services.live_review_bindings import REVIEW_CHANGED, fingerprint
from shuffify.services.live_review_context import context_rejected
from shuffify.services.operations.commands.routine_capture import (
    DIRECT_MODELS,
    CaptureNotFound,
    CaptureRejected,
    capture_direct,
)
from shuffify.services.owner import routine_run
from shuffify.services.routine_policy import GRAPH_RUN_MESSAGE, requires_graph_run
from shuffify.services.routine_starter_eligibility import starter_browser_scope, starter_grant
from shuffify.services.worker_control import WorkerControlClient

_REVIEWS = "manual_routine_reviews"
_MAX_REVIEWS = 20


def remember_review(workspace, schedule_id, api, review, started_at):
    """Return the existing web shape with an opaque reference to the exact server-held decision."""
    from shuffify.routes.owner import BrowserRead

    login = spotify_grant_scope(workspace)
    if login is None:
        return context_rejected("review_changed", 409, REVIEW_CHANGED, kind="schedule")
    try:
        plan, summary = routine_run.browser_plan(BrowserRead(workspace.id), workspace, schedule_id, api, review)
    except (ToolError, ReorderRejected) as error:
        return context_rejected(error.code, 409, "Cannot safely run this routine. Review the playlist and try again.",
                                kind="schedule")
    # Earlier web clients ignore the date warning. Never issue a replacement review to them.
    if plan.get("exact_order_method") == "replace" and request.headers.get("X-Run-Review-Version") != "2":
        return context_rejected("review_changed", 409, "Refresh Raccoon to review how Date Added will change.",
                                kind="schedule")
    ref = secrets.token_hex(32)
    now = utc_text(datetime.now(timezone.utc))
    pending = {k: v for k, v in session.get(_REVIEWS, {}).items() if v["expires_at"] > now and v["login"] == login}
    pending[ref] = {**plan, "login": login, "expires_at": summary["expires_at"]}
    session[_REVIEWS] = dict(list(pending.items())[-_MAX_REVIEWS:])
    review["review_binding"]["scope"] = ref
    # Match the browser's request start so planning time isn't counted twice.
    review["run_once"] = {**summary, "request_started_at": utc_text(started_at)}
    return {"success": True, "context": review}, 200


def _assert_fresh(storage, workspace, schedule_id, reviewed, plan):
    if (not reviewed or not plan or plan["schedule_id"] != schedule_id
            or plan["login"] != spotify_grant_scope(workspace)):
        raise ToolError("review_changed")
    if plan["expires_at"] <= utc_text(datetime.now(timezone.utc)):
        raise ToolError("review_expired")
    # The queue owner lock serializes competing keys. An accepted identical key
    # was returned by enqueue() already, even after expiry or a changed timer.
    previous = storage.scalar(select(JobExecution.id).where(
        JobExecution.workspace_id == workspace.id, JobExecution.schedule_id == schedule_id,
        JobExecution.payload["intent"]["reviewed"]["reviewed_scope"].as_string() == reviewed["reviewed_scope"],
    ).limit(1))
    if previous is not None:
        raise ToolError("review_changed")


def _capture(build, on_rejection):
    try:
        return build(), None
    except CaptureNotFound as error:
        raise AdmissionRejected(on_rejection(str(error), 404)) from error
    except CaptureRejected as error:
        status = 409 if error.code == "starter_unavailable" else 400
        raise AdmissionRejected(on_rejection(error.message, status)) from error
    except ValidationError as error:
        message = "Review the routine's playlist settings before running it."
        raise AdmissionRejected(on_rejection(message, 400)) from error


def admit_schedule(workspace, schedule_id, *, reviewed, starter_scope, on_rejection):
    """Replay an accepted key before reading this routine's current definition."""
    intent = {"schedule_id": schedule_id, "reviewed": reviewed}
    if starter_scope is not None:
        intent["starter_scope_digest"] = fingerprint(starter_scope)

    plan = session.get(_REVIEWS, {}).get(reviewed["reviewed_scope"]) if reviewed else None
    # Read the worker capability before taking database locks. Enforce it only
    # for a fresh capture so an old acknowledgement can always be recovered.
    exact = plan and plan["exact_order_digest"]
    worker = WorkerControlClient().registrations([]) if exact else None

    def build(storage):
        if requires_graph_run(storage, workspace.id, schedule_id):
            raise AdmissionRejected((jsonify(error_payload(
                GRAPH_RUN_MESSAGE, 409, error_code="routine_graph_linked", retryable=False,
            )), 409))
        if starter_scope is not None:
            # The queue has locked the workspace and checked the request's current grant.
            login_session_id = getattr(session, "sid", None)
            if not login_session_id or not compare_digest(
                starter_scope, starter_browser_scope(workspace, starter_grant(workspace), login_session_id),
            ):
                raise AdmissionRejected(on_rejection(
                    "Your starter session changed. Go back to Routines to review this run.", 409,
                ))
        if not plan and not storage.scalar(select(Schedule.id).filter_by(id=schedule_id, workspace_id=workspace.id)):
            raise AdmissionRejected(on_rejection("Schedule not found", 404))
        try:
            _assert_fresh(storage, workspace, schedule_id, reviewed, plan)
            if not routine_run.order_worker_ready(plan, worker):
                raise ToolError("unavailable", retryable=True)
            return routine_run.capture_review(storage, workspace.id, plan, locks), None
        except (ToolError, ReorderRejected) as error:
            status = 503 if error.code == "unavailable" else 409
            message = "The worker is unavailable. Try again." if status == 503 else REVIEW_CHANGED
            raise AdmissionRejected(context_rejected(
                error.code, status, message, retryable=error.retryable, kind="schedule",
            )) from error

    def before_insert():
        # Target reservation can outlast the decision even after successful capture.
        if plan["expires_at"] <= utc_text(datetime.now(timezone.utc)):
            raise AdmissionRejected(context_rejected("review_expired", 409, REVIEW_CHANGED, kind="schedule"))

    with ExitStack() as locks:
        return enqueue_command(workspace, "schedule_run", intent, build, schedule_id=schedule_id,
                               before_insert=before_insert)


def admit_direct(workspace, playlist_id, kind, *, source_playlist_ids=None, reviewed=None, on_rejection):
    """Reserve the captured collection/archive without authenticating Spotify."""
    operation_kind = DIRECT_MODELS[kind].kind

    def build(storage):
        return _capture(
            lambda: capture_direct(storage, workspace.id, playlist_id, kind,
                                   source_playlist_ids=source_playlist_ids, reviewed=reviewed), on_rejection,
        )

    intent = {"playlist_id": playlist_id, "source_playlist_ids": source_playlist_ids, "reviewed": reviewed}
    return enqueue_command(workspace, operation_kind, intent, build)
