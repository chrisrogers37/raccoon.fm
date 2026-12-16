"""Keep a decision recoverable beyond the short-lived agent preview, without retaining its contents."""

import hashlib
import hmac

from sqlalchemy import select

from shuffify.models.agent_preview import AgentPreview
from shuffify.models.db import RoutineActivationReceipt, db
from shuffify.models.routine_graph import RoutineGraph
from shuffify.schemas.owner.activation import ActivationLookup, ActivationResult
from shuffify.services import agent_grants, agent_read, signed_digest
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.owner.routines import parse
from shuffify.services.routine_activation_service import (
    RECEIPT_RETENTION,
    RoutineActivationService,
    _grant_scope,
)


def preview_digest(ref):
    return hashlib.sha256(ref.encode("ascii")).hexdigest()


def activation_key(context, digest, workspace):
    """Anonymous, non-reversible idempotency key. Do not store the actual preview reference."""
    scope = _grant_scope(workspace.spotify_connection)
    facts = fingerprint([context.workspace_id, context.audience, context.grant_id, context.generation,
                         context.write_version, scope, digest])
    return "owner:" + hmac.digest(signed_digest.key("raccoon.owner.activation.v1"), facts.encode(), "sha256").hex()


def record_standalone(context, digest, workspace, schedule, reviewed_digest):
    # Setup creates a normal schedule directly. Give it the same seven-day lookup as the full editor.
    RoutineActivationReceipt.query.filter(
        RoutineActivationReceipt.workspace_id == workspace.id,
        RoutineActivationReceipt.accepted_at < agent_grants.utcnow() - RECEIPT_RETENTION,
    ).delete(synchronize_session=False)
    db.session.add(RoutineActivationReceipt(
        workspace_id=workspace.id, request_key=activation_key(context, digest, workspace),
        payload_hash=reviewed_digest, accepted_at=schedule.created_at, schedule_id=schedule.id,
        schedule_created_at=schedule.created_at, target_playlist_id=schedule.target_playlist_id,
        **_grant_scope(workspace.spotify_connection),
    ))


def _legacy_receipt(context, digest):
    """Older previews used unrelated random request keys. Report only a retained acceptance."""
    saved = db.session.scalar(select(AgentPreview).filter_by(
        digest=digest, grant_id=context.grant_id, generation=context.generation, write_version=context.write_version,
    ).where(AgentPreview.expires_at > agent_grants.utcnow()))
    if saved and saved.tool in {"preview_routine_create", "preview_routine_edit", "preview_starter",
                                 "preview_playlist_setup"}:
        receipt = saved.receipt or {}
        if (receipt.get("status") in {"applied", "activated"} and receipt.get("accepted_at")
                and ("routine_ref" in receipt or "graph_ref" in receipt)):
            return ActivationResult(status="accepted", accepted_at=receipt["accepted_at"])
    return ActivationResult(status="unresolved")


def get_activation_receipt(context, arguments):
    query = parse(ActivationLookup, arguments)
    if not context.write_enabled:
        raise agent_read.ToolError("scope_denied")
    workspace = agent_read._workspace(context.workspace_id)
    if not agent_read._spotify_visible(workspace):
        raise agent_read.ToolError("not_found")
    digest = preview_digest(query.preview_ref)
    key = activation_key(context, digest, workspace)
    cutoff = agent_grants.utcnow() - RECEIPT_RETENTION
    target = db.session.scalar(select(RoutineActivationReceipt.target_playlist_id).where(
        RoutineActivationReceipt.workspace_id == workspace.id, RoutineActivationReceipt.request_key == key,
        RoutineActivationReceipt.accepted_at >= cutoff,
    ))
    if target:
        receipt, _ = RoutineActivationService.lookup_receipt(workspace, target, key)
        result = ActivationResult(status="unresolved")
        if receipt["status"] in ("accepted_current", "accepted_deleted"):
            routine_ref = (agent_read.make_ref("routine", workspace.id, receipt["schedule_id"])
                           if receipt["status"] == "accepted_current" else None)
            result = ActivationResult(status=receipt["status"], accepted_at=receipt["accepted_at"],
                                      routine_ref=routine_ref)
    else:
        graph = db.session.scalar(select(RoutineGraph).where(
            RoutineGraph.workspace_id == workspace.id, RoutineGraph.request_key == key,
            RoutineGraph.accepted_at >= cutoff,
        ))
        result = (ActivationResult(status="accepted_graph", accepted_at=agent_read.utc_text(graph.accepted_at),
                                   graph_ref=agent_read.make_ref("graph", workspace.id, graph.id))
                  if graph else _legacy_receipt(context, digest))
    agent_grants.require_write(db.session, context)
    return result.model_dump(mode="json", exclude_none=True)
