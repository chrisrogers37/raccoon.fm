"""The first-party browser adapter for routine proposals and reviewed same-playlist graphs."""

import secrets
from contextlib import ExitStack

from sqlalchemy import select

from raccoon.models.db import db
from raccoon.models.routine_graph import RoutineGraph
from raccoon.schemas.playlist_setup_requests import is_playlist_id
from raccoon.services import (
    agent_grants,
    agent_playlist_match,
    agent_playlist_targets,
    agent_setup_apply,
    agent_setup_draft,
    routine_draft,
    routine_graph,
    signed_digest,
)
from raccoon.services.agent_read import ToolError, make_ref, utc_text
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.live_review_scope import fresh_reads
from raccoon.services.playlist_lock import lock_configuration_targets
from raccoon.services.playlist_setup_service import read_state
from raccoon.services.routine_activation_service import RECEIPT_RETENTION
from raccoon.services.routine_graph_activation import GraphError, accept_reviewed_graph
from raccoon.services.routine_policy import ROUTINE_LIMITS
from raccoon.services.track_lock_service import TrackLockService
from raccoon.services.worker_control import WorkerControlClient, review_worker_ready

_PURPOSE = "raccoon.web.graph.approval.v1"


def draft(arguments):
    """Author a draft without picking or reading a playlist."""
    try:
        if "nodes" in arguments:
            return routine_graph.draft_routine_graph(arguments)
        return routine_draft.draft_routine(arguments)
    except routine_draft.InvalidRoutineDraft:
        raise ToolError("invalid_input") from None


def _proposal(target, arguments):
    if "playlist_ref" in arguments or not is_playlist_id(target):
        raise ToolError("invalid_input")
    _, proposal = agent_setup_draft.parse_arguments({"playlist_ref": target, **arguments})
    if proposal.routine and "nodes" in proposal.routine and len(proposal.routine["nodes"]) < 2:
        raise ToolError("invalid_input")
    return proposal


def _observe(api, workspace, target, args, proposal, revision):
    """Use the existing setup review and fresh provider evidence, including the exact pin."""
    if (proposal.items or "nodes" not in proposal.routine or
            proposal.pin and (proposal.pin["action"] != "keep" or not any(
                step["action"] == "shuffle" for node in proposal.routine["nodes"] for step in node["steps"]
            ))):
        raise ToolError("unsupported_change")
    with fresh_reads():
        state = read_state(workspace.id, target)
        pins = TrackLockService.get_locks_for_playlist(workspace.id, target)
        if agent_playlist_targets.setup_revision(state, pins) != revision:
            raise ToolError("review_changed")
    plan = {
        "target_id": target, "revision": revision, "routine": args["routine"],
        "keep_position": proposal.pin["position"] if proposal.pin else None,
    }
    observed = agent_setup_apply._observe(api, workspace, workspace.spotify_connection.spotify_id, state, pins, plan)
    with fresh_reads():
        current = read_state(workspace.id, target)
        current_pins = TrackLockService.get_locks_for_playlist(workspace.id, target)
        if agent_playlist_targets.setup_revision(current, current_pins) != revision:
            raise ToolError("review_changed")
    if not observed.graph_digest:
        raise ToolError("unsupported_change")
    return plan, observed


def _binding(workspace, scope, target, args):
    return {"workspace": workspace.id, "actor": scope, "target": target, "input": fingerprint(args)}


def compare(api, workspace, scope, target, args):
    """Staged changes are always comparison-only. Only an executable graph can receive a signed review."""
    proposal = _proposal(target, args)

    def resolve(value, role):
        if not isinstance(value, str) or not value or not value.isascii():
            raise ToolError("invalid_input")
        if role.startswith("source:") and (not value.isdecimal() or len(value) > 19):
            raise ToolError("invalid_input")
        return value

    comparison, revision = agent_playlist_targets.inspect_bound_setup(
        workspace, workspace.spotify_connection.spotify_id, target, target,
        proposal.pin["position"] if proposal.pin else None, proposal=proposal,
        run_read=lambda read: read(api),
        resolve=resolve,
        seal=lambda value, role: str(value), include_revision=True,
    )
    result = {"comparison": comparison}
    if not proposal.routine or "nodes" not in args["routine"] or proposal.items or (
            proposal.pin and proposal.pin["action"] != "keep"):
        return result
    if comparison["missing"] or proposal.routine["execution"]["support"] != "supported":
        return result
    try:
        plan, observed = _observe(api, workspace, target, args, proposal, revision)
    except ToolError as error:
        if error.code not in ("unsupported_change", "setup_prerequisites", "existing_routine", "pin_unresolved"):
            raise
        if isinstance(error, agent_setup_apply.RoutineLimit):
            return {**result, "blocked_reason": error.limit, "blocked_message": error.next_action}
        return {**result, "blocked_reason": error.code}
    review = {"nonce": secrets.token_urlsafe(24), "revision": plan["revision"], "digest": observed.digest}
    signature = signed_digest.issue(_PURPOSE, {**_binding(workspace, scope, target, args), **review})
    return {
        **result, "approval": {**review, "signature": signature},
        "preview": agent_setup_apply._safe_summary(target, proposal, observed, create_another=False),
    }


def _receipt(graph):
    return {"status": "activated", "graph_ref": make_ref("graph", graph.workspace_id, graph.id),
            "routines": len(graph.plan["nodes"]), "accepted_at": utc_text(graph.accepted_at)}


def decide(api, workspace, scope, target, body, *, inspect_only):
    """Verify the one web approval and recheck all prerequisites while holding the normal admission locks."""
    required = {"proposal", "approval"} if inspect_only else {"proposal", "approval", "confirmed"}
    if set(body) != required or (not inspect_only and body["confirmed"] is not True):
        raise ToolError("invalid_input")
    args, approval = body["proposal"], body["approval"]
    if (not isinstance(args, dict) or not isinstance(approval, dict)
            or set(approval) != {"nonce", "revision", "digest", "signature"}):
        raise ToolError("invalid_input")
    review = {key: approval[key] for key in ("nonce", "revision", "digest")}
    binding = {**_binding(workspace, scope, target, args), **review}
    failure = signed_digest.verify(_PURPOSE, binding, approval["signature"], max_age_s=600)
    if failure and failure != "expired":
        raise ToolError("review_changed")
    key = "web-graph:" + fingerprint(binding)

    def prior():
        return db.session.scalar(select(RoutineGraph).where(
            RoutineGraph.workspace_id == workspace.id, RoutineGraph.request_key == key,
            RoutineGraph.accepted_at >= agent_grants.utcnow() - RECEIPT_RETENTION,
        ))

    existing = prior()
    if existing is not None:
        return _receipt(existing)
    if inspect_only:
        return {"status": "unresolved"}
    if failure:
        raise ToolError("review_expired")
    worker = WorkerControlClient().registrations([])
    if not review_worker_ready(worker, "agent_command_version"):
        raise ToolError("unavailable", retryable=True)
    proposal = _proposal(target, args)
    with ExitStack() as locks:
        if not lock_configuration_targets(locks, [target], session=db.session):
            raise ToolError("playlist_busy", retryable=True)
        existing = prior()
        if existing is not None:
            return _receipt(existing)
        plan, observed = _observe(api, workspace, target, args, proposal, review["revision"])
        if observed.digest != review["digest"]:
            raise ToolError("review_changed")
        if signed_digest.verify(_PURPOSE, binding, approval["signature"], max_age_s=600):
            raise ToolError("review_expired")
        try:
            graph = accept_reviewed_graph(
                db.session, workspace.id, plan["routine"], agent_setup_apply._bindings(plan),
                request_key=key, approved_digest=observed.graph_digest,
                now=agent_grants.utcnow(), api=observed.evidence,
            )
        except GraphError as error:
            if error.code in ROUTINE_LIMITS:
                raise agent_setup_apply.RoutineLimit(error.code, error.sentence) from None
            raise ToolError("review_changed") from None
        result = _receipt(graph)
        db.session.commit()
        return result


def handle(api, workspace, scope, target, action, body):
    if not scope:
        raise ToolError("review_changed")
    try:
        if action == "review":
            return compare(api, workspace, scope, target, body)
        return decide(api, workspace, scope, target, body, inspect_only=action == "receipt")
    except agent_playlist_match.MatchError as error:
        raise ToolError(error.code) from None
    except (KeyError, ValueError, TypeError):
        raise ToolError("invalid_input") from None
