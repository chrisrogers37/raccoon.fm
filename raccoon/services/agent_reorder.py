"""Headless Newest First review and admission to the durable Workshop writer.

Only the transport can record conversational confirmation. It keeps the private
plan server-side, presents the safe preview, and calls apply with that plan and
the same request key on retries of the confirmed write.
"""

import secrets
from contextlib import ExitStack
from datetime import datetime, timedelta

from flask import current_app, has_request_context
from flask_limiter.errors import RateLimitExceeded
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from raccoon.enums import ConnectionStatus
from raccoon.models.db import JobExecution, SpotifyConnection, TrackLock, Workspace, db
from raccoon.schemas.playlist_setup_requests import is_playlist_id
from raccoon.services import agent_grants, signed_digest
from raccoon.services.agent_read import make_ref, utc_text
from raccoon.services.agent_reorder_preview import ReorderRejected
from raccoon.services.agent_reorder_reader import read_preview_baseline
from raccoon.services.agent_reorder_review import build_review, public_review
from raccoon.services.executors.base_executor import JobExecutionError, JobExecutorService
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.commands.schemas import WorkshopCommitCommand
from raccoon.services.operations.history import HistoryStore
from raccoon.services.operations.repository import (
    BusyOperation,
    OperationRepository,
    OutstandingOperationLimit,
    PlaylistNeedsReview,
    RequestKeyConflict,
)
from raccoon.services.playlist_lock import lock_configuration_targets
from raccoon.services.playlist_service import PlaylistAccessError
from raccoon.services.track_lock_service import TrackLockService
from raccoon.services.workshop_commit_service import (
    IncompletePlaylistRead,
    PlaylistChangedDuringRead,
    UnsupportedPlaylistItems,
)
from raccoon.services.workspace_control import WorkspaceAdmissionBlocked, read_control
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy, guard_spotify_dispatch
from raccoon.spotify.exceptions import (
    SpotifyError,
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyQuotaExceededError,
    SpotifyRateLimitError,
    SpotifyRefreshUnavailable,
)

REVIEW_TTL = timedelta(minutes=10)
_PURPOSE = "shuffify.agent.newest_first.v1"


def _grant_scope(context):
    return {
        "workspace_id": context.workspace_id,
        "grant_id": context.grant_id,
        "grant_ref": context.grant_ref,
        "generation": context.generation,
        "write_version": context.write_version,
    }


def _connection_scope(storage, workspace_id):
    connection = storage.execute(select(
        SpotifyConnection.id, SpotifyConnection.spotify_id, SpotifyConnection.credential_generation,
        SpotifyConnection.control_generation,
    ).where(SpotifyConnection.workspace_id == workspace_id, SpotifyConnection.status == ConnectionStatus.OK)
    ).one_or_none()
    control = read_control(storage, workspace_id)
    if (connection is None or not connection.spotify_id or control.state != "active"
            or connection.control_generation != control.generation):
        raise ReorderRejected("unavailable")
    return {
        "id": connection.id,
        "owner": connection.spotify_id,
        "credential_generation": connection.credential_generation,
        "control_generation": connection.control_generation,
        "control_changed_at": utc_text(control.changed_at),
    }


def _require_connection(storage, context, connection):
    if _connection_scope(storage, context.workspace_id) != connection:
        raise ReorderRejected("review_changed")


def _pins(storage, context, playlist_id):
    return storage.scalars(select(TrackLock).where(
        TrackLock.workspace_id == context.workspace_id, TrackLock.spotify_playlist_id == playlist_id,
        TrackLockService._active_filter(),
    )).all()


def _read(context, playlist_id, connection):
    def still_allowed(storage):
        if not agent_grants.playlist_access_current(storage, context):
            raise SpotifyDispatchBlocked()
        _require_connection(storage, context, connection)

    # Release the local transaction before a network attempt. The transport
    # takes its own workspace lock for each outbound request and refresh.
    with Session(db.engine) as storage:
        workspace = storage.get(Workspace, context.workspace_id, options=[joinedload(Workspace.spotify_connection)])
        _require_connection(storage, context, connection)
    try:
        with guard_spotify_dispatch(None, under_lock=still_allowed):
            return read_preview_baseline(
                JobExecutorService._get_spotify_api(workspace), playlist_id, connection["owner"],
            )
    except (PlaylistAccessError, SpotifyForbiddenError, SpotifyNotFoundError):
        raise ReorderRejected("not_found") from None
    except UnsupportedPlaylistItems:
        raise ReorderRejected("unsupported_playlist_items") from None
    except PlaylistChangedDuringRead:
        raise ReorderRejected("review_changed") from None
    except SpotifyRateLimitError as error:
        raise ReorderRejected("rate_limited", retryable=not isinstance(error, SpotifyQuotaExceededError),
                              retry_after_s=error.retry_after) from None
    except (SpotifyDispatchBusy, SpotifyRefreshUnavailable) as error:
        raise ReorderRejected("unavailable", retryable=True, retry_after_s=error.retry_after) from None
    except (IncompletePlaylistRead, SpotifyError, JobExecutionError):
        raise ReorderRejected("unavailable", retryable=True) from None


def _require_unexpired(plan, context, grant):
    now = agent_grants.utcnow()
    if now >= min(context.expires_at, grant.expires_at):
        raise agent_grants.AgentAuthError("invalid")
    if now >= datetime.fromisoformat(plan["expires_at"]):
        raise ReorderRejected("review_expired")


def prepare(context, playlist_id):
    """Return a private JSON plan and a safe preview of one owned Spotify playlist."""
    if not is_playlist_id(playlist_id):
        raise ReorderRejected("invalid_input")
    with Session(db.engine) as storage, storage.begin():
        agent_grants.require_write(storage, context)
        connection = _connection_scope(storage, context.workspace_id)
    observed = _read(context, playlist_id, connection)
    with Session(db.engine) as storage, storage.begin():
        grant = agent_grants.require_write(storage, context)
        _require_connection(storage, context, connection)
        review = build_review(observed, _pins(storage, context, playlist_id))
        expires_at = min([
            utc_text(agent_grants.utcnow() + REVIEW_TTL), utc_text(context.expires_at), utc_text(grant.expires_at),
            *(pin["expires_at"] for pin in review["pins"] if pin["expires_at"] is not None),
        ])
        plan = {
            "version": 1, "review_id": secrets.token_urlsafe(16), "grant": _grant_scope(context),
            "connection_digest": fingerprint(connection), "playlist_id": playlist_id,
            "review_digest": fingerprint(review), "move_count": review["move_count"], "expires_at": expires_at,
        }
        _require_unexpired(plan, context, grant)
    return {**plan, "seal": signed_digest.issue(_PURPOSE, plan)}, public_review(review, expires_at=expires_at)


def _load_plan(context, private_plan):
    try:
        if not isinstance(private_plan, dict):
            raise ReorderRejected("review_invalid")
        plan = dict(private_plan)
        seal = plan.pop("seal")
        error = signed_digest.verify(_PURPOSE, plan, seal, max_age_s=int(REVIEW_TTL.total_seconds()))
        # An expired review may still identify an already accepted operation.
        if error not in (None, "expired") or plan["version"] != 1 or plan["grant"] != _grant_scope(context):
            raise ReorderRejected("review_invalid")
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ReorderRejected("review_invalid") from None
    return plan


def _receipt(context, operation_id):
    return {"status": "accepted", "run_ref": make_ref("run", context.workspace_id, operation_id)}


def _accepted(storage, context, key, intent):
    existing = storage.execute(select(JobExecution.id, JobExecution.kind, JobExecution.payload).where(
        JobExecution.workspace_id == context.workspace_id, JobExecution.request_key == key,
    )).one_or_none()
    if existing is None:
        return None
    if existing.kind != "workshop_commit" or (existing.payload or {}).get("intent") != intent:
        raise ReorderRejected("request_key_conflict")
    return _receipt(context, existing.id)


def history_scope(context):
    """All direct changes on this grant share its existing history, independent of browser sessions."""
    return fingerprint({"purpose": _PURPOSE, "workspace_id": context.workspace_id, "grant_id": context.grant_id})


def reorder_command(playlist_id, observed, sources, pin_revision, *, triggered_by):
    """Capture a fully reviewed permutation without sampling again."""
    return WorkshopCommitCommand(
        playlist_id=playlist_id, baseline_track_uris=list(observed.track_uris),
        track_uris=[observed.track_uris[source] for source in sources],
        baseline_added_at=observed.track_added_at, sources=sources,
        agent_reorder_pin_revision=pin_revision,
        baseline_snapshot_id=observed.snapshot_id,
        triggered_by=triggered_by,
    )


def capture_reorder(storage, context, playlist_id, observed, sources, pin_revision):
    command = reorder_command(playlist_id, observed, sources, pin_revision, triggered_by="agent")
    history = HistoryStore(session=storage).capture(context.workspace_id, history_scope(context), [playlist_id])
    return command, history


def _command_payload(storage, context, playlist_id, observed, review):
    command, history = capture_reorder(
        storage, context, playlist_id, observed, review["sources"], fingerprint(review["pins"]),
    )
    return [playlist_id], {"version": 1, "command": command.model_dump(mode="json"), "history": history}


def apply(context, private_plan, request_key, *, on_admit=None):
    """Revalidate a confirmed plan and return its durable admission receipt.

    For a newly reserved operation, on_admit(storage, receipt) may record the
    confirmation in this transaction or raise to roll back admission.
    """
    if not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 128:
        raise ReorderRejected("invalid_input")
    plan = _load_plan(context, private_plan)
    playlist_id = plan["playlist_id"]
    key = "agent-reorder:" + fingerprint([context.grant_id, request_key])
    intent = {"review": fingerprint(plan)}
    with Session(db.engine) as storage, storage.begin():
        grant = agent_grants.require_write(storage, context)
        receipt = _accepted(storage, context, key, intent)
        if receipt is not None:
            return receipt
        _require_unexpired(plan, context, grant)
        connection = _connection_scope(storage, context.workspace_id)
        if fingerprint(connection) != plan["connection_digest"]:
            raise ReorderRejected("review_changed")
        if not plan["move_count"]:
            return {"status": "no_changes"}

    observed = _read(context, playlist_id, connection)
    repository = OperationRepository()
    try:
        with ExitStack() as locks, repository._transaction(write=True) as storage:
            # Ordinary admission takes the queue owner lock before the workspace
            # row. Keep that order when checking the grant in the same transaction.
            repository._admission_locks(storage, targets=(), workspace_id=context.workspace_id, request_key=key,
                                        schedule_id=None, scheduled_for=None)
            grant = agent_grants.require_write(storage, context)
            receipt = _accepted(storage, context, key, intent)
            if receipt is not None:
                return receipt
            _require_unexpired(plan, context, grant)
            _require_connection(storage, context, connection)
            if not lock_configuration_targets(locks, [playlist_id], session=storage):
                raise ReorderRejected("playlist_busy", retryable=True)
            try:
                fresh = build_review(observed, _pins(storage, context, playlist_id))
            except ReorderRejected:
                raise ReorderRejected("review_changed") from None
            if fingerprint(fresh) != plan["review_digest"]:
                raise ReorderRejected("review_changed")

            def capture(admission):
                with ExitStack() as request_budget:
                    if has_request_context():
                        request_budget.enter_context(current_app.extensions["interactive_queue_limit"])
                    return _command_payload(admission, context, playlist_id, observed, fresh)

            accepted = repository.enqueue(
                kind="workshop_commit", workspace_id=context.workspace_id, intent=intent, command_factory=capture,
                request_key=key, storage=storage, before_insert=lambda: _require_unexpired(plan, context, grant),
            )
            receipt = _receipt(context, accepted.id)
            if on_admit is not None:
                on_admit(storage, receipt)
            return receipt
    except PlaylistNeedsReview:
        raise ReorderRejected("playlist_needs_review") from None
    except BusyOperation:
        raise ReorderRejected("playlist_busy", retryable=True) from None
    except RequestKeyConflict:
        raise ReorderRejected("request_key_conflict") from None
    except (OutstandingOperationLimit, RateLimitExceeded):
        raise ReorderRejected("rate_limited", retryable=True) from None
    except WorkspaceAdmissionBlocked:
        raise ReorderRejected("unavailable") from None
