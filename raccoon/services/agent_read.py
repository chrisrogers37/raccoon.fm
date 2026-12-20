"""Model-safe read tools for workspace agents: setup status, recent activity and one operation's status.

The base tools read local rows. The playlist tools read Spotify to resolve a
user-supplied name or URL and check raccoon.fm setup, and the draft tools only propose.
No Spotify identifier, playlist name, track, user label or provider text reaches a result:
each field below is built from a closed enum, a time, a count, an opaque
reference or a fixed string. Browser serializers are not reused for output.

An opaque reference is an AES-SIV (RFC 5297) sealing of the 8-byte row id, with the
kind and workspace as associated data (24 bytes, 32 unpadded base64url characters), so
the id is not readable, a reference for one workspace
never opens in another, and a forged, foreign or missing one is the same
``not_found``. A cursor is AES-GCM sealed under the same purpose-derived key
family and bound to its tool and workspace.
"""

import base64
import json
import re
import secrets
import struct
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, AESSIV
from flask import current_app
from sqlalchemy import BigInteger, and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB

from raccoon.enums import ActivityType
from raccoon.models.activity_feed import OPERATION_TYPES, WorkspaceFeedEvent
from raccoon.models.db import ActivityLog, JobExecution, Workspace, db
from raccoon.services import agent_playlist_targets as targets
from raccoon.services import agent_setup_draft as setup_draft
from raccoon.services import routine_draft, routine_graph, signed_digest
from raccoon.services.agent_grants import SCOPE_READ, WRITE_ERRORS
from raccoon.services.agent_playlist_match import MAX_NAME_LENGTH, MAX_URL_LENGTH
from raccoon.services.owner.bindings import READS

INSTRUCTIONS = "Read-only access to one raccoon.fm workspace, its playlists, saved routines, settings and activity."
LOOKUP_TOOLS = ("resolve_playlist", "get_playlist_setup")
PUBLIC_READS = {operation.tool: operation for operation in READS}
OWNER_READS = {op.tool: (op.request, op.result, op.description) for op in READS if op.domain in ("routines", "graphs")}
READ_TOOLS = ("get_setup_status", "list_recent_activity", "get_operation_status",
              *(op.tool for op in READS if not op.provider_read), *LOOKUP_TOOLS,
              *(op.tool for op in READS if op.provider_read))
DRAFTERS = {"draft_routine": routine_draft.draft_routine, "draft_routine_graph": routine_graph.draft_routine_graph}
ALL_TOOLS = (*READ_TOOLS, *DRAFTERS, setup_draft.TOOL)
MAX_INPUT_BYTES = 4096
MAX_BATCH_INPUT_BYTES = 8192
# ASCII-escaped Unicode can take three times its UTF-8 size. Ordinary JSON spacing
# costs less per byte than that. Bound JSON-RPC framing separately from normalized intent.
MAX_WIRE_BYTES = 3 * MAX_BATCH_INPUT_BYTES + 1024
_PLAYLIST_REF = re.compile(r"[A-Za-z0-9_-]+")
MAX_CURSOR = 512
MAX_RESPONSE_BYTES = 32768
DEFAULT_LIMIT, MAX_LIMIT = 20, 50
# An operation still queued or running this long after its last sign of progress is reported as overdue.
# A deferral deadline (a Retry-After the queue is honoring) and a heartbeat both count as progress.
OVERDUE_SECONDS = 900
CURSOR_PURPOSE = "shuffify.agent.cursor.v1"
REF_PURPOSE = "shuffify.agent.ref.v2"
REF_BYTES = 24
_OPAQUE_REF = re.compile(r"[A-Za-z0-9_-]{32}")


def valid_opaque_ref(ref):
    """Shape of a run, event or log reference (not a grant reference, which is 22 characters)."""
    return isinstance(ref, str) and _OPAQUE_REF.fullmatch(ref) is not None


STEPS = ("app_setup", "connect_spotify", "reconnect_spotify", "withdrawal_cleanup", "paused", "ready")
ACTIONS = ("reorder", "collect", "add", "restore", "other")
ORIGINS = ("agent", "routine", "manual", "unknown")
STATES = (
    "queued", "running", "compensating", "succeeded", "failed", "rolled_back", "needs_attention", "skipped", "unknown",
)
EFFECTS = ("none_verified", "target_verified", "baseline_verified", "partial_known", "unknown")
RESOLUTIONS = ("open", "accepted_current_order", "restored", "none")
NEXT_ACTIONS = ("review_activity", "inspect_attention", "review_restore", "none")
ERROR_CODES = ("invalid_input", "invalid_cursor", "scope_denied", "not_found", "rate_limited", "unavailable")

_SETUP_TEXT = {
    "app_setup": "Ask the owner to set up Spotify, or finish in the same browser if they already saved an app.",
    "connect_spotify": "Ask the workspace owner to connect Spotify in raccoon.fm.",
    "reconnect_spotify": "Ask the workspace owner to reconnect Spotify in raccoon.fm.",
    "withdrawal_cleanup": "Wait for raccoon.fm to finish removing data from the previous Spotify connection. "
                          "Check progress in Settings.",
    "paused": "Ask the workspace owner to resume the workspace in raccoon.fm settings.",
    "ready": "Nothing to set up.",
}
_ACTION_OF = {
    "shuffle": "reorder", "workshop_commit": "reorder",
    "raid_now": "collect", "raid_and_drip": "collect", "workshop_finalize_raids": "collect",
    "drip_now": "add", "workshop_archive_append": "add", "pair_create": "add", "raid_link_create": "add",
    "operation_restore": "restore", "snapshot_restore": "restore", "undo": "restore",
    "workshop_finalize_restore": "restore",
}
_STATE_OF_LEGACY = {"running": "running", "queued": "queued", "success": "succeeded", "succeeded": "succeeded",
                    "failed": "failed", "failed_rolled_back": "rolled_back", "skipped": "skipped"}
_ORIGIN_OF = {"scheduler": "routine", "manual": "manual", "agent": "agent"}


class ToolError(Exception):
    """A tool refusal. ``code`` is one of ``ERROR_CODES``; nothing else is shown."""

    def __init__(self, code, *, retryable=False, web_path=None, retry_after_s=None):
        super().__init__(code)
        self.code, self.retryable, self.web_path = code, retryable, web_path
        self.retry_after_s = retry_after_s


# --- shared helpers -----------------------------------------------------------


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text):
    """Strict base64url: only the canonical unpadded spelling of some bytes decodes."""
    if not isinstance(text, str) or not text or not text.isascii():
        raise ValueError
    raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if _b64(raw) != text:
        raise ValueError
    return raw


def _ref_aad(kind, workspace_id):
    """Associated data binding a reference to its kind and workspace, one unambiguous element each."""
    return [f"kind:{kind}".encode(), f"workspace:{workspace_id}".encode()]


def make_ref(kind, workspace_id, row_id):
    """Stable, authenticated, non-disclosing reference for a row of this workspace.

    AES-SIV is deterministic by design, so a row's reference never changes. The result is the 16-byte
    synthetic IV plus the encrypted 8-byte row id: 24 bytes, 32 unpadded base64url characters.
    """
    return _b64(AESSIV(signed_digest.key(REF_PURPOSE)).encrypt(struct.pack(">Q", row_id), _ref_aad(kind, workspace_id)))


def parse_ref(kind, workspace_id, ref):
    """The row id a reference names for this workspace, or None for anything else."""
    if not valid_opaque_ref(ref):
        return None
    try:
        raw = _unb64(ref)
        if len(raw) != REF_BYTES:
            return None
        body = AESSIV(signed_digest.key(REF_PURPOSE)).decrypt(raw, _ref_aad(kind, workspace_id))
    except (ValueError, InvalidTag):
        return None
    row_id = struct.unpack(">Q", body)[0]
    return row_id if 0 < row_id < 2**63 else None


def utc_text(value):
    """RFC 3339 UTC with microseconds, or None."""
    if value is None:
        return None
    return _utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def public_origin():
    """The configured raccoon.fm origin, or None when it is not a safe one. The request's Host is never used.

    Safe means an HTTPS origin with no credentials, path, query or fragment. A bare loopback http origin
    is accepted outside production, which is how the local test harness serves the site.
    """
    from raccoon.csrf_origin import is_local_http_origin

    configured = current_app.config.get("PUBLIC_ORIGIN")
    if not isinstance(configured, str) or not configured or any(c.isspace() or ord(c) < 33 for c in configured):
        return None
    try:
        parts = urlsplit(configured)
        port = parts.port
    except ValueError:
        return None
    if (
        not parts.hostname or parts.username is not None or parts.password is not None
        or parts.path not in ("", "/") or "?" in configured or "#" in configured or configured.endswith(":")
    ):
        return None
    local = parts.scheme == "http" and current_app.config.get("CONFIG_NAME") != "production" \
        and is_local_http_origin(configured.rstrip("/"))
    if parts.scheme != "https" and not local:
        return None
    if port == (443 if parts.scheme == "https" else 80):
        port = None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{parts.scheme}://{host}{f':{port}' if port is not None else ''}"


def web_url(path):
    """A link on the configured public origin. ``unavailable`` when none is safe: a link is never guessed."""
    origin = public_origin()
    if origin is None or not path.startswith("/") or path.startswith("//") or "\\" in path:
        raise ToolError("unavailable")
    return origin + path


def run_path(run_ref):
    """The browser page for one operation: ``/activity/runs/<run_ref>``, owner session only."""
    return f"/activity/runs/{run_ref}"


def _workspace(workspace_id):
    workspace = db.session.get(Workspace, workspace_id)
    if workspace is None:
        raise ToolError("unavailable", retryable=True)
    return workspace


def _spotify_visible(workspace):
    from raccoon.routes.operations import can_show_spotify_history

    return can_show_spotify_history(workspace)


# --- input validation ---------------------------------------------------------


def input_limit(tool):
    """Maximum compact UTF-8 argument bytes, shared by both transports and the CLI manifest."""
    return MAX_BATCH_INPUT_BYTES if tool in ("stage_draft", "preview_inbox_dismiss") else MAX_INPUT_BYTES


def _check_size(tool, arguments):
    try:
        encoded = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ToolError("invalid_input") from None
    if len(encoded) > input_limit(tool):
        raise ToolError("invalid_input")


def validate_input(tool, arguments):
    """The closed input of ``tool``, or ``ToolError('invalid_input'|'invalid_cursor')``."""
    if not isinstance(arguments, dict):
        raise ToolError("invalid_input")
    _check_size(tool, arguments)
    if tool in (*PUBLIC_READS, *DRAFTERS, *LOOKUP_TOOLS, setup_draft.TOOL):
        return arguments  # the draft parsers and the targets service own their closed shapes
    allowed = {"get_setup_status": set(), "list_recent_activity": {"limit", "cursor"},
               "get_operation_status": {"run_ref"}}[tool]
    if not set(arguments) <= allowed:
        raise ToolError("invalid_input")
    if tool == "list_recent_activity":
        limit = arguments.get("limit", DEFAULT_LIMIT)
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ToolError("invalid_input")
        cursor = arguments.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise ToolError("invalid_input")
        if cursor is not None and (len(cursor) > MAX_CURSOR or not cursor):
            raise ToolError("invalid_cursor")
        return {"limit": limit, "cursor": cursor}
    if tool == "get_operation_status":
        if "run_ref" not in arguments or not isinstance(arguments["run_ref"], str):
            raise ToolError("invalid_input")
        if not valid_opaque_ref(arguments["run_ref"]):
            raise ToolError("not_found")
        return {"run_ref": arguments["run_ref"]}
    return {}


# --- get_setup_status ---------------------------------------------------------


def setup_status(context):
    """Read durable setup state. A pending app belongs to the owner's browser session."""
    from raccoon.routes import usable_connection
    from raccoon.services.scheduler_service import SchedulerService
    from raccoon.services.user_service import verified_app_id
    from raccoon.services.workspace_control import can_start_connect, read_control

    workspace = _workspace(context.workspace_id)
    control = read_control(db.session, workspace.id)
    connected = usable_connection(workspace) is not None
    app_verified = verified_app_id(workspace.spotify_connection) is not None
    if control.blocks_spotify and not can_start_connect(db.session, workspace.id, control):
        step = "withdrawal_cleanup"
    elif control.blocks_spotify or (app_verified and not connected):
        step = "reconnect_spotify"
    elif connected:
        step = "paused" if control.state == "paused" else "ready"
    else:
        step = "app_setup"
    next_action = _SETUP_TEXT[step]
    if step == "reconnect_spotify" and not app_verified:
        next_action = "Ask the workspace owner to set up a Spotify app and authorize Spotify again in raccoon.fm."
    return {
        "step": step,
        "paused_routines": 0 if step == "ready" else SchedulerService.count_enabled_schedules(workspace.id),
        "next_action": next_action,
        "web_url": web_url("/library" if step == "ready" else "/settings"),
    }


# --- list_recent_activity -----------------------------------------------------
#
# One feed of two local sources. Queue and legacy executions (JobExecution) and the activity log
# (ActivityLog) are merged under one immutable order: time newest first, then source, then row id.
# The two sources keep separate insertion high-water marks, so rows added mid-walk join neither.
# Session logs stay out of this feed. An operation summary is folded into its run when the workspace's
# feed binds them or its metadata names a matching run.

_OCCURRED = func.coalesce(JobExecution.admitted_at, JobExecution.started_at)
_COMMAND_ORIGIN = JobExecution.payload["command"]["triggered_by"].as_string()
_ROUTINE_JOB_TYPE = JobExecution.payload["command"]["definition"]["job_type"].as_string()
_LOG, _JOB = 0, 1  # source rank: at one instant a queue run sorts before a log row
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_CURSOR_FORMAT = ">BQBQQQ"
_LOG_ACTION = {"shuffle": "reorder", "workshop_commit": "reorder", "snapshot_restore": "restore", "undo": "restore"}


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _micros(value):
    return (_utc(value) - _EPOCH) // timedelta(microseconds=1)


def _cursor_aad(workspace_id):
    return f"{CURSOR_PURPOSE}:list_recent_activity:{workspace_id}".encode()


def _seal(workspace_id, last, marks):
    """An opaque cursor: the last item's position and both high-water marks, sealed and bound to this workspace."""
    when, rank, row_id = last
    body = struct.pack(_CURSOR_FORMAT, 1, _micros(when), rank, row_id, *marks)
    nonce = secrets.token_bytes(12)
    return _b64(nonce + AESGCM(signed_digest.key(CURSOR_PURPOSE)).encrypt(nonce, body, _cursor_aad(workspace_id)))


def _open_cursor(text, workspace_id):
    """``((time, rank, id), (job_mark, log_mark))`` from a cursor this server sealed for this workspace."""
    try:
        raw = _unb64(text)
        if len(raw) != 12 + struct.calcsize(_CURSOR_FORMAT) + 16:
            raise ValueError
        body = AESGCM(signed_digest.key(CURSOR_PURPOSE)).decrypt(raw[:12], raw[12:], _cursor_aad(workspace_id))
        version, micros, rank, row_id, job_mark, log_mark = struct.unpack(_CURSOR_FORMAT, body)
        if version != 1 or rank not in (_LOG, _JOB) or not 0 < row_id < 2**63 or max(job_mark, log_mark) >= 2**63:
            raise ValueError
        return (_EPOCH + timedelta(microseconds=micros), rank, row_id), (job_mark, log_mark)
    except (ValueError, TypeError, InvalidTag, OverflowError, struct.error):
        raise ToolError("invalid_cursor") from None


def _legacy_state(status):
    return _STATE_OF_LEGACY.get(status, "unknown")


def public_run_state(state, status):
    """Expose only recognized execution states, including history without a queue row."""
    if not state:
        return _legacy_state(status)
    return state if state in STATES else "unknown"


def _reduced_visible():
    """Executions that stay answerable once Spotify history is withdrawn: proven agent receipts and owned attention.

    An agent receipt is a queue run whose stored command names the agent as its origin. Attention is a queue
    run that needs the owner. Nothing else is shown, so a routine's or a person's completed run is not.
    """
    return and_(
        JobExecution.kind.is_not(None), JobExecution.state.is_not(None),
        or_(_COMMAND_ORIGIN == "agent", JobExecution.state == "needs_attention"),
    )


def _item(row):
    queued = row.kind is not None
    run_ref = make_ref("run", row.workspace_id, row.id) if queued else None
    origin = row.command_origin if queued else row.legacy_origin
    if row.scheduled_for is not None:
        origin = "scheduler"
    action = _ACTION_OF.get(row.kind, "other")
    if row.kind in (None, "schedule_run") and row.job_type == "shuffle":
        action = "reorder"
    return {
        "event_ref": make_ref("event", row.workspace_id, row.id),
        "occurred_at": utc_text(row.occurred_at),
        "action": action,
        "origin": _ORIGIN_OF.get(origin, "unknown"),
        "state": (row.state if row.state in STATES else "unknown") if queued else _legacy_state(row.status),
        "run_ref": run_ref,
        "web_url": web_url(run_path(run_ref) if run_ref else "/activity"),
    }


def _log_item(row):
    """A log row says an action was recorded. It carries no verified state, so the state stays unknown."""
    action = _LOG_ACTION.get(row.activity_type, "other")
    if row.activity_type in _RUN_LOGS and row.job_type == "shuffle":
        action = "reorder"
    return {
        "event_ref": make_ref("log", row.workspace_id, row.id),
        "occurred_at": utc_text(row.occurred_at),
        "action": action,
        "origin": _ORIGIN_OF.get(row.triggered_by, "unknown"),
        "state": "unknown",
        "run_ref": None,
        "web_url": web_url("/activity"),
    }


def _after(when, rank, id_column, last):
    """Rows of one source that come after ``last`` in the walk: older, or tied and later in (source, id) order."""
    last_when, last_rank, last_id = last
    if rank < last_rank:
        return when <= last_when
    if rank == last_rank:
        return or_(when < last_when, and_(when == last_when, id_column < last_id))
    return when < last_when


_RUN_LOGS = (ActivityType.SCHEDULE_RUN.value, ActivityType.SCHEDULE_RUN_ROLLED_BACK.value)


def _typed_link(key):
    """``(is_valid, run_id)`` for an Activity log's metadata ``key``: a JSON integer in 1..2**31-1 and nothing else.

    This is ``activity_feed.linked_run_id`` in SQL: a string, float, boolean or oversized number is no link.
    """
    if db.session.get_bind().dialect.name == "postgresql":
        # Explicit operators: they work on every PostgreSQL version, unlike jsonb subscripting.
        document = cast(ActivityLog.metadata_json, JSONB)
        node, text = document.op("->")(key), document.op("->>")(key)
        value = case((text.op("~")(r"^[1-9][0-9]{0,9}$"), cast(text, BigInteger)), else_=None)
        return and_(func.jsonb_typeof(node) == "number", value <= 2_147_483_647), value
    path = f"$.{key}"
    value = func.json_extract(ActivityLog.metadata_json, path)
    return and_(func.json_type(ActivityLog.metadata_json, path) == "integer", value > 0,
                value <= 2_147_483_647), value


def _linked_to_run():
    """A log row that ``activity_feed.summarizes_run`` folds into a run of this workspace.

    Only a typed link counts, ``execution_id`` for the schedule-run logs and ``operation_id`` for the rest, and
    only to a run the log's own type summarizes. An unrelated log that merely carries an ``operation_id`` stays.
    """
    routine = or_(JobExecution.kind == "schedule_run", and_(JobExecution.kind.is_(None), or_(
        JobExecution.schedule_id.is_not(None), JobExecution.starter_outcome_version.is_not(None))))
    ok, run_id = _typed_link("execution_id")
    branches = [and_(ActivityLog.activity_type.in_(_RUN_LOGS), ok, select(JobExecution.id).where(
        JobExecution.workspace_id == ActivityLog.workspace_id, JobExecution.id == run_id,
        or_(routine, JobExecution.kind.in_(("raid_now", "drip_now", "raid_and_drip"))),
    ).exists())]
    ok, run_id = _typed_link("operation_id")
    summaries = {}
    for kind, activity_type in OPERATION_TYPES.items():
        if activity_type not in _RUN_LOGS:
            summaries.setdefault(activity_type, []).append(kind)
    branches.append(and_(ok, select(JobExecution.id).where(
        JobExecution.workspace_id == ActivityLog.workspace_id, JobExecution.id == run_id,
        or_(*(and_(ActivityLog.activity_type == activity_type, JobExecution.kind.in_(kinds))
              for activity_type, kinds in summaries.items())),
    ).exists()))
    # A historical receipt (``runtime.local_steps``) was bound to its run in the feed itself, with no typed link in
    # the log. That persisted association counts only when the same workspace owns the execution it names.
    branches.append(select(WorkspaceFeedEvent.id).where(
        WorkspaceFeedEvent.workspace_id == ActivityLog.workspace_id,
        WorkspaceFeedEvent.summary_activity_id == ActivityLog.id,
        WorkspaceFeedEvent.execution_id.is_not(None),
        select(JobExecution.id).where(
            JobExecution.id == WorkspaceFeedEvent.execution_id,
            JobExecution.workspace_id == WorkspaceFeedEvent.workspace_id,
        ).exists(),
    ).exists())
    return or_(*branches)


def recent_activity(context, limit, cursor):
    """Newest-first events from executions and the activity log, under fixed per-source high-water marks."""
    from raccoon.services.owner import history_access

    workspace = history_access.snapshot(context)
    visible = workspace.history_visible
    if cursor is None:
        last = None
        marks = (
            db.session.scalar(select(func.coalesce(func.max(JobExecution.id), 0)).where(
                JobExecution.workspace_id == workspace.id)),
            db.session.scalar(select(func.coalesce(func.max(ActivityLog.id), 0)).where(
                ActivityLog.workspace_id == workspace.id)) if visible else 0,
        )
    else:
        last, marks = _open_cursor(cursor, workspace.id)
    runs = select(
        JobExecution.id, JobExecution.workspace_id, JobExecution.kind, JobExecution.state, JobExecution.status,
        JobExecution.scheduled_for, _OCCURRED.label("occurred_at"), _COMMAND_ORIGIN.label("command_origin"),
        JobExecution.result_json["metadata"]["triggered_by"].as_string().label("legacy_origin"),
        func.coalesce(_ROUTINE_JOB_TYPE, JobExecution.result_json["operation"].as_string()).label("job_type"),
    ).where(JobExecution.workspace_id == workspace.id, JobExecution.id <= marks[0])
    if not visible:
        runs = runs.where(_reduced_visible())
    if last is not None:
        runs = runs.where(_after(_OCCURRED, _JOB, JobExecution.id, last))
    candidates = [(_JOB, row) for row in db.session.execute(
        runs.order_by(_OCCURRED.desc(), JobExecution.id.desc()).limit(limit + 1)).all()]
    if visible:
        linked = _linked_to_run()
        logs = select(
            ActivityLog.id, ActivityLog.workspace_id, ActivityLog.activity_type,
            ActivityLog.created_at.label("occurred_at"),
            ActivityLog.metadata_json["triggered_by"].as_string().label("triggered_by"),
            ActivityLog.metadata_json["result_detail"]["operation"].as_string().label("job_type"),
        ).where(ActivityLog.workspace_id == workspace.id, ActivityLog.id <= marks[1], ~linked,
                ActivityLog.activity_type.not_in((ActivityType.LOGIN, ActivityType.LOGOUT)))
        if last is not None:
            logs = logs.where(_after(ActivityLog.created_at, _LOG, ActivityLog.id, last))
        candidates += [(_LOG, row) for row in db.session.execute(
            logs.order_by(ActivityLog.created_at.desc(), ActivityLog.id.desc()).limit(limit + 1)).all()]
    candidates.sort(key=lambda pair: (_micros(pair[1].occurred_at), pair[0], pair[1].id), reverse=True)
    page = candidates[:limit]
    next_cursor = None
    if len(candidates) > limit:
        rank, tail = page[-1]
        next_cursor = _seal(workspace.id, (tail.occurred_at, rank, tail.id), marks)
    return history_access.checked(context, workspace, {
        "items": [_item(row) if rank == _JOB else _log_item(row) for rank, row in page], "next_cursor": next_cursor,
    })


# --- get_operation_status -----------------------------------------------------


def _acknowledged(plans):
    return isinstance(plans, list) and all(
        isinstance(plan, dict) and isinstance(plan.get("batches"), list)
        and all(isinstance(batch, dict) and batch.get("state") == "acknowledged" for batch in plan["batches"])
        for plan in plans)


def _rollback_evidence(journal):
    """What a settled journal proves about a rollback: ``"baseline"``, ``"retained"`` or None (not proven).

    The worker settles a compensated run only after the journal reconciled every compensation write
    (``status`` ``rolled_back`` in phase ``compensating``). The stored result may still be the original failure,
    so the journal is the proof. Steps accepted before the failure stay retained, so a rollback that left any is
    not the original baseline. Any unfinished, rejected or unconfirmed write means nothing is proven.
    """
    if journal.get("status") != "rolled_back" or journal.get("phase") != "compensating":
        return None
    if (journal.get("recovery") or {}).get("available") is True:
        return None  # the original abort cause is kept after compensation, so only settlement is judged
    compensation, plans = journal.get("compensation"), journal.get("plans")
    if not isinstance(compensation, list) or not isinstance(plans, list) or not _acknowledged(compensation):
        return None  # a missing list is incomplete evidence, never a vacuous pass
    scope = journal.get("compensation_scope")
    start = scope.get("start") if isinstance(scope, dict) else 0
    if type(start) is not int or start < 0:
        return None
    batches = [batch for plan in plans[start:] if isinstance(plan, dict) for batch in plan.get("batches") or []]
    if any(not isinstance(batch, dict) for batch in batches):
        return None
    if not compensation and any(batch.get("state") in ("dispatched", "acknowledged") for batch in batches):
        return None  # effects were sent and nothing was recorded as undone
    boundaries = journal.get("boundaries")
    accepted = boundaries.get("accepted") if isinstance(boundaries, dict) else None
    return "retained" if accepted else "baseline"


def _verified_direct_order(kind, state, result, targets):
    """A direct playlist operation can verify its ordered readback even when history confirmation fails."""
    operation = result.get("operation")
    if kind not in ("shuffle", "snapshot_restore", "undo"):
        return False
    if not isinstance(operation, dict) or operation.get("kind") != kind:
        return False
    aggregate = operation.get("aggregate_status")
    succeeded = state == "succeeded" and result.get("success") is True and aggregate == "complete"
    history_failed = (
        state == "needs_attention" and result.get("success") is False and aggregate in ("partial", "unknown")
        and operation.get("error_code") == "history_confirmation_failed"
    )
    if not (succeeded or history_failed):
        return False
    resources = operation.get("resources")
    if not isinstance(resources, list) or len(resources) != 1 or not isinstance(resources[0], dict):
        return False
    resource = resources[0]
    desired = resource.get("desired_track_uris")
    return (
        isinstance(targets, list) and len(targets) == 1 and resource.get("resource") == targets[0]
        and resource.get("step") == kind and resource.get("verification") == "ordered"
        and resource.get("status") in ("complete", "not_required") and resource.get("error_code") is None
        and isinstance(desired, list) and desired == resource.get("current_track_uris")
    )


def _verified_visibility(state, result, targets):
    operation = result.get("operation")
    if (state != "succeeded" or result.get("success") is not True or not isinstance(operation, dict)
            or operation.get("kind") != "privacy" or operation.get("aggregate_status") != "complete"):
        return False
    resources = operation.get("resources")
    if not isinstance(resources, list) or len(resources) != 1 or not isinstance(resources[0], dict):
        return False
    resource = resources[0]
    desired, actual = resource.get("desired_metadata"), resource.get("current_metadata")
    return (
        isinstance(targets, list) and len(targets) == 1 and resource.get("resource") == targets[0]
        and resource.get("step") == "privacy" and resource.get("mutation_type") == "metadata"
        and resource.get("verification") == "metadata" and resource.get("status") in ("complete", "not_required")
        and resource.get("error_code") is None and isinstance(desired, dict) and isinstance(actual, dict)
        and type(result.get("public")) is bool and desired.get("public") is actual.get("public") is result["public"]
    )


def _effect(state, result, journal=None, *, kind=None, targets=None):
    """What the journal's own result proves about the playlist. Uncertain evidence is never upgraded.

    A rolled-back run reports its baseline as verified when the worker's settled rollback receipt
    (``operation_rolled_back``) or the journal's own verified compensation shows it, and no accepted step was
    retained. Retained accepted work is a known partial outcome. A missing, redacted or reduced result or journal
    (a disconnected workspace passes no journal) proves nothing, so it stays unknown.
    """
    result = result if isinstance(result, dict) else {}
    journal = journal if isinstance(journal, dict) else None
    target = result.get("target_status")
    if result.get("creation_unknown") is True or target == "unknown":
        return "unknown"
    # A compensated run whose worker could not confirm its saved history stays ``needs_attention``; the journal
    # still records the settled rollback, so the same proof applies. Its error code is the history failure.
    rolled_back = state == "rolled_back" or (
        state == "needs_attention" and result.get("error_code") == "history_confirmation_failed"
        and journal is not None and journal.get("status") == "rolled_back"
    )
    if rolled_back:
        if journal and (journal.get("status") is not None or journal.get("phase") is not None):
            proof = _rollback_evidence(journal)
        elif result.get("error_code") == "operation_rolled_back":
            accepted = ((journal or {}).get("boundaries") or {}).get("accepted")
            proof = "retained" if accepted else "baseline"
        else:
            proof = None
        # Settled compensation outranks the original abort's ``partial``; no proof leaves that result in charge.
        if proof is not None:
            return {"baseline": "baseline_verified", "retained": "partial_known"}[proof]
    if kind == "unarchive":
        from raccoon.services.owner import unarchive

        return unarchive.effect(state, journal, targets)
    if kind in ("setup_playlist_create", "raid_link_create", "pair_create"):
        from raccoon.services.owner import creation

        return creation.effect(kind, state, journal, targets)
    if kind in ("undo", "snapshot_restore"):
        return "target_verified" if _verified_direct_order(kind, state, result, targets) else "unknown"
    if kind == "visibility":
        return "target_verified" if _verified_visibility(state, result, targets) else "unknown"
    if kind in ("workshop_finalize_raids", "workshop_finalize_restore", "workshop_archive_append"):
        from raccoon.services.owner import cleanup

        return cleanup.effect(kind, state, journal, targets)
    if kind == "pending_dismiss":
        from raccoon.services.owner import inbox

        return inbox.effect(state, journal)
    if target == "partial":
        return "partial_known"
    if rolled_back:
        return "unknown"  # a rolled-back target was never saved, so a stale ``saved`` is not claimed
    if state == "needs_attention" and result.get("error_code") == "history_confirmation_failed" \
            and target in ("saved", "already_applied"):
        return "target_verified"  # the worker verified the playlist; only its saved history needs review
    if state == "succeeded" and target in ("saved", "already_applied"):
        return "target_verified"
    if target is None and _verified_direct_order(kind, state, result, targets):
        return "target_verified"
    if state == "failed" and target == "not_written":
        return "none_verified"
    return "unknown"


def _owner_accepted(workspace_id, targets, journal):
    """True only when the owner's own review recorded acceptance of every target of this run.

    The record is the one the playlist review writes under ``runtime.acknowledgements``, bound to this workspace
    and a snapshot. Acknowledging an incident alert writes nothing here, so it never counts.
    """
    runtime = journal.get("runtime") if isinstance(journal, dict) else None
    accepted = runtime.get("acknowledgements") if isinstance(runtime, dict) else None
    if not isinstance(accepted, dict) or not isinstance(targets, list) or not targets:
        return False
    return all(
        isinstance(accepted.get(target), dict) and type(accepted[target].get("workspace_id")) is int
        and accepted[target]["workspace_id"] == workspace_id
        and isinstance(accepted[target].get("snapshot_id"), str) and accepted[target]["snapshot_id"]
        for target in targets
    )


def _restored(workspace_id, parent_id, journal):
    """True only when the parent's restore marker names a completed restore of this workspace that names it back.

    Both receipts must agree (``activity_feed``'s own rule): the parent's ``runtime.restoration`` and the
    succeeded ``operation_restore`` child's final result. Anything missing or mismatched is not restored.
    """
    runtime = journal.get("runtime") if isinstance(journal, dict) else None
    marker = runtime.get("restoration") if isinstance(runtime, dict) else None
    child_id = marker.get("operation_id") if isinstance(marker, dict) else None
    if type(child_id) is not int or child_id <= 0:
        return False
    child = db.session.execute(select(
        JobExecution.kind, JobExecution.state, JobExecution.completed_at, JobExecution.journal,
    ).where(JobExecution.id == child_id, JobExecution.workspace_id == workspace_id)).one_or_none()
    if child is None or child.kind != "operation_restore" or child.state != "succeeded" or child.completed_at is None:
        return False
    final = child.journal.get("result") if isinstance(child.journal, dict) else None
    # Early restoration receipts predate status. An explicit non-complete status always wins.
    return (isinstance(final, dict) and final.get("success") is True and final.get("status", "complete") == "complete"
            and final.get("parent_resolution") == "complete"
            and final.get("parent_operation_id") == parent_id and type(final.get("parent_operation_id")) is int)


def owned_run_detail(access, run_ref, *, expanded=False):
    """Return (operation, status) from one owned row, or raise ToolError('not_found')."""
    from raccoon.services.operations.repository import public_operation
    from raccoon.services.operations.restore_attempts import blocking_attempt

    operation_id = parse_ref("run", access.id, run_ref)
    if operation_id is None:
        raise ToolError("not_found")
    visible = access.history_visible
    query = select(
        JobExecution.id, JobExecution.workspace_id, JobExecution.kind, JobExecution.state,
        JobExecution.admitted_at, JobExecution.started_at, JobExecution.completed_at, JobExecution.heartbeat_at,
        JobExecution.lease_owner, JobExecution.lease_expires_at, JobExecution.targets, JobExecution.journal,
        JobExecution.schedule_id, JobExecution.scheduled_for, _COMMAND_ORIGIN.label("origin"),
    ).where(JobExecution.id == operation_id, JobExecution.workspace_id == access.id,
            JobExecution.kind.is_not(None), JobExecution.state.is_not(None))
    if not visible:
        query = query.where(_reduced_visible())
    row = db.session.execute(query).one_or_none()
    if row is None:
        raise ToolError("not_found")
    attempt = blocking_attempt(db.session, access.id, operation_id) if visible and row.state == "needs_attention" \
        else None
    operation = public_operation(row, restoration_attempt=attempt.id if attempt is not None else None,
                                 spotify_visible=visible)
    state = row.state if row.state in STATES else "unknown"
    journal = row.journal if visible and isinstance(row.journal, dict) else {}
    effect = _effect(state, journal.get("result"), journal, kind=row.kind, targets=row.targets)
    if visible and effect == "unknown" and "verified_target_v1" in journal:
        from raccoon.services.operations.retention import retained_target_verified

        if retained_target_verified(row):
            effect = "target_verified"
    if visible and row.kind == "operation_restore" and state == "succeeded":
        from raccoon.services.owner.recovery import confirmed_child

        effect = "target_verified" if confirmed_child(access.id, operation_id, journal) else "unknown"
    positions = detail = None
    if row.kind in ("schedule_run", "raid_now", "drip_now", "raid_and_drip") and effect not in (
        "baseline_verified", "none_verified",
    ):
        # Require a settled journal even if a generic target label says saved.
        if row.kind == "schedule_run":
            from raccoon.services.owner.routines import routine_evidence

            proof, positions, detail = routine_evidence(operation_id, state, journal)
        else:
            from raccoon.services.owner.immediate import evidence

            proof, positions, detail = evidence(operation_id, state, journal, row.kind)
        if state == "rolled_back" and effect == "partial_known":
            proof = effect
        effect = proof if expanded or proof in EFFECTS else "unknown"
    recovery = operation.get("recovery") or {}
    resolution = "none"
    if state == "needs_attention":
        if _restored(access.id, operation_id, row.journal):
            resolution = "restored"
        elif _owner_accepted(access.id, row.targets, row.journal):
            resolution = "accepted_current_order"
        else:
            resolution = "open"
    # A parent already resolved by a completed restore is never offered for restore again.
    restore_candidate = state == "needs_attention" and recovery.get("available") is True and resolution != "restored"
    accepted_at = row.admitted_at or row.started_at
    stamps = [value for value in (accepted_at, row.started_at, row.heartbeat_at, row.completed_at) if value]
    updated = max(stamps, key=_utc)
    now = datetime.now(timezone.utc)
    # The queue defers work it was told to hold (a Retry-After) by leaving a deadline and no lease owner. Waiting
    # for that deadline, and a recent heartbeat, are progress, so only silence past OVERDUE_SECONDS is overdue.
    progress = [value for value in (accepted_at, row.heartbeat_at) if value]
    if row.lease_owner is None and row.lease_expires_at is not None:
        progress.append(row.lease_expires_at)
    overdue = state in ("queued", "running", "compensating") and (
        now - _utc(max(progress, key=_utc))).total_seconds() > OVERDUE_SECONDS
    result = journal.get("result")
    order_only = (row.kind == "schedule_run" and isinstance(result, dict) and result.get("execution_id") == row.id
                  and result.get("rollback_scope") == "track_order_only")
    if order_only and not expanded and effect == "baseline_verified":
        # Legacy status has no scope field. It cannot promise that Date Added was restored.
        effect = "partial_known"
    if resolution == "restored":
        next_action = "none"  # a completed restore settles the parent whatever its original effect was
    elif state == "needs_attention" and resolution == "open":
        next_action = "review_restore" if restore_candidate else "inspect_attention"
    elif state == "failed" or (state in ("succeeded", "rolled_back", "skipped") and effect == "unknown") \
            or effect == "partial_known":
        next_action = "review_activity"
    else:
        next_action = "none"
    extra = {}
    if expanded:
        from raccoon.services.scheduler_service import routine_origin

        routine_id = row.schedule_id if visible and row.kind == "schedule_run" else None
        if order_only:
            extra["rollback_scope"] = "track_order_only"
        extra.update({
            "changed_positions": positions,
            "routine_detail": detail,
            "trigger": (routine_origin(row, row.origin) or "unknown") if visible else "unknown",
            "routine_ref": make_ref("routine", access.id, routine_id) if routine_id else None,
        })
    return operation, {
        **extra, "run_ref": run_ref, "state": state, "effect": effect, "overdue": overdue,
        "accepted_at": utc_text(accepted_at), "updated_at": utc_text(updated),
        "completed_at": utc_text(row.completed_at),
        "restore_candidate": restore_candidate, "attention_resolution": resolution, "next_action": next_action,
    }


def operation_status(context, run_ref):
    from raccoon.services.owner import history_access

    access = history_access.snapshot(context)
    _, status = owned_run_detail(access, run_ref)
    return history_access.checked(context, access, {**status, "web_url": web_url(run_path(run_ref))})


def available_tools(context):
    """Never offer a change tool to a read-only connection, even after a previous discovery."""
    if SCOPE_READ not in context.scopes:
        return ()
    if context.write_enabled:
        from raccoon.services import agent_writes

        return ALL_TOOLS + agent_writes.TOOLS
    return ALL_TOOLS


def _draft(tool, context, given):
    """Validate the whole proposal before looking up its one optional playlist."""
    rest = dict(given)
    lookup = {key: rest.pop(key) for key in ("playlist_ref", "pin_position") if key in rest}
    try:
        draft = DRAFTERS[tool](rest)
    except routine_draft.InvalidRoutineDraft as error:
        raise ToolError("invalid_input") from error
    if lookup:
        draft["target"] = targets.get_playlist_setup(context, lookup)
        routine_draft.mark_target_selected(draft)
    return draft


def run_tool(tool, context, arguments):
    """Validate ``arguments`` and run one tool. Returns ``(data, run_ref_or_None)`` or raises ``ToolError``."""
    # Keep direct service callers subject to the same scope check as the transport.
    if tool not in available_tools(context):
        raise ToolError("not_found")
    if tool not in ALL_TOOLS:
        from raccoon.services import agent_writes

        if not isinstance(arguments, dict):
            raise ToolError("invalid_input")
        _check_size(tool, arguments)
        return agent_writes.run(tool, context, arguments)
    given = validate_input(tool, arguments)
    if tool in PUBLIC_READS:
        operation = PUBLIC_READS[tool]
        return getattr(operation.service(), operation.tool)(context, given), None
    if tool == setup_draft.TOOL:
        return setup_draft.draft(context, given), None
    if tool in DRAFTERS:
        return _draft(tool, context, given), None
    if tool == "resolve_playlist":
        return targets.resolve_playlist(context, given), None
    if tool == "get_playlist_setup":
        return targets.get_playlist_setup(context, given), None
    if tool == "get_setup_status":
        return setup_status(context), None
    if tool == "list_recent_activity":
        return recent_activity(context, given["limit"], given["cursor"]), None
    return operation_status(context, given["run_ref"]), given["run_ref"]


# --- published schemas --------------------------------------------------------

_REF = {"type": "string", "pattern": f"^{_OPAQUE_REF.pattern}$"}
_TIME = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$"}
_URL = {"type": "string", "format": "uri", "maxLength": 300}


def _obj(properties, required=None):
    return {"type": "object", "properties": properties, "required": list(properties if required is None else required),
            "additionalProperties": False}


_ACTIVITY = _obj({
    "event_ref": _REF, "occurred_at": _TIME, "action": {"enum": list(ACTIONS)}, "origin": {"enum": list(ORIGINS)},
    "state": {"enum": list(STATES)}, "run_ref": {"anyOf": [_REF, {"type": "null"}]}, "web_url": _URL,
})
_DATA = {
    "get_setup_status": _obj({
        "step": {"enum": list(STEPS)}, "paused_routines": {"type": "integer", "minimum": 0},
        "next_action": {"type": "string", "maxLength": 120}, "web_url": _URL,
    }),
    "list_recent_activity": _obj({
        "items": {"type": "array", "maxItems": MAX_LIMIT, "items": _ACTIVITY},
        "next_cursor": {"anyOf": [{"type": "string", "maxLength": MAX_CURSOR}, {"type": "null"}]},
    }),
    "get_operation_status": _obj({
        "run_ref": _REF, "state": {"enum": list(STATES)}, "effect": {"enum": list(EFFECTS)},
        "overdue": {"type": "boolean"},
        "accepted_at": _TIME, "updated_at": _TIME, "completed_at": {"anyOf": [_TIME, {"type": "null"}]},
        "restore_candidate": {"type": "boolean"}, "attention_resolution": {"enum": list(RESOLUTIONS)},
        "next_action": {"enum": list(NEXT_ACTIONS)}, "web_url": _URL,
    }),
}
_ERROR = _obj({
    "ok": {"const": False},
    "error": _obj({"code": {"enum": sorted(set(ERROR_CODES + WRITE_ERRORS))}, "retryable": {"type": "boolean"},
                   "retry_after_s": {"type": "integer", "minimum": 1}, "web_url": _URL},
                  required=("code", "retryable")),
})
_INPUT = {
    "get_setup_status": _obj({}),
    "list_recent_activity": _obj({
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT},
        "cursor": {"type": "string", "minLength": 1, "maxLength": MAX_CURSOR},
    }, required=()),
    "get_operation_status": _obj({"run_ref": _REF}),
}
_DESCRIPTION = {
    "get_setup_status": "Read-only. Where this raccoon.fm workspace is in setup, and where its owner can finish it.",
    "list_recent_activity": "Read-only. Recent operations in this workspace, newest first, without playlist details.",
    "get_operation_status": "Read-only. State, verified effect and next step for one operation from recent activity.",
}


STEPS_EXAMPLE = '[{"action":"collect"},{"action":"add","count":3},{"action":"shuffle"}]'
_STEPS_HINT = (
    "Steps are objects, never shorthand strings. Example steps: " + STEPS_EXAMPLE + ". "
    'For newest by date added, use {"action":"shuffle","method":"newest_first"}. '
    "Newest First sorts movable tracks around pinned positions. "
    "Shuffle without a method is random. Never substitute it for a requested order. "
    "Include only requested steps. Put the user's stated maximum inside the add step as count. Never guess it. "
)
_NOT_READY = "A draft cannot be activated. Report any unchecked prerequisites. "
_EFFECTS = (
    "Each step carries a machine-readable effect. Collect stages finds and may append them to the linked "
    "collection but never to the target. Add moves at most count tracks that are not already in the target from "
    "the collection to the start of the target and removes them from the collection. Shuffle reorders the target. "
    "Add can select older tracks even if Collect finds nothing. "
    "Requiring exactly N tracks or limiting Add or Shuffle to new finds is unsupported, "
    "so say so instead of reinterpreting it. "
)
_TARGETED = (
    "Draft only. Nothing is saved or activated. For a named playlist, call resolve_playlist first. "
    "Pass its playlist_ref here to check setup and optional pin_position through Spotify. "
)
DRAFT_INSTRUCTIONS = (
    " Use draft_playlist_setup for a named playlist's proposed sources, collection, automatic additions, "
    "pins and optional routine together. Resolve owned playlists first. Ask about missing choices. "
    "The tools draft_routine and draft_routine_graph only propose and never save or activate anything. "
    "Pass the user's timing exactly and keep their step order. Ask for missing details instead of guessing. "
    "Do not convert unsupported requests or invent names, provider IDs, counts, timing or timezones. "
    "A standalone after_success trigger needs more execution support. Use depends_on for dependencies "
    "inside a timed graph. "
    "A repeated local clock time can run twice when clocks go back. Do not promise once per local day. "
    "Use draft_routine_graph when the user gives an explicit schedule and several routines. "
    "Separate nodes may be independent roots on a shared trigger, so add depends_on "
    "only where the user requires an order. "
    "Choose new local integer node labels from 1 to 12 for this draft only because they are not database ids or "
    "existing routine ids. Keep the ordered steps inside a node separate from the depends_on edges between nodes. "
    "Every predecessor in depends_on must verify success in the same run before that node starts, and a graph "
    "cannot contain a cycle. A draft never activates anything. Report unchecked prerequisites even with a target. "
    "Both safety.prerequisites_verified and safety.activation_available remain false. "
    "A graph reports execution.support as supported when each node fits a routine executor. "
    "Never use get_setup_status to judge draft readiness or to say there are no blockers. "
    "Tell the user the result is a draft for their review, which prerequisites are unverified and when execution "
    "is unsupported. Report each step's effect as given. Count is a maximum, selected tracks move out of the "
    "linked collection, collect never adds to the target and shuffle acts on the whole target. "
    "Add can move older tracks. Exactly N or adding or shuffling only new finds is unsupported "
    "so do not reinterpret it. Never say a routine was created."
)


_PLAYLIST_REF_SCHEMA = {"type": "string", "minLength": 1, "maxLength": targets.MAX_REF,
                        "pattern": f"^{_PLAYLIST_REF.pattern}$"}
_PIN_POSITION = {"type": "integer", "minimum": 1, "maximum": targets.MAX_PIN}
_LOOKUP_INPUT = {
    "resolve_playlist": {
        **_obj({
            "name": {"type": "string", "minLength": 1, "maxLength": MAX_NAME_LENGTH},
            "url": {"type": "string", "minLength": 1, "maxLength": MAX_URL_LENGTH},
        }, required=[]),
        "minProperties": 1, "maxProperties": 1,
    },
    "get_playlist_setup": _obj({"playlist_ref": _PLAYLIST_REF_SCHEMA, "pin_position": _PIN_POSITION},
                               required=("playlist_ref",)),
}
_LOOKUP_DATA = {
    "resolve_playlist": {"oneOf": [
        _obj({"status": {"const": "ambiguous"}}),
        _obj({"status": {"const": "matched"}, "playlist_ref": _PLAYLIST_REF_SCHEMA}),
    ]},
    "get_playlist_setup": _obj({
        "playlist_ref": _PLAYLIST_REF_SCHEMA, "owned": {"const": True},
        "saved_source_count": {"type": "integer", "minimum": 0},
        "linked_collection": {"enum": ["missing", "owned", "unavailable"]}, "automatic_add": {"type": "boolean"},
        "active_pin_count": {"type": "integer", "minimum": 0},
        "pin_check": {"enum": ["not_requested", "not_pinned", "verified", "needs_review"]},
        "existing_routine_count": {"type": "integer", "minimum": 0},
    }),
}
_LOOKUP_DESCRIPTION = {
    "resolve_playlist": (
        "Read-only. Send only name (exact) or url (Spotify playlist link without query). Returns a ten-minute "
        "playlist_ref for an owned playlist. If ambiguous ask for the link. Do not print references."
    ),
    "get_playlist_setup": (
        "Read-only. Counts and checks for one owned playlist_ref. Send pin_position (one-based) only to check "
        "whether a stored copy is currently pinned there."
    ),
}
_INPUT.update(_LOOKUP_INPUT)
_DATA.update(_LOOKUP_DATA)
_DESCRIPTION.update(_LOOKUP_DESCRIPTION)
_INPUT[setup_draft.TOOL] = setup_draft.INPUT_SCHEMA
_DATA[setup_draft.TOOL] = setup_draft.output_schema(_LOOKUP_DATA["get_playlist_setup"])
_DESCRIPTION[setup_draft.TOOL] = setup_draft.DESCRIPTION + " " + _STEPS_HINT
# Every draft tool takes the optional target and returns its setup check.
_TARGET_INPUT = {"playlist_ref": _PLAYLIST_REF_SCHEMA, "pin_position": _PIN_POSITION}
for _name, _module, _text in (
    ("draft_routine", routine_draft,
     "It proposes one routine from the user's structured timing and ordered steps. " + _NOT_READY
     + "The word supported means the executor shape only. " + _EFFECTS
     + "Use draft_routine_graph for several dependent routines."),
    ("draft_routine_graph", routine_graph,
     "Never put count on a graph node. "
     "It proposes several routines on one explicit schedule as nodes with new local integer labels "
     "from 1 to 12 that are not database ids. Each node's depends_on lists the predecessors that must verify "
     "success in the same run before it starts, and steps inside a node stay ordered. Separate nodes with an "
     "empty depends_on are independent roots that share the schedule. " + _NOT_READY + _EFFECTS),
):
    _INPUT[_name] = {
        **_module.INPUT_SCHEMA,
        "properties": {**_module.INPUT_SCHEMA["properties"], **_TARGET_INPUT},
        "dependentRequired": {"pin_position": ["playlist_ref"]},
    }
    _DATA[_name] = {
        **_module.OUTPUT_SCHEMA,
        "properties": {**_module.OUTPUT_SCHEMA["properties"], "target": _LOOKUP_DATA["get_playlist_setup"]},
    }
    _DESCRIPTION[_name] = _TARGETED + _STEPS_HINT + _text
LOOKUP_INSTRUCTIONS = (
    " Playlist lookup: send resolve_playlist only an exact playlist name or canonical link the user supplied, "
    "without share parameters. Its results are raccoon.fm references and counts, never playlist content to repeat. "
    "When it returns ambiguous, ask the user for the playlist link. A verified pin refers only to the stored "
    "copy currently at the requested slot. Do not promise it will stay there or infer its title. "
)
TARGET_DRAFT_INSTRUCTIONS = (
    " For a named destination, resolve it first then include its playlist_ref in the draft. "
    "For draft_playlist_setup use pin with action and position. Compare current with proposed and use missing "
    "to ask the next question. Never choose a saved source or routine from an ordinal alone. "
    "For draft_routine and draft_routine_graph use pin_position if requested and read target. "
    "Use one target for the whole draft or graph, "
    "never a different one per node. Check the proposed settings when available. "
    "Flag missing sources for Collect and a missing or inaccessible collection "
    "or disabled automatic additions for Add. If resolution fails, say so rather than silently dropping the target."
)


def _inline_schema(model):
    """Embed non-recursive public types under an MCP result envelope without dangling root references."""
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(value):
        if isinstance(value, list):
            return [inline(item) for item in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            return inline(definitions[value["$ref"].split("/")[-1]])
        return {key: inline(item) for key, item in value.items() if key != "title" and item is not None}

    return inline(schema)


for _entry in READS:
    _INPUT[_entry.tool] = _inline_schema(_entry.request)
    _DATA[_entry.tool] = _inline_schema(_entry.result)
    _DESCRIPTION[_entry.tool] = _entry.description


def instructions(context):
    """The server instructions: base, then playlist lookup, then drafting with its target."""
    if not available_tools(context):
        return INSTRUCTIONS
    intro = INSTRUCTIONS
    if context.write_enabled:
        from raccoon.services import agent_writes

        intro = agent_writes.INSTRUCTIONS
    return intro + LOOKUP_INSTRUCTIONS + DRAFT_INSTRUCTIONS + TARGET_DRAFT_INSTRUCTIONS


def output_schema(data):
    """Both transports return the same success projection or sanitized failure."""
    return {"type": "object", "oneOf": [_obj({"ok": {"const": True}, "data": data}), _ERROR]}


def tool_definitions(context):
    """Discover the tools this connection can use right now."""
    if not available_tools(context):
        return []
    writes = []
    if context.write_enabled:
        from raccoon.services import agent_writes

        writes = agent_writes.definitions()
    staging = {"stage_draft", "shuffle_draft", "stage_pending", "stage_archived", "discard_draft"}
    return [{
        "name": name, "description": _DESCRIPTION[name], "inputSchema": _INPUT[name],
        "outputSchema": output_schema(_DATA[name]),
        "annotations": {
            "readOnlyHint": name not in staging, "destructiveHint": name == "discard_draft",
            "idempotentHint": name not in staging,
            "openWorldHint": (PUBLIC_READS[name].provider_read if name in PUBLIC_READS
                              else name in (*LOOKUP_TOOLS, *DRAFTERS, setup_draft.TOOL)),
        },
    } for name in ALL_TOOLS] + writes


def error_envelope(error):
    """The model-safe failure shape for a ``ToolError``."""
    body = {"code": error.code, "retryable": bool(error.retryable)}
    if type(error.retry_after_s) is int and error.retry_after_s > 0:
        body["retry_after_s"] = error.retry_after_s
    if error.web_path and public_origin() is not None:
        body["web_url"] = web_url(error.web_path)
    return {"ok": False, "error": body}
