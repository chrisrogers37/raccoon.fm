"""One reviewed change per opaque reference. The connected agent relays the user's decision."""

import hashlib
import json
import secrets
from datetime import datetime, timedelta

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from shuffify.models.agent_preview import AgentPreview
from shuffify.models.db import db
from shuffify.services import agent_grants, agent_playlist_targets, agent_setup_draft, signed_digest
from shuffify.services.agent_read import ToolError, utc_text, valid_opaque_ref
from shuffify.services.agent_reorder_preview import ReorderRejected
from shuffify.services.routine_draft import object_schema as obj
from shuffify.services.worker_control import WorkerControlClient

REORDER = "preview_reorder"
SETUP = "preview_playlist_setup"
APPLY = "apply_preview"
CANCEL = "cancel_preview"
TOOLS = (REORDER, SETUP, APPLY, CANCEL)
_PURPOSE = "raccoon.agent.preview.v1"
_TTL = timedelta(minutes=10)
_RECEIPT_TTL = timedelta(days=1)
INSTRUCTIONS = (
    "This connection allows changes. A draft is never permission to save. For a requested change, use "
    "preview_reorder or preview_playlist_setup. Show the target the user supplied, the complete proposed "
    "change, including order or schedule and dependencies, and ask for a simple yes. Wait for the user's "
    "next message. Only then apply that exact preview. Never confirm for the user. If they change their "
    "mind, cancel it. A different request or expired preview needs a new preview and confirmation. "
    "An accepted reorder is queued. Use get_operation_status to verify it before reporting success. "
    "Approved routines continue in Raccoon when the agent is disconnected."
)
_DESCRIPTION = {
    REORDER: "Preview Newest First on an owned playlist, preserving pins. Resolve the user's exact link or name "
             "first. Position mapping lists original positions in the proposed order, starting at 1. Show every "
             "position and pinned slot. Explain that track titles are private and unavailable in chat. "
             "If the user needs titles do not ask for approval. No playlist write.",
    SETUP: "Preview saving settings or activating a scheduled routine or graph. Use changes OR routine, "
           "separately. With a sort you may include pin action keep. Save required settings first. "
           "Show the effects, affected routines, exact schedule and dependencies. If existing_routine, ask "
           "whether to add a separate routine. Use create_another only if the user explicitly asks for an "
           "additional schedule. Ask for a separate yes to save.",
    APPLY: "Apply exactly the change just reviewed. Set confirmed to true only after the user says yes in "
           "response to that preview. Repeat the same reference to recover the same receipt.",
    CANCEL: "Discard an unconfirmed preview. This cannot undo an accepted operation or stop a saved routine.",
}
_REF = {"type": "string", "pattern": "^[A-Za-z0-9_-]{32}$"}
_INPUT = {
    REORDER: obj({"playlist_ref": agent_setup_draft.INPUT_SCHEMA["properties"]["playlist_ref"]}),
    SETUP: {
        **agent_setup_draft.INPUT_SCHEMA,
        "properties": {**agent_setup_draft.INPUT_SCHEMA["properties"], "create_another": {"type": "boolean"}},
    },
    APPLY: obj({"preview_ref": _REF, "confirmed": {"type": "boolean", "const": True}}),
    CANCEL: obj({"preview_ref": _REF}),
}


def definitions():
    return [{
        "name": name, "description": _DESCRIPTION[name], "inputSchema": _INPUT[name],
        "annotations": {"readOnlyHint": False, "destructiveHint": name == APPLY,
                        "idempotentHint": name in (APPLY, CANCEL), "openWorldHint": name != CANCEL},
    } for name in TOOLS]


def _cipher():
    return AESGCM(signed_digest.key(_PURPOSE))


def _aad(row):
    return f"{row.grant_id}:{row.generation}:{row.write_version}:{row.tool}:{row.digest}".encode()


def _digest(ref):
    return hashlib.sha256(ref.encode("ascii")).hexdigest()


def _prepare(context, tool, args):
    if tool == REORDER:
        from shuffify.services import agent_reorder

        if set(args) != {"playlist_ref"}:
            raise ToolError("invalid_input")
        workspace, _, binding = agent_playlist_targets._begin(context)
        target = agent_playlist_targets._open(context, binding, args["playlist_ref"])
        private, public = agent_reorder.prepare(context, target)
    else:
        from shuffify.services import agent_setup_apply

        private, public = agent_setup_apply.prepare(context, args)
    grant = agent_grants.require_write(db.session, context)
    if tool == REORDER:
        # Reorder reads in its own transaction. Fence withdrawal through the preview commit.
        agent_playlist_targets.require_current_binding(context, workspace, binding, write=True)
    if public.get("status") == "no_changes":
        return public
    now = agent_grants.utcnow()
    expires = min(now + _TTL, context.expires_at, grant.expires_at)
    if public.get("expires_at"):
        expires = min(expires, datetime.fromisoformat(public["expires_at"]))
    if expires <= now:
        raise ToolError("review_expired")
    ref = secrets.token_urlsafe(24)
    row = AgentPreview(digest=_digest(ref), grant_id=context.grant_id, generation=context.generation,
                       write_version=context.write_version, tool=tool, expires_at=expires)
    nonce = secrets.token_bytes(12)
    row.plan = nonce + _cipher().encrypt(nonce, json.dumps(private).encode(), _aad(row))
    db.session.add(row)
    return {**public, "status": "preview", "requires_confirmation": True,
            "preview_ref": ref, "expires_at": utc_text(expires)}


def _preview(storage, context, digest, *, lock=False):
    query = select(AgentPreview).filter_by(digest=digest, grant_id=context.grant_id,
                                           generation=context.generation, write_version=context.write_version)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = storage.scalar(query)
    if row is None:
        raise ToolError("not_found")
    if row.expires_at <= agent_grants.utcnow():
        raise ToolError("review_expired")
    return row


def _finish(storage, context, digest, receipt):
    # Lock only at admission, after provider reads. Race losers roll their staged work back.
    agent_grants.require_write(storage, context)
    row = _preview(storage, context, digest, lock=True)
    if row.receipt is not None:
        raise ToolError("review_changed")
    row.plan, row.receipt = None, receipt
    # A lost response at the approval deadline must still be recoverable after it.
    row.expires_at = agent_grants.utcnow() + _RECEIPT_TTL


def _decide(context, tool, args):
    ref = args.get("preview_ref")
    if not valid_opaque_ref(ref) or args.keys() != _INPUT[tool]["properties"].keys():
        raise ToolError("invalid_input")
    if tool == APPLY and args["confirmed"] is not True:
        raise ToolError("invalid_input")
    digest = _digest(ref)
    row = _preview(db.session, context, digest)
    if row.receipt is not None:
        agent_grants.require_write(db.session, context)
        if (row.receipt["status"] == "cancelled") != (tool == CANCEL):
            raise ToolError("review_changed")
        return row.receipt
    if tool == CANCEL:
        receipt = {"status": "cancelled"}
        _finish(db.session, context, digest, receipt)
        return receipt
    try:
        plan = json.loads(_cipher().decrypt(row.plan[:12], row.plan[12:], _aad(row)))
    except (InvalidTag, ValueError):
        raise ToolError("review_changed") from None
    if row.tool == REORDER or plan.get("routine"):
        # A previous worker can still lead during a rolling deployment. It would give
        # every graph node its own timer and does not understand occurrence-only moves.
        worker = WorkerControlClient().registrations([])
        if (not worker or worker.get("agent_command_version") != 1 or worker.get("leader") is not True
                or worker.get("scheduler_running") is not True):
            raise ToolError("unavailable", retryable=True)
    if row.tool == REORDER:
        from shuffify.services import agent_reorder

        # Admission owns a separate transaction. End our read before it locks the queue.
        db.session.rollback()
        return agent_reorder.apply(context, plan, digest,
                                   on_admit=lambda storage, receipt: _finish(storage, context, digest, receipt))
    if row.tool != SETUP:
        raise ToolError("review_changed")
    from shuffify.services import agent_setup_apply

    receipt = agent_setup_apply.apply(context, plan, digest)
    _finish(db.session, context, digest, receipt)
    return receipt


def run(tool, context, args):
    try:
        data = _prepare(context, tool, args) if tool in (REORDER, SETUP) else _decide(context, tool, args)
    except ReorderRejected as error:
        code = {
            "indistinguishable_copies": "ambiguous_copy", "unsupported_playlist_items": "unsupported_order",
            "playlist_needs_review": "check_playlist",
        }.get(error.code, error.code)
        if code not in agent_grants.WRITE_ERRORS and code not in ("invalid_input", "unavailable", "not_found",
                                                                   "rate_limited"):
            code = "review_changed"
        raise ToolError(code, retryable=error.retryable, retry_after_s=error.retry_after_s) from None
    return data, data.get("run_ref")
