"""Short, fenced database transactions for durable operation admission and execution."""

import json
import logging
import math
import re
import secrets
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import JSON, Text, and_, case, cast, event, func, null, or_, select, text, type_coerce, update
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session, aliased, with_expression

from raccoon.models.db import JobExecution, Schedule, SpotifyConnection, Workspace, db
from raccoon.models.journal_storage import ARRAY_TABLE, JournalStorageError
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services.base import begin_sqlite_write, lock_not_available, set_lock_timeout
from raccoon.services.execution_result_service import serialize_execution_detail, terminal_schedule_detail
from raccoon.services.operations.control import has_open_read_retry
from raccoon.services.operations.wake import COMPLETION_CHANNEL, OPERATION_CHANNEL, direct_engine
from raccoon.services.playlist_lock import (
    _held_targets,
    _local_guard,
    _local_locks,
    _mark_owned,
    _owner,
    _playlist_lock_key,
)
from raccoon.services.starter_provenance import STARTER_OUTCOME_VERSION, scheduled_starter_incarnation
from raccoon.services.workspace_control import (
    ControlStatus,
    WorkspaceAdmissionBlocked,
    cancel_queued,
    ended_before_write,
    lock_claim_control,
    lock_control,
    pause_cancellation,
)

logger = logging.getLogger(__name__)
MAX_OUTSTANDING_OPERATIONS_PER_WORKSPACE = 5
ACTIVE_STATES = frozenset({"queued", "running", "compensating"})
LEASED_STATES = frozenset({"running", "compensating"})
TERMINAL_STATES = frozenset({"succeeded", "failed", "rolled_back", "needs_attention"})
# These create a playlist or edit its details. Every other kind can write tracks.
_WRITES_NO_TRACKS = ("visibility", "pair_create", "raid_link_create", "setup_playlist_create")
# How many later operations a review looks through for a change that stored no snapshot.
_LATER_OPERATIONS = 10
_STATUS = {"succeeded": "success", "failed": "failed", "rolled_back": "failed_rolled_back", "needs_attention": "failed"}
_UNSET = object()
_HOLD_PURPOSE = "shuffify.playlist.attention.v1"
_CODE = re.compile(r"[a-z][a-z0-9_]{0,79}\Z")
_PRIVATE_FIELDS = frozenset({
    "journal", "payload", "lease_owner", "lease_expires_at", "heartbeat_at", "authorization", "client_secret",
    "access_token", "refresh_token", "spotify_token", "csrf_token", "token_info", "encrypted_refresh_token",
})


class BusyOperation(RuntimeError):
    """An accepted operation already reserves at least one requested target."""

    def __init__(self, operation_id, owner_id):
        self.operation_id = operation_id
        self.owner_id = owner_id
        super().__init__("A playlist operation is already active.")


class PlaylistNeedsReview(BusyOperation):
    """A needs_attention operation on a requested target has not been restored or resolved."""

    def __init__(self, operation_id, owner_id):
        super().__init__(operation_id, owner_id)
        self.args = ("An earlier operation on this playlist needs review.",)


class RequestKeyConflict(RuntimeError):
    """An idempotency or scheduled-fire key belongs to a different command."""


class OutstandingOperationLimit(RuntimeError):
    """The workspace has no room for another durable operation."""

    code = "outstanding_operation_limit"

    def __init__(self):
        super().__init__(f"You can have up to {MAX_OUTSTANDING_OPERATIONS_PER_WORKSPACE} unfinished playlist "
                         "operations. Wait for one to finish, then try again.")


class LeaseLost(RuntimeError):
    """The caller no longer owns an unexpired execution lease."""


@dataclass(frozen=True)
class ParkedWorkspace:
    workspace_id: int


@dataclass(frozen=True)
class Lease:
    operation_id: int
    owner: str
    targets: tuple[str, ...]
    recovering: bool


def _json_copy(value):
    """Require JSON object keys and finite JSON values, then detach mutable input."""
    def check(item):
        if isinstance(item, dict):
            if any(not isinstance(key, str) for key in item):
                raise ValueError("JSON object keys must be strings.")
            for child in item.values():
                check(child)
        elif isinstance(item, list):
            for child in item:
                check(child)
        elif item is not None and not isinstance(item, (str, bool, int, float)):
            raise ValueError("Operation data must contain JSON values.")

    check(value)
    return json.loads(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False))


def _targets(values):
    if isinstance(values, (str, bytes)):
        raise ValueError("Targets must be a sequence of resource IDs.")
    values = tuple(values)
    if any(not isinstance(value, str) or not value or len(value) > 255 for value in values):
        raise ValueError("Each target must be a nonempty resource ID of at most 255 characters.")
    return tuple(sorted(set(values)))


def _has_confirmed_write(journal, targets):
    # An inferred acknowledgement can exist without a successful authenticated write.
    if not isinstance(journal, dict):
        return False
    for phase in ("plans", "compensation"):
        for step in journal.get(phase, []):
            if step.get("resource") in targets:
                for batch in step.get("batches", []):
                    status = batch.get("last_http_status")
                    if type(status) is int and 200 <= status < 300:
                        return True
    return False


def _written(plans):
    """The playlists whose tracks these plans wrote. The other two kinds create a playlist and edit its details."""
    return {plan["resource"] for plan in plans
            if plan["batches"] and plan["kind"] in ("replace", "move", "add", "remove")}


def _stored(receipts):
    """The snapshots that these receipts show as stored. One deleted since stays in them."""
    for name, receipt in receipts:
        if name.endswith((".snapshot.v1", ".snapshots.v1")):
            for item in filter(None, receipt if isinstance(receipt, list) else [receipt]):
                yield item.get("value") or item


def _changed_without_snapshot(steps, plans, receipts, snapshot):
    """Whether an accepted step wrote the playlist's tracks after this snapshot of it and stored no other.

    An accepted step is verified and stays, also when a later step of its run fails.
    """
    try:
        for step in reversed(steps or ()):
            stored = list(_stored((name, receipts[name]) for name in step["local_steps"]))
            if any(item.get("id") == snapshot.id for item in stored):
                return False  # The steps before this one are older than the snapshot.
            if (snapshot.playlist_id in _written(plans[step["start"]:step["end"]])
                    and all(item.get("playlist_id") != snapshot.playlist_id for item in stored)):
                return True
    except (KeyError, AttributeError, TypeError):
        # Unknown or damaged evidence proves nothing. The review can do without this fact.
        pass
    return False


def _utc(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _positive_seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("Lease duration must be a positive finite number.")
    return value


def _public_value(value):
    if isinstance(value, dict):
        return {key: _public_value(child) for key, child in value.items()
                if key.lower().replace("-", "_") not in _PRIVATE_FIELDS}
    if isinstance(value, list):
        return [_public_value(child) for child in value]
    return deepcopy(value)


def public_operation(row, *, restoration_attempt=None, spotify_visible=True):
    """Expose result and bounded progress, never command payloads or private journals."""
    operation = {
        "id": row.id, "kind": row.kind, "state": row.state,
        "started_at": row.started_at.isoformat() if row.state != "queued" and row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
    }
    if not spotify_visible:
        return {
            **operation, "targets": [], "progress": {},
            "recovery": {"available": False, "action": None, "reason": None},
            "result": {
                "success": False, "category": "error", "error_code": "needs_attention", "retryable": False,
                "target_status": "unknown", "message": "Outcome unknown.",
            } if row.state == "needs_attention" else None,
        }
    journal = row.journal if isinstance(row.journal, dict) else {}
    source_progress = journal.get("progress")
    progress = {}
    if isinstance(source_progress, dict):
        for key in ("batches_done", "total_batches"):
            value = source_progress.get(key)
            if type(value) is int and value >= 0:
                progress[key] = value
        if source_progress.get("phase") in {"forward", "compensating"}:
            progress["phase"] = source_progress["phase"]
    source_recovery = journal.get("recovery")
    recovery = {"available": False, "action": None, "reason": None}
    if isinstance(source_recovery, dict):
        reason = source_recovery.get("reason")
        if isinstance(reason, str) and _CODE.fullmatch(reason):
            recovery["reason"] = reason
    if row.state == "needs_attention":
        from .restoration import RestoreUnavailable, capture_restore

        released = (journal.get("runtime") or {}).get("acknowledgements", {})
        if released:
            recovery["acknowledged_targets"] = [target for target in (row.targets or []) if target in released]
        try:
            capture_restore(row, row.workspace_id)
            if restoration_attempt is None:
                recovery.update(available=True, action="restore")
            else:
                recovery.update(available=False, action=None, reason="restoration_attempt_unresolved",
                                restoration_operation_id=restoration_attempt)
        except RestoreUnavailable as error:
            recovery.update(available=False, action=None, reason=error.code)
            if error.operation_id is not None:
                recovery["resolved_operation_id"] = error.operation_id
    return {
        **operation, "targets": list(row.targets or []),
        "progress": progress, "result": _public_value(journal.get("result")), "recovery": recovery,
    }


def _admission_lock_ids(keys):
    encoded = sorted(json.dumps(key, separators=(",", ":")) for key in keys)
    return [_playlist_lock_key("queue-admission:" + key) for key in encoded]


def try_lock_history_owner(session, workspace_id):
    """Exclude in-flight admission captures while changing the owner's saved history."""
    if session.get_bind().dialect.name != "postgresql":
        return True  # Cleanup and admission both own a SQLite write transaction.
    owner_lock, = _admission_lock_ids([("owner", workspace_id)])
    return session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": owner_lock})


class OperationRepository:
    """Keep admission, lease ownership and journal persistence outside Flask's scoped session."""

    def __init__(self, engine=None, *, lease_seconds=60):
        self.engine = engine if engine is not None else db.engine
        self.lease_seconds = _positive_seconds(lease_seconds)
        self.local_completion_callback = None
        self._postgres = self.engine.dialect.name == "postgresql"
        self._lock_engine = None

    @contextmanager
    def _transaction(self, *, write=False):
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            if write and self.engine.dialect.name == "sqlite":
                # SQLite has no row/advisory transaction locks. Serialize admissions
                # and claims before their first read, including across local processes.
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield session

    def _now(self, session):
        return _utc(session.scalar(select(func.clock_timestamp()))) if self._postgres else datetime.now(timezone.utc)

    @staticmethod
    def _detach(session, row):
        if row is None:
            return None
        session.flush()
        for field in ("payload", "targets", "journal", "result_json"):
            setattr(row, field, deepcopy(getattr(row, field)))
        session.expunge(row)
        return row

    def _admission_locks(self, session, *, targets, workspace_id, request_key, schedule_id, scheduled_for):
        if not self._postgres:
            return
        keys = [("target", target) for target in targets]
        if workspace_id is not None:
            # The owner key sorts before target keys, including targets acquired later by a factory.
            keys.append(("owner", workspace_id))
            if request_key is not None:
                keys.append(("request", workspace_id, request_key))
        if schedule_id is not None and scheduled_for is not None:
            keys.append(("fire", schedule_id, scheduled_for.isoformat()))
        for lock_id in _admission_lock_ids(keys):
            session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})

    @contextmanager
    def scheduled_fire_transaction(self, schedule_id, due):
        """Serialize admission, busy deferral and final history for this exact fire."""
        with self._transaction(write=True) as storage:
            self._admission_locks(storage, targets=(), workspace_id=None, request_key=None,
                                  schedule_id=schedule_id, scheduled_for=due)
            workspace_id = storage.scalar(select(Schedule.workspace_id).where(Schedule.id == schedule_id))
            if workspace_id is not None:
                self._admission_locks(storage, targets=(), workspace_id=workspace_id, request_key=None,
                                      schedule_id=None, scheduled_for=None)
                lock_control(storage, workspace_id)
            yield storage

    @staticmethod
    def _same_command(row, *, kind, workspace_id, targets, payload, schedule_id, scheduled_for):
        return (row.kind == kind and row.workspace_id == workspace_id and tuple(row.targets or []) == targets
                and json.dumps(row.payload, sort_keys=True, separators=(",", ":"))
                == json.dumps(payload, sort_keys=True, separators=(",", ":"))
                and row.schedule_id == schedule_id and row.scheduled_for == scheduled_for)

    def enqueue(self, *, kind, workspace_id, targets=None, payload=None, request_key=None, schedule_id=None,
                scheduled_for=None, intent=None, command_factory=None, storage=None, before_insert=None):
        """Reserve targets once, replaying keyed intent before capturing volatile local facts.

        A command factory receives this transaction's Session, performs only local reads and returns ``(targets,
        payload)``. Its immutable request intent identifies retries even after
        the selected snapshot or browser history has changed. Never perform
        Spotify I/O or commit database mutations inside this callback. Scheduled
        admission can supply its fire transaction and a deadline/leadership check
        to run after waiting for all admission locks, just before insertion.
        """
        if not isinstance(kind, str) or not kind or len(kind) > 80:
            raise ValueError("Operation kind must contain 1 to 80 characters.")
        if type(workspace_id) is not int or workspace_id <= 0:
            raise ValueError("Workspace ID must be a positive integer.")
        if request_key is not None and (
            not isinstance(request_key, str) or not request_key or len(request_key) > 128
        ):
            raise ValueError("Request key must contain 1 to 128 characters.")
        if command_factory is not None and (not callable(command_factory) or not isinstance(intent, dict)
                                            or targets is not None or payload is not None):
            raise ValueError("A command factory requires intent and supplies its own targets and payload.")
        if command_factory is None and not isinstance(payload, dict):
            raise ValueError("An operation payload must be an object.")
        scheduled_for = _utc(scheduled_for)
        if command_factory is None:
            targets, payload = _targets(targets), _json_copy(payload)
        else:
            intent = _json_copy(intent)
        with (nullcontext(storage) if storage is not None else self._transaction(write=True)) as session:
            self._admission_locks(session, targets=targets or [], workspace_id=workspace_id,
                                  request_key=request_key, schedule_id=schedule_id, scheduled_for=scheduled_for)
            lookup = []
            if request_key is not None:
                lookup.append(and_(JobExecution.workspace_id == workspace_id, JobExecution.request_key == request_key))
            if schedule_id is not None and scheduled_for is not None:
                lookup.append(and_(JobExecution.schedule_id == schedule_id,
                                   JobExecution.scheduled_for == scheduled_for))
            existing = session.scalars(select(JobExecution).where(or_(*lookup))).all() if lookup else []
            for row in existing:
                if command_factory is None:
                    same = self._same_command(row, kind=kind, workspace_id=workspace_id, targets=targets,
                                              payload=payload, schedule_id=schedule_id, scheduled_for=scheduled_for)
                else:
                    same = (row.kind == kind and row.workspace_id == workspace_id
                            and isinstance(row.payload, dict) and "intent" in row.payload
                            and json.dumps(row.payload["intent"], sort_keys=True, separators=(",", ":"))
                            == json.dumps(intent, sort_keys=True, separators=(",", ":"))
                            and row.schedule_id == schedule_id and row.scheduled_for == scheduled_for)
                if not same:
                    raise RequestKeyConflict("This request key belongs to different changes.")
            if existing:
                if len({row.id for row in existing}) != 1:
                    raise RequestKeyConflict("The request and scheduled fire identify different operations.")
                return self._detach(session, existing[0])
            try:
                control = lock_control(session, workspace_id)
            except NoResultFound as error:
                raise WorkspaceAdmissionBlocked("missing") from error
            if control.state != "active":
                raise WorkspaceAdmissionBlocked(control.state)
            # The owner lock (or SQLite's write transaction) covers the capacity check and insert.
            last_allowed = select(JobExecution.id).where(
                JobExecution.workspace_id == workspace_id, JobExecution.kind.is_not(None),
                JobExecution.state.in_(ACTIVE_STATES),
            ).offset(MAX_OUTSTANDING_OPERATIONS_PER_WORKSPACE - 1).limit(1)
            if session.scalar(last_allowed) is not None:
                raise OutstandingOperationLimit()
            if command_factory is not None:
                targets, payload = command_factory(session)
                targets, payload = _targets(targets), _json_copy(payload)
                if not isinstance(payload, dict):
                    raise ValueError("An operation payload must be an object.")
                payload["intent"] = intent
                self._admission_locks(session, targets=targets, workspace_id=None, request_key=None,
                                      schedule_id=None, scheduled_for=None)
            if targets:
                overlap = self._target_overlap(targets)
                active = self._admission_blocker(session, overlap, targets, workspace_id)
                if active is not None:
                    raise BusyOperation(active.id, active.workspace_id)
                blocker = self._unresolved_attention(
                    session, workspace_id, targets, exempt=self._restore_parent_id(kind, payload),
                )
                if blocker is not None:
                    raise PlaylistNeedsReview(blocker.id, blocker.workspace_id)
            if before_insert is not None:
                before_insert()
            now = self._now(session)
            row = JobExecution(kind=kind, workspace_id=workspace_id, targets=list(targets), payload=payload,
                               request_key=request_key, schedule_id=schedule_id, scheduled_for=scheduled_for,
                               state="queued", status="queued", started_at=now, admitted_at=now, journal={},
                               starter_incarnation=scheduled_starter_incarnation(
                                   kind, schedule_id, scheduled_for, payload,
                               ),
                               control_generation=control.generation)
            session.add(row)
            session.flush()
            if self._postgres:
                session.execute(
                    text("SELECT pg_notify(:channel, :id)"), {"channel": OPERATION_CHANNEL, "id": str(row.id)}
                )
            return self._detach(session, row)

    def playlist_blocked_reason(self, session, workspace_id, playlist_id):
        return self._blocked_reason(session, workspace_id, playlist_id, local=False)

    def snapshot_blocked_reason(self, session, workspace_id, playlist_id, *, deleting=None, lock=False):
        """Saving or deleting a local snapshot cannot affect any other workspace."""
        return self._blocked_reason(session, workspace_id, playlist_id, local=True, deleting=deleting, lock=lock)

    def _blocked_reason(self, session, workspace_id, playlist_id, *, local, deleting=None, lock=False):
        """Protect recovery options while a target is held or actively changing."""
        targets = [playlist_id]
        if lock:
            if not self._postgres:
                begin_sqlite_write(session)
            if not try_lock_history_owner(session, workspace_id):
                return "playlist_busy"
        overlap = self._target_overlap(targets)
        if local:
            # A private draft may name any playlist. Never expose another workspace's operations.
            overlap = and_(overlap, JobExecution.workspace_id == workspace_id)
        if deleting is not None:
            # Admission copied this exact snapshot. Its queued restore no longer needs the source row.
            captured = and_(
                JobExecution.workspace_id == workspace_id, JobExecution.kind == "snapshot_restore",
                JobExecution.state == "queued",
                JobExecution.payload["command"]["snapshot"]["id"].as_integer() == deleting,
            )
            overlap = and_(overlap, captured.is_not(True))
        # Match admission order. A running operation may finish under a hold between reads.
        if self._admission_blocker(session, overlap, targets, workspace_id) is not None:
            return "playlist_busy"
        if self._unresolved_attention(session, workspace_id, targets, local=local) is not None:
            return "check_playlist"
        return None

    def workshop_recovery_blocked(self, workspace_id, playlist_id):
        """Check whether a local order must stay in inspection."""
        targets = [playlist_id]
        with Session(self.engine) as storage:
            return (
                self._admission_blocker(storage, self._target_overlap(targets), targets, workspace_id)
                is not None or self._unresolved_attention(storage, workspace_id, targets) is not None
            )

    def changed_without_snapshot(self, snapshot, *, storage):
        """Whether an operation changed the playlist's tracks after this snapshot of it and stored no other.

        Reads the newest few records, one at a time, up to the first that proves it. Retention drops the steps
        after a while, and nothing proves the change then.
        """
        later = storage.scalars(select(JobExecution.id).where(
            JobExecution.workspace_id == snapshot.workspace_id, JobExecution.kind.not_in(_WRITES_NO_TRACKS),
            JobExecution.completed_at > snapshot.created_at, self._target_overlap([snapshot.playlist_id]),
        ).order_by(JobExecution.id.desc()).limit(_LATER_OPERATIONS)).all()
        journal = JobExecution.journal
        evidence = select(journal["boundaries"]["accepted"], journal["plans"], journal["runtime"]["local_steps"])
        return any(
            _changed_without_snapshot(*record, snapshot)
            for key in later for record in storage.execute(evidence.where(JobExecution.id == key))
        )

    def _target_overlap(self, targets):
        if self._postgres:
            return cast(JobExecution.targets, JSONB).has_any(cast(list(targets), ARRAY(Text)))
        elements = func.json_each(JobExecution.targets).table_valued("value")
        return select(1).select_from(elements).where(elements.c.value.in_(targets)).exists()

    @staticmethod
    def _admission_blocker(session, overlap, targets, workspace_id):
        same_owner = JobExecution.workspace_id == workspace_id
        # Keep the indexed candidate set and its ID ordering. Only foreign leased
        # candidates need their write evidence inspected; queued rows have none.
        candidates = select(
            JobExecution.id, JobExecution.workspace_id, JobExecution.targets,
            case((same_owner, None), else_=JobExecution.journal).label("journal"),
        ).where(
            JobExecution.kind.is_not(None), JobExecution.state.in_(ACTIVE_STATES), overlap,
            or_(same_owner, JobExecution.state.in_(LEASED_STATES)),
        ).order_by(JobExecution.id)
        for row in session.execute(candidates):
            if row.workspace_id == workspace_id:
                return row
            shared = set(targets).intersection(row.targets)
            if _has_confirmed_write(row.journal, shared):
                return row
        return None

    def _started_overlap(self, targets, *, completed_since=None):
        started = and_(
            JobExecution.state.in_(LEASED_STATES),
            cast(JobExecution.journal, Text).not_in(("{}", "null")),
        )
        if completed_since is not None:
            started = or_(started, JobExecution.completed_at >= completed_since)
        return select(JobExecution).where(
            JobExecution.kind.is_not(None), self._target_overlap(targets), started,
        )

    def fence_started_overlap(self, session, targets, *, completed_since=None):
        """Reserve the started-overlap decision through a caller's local configuration commit."""
        if not self._postgres:
            begin_sqlite_write(session)
        return session.execute(self._started_overlap(targets, completed_since=completed_since)
                               .with_only_columns(JobExecution.kind, JobExecution.targets, JobExecution.payload,
                                                  JobExecution.lease_owner, JobExecution.lease_expires_at,
                                                  JobExecution.id, JobExecution.workspace_id, JobExecution.state)
                               .limit(2).with_for_update(read=True, nowait=True)).all()

    def prepared_before_observation(self, session, operation_id, plan_key, playlist_id):
        """Read a resource's frozen observation while its operation row is fenced."""
        observation = JobExecution.journal["runtime"]["prepared"][plan_key]["before"][playlist_id]
        return session.scalar(select(observation).where(JobExecution.id == operation_id))

    def begin_execution(self, lease, row):
        """Open the journal under the target locks, or wait for unfinished work on any target."""
        if not row.targets or row.journal:
            return None
        # PostgreSQL workers hold session-level target locks here. BEGIN IMMEDIATE
        # makes the check and journal creation atomic across SQLite processes too.
        with self._transaction(write=True) as session:
            conflict = self._turn_conflict(session, row)
            if conflict is not None:
                return conflict
            owned, _ = self._leased_row(session, lease)
            # Existing nonempty journals already own their turn, including after
            # a crash or deferral. A freshly claimed row still has an empty one.
            owned.journal = {"version": 1}
        return None

    def _turn_conflict(self, session, row):
        started = session.scalar(self._started_overlap(row.targets).with_only_columns(JobExecution.id)
                                 .where(JobExecution.id != row.id).limit(1))
        if started is not None:
            return "busy"
        if self._unresolved_attention(
            session, row.workspace_id, row.targets, exempt=self._restore_parent_id(row.kind, row.payload),
        ) is not None:
            return "needs_attention"
        return None

    def turn_conflict(self, row):
        """What begin_execution would answer now. Only begin_execution, under the target locks, decides."""
        with self._transaction() as session:
            return self._turn_conflict(session, row)

    @staticmethod
    def _restore_parent_id(kind, payload):
        if kind == "operation_restore" and isinstance(payload, dict):
            try:
                return payload["command"]["capture"]["operation_id"]
            except (KeyError, TypeError):
                pass
        return None

    def _unresolved_attention(self, session, workspace_id, targets, *, exempt=None, lock=False, local=False):
        """Find the oldest applicable hold on any requested target. A restore exempts its own parent."""
        candidates = select(
            JobExecution.id, JobExecution.workspace_id, JobExecution.targets, JobExecution.journal,
        ).where(
            JobExecution.kind.is_not(None), JobExecution.state == "needs_attention", self._target_overlap(targets),
        ).order_by(JobExecution.id)
        if local:
            candidates = candidates.where(JobExecution.workspace_id == workspace_id)
        if lock:
            candidates = candidates.with_for_update()
        for row in session.execute(candidates):
            if row.id == exempt:
                continue
            runtime = (row.journal or {}).get("runtime") or {}
            restoration = runtime.get("restoration")
            if isinstance(restoration, dict) and restoration.get("operation_id") is not None:
                continue
            shared = set(targets).intersection(row.targets).difference(runtime.get("acknowledgements", {}))
            if shared and (row.workspace_id == workspace_id or _has_confirmed_write(row.journal, shared)):
                return row
        return None

    @staticmethod
    def _hold_facts(workspace_id, playlist_id, snapshot_id, row, playlist_revision):
        facts = dict(workspace_id=workspace_id, playlist_id=playlist_id, snapshot_id=snapshot_id, operation_id=row.id)
        if playlist_revision is not None:
            facts["playlist_revision"] = playlist_revision
        return facts

    def attention_hold(self, workspace_id, playlist_id, snapshot_id, *, playlist_revision):
        """Issue a token and capture private comparison data from the very same blocker."""
        from raccoon.services import signed_digest

        from .hold_review import recorded_order

        with self._transaction(write=False) as session:
            row = self._unresolved_attention(session, workspace_id, [playlist_id])
            if row is None:
                return None, None
            facts = self._hold_facts(workspace_id, playlist_id, snapshot_id, row, playlist_revision)
            order = recorded_order(row.journal, playlist_id) if row.workspace_id == workspace_id else None
            return signed_digest.issue(_HOLD_PURPOSE, facts), order

    def attention_review(self, workspace_id, playlist_id, snapshot_id, *, confirmation=_UNSET, storage=None,
                         playlist_revision=None):
        """Bind a review to one actor, Spotify version and blocking row, without exposing the row ID."""
        from raccoon.services import signed_digest

        applying = confirmation is not _UNSET
        # Delegated approvals share this transaction with the single-use confirmation receipt.
        transaction = self._transaction(write=applying) if storage is None else nullcontext(storage)
        with transaction as session:
            row = self._unresolved_attention(session, workspace_id, [playlist_id], lock=applying)
            if row is None:
                return None
            facts = self._hold_facts(workspace_id, playlist_id, snapshot_id, row, playlist_revision)
            if not applying:
                return signed_digest.issue(_HOLD_PURPOSE, facts)
            if signed_digest.verify(_HOLD_PURPOSE, facts, confirmation, max_age_s=900) is not None:
                return None
            journal = deepcopy(row.journal or {})
            acknowledgements = journal.setdefault("runtime", {}).setdefault("acknowledgements", {})
            acknowledgements[playlist_id] = {"workspace_id": workspace_id, "snapshot_id": snapshot_id}
            session.execute(update(JobExecution).where(JobExecution.id == row.id).values(journal=journal))
            return True

    def get(self, operation_id):
        """Return a private detached storage row to a worker."""
        with self._transaction() as session:
            # Each read has a new Session and freshly deserialized JSON. Unlike
            # writes there are no caller-owned values to copy before detaching.
            row = session.get(JobExecution, operation_id)
            if row is not None:
                session.expunge(row)
            return row

    def connection(self, workspace_id):
        """The workspace's Spotify connection row id and status, or None before it has one."""
        with self._transaction() as session:
            return session.execute(
                select(SpotifyConnection.id, SpotifyConnection.status).where(
                    SpotifyConnection.workspace_id == workspace_id
                )
            ).one_or_none()

    def get_owned(self, workspace_id, operation_id):
        """Return a sanitized operation DTO only to its persisted owner."""
        if workspace_id is None:
            return None
        with self._transaction() as session:
            row = session.scalar(select(JobExecution).where(
                JobExecution.id == operation_id, JobExecution.workspace_id == workspace_id,
                JobExecution.kind.is_not(None),
                JobExecution.state.is_not(None),
            ))
            if row is None:
                return None
            child = None
            if row.state == "needs_attention":
                from .restore_attempts import blocking_attempt

                child = blocking_attempt(session, workspace_id, row.id)
            return public_operation(row, restoration_attempt=child.id if child is not None else None)

    def _unmarked_journal(self):
        # Test key presence, even when the value is JSON null. SQLite's JSON_EXTRACT loses that distinction.
        if self._postgres:
            return JobExecution.journal[ARRAY_TABLE].is_(None)
        return func.json_type(JobExecution.journal, f"$.{ARRAY_TABLE}").is_(None)

    def next_ready_at(self):
        """Return the earliest known active deadline so an idle worker needs no database polling."""
        with self._transaction() as session:
            return _utc(session.scalar(select(func.min(JobExecution.lease_expires_at)).where(
                JobExecution.kind.is_not(None), JobExecution.state.in_(ACTIVE_STATES),
                JobExecution.lease_expires_at.is_not(None), self._unmarked_journal(),
            )))

    @staticmethod
    def _waiting_since():
        """Rank by the later of stored started_at and the owner's most recent turn."""
        previous = aliased(JobExecution)
        latest = select(func.max(previous.last_claimed_at)).where(previous.last_claimed_at > JobExecution.started_at)
        # Keep each lookup a range in the (workspace_id, last_claimed_at) index.
        last_turn = latest.where(previous.workspace_id == JobExecution.workspace_id).scalar_subquery()
        return func.coalesce(last_turn, JobExecution.started_at)

    def claim(self, *, operation_id=None, lease_seconds=None, exclude_workspaces=()):
        """Atomically claim queued work or recover an expired execution with a fresh fence token.

        An untargeted claim returns ParkedWorkspace when a busy row is deferred for a second so
        a drain can continue with other workspaces. An empty or unavailable targeted claim returns None.
        """
        duration = self.lease_seconds if lease_seconds is None else _positive_seconds(lease_seconds)
        with self._transaction(write=True) as session:
            now = self._now(session)
            ready = or_(
                and_(JobExecution.state == "queued", or_(JobExecution.lease_expires_at.is_(None),
                                                         JobExecution.lease_expires_at <= now)),
                and_(JobExecution.state.in_(LEASED_STATES), JobExecution.lease_expires_at <= now),
            )
            revoked = select(WorkspaceControl.workspace_id).where(
                WorkspaceControl.workspace_id == JobExecution.workspace_id,
                WorkspaceControl.generation != JobExecution.control_generation,
            ).exists()
            settle_deferred = and_(JobExecution.state.in_(ACTIVE_STATES), JobExecution.lease_owner.is_(None), revoked)
            canceled_on_pause = and_(JobExecution.state == "queued", select(WorkspaceControl.workspace_id).where(
                WorkspaceControl.workspace_id == JobExecution.workspace_id,
                JobExecution.started_at <= WorkspaceControl.cancel_queued_before,
            ).exists())
            # Active rows must use the original representation. Inspect the raw candidate before decoding,
            # otherwise a damaged journal can prevent every other workspace from being claimed.
            statement = select(JobExecution).options(
                with_expression(JobExecution.journal, type_coerce(JobExecution.journal, JSON())),
            ).where(
                JobExecution.kind.is_not(None), or_(ready, settle_deferred, canceled_on_pause),
            )
            if exclude_workspaces:
                statement = statement.where(JobExecution.workspace_id.not_in(exclude_workspaces))
            if operation_id is not None:
                statement = statement.where(JobExecution.id == operation_id)
            else:
                statement = statement.order_by(self._waiting_since(), JobExecution.started_at, JobExecution.id)
            statement = statement.limit(1).with_for_update(skip_locked=True)
            row = session.scalar(statement)
            if row is not None and isinstance(row.journal, dict) and ARRAY_TABLE in row.journal:
                logger.error("Active operation has a compact journal. Claim blocked pending operator review.")
                if operation_id is not None:
                    raise JournalStorageError()
                # One bounded retry excludes all marked rows while preserving queue ordering and row locks.
                row = session.scalar(statement.where(self._unmarked_journal()))
            if row is None:
                return None
            wait_started_at = datetime.now(timezone.utc)
            try:
                control = lock_claim_control(session, row.workspace_id, nowait=has_open_read_retry(row.journal))
            except NoResultFound:
                # Old storage without enforced foreign keys can retain an orphan.
                # Its running work can still publish the journal's local evidence.
                control = ControlStatus(state="withdrawn")
            now = self._now(session)
            if control is None:
                # Another transaction kept the workspace row locked past the claim's wait. Put the row
                # back for a second and pass its workspace's turn, so other workspaces' work goes first.
                from .journal import pause_read_retry_for_workspace

                row.journal = pause_read_retry_for_workspace(row.journal, wait_started_at)
                row.lease_owner, row.lease_expires_at = None, now + timedelta(seconds=1)
                if operation_id is not None:
                    return None
                row.last_claimed_at = now
                return ParkedWorkspace(row.workspace_id)
            if row.state == "queued":
                if control.blocks_spotify or control.generation != row.control_generation:
                    cancel_queued(session, row.workspace_id, now, ended_before_write(), operation_id=row.id)
                    return None
                if control.state == "paused" or (
                    control.cancel_queued_before is not None and row.started_at <= control.cancel_queued_before
                ):
                    cancel_queued(session, row.workspace_id, now, pause_cancellation(), operation_id=row.id)
                    return None
            if operation_id is None:
                row.last_claimed_at = now
            recovering = row.state in LEASED_STATES
            owner = secrets.token_urlsafe(32)
            if not recovering:
                if row.admitted_at is None:
                    row.admitted_at = row.started_at
                row.state, row.status, row.started_at = "running", "running", now
            row.lease_owner, row.heartbeat_at = owner, now
            row.lease_expires_at = now + timedelta(seconds=duration)
            return Lease(row.id, owner, _targets(row.targets or []), recovering)

    def check_dispatch(self, lease, operation, *, storage=None):
        """Authorize the next provider attempt without retaining a lock during HTTP."""
        from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked

        with (self._transaction() if storage is None else nullcontext(storage)) as storage:
            clock = func.clock_timestamp() if self._postgres else null()
            current = storage.execute(
                select(JobExecution.lease_expires_at, Workspace.id, clock.label("now"),
                       WorkspaceControl.state, WorkspaceControl.generation)
                .outerjoin(Workspace, Workspace.id == JobExecution.workspace_id)
                .outerjoin(WorkspaceControl, WorkspaceControl.workspace_id == JobExecution.workspace_id)
                .where(
                    JobExecution.id == lease.operation_id, JobExecution.workspace_id == operation.workspace_id,
                    JobExecution.lease_owner == lease.owner, JobExecution.state.in_(LEASED_STATES),
                )
            ).one_or_none()
            now = current and _utc(current.now) or self._now(storage)
            if current is None or current.lease_expires_at is None or current.lease_expires_at <= now:
                raise LeaseLost("This operation's execution lease is no longer owned.")
            control = ControlStatus(current.state or "active", current.generation or 0)
            if current.id is None or control.blocks_spotify or control.generation != operation.control_generation:
                raise SpotifyDispatchBlocked()

    def _leased_row(self, session, lease):
        row = session.scalar(select(JobExecution).where(
            JobExecution.id == lease.operation_id, JobExecution.lease_owner == lease.owner,
            JobExecution.state.in_(LEASED_STATES), JobExecution.kind.is_not(None),
        ).with_for_update())
        now = self._now(session)
        if row is None or row.lease_expires_at is None or row.lease_expires_at <= now:
            raise LeaseLost("This operation's execution lease is no longer owned.")
        return row, now

    def renew(self, lease, *, lease_seconds=None):
        """Renew only the live fence token without changing journal or result state."""
        duration = self.lease_seconds if lease_seconds is None else _positive_seconds(lease_seconds)
        with self._transaction(write=True) as session:
            row, now = self._leased_row(session, lease)
            row.heartbeat_at, row.lease_expires_at = now, now + timedelta(seconds=duration)
            return self._detach(session, row)

    def checkpoint(self, lease, journal, *, state=None):
        """Replace the complete journal while holding the checked token's row lock."""
        if not isinstance(journal, dict):
            raise ValueError("An operation journal must be an object.")
        journal = _json_copy(journal)
        if state is not None and state not in LEASED_STATES:
            raise ValueError("Checkpoint state must be running or compensating.")
        with self._transaction(write=True) as session:
            row, _now = self._leased_row(session, lease)
            if state == "running" and row.state == "compensating":
                raise ValueError("A compensating operation cannot resume its forward execution.")
            if state is not None:
                row.state = state
            row.journal = journal
            # _json_copy already detached the only caller-owned value. Other
            # fields came from this transaction's fresh, private database read.
            session.flush()
            session.expunge(row)
            return row

    def local_step(self, lease, name, callback, *, journal_update=None):
        """Commit local effects and their replay receipt in one short fenced transaction.

        The callback receives this transaction's explicit SQLAlchemy Session.
        It must perform database work only, without committing or external I/O.
        Its result must be JSON and is replayed without running the callback.
        An optional pure ``journal_update(document, result)`` returns the journal
        committed alongside the effect, for an accepted step's atomic boundary.
        """
        if not isinstance(name, str) or not name or len(name) > 128:
            raise ValueError("A local step name must contain 1 to 128 characters.")
        if journal_update is not None and not callable(journal_update):
            raise ValueError("A local journal update must be callable.")
        with self._transaction(write=True) as session:
            row, _now = self._leased_row(session, lease)
            journal = deepcopy(row.journal or {})
            receipts = journal.setdefault("runtime", {}).setdefault("local_steps", {})
            if name in receipts:
                return deepcopy(receipts[name])

            def prevent_commit(active_session):
                if not active_session.in_nested_transaction():
                    raise RuntimeError("A local step callback must not commit its caller's transaction.")

            event.listen(session, "before_commit", prevent_commit)
            try:
                result = _json_copy(callback(session))
                receipts[name] = result
                if journal_update is not None:
                    updated = _json_copy(journal_update(deepcopy(journal), deepcopy(result)))
                    if not isinstance(updated, dict):
                        raise ValueError("A local journal update must return an object.")
                    # Existing local receipts describe already-committed effects.
                    # A new acceptance boundary cannot erase or replace them.
                    updated.setdefault("runtime", {})["local_steps"] = deepcopy(receipts)
                    journal = updated
                    receipts = journal["runtime"]["local_steps"]
            finally:
                event.remove(session, "before_commit", prevent_commit)
            # A callback that unexpectedly runs past its lease cannot commit
            # either its effects or the receipt, even though it held the row lock.
            self._leased_row(session, lease)
            receipts[name] = result
            row.journal = journal
            session.flush()
            return deepcopy(result)

    def finish(self, lease, state, *, result=None, error_message=None, tracks_added=_UNSET, tracks_total=_UNSET,
               legacy_status=None):
        """Complete a live claim, preserve rich result and maintain execution-history compatibility."""
        if state not in TERMINAL_STATES:
            raise ValueError("An operation must finish in a terminal state.")
        if result is not None and not isinstance(result, dict):
            raise ValueError("An operation result must be an object.")
        result = _json_copy(result) if result is not None else None
        for value in (tracks_added, tracks_total):
            if value is not _UNSET and value is not None and (type(value) is not int or value < 0):
                raise ValueError("Execution counts must be nonnegative integers or unknown.")
        if legacy_status is not None:
            operation = result.get("operation") if isinstance(result, dict) else None
            code = (result.get("error_code") or result.get("skipped_reason")
                    or (operation.get("error_code") if isinstance(operation, dict) else None)) if result else None
            if (legacy_status != "skipped" or state != "failed" or not result
                    or result.get("status") != "skipped" or code != "drip_disabled"):
                raise ValueError("Only a failed closed Drip gate can retain skipped execution status.")
        with self._transaction(write=True) as session:
            row, now = self._leased_row(session, lease)
            journal = deepcopy(row.journal or {})
            from raccoon.services.operations.starter_proof import (
                durable_starter_readback,
                durable_starter_rollback,
                is_scheduled_starter,
                starter_grant_current,
                starter_outcome,
            )
            from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked

            if is_scheduled_starter(row):
                facts = result or {}
                changed = durable_starter_readback(journal) if state == "succeeded" else None
                restored = state == "rolled_back" and durable_starter_rollback(journal)
                # A verified terminal receipt already won the withdrawal lock.
                # Otherwise, let the worker settle a revoked run without Spotify I/O.
                if changed is None and not restored and facts.get("error_code") != "spotify_access_ended":
                    if not starter_grant_current(session, row):
                        raise SpotifyDispatchBlocked()
                    row, now = self._leased_row(session, lease)
                row.starter_outcome_version = STARTER_OUTCOME_VERSION
                row.starter_outcome = starter_outcome(state, facts, journal, changed)
                row.starter_changed_positions = changed if row.starter_outcome == "verified" else None
            if result is not None:
                journal["result"] = result
                if row.kind == "schedule_run" and row.scheduled_for is not None:
                    projection = terminal_schedule_detail(row.id, result, journal)
                    if projection["detail_status"] != "available":
                        row.result_json = None
                else:
                    projection = serialize_execution_detail(result.get("result_detail"))
                if projection["detail_status"] == "available":
                    row.result_json = {key: value for key, value in projection.items() if key != "detail_status"}
            row.journal, row.state, row.status, row.completed_at = journal, state, legacy_status or _STATUS[state], now
            row.lease_owner = row.lease_expires_at = None
            row.error_message = error_message
            if tracks_added is not _UNSET:
                row.tracks_added = tracks_added
            if tracks_total is not _UNSET:
                row.tracks_total = tracks_total
            if self._postgres:
                session.execute(select(func.pg_notify(COMPLETION_CHANNEL, str(row.id))))
            completed = self._detach(session, row)
        if self.local_completion_callback is not None:
            try:
                self.local_completion_callback({completed.id})
            except Exception as error:
                logger.info("Local scheduled retry wake unavailable (%s)", type(error).__name__)
        return completed

    def defer(self, lease, *, delay_seconds=1):
        """Release a claim until a known deadline without replaying an operation already in recovery."""
        delay = _positive_seconds(delay_seconds)
        with self._transaction(write=True) as session:
            row, now = self._leased_row(session, lease)
            if not lease.recovering and row.state == "running" and (not row.journal or row.journal == {"version": 1}):
                row.state, row.status, row.journal = "queued", "queued", {}
            row.lease_owner = None
            row.lease_expires_at = now + timedelta(seconds=delay)
            return self._detach(session, row)

    @contextmanager
    def target_locks(self, targets, *, timeout_s=2):
        """Hold sorted execution locks across commits; nested domain-service locks share ownership."""
        targets = _targets(targets)
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s):
            raise ValueError("Lock timeout must be finite.")
        deadline = time.monotonic() + max(0.0, timeout_s)
        owner = _owner()
        required = [target for target in targets if (owner, "execution", target) not in _held_targets.get()]
        if not required:
            # This owner has every target already: nothing to lock, so no connection to open.
            yield True
            return
        with ExitStack() as stack:
            acquired = stack.enter_context(self._postgres_locks(required, deadline) if self._postgres
                                           else self._sqlite_locks(required, deadline))
            if acquired:
                for target in required:
                    stack.enter_context(_mark_owned((owner, "execution", target), True))
            yield acquired

    def _target_lock_engine(self):
        # A session advisory lock outlives the transaction that takes it. Behind a transaction-mode
        # pooler a later transaction can run on another server connection and miss the release.
        if self._lock_engine is None:
            self._lock_engine = direct_engine(self.engine.url)
        return self._lock_engine

    @contextmanager
    def _postgres_locks(self, targets, deadline):
        connection, acquired, complete = self._target_lock_engine().connect(), [], True
        try:
            for target in targets:
                remaining = deadline - time.monotonic()
                try:
                    with connection.begin():
                        if remaining <= 0:
                            locked = connection.scalar(text("SELECT pg_try_advisory_lock(:key)"),
                                                       {"key": _playlist_lock_key(target)})
                            if not locked:
                                complete = False
                                break
                        else:
                            set_lock_timeout(connection, remaining)
                            connection.execute(text("SELECT pg_advisory_lock(:key)"),
                                               {"key": _playlist_lock_key(target)})
                        acquired.append(target)
                except Exception as error:
                    if not lock_not_available(error):
                        raise
                    complete = False
                    break
            yield complete
        finally:
            try:
                with connection.begin():
                    for target in reversed(acquired):
                        released = connection.scalar(text("SELECT pg_advisory_unlock(:key)"),
                                                     {"key": _playlist_lock_key(target)})
                        if not released:
                            logger.warning("Operation target lock %s was missing at release", target)
            except Exception:
                logger.warning("Could not release operation target locks; discarding connection", exc_info=True)
                connection.invalidate()
            finally:
                connection.close()

    @contextmanager
    def _sqlite_locks(self, targets, deadline):
        entries, acquired, complete = [], [], True
        try:
            for target in targets:
                # Share process-local execution locks with legacy service helpers.
                # The worker's ownership markers make nested calls reentrant.
                key = target
                with _local_guard:
                    lock, users = _local_locks.get(key, (threading.Lock(), 0))
                    _local_locks[key] = (lock, users + 1)
                entries.append(key)
                if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    complete = False
                    break
                acquired.append(lock)
            yield complete
        finally:
            for lock in reversed(acquired):
                lock.release()
            with _local_guard:
                for key in entries:
                    lock, users = _local_locks[key]
                    if users == 1:
                        del _local_locks[key]
                    else:
                        _local_locks[key] = (lock, users - 1)
