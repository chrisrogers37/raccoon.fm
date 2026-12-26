"""One reviewed change per opaque reference. The connected agent relays the user's decision."""

import hashlib
import json
import secrets
from datetime import datetime, timedelta

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import db
from raccoon.schemas.owner import outcomes
from raccoon.schemas.owner.routines import RunPreviewRequest
from raccoon.schemas.owner.starter import StarterVisit
from raccoon.services import agent_grants, agent_playlist_targets, agent_setup_draft, signed_digest
from raccoon.services.agent_read import ToolError, _inline_schema, output_schema, utc_text, valid_opaque_ref
from raccoon.services.agent_reorder_preview import ReorderRejected
from raccoon.services.owner.bindings import CONFIGURATION, QUEUED
from raccoon.services.routine_draft import object_schema as obj
from raccoon.services.worker_control import WorkerControlClient, review_worker_ready

REORDER = "preview_reorder"
SETUP = "preview_playlist_setup"
RUN = "preview_routine_run"
GET = "get_preview"
APPLY = "apply_preview"
CANCEL = "cancel_preview"
LOCAL = {operation.tool: operation for operation in CONFIGURATION}
DURABLE = {operation.tool: operation for operation in QUEUED}
ADMISSIONS = (REORDER, RUN, *DURABLE)
PREVIEWS = (*ADMISSIONS, SETUP, *LOCAL)
VISIT = "record_starter_visit"
TOOLS = (*PREVIEWS, GET, APPLY, CANCEL, VISIT)
_PURPOSE = "raccoon.agent.preview.v1"
_TTL = timedelta(minutes=10)
_RECEIPT_TTL = timedelta(days=1)
_KEEP_REVIEW = "Keep the exact preview_ref private in this conversation for the next turn."
_RECOVER = (
    "Use get_preview to recover the review or its receipt. If a submission may have succeeded and you "
    "lost its reference, check list_activity and stop before resubmitting."
)
INSTRUCTIONS = (
    "This connection allows changes. A draft is never permission to save. For a requested change, use "
    "the matching preview tool. To run an existing routine once, "
    "use list_routines and get_routine to identify it, then preview_routine_run. Ask which one if ambiguous. "
    f"{_KEEP_REVIEW} {_RECOVER} Show the target the user supplied and the complete proposed change, including "
    "order or schedule and dependencies. Ask for a simple yes. Wait for the user's next message. Only then "
    "apply that exact preview. Never confirm for the user. If they decline, use cancel_preview. A different "
    "request, lost reference or expired preview needs a new preview and confirmation. "
    "Accepted runs, restores and reorders are queued. Use get_run to verify each effect before reporting success. "
    "A preview's move_count counts contiguous range moves. Compare positions to explain which rows change. "
    "For an immediate collection action, use preview_collection_run. inbox_verified means tracks were staged "
    "in the Inbox without a playlist write. Approved routines continue in raccoon.fm when the agent is disconnected."
)
_DESCRIPTION = {
    **{op.tool: op.description for op in (*CONFIGURATION, *QUEUED)},
    VISIT: "Record an explicit visit to a guided example the user chose to view. Never call for discovery.",
    REORDER: "Preview Newest First on an owned playlist, preserving pins. Resolve the user's exact link or name "
             "first. Position mapping lists original positions in the proposed order, starting at 1. Show every "
             "position and pinned slot. Explain that track titles are private and unavailable in chat. "
             "If the user needs titles do not ask for approval. No playlist write.",
    SETUP: "Preview saving settings or activating a scheduled routine or graph. Use changes OR routine, "
           "separately. With a sort you may include pin action keep. Save required settings first. "
           "Show the effects, affected routines, exact schedule and dependencies. If existing_routine, ask "
           "whether to add a separate routine. Use create_another only if the user explicitly asks for an "
           "additional schedule. Ask for a separate yes to save.",
    RUN: "Review one manual run of the selected saved routine. Its timer and enabled state will not change. "
         "A graph anchor runs alone. No graph cascade. Show the saved action and time, affected resources, "
         "pins, any position mapping and warnings. Even zero moves need a separate yes to record a run.",
    GET: "Recover this connection's exact review, cancellation or acceptance receipt without applying anything.",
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
    **{op.tool: _inline_schema(op.request) for op in (*CONFIGURATION, *QUEUED)},
    RUN: RunPreviewRequest.model_json_schema(),
    VISIT: _inline_schema(StarterVisit),
    GET: obj({"preview_ref": _REF}),
    APPLY: obj({"preview_ref": _REF, "confirmed": {"type": "boolean", "const": True}}),
    CANCEL: obj({"preview_ref": _REF}),
}


RESULTS = {
    **dict.fromkeys((REORDER, SETUP, RUN), outcomes.PREVIEW),
    **{entry.tool: entry.result for entry in (*CONFIGURATION, *QUEUED)},
    GET: outcomes.RECOVERED,
    APPLY: outcomes.APPLIED,
    CANCEL: (outcomes.Cancelled,),
    VISIT: (outcomes.VisitReceipt,),
}
# Like the input schemas, these are static. Tool availability is still checked per request.
_OUTPUT = {
    name: output_schema({"anyOf": [_inline_schema(model) for model in models]})
    for name, models in RESULTS.items()
}


def definitions():
    operations = {**LOCAL, **DURABLE}
    # A client promoted to write access may refresh tools without reinitializing.
    # Keep conversation guidance out of the shared CLI help.
    guidance = {GET: f" {_KEEP_REVIEW}", APPLY: f" {_RECOVER}"}
    return [{
        "name": name, "description": _DESCRIPTION[name] + guidance.get(name, ""), "inputSchema": _INPUT[name],
        "outputSchema": _OUTPUT[name],
        "annotations": {
            "readOnlyHint": name == GET, "destructiveHint": name == APPLY,
            "idempotentHint": name in (APPLY, CANCEL, GET, VISIT),
            "openWorldHint": (operations[name].provider_read if name in operations
                              else name not in (CANCEL, GET, VISIT)),
        },
    } for name in TOOLS]


def _cipher():
    return AESGCM(signed_digest.key(_PURPOSE))


def _aad(row):
    return f"{row.grant_id}:{row.generation}:{row.write_version}:{row.tool}:{row.digest}".encode()


def _digest(ref):
    return hashlib.sha256(ref.encode("ascii")).hexdigest()


def _prepare(context, tool, args):
    if tool == REORDER:
        from raccoon.services import agent_reorder

        if set(args) != {"playlist_ref"}:
            raise ToolError("invalid_input")
        workspace, _, binding = agent_playlist_targets.current_binding(context)
        target = agent_playlist_targets.open_reference(context, binding, args["playlist_ref"])
        private, public = agent_reorder.prepare(context, target)
    elif tool in DURABLE:
        operation = DURABLE[tool]
        if operation.domain in ("direct", "creation"):
            private, public = operation.service().prepare(context, tool, args)
        else:
            private, public = operation.service().prepare(context, args)
    elif tool in LOCAL:
        private, public = LOCAL[tool].service().prepare(context, tool, args)
    elif tool == RUN:
        from raccoon.services.owner import routine_run

        private, public = routine_run.prepare(context, args)
    else:
        from raccoon.services import agent_setup_apply

        private, public = agent_setup_apply.prepare(context, args)
    grant = agent_grants.require_write(db.session, context)
    if tool == REORDER:
        # Reorder reads in its own transaction. Fence withdrawal through the preview commit.
        agent_playlist_targets.require_current_binding(context, workspace, binding, write=True)
    if public.get("status") in ("no_changes", "owner_review_required"):
        return public
    now = agent_grants.utcnow()
    expires = min(now + _TTL, context.expires_at, grant.expires_at)
    if public.get("expires_at"):
        expires = min(expires, datetime.fromisoformat(public["expires_at"]))
    if expires <= now:
        raise ToolError("review_expired")
    ref = private.pop("_activation_preview_ref", None) or secrets.token_urlsafe(24)
    row = AgentPreview(digest=_digest(ref), grant_id=context.grant_id, generation=context.generation,
                       write_version=context.write_version, tool=tool, expires_at=expires)
    nonce = secrets.token_bytes(12)
    # Keep the original safe projection alongside the sealed plan for review on another invocation.
    sealed = {"private": private, "public": public}
    row.plan = nonce + _cipher().encrypt(nonce, json.dumps(sealed).encode(), _aad(row))
    db.session.add(row)
    return {**public, "status": "preview", "requires_confirmation": True,
            "preview_ref": ref, "expires_at": utc_text(expires)}


def _preview(storage, context, digest, *, lock=False):
    query = select(AgentPreview).filter_by(digest=digest, grant_id=context.grant_id,
                                           write_version=context.write_version)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = storage.scalar(query)
    # OAuth renewal replaces the access token, not the connection. A terminal
    # receipt has no executable plan. Never revive a pending or rotated preview.
    if row is None or (row.generation != context.generation and not (
        context.token_class == agent_grants.OAUTH_CLASS and row.generation < context.generation
        and row.plan is None and row.receipt is not None
    )):
        raise ToolError("not_found")
    if row.expires_at <= agent_grants.utcnow():
        raise ToolError("review_expired")
    return row


def has_receipt(context, ref):
    """Whether a preview has its receipt, after waiting for a decision under way. The caller ends the transaction.

    The receipt is stored together with the change, so without one nothing has started.
    """
    return _preview(db.session, context, _digest(ref), lock=True).receipt is not None


def _finish(storage, context, digest, receipt):
    # Lock only at admission, after provider reads. Race losers roll their staged work back.
    agent_grants.require_write(storage, context)
    row = _preview(storage, context, digest, lock=True)
    if row.receipt is not None:
        if row.tool in (RUN, *DURABLE, *LOCAL) and row.receipt == receipt:
            return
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
    if tool == GET:
        agent_grants.require_write(db.session, context)
    row = _preview(db.session, context, digest, lock=tool == GET)
    if row.receipt is not None:
        agent_grants.require_write(db.session, context)
        if tool != GET and (row.receipt["status"] == "cancelled") != (tool == CANCEL):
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
    if tool == GET:
        if "public" not in plan:
            # A pre-migration preview is still applicable but cannot be reconstructed faithfully.
            raise ToolError("review_changed")
        return {**plan["public"], "status": "preview", "requires_confirmation": True,
                "preview_ref": ref, "expires_at": utc_text(row.expires_at)}
    plan = plan.get("private", plan)
    if row.tool in ADMISSIONS or plan.get("routine") or plan.get("watch_timing"):
        # A previous worker can still lead during a rolling deployment. It would give
        # every graph node its own timer and does not understand occurrence-only moves.
        worker = WorkerControlClient().registrations([])
        required = ["agent_command_version"]
        if row.tool in DURABLE:
            domain = DURABLE[row.tool].domain
            if domain == "draft_commit" and (plan.get("membership") or plan.get("replace_order")
                                             or plan.get("order_method") == "unchanged"):
                required.append("workshop_review_version")
            if domain == "cleanup" or (domain == "draft_commit" and plan.get("tasks")):
                required.append("cleanup_review_version")
            if domain == "unarchive":
                required.append("unarchive_review_version")
            if domain == "creation":
                required.append("asset_review_version")
        if not review_worker_ready(worker, *required):
            raise ToolError("unavailable", retryable=True)
    if row.tool in ADMISSIONS:
        from raccoon.services import agent_reorder

        if row.tool == RUN:
            from raccoon.services.owner import routine_run as admitted

            if not admitted.order_worker_ready(plan, worker):
                raise ToolError("unavailable", retryable=True)
        elif row.tool in DURABLE:
            admitted = DURABLE[row.tool].service()
        else:
            admitted = agent_reorder
        # Admission owns a separate transaction. End our read before it locks the queue.
        db.session.rollback()
        try:
            return admitted.apply(context, plan, digest,
                                  on_admit=lambda storage, receipt: _finish(storage, context, digest, receipt))
        except (ToolError, ReorderRejected):
            # A parallel decision can finish between reading this preview and checking the live baseline.
            # Recover only its exact locked receipt after discarding any work staged by this request.
            db.session.rollback()
            agent_grants.require_write(db.session, context)
            saved = _preview(db.session, context, digest, lock=True).receipt
            if saved and saved.get("status") == "accepted":
                return saved
            raise
    if row.tool in LOCAL:
        def prior_receipt():
            previous = _preview(db.session, context, digest, lock=True).receipt
            if previous and previous.get("status") == "cancelled":
                raise ToolError("review_changed")
            return previous

        operation = LOCAL[row.tool]
        if operation.domain == "pins":
            # The service commits while the playlist lock is still held.
            return operation.service().apply(
                context, plan, prior_receipt=prior_receipt,
                on_apply=lambda receipt: _finish(db.session, context, digest, receipt),
            )
        receipt = operation.service().apply(context, plan, prior_receipt=prior_receipt)
        _finish(db.session, context, digest, receipt)
        return receipt
    if row.tool != SETUP:
        raise ToolError("review_changed")
    from raccoon.services import agent_setup_apply

    receipt = agent_setup_apply.apply(context, plan, digest)
    _finish(db.session, context, digest, receipt)
    return receipt


def run(tool, context, args):
    try:
        if tool == VISIT:
            from raccoon.services.owner.starter import record_starter_visit

            agent_grants.require_write(db.session, context)
            data = record_starter_visit(context, args)
        elif tool in PREVIEWS:
            data = _prepare(context, tool, args)
        else:
            data = _decide(context, tool, args)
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
