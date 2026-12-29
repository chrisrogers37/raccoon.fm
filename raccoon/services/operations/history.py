"""Per-session Undo receipts committed with the operation that confirmed them.

Writer requests capture only the relevant legacy entries. Workers supply the
mapping returned by ``session_for`` to StateService, then checkpoint ``stage``'s
document before finishing the same operation row. Reads ignore staged receipts
until that row has a matching confirmed terminal state. Polling never writes
history back into the browser session.

Call ``assert_revision`` before an Undo's first effect while holding the worker's
complete target lock set. ``stage`` repeats the check, but target reservations
and locks remain necessary to serialize confirmation with another writer.
Retention must exclude ``protected_operation_ids`` from deletion; the most recent
receipt (including a clear) is the durable history record, not a UI acknowledgement.
"""

import hmac
import re
import secrets
from contextlib import nullcontext
from copy import deepcopy

from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import Session

from raccoon.models.db import JobExecution, db
from raccoon.services.operations.repository import ACTIVE_STATES
from raccoon.services.state_service import PLAYLIST_STATES_KEY, StaleHistoryError, StateError

HISTORY_SCOPE_KEY = "history_scope"
_SCOPE = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
_CONFIRMED_STATES = frozenset({"succeeded", "rolled_back", "failed"})


class HistoryError(StateError):
    """A history receipt or attempted transition cannot be safely confirmed."""


def get_history_scope(session):
    """Create one opaque server-side session scope without copying authentication."""
    scope = session.get(HISTORY_SCOPE_KEY)
    if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
        # An exact confirmation can be the first request for this history.
        # Its response cannot write back the login (logout may race it).
        # Concurrent first requests for the same server-issued login must
        # therefore agree on the scope without persisting the session ID.
        sid = getattr(session, "sid", None)
        if sid:
            from raccoon.services import signed_digest

            scope = hmac.digest(signed_digest.key("history.browser.v1"), sid.encode(), "sha256").hex()
        else:
            scope = secrets.token_urlsafe(32)
        session[HISTORY_SCOPE_KEY] = scope
    return scope


def _identity(workspace_id, scope):
    if type(workspace_id) is not int or workspace_id <= 0:
        raise HistoryError("History requires an authenticated user.")
    if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
        raise HistoryError("The saved history scope is unavailable.")


def _targets(playlist_ids):
    if isinstance(playlist_ids, (str, bytes)):
        raise HistoryError("History requires a collection of playlist IDs.")
    values = tuple(playlist_ids)
    if any(not isinstance(value, str) or not value or len(value) > 255 for value in values):
        raise HistoryError("The saved playlist identity is unavailable.")
    return tuple(sorted(set(values)))


def _entry(value):
    """Copy precisely StateService's format, preserving order and duplicate URIs."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise HistoryError("The saved playlist history is unavailable.")
    states, index = value.get("states"), value.get("current_index")
    if (not isinstance(states, list) or not states or type(index) is not int or not 0 <= index < len(states)
            or any(not isinstance(uris, list) or any(not isinstance(uri, str) for uri in uris) for uris in states)):
        raise HistoryError("The saved playlist history is unavailable.")
    return {"states": deepcopy(states), "current_index": index}


def _assert_confirmed_writes(journal, state):
    if state == "failed":
        accepted = journal.get("boundaries", {}).get("accepted", [])
        scope = journal.get("compensation_scope", {})
        if (journal.get("phase") != "forward" or journal.get("status") != "failed"
                or not accepted or type(accepted[-1].get("end")) is not int
                or not isinstance(scope, dict) or scope.get("start", -1) < accepted[-1]["end"]):
            raise HistoryError("A failed operation has no verified retained history boundary.")
        plans = journal.get("plans", [])
        end = accepted[-1]["end"]
        if (not isinstance(plans, list) or not 0 <= end <= len(plans)
                or any(batch.get("state") != "acknowledged" for plan in plans[:end] for batch in plan["batches"])
                or any(batch.get("state") in {"dispatched", "acknowledged"}
                       for plan in plans[end:] for batch in plan["batches"])):
            raise HistoryError("An unresolved failed child cannot confirm retained history.")
        return
    expected_phase = "compensating" if state == "rolled_back" else "forward"
    if ("status" in journal and journal["status"] != state
            or "phase" in journal and journal["phase"] != expected_phase):
        raise HistoryError("An unresolved playlist write cannot confirm history.")
    plan_key = "compensation" if state == "rolled_back" else "plans"
    plans = journal.get(plan_key, [])
    if not isinstance(plans, list):
        raise HistoryError("The operation's write confirmation is unavailable.")
    if plans:
        if journal.get("phase") != expected_phase or journal.get("status") != state:
            raise HistoryError("The operation's playlist writes are not yet confirmed.")
    for plan in plans:
        if not isinstance(plan, dict) or not isinstance(plan.get("batches"), list):
            raise HistoryError("The operation's write confirmation is unavailable.")
        if any(not isinstance(batch, dict) or batch.get("state") != "acknowledged" for batch in plan["batches"]):
            raise HistoryError("An unconfirmed playlist write cannot advance history.")


class HistorySession(dict):
    """A credentials-free StateService mapping with frozen identity and before-state."""

    def __init__(self, workspace_id, scope, entries, revisions):
        super().__init__({PLAYLIST_STATES_KEY: {key: deepcopy(value) for key, value in entries.items()
                                              if value is not None}})
        self.workspace_id = workspace_id
        self.scope = scope
        self.modified = False
        self._before = deepcopy(entries)
        self._revisions = dict(revisions)

    @property
    def before(self):
        return deepcopy(self._before)

    @property
    def revisions(self):
        return dict(self._revisions)

    def restore(self, working):
        """Restore checkpointed worker progress while retaining the original rollback baseline."""
        if not isinstance(working, dict) or set(working) != {PLAYLIST_STATES_KEY}:
            raise HistoryError("The command's working history is unavailable.")
        entries = working[PLAYLIST_STATES_KEY]
        if not isinstance(entries, dict) or set(entries) - set(self._before):
            raise HistoryError("Working history includes an unexpected playlist.")
        self[PLAYLIST_STATES_KEY] = {key: _entry(value) for key, value in entries.items() if value is not None}
        self.modified = self[PLAYLIST_STATES_KEY] != {key: value for key, value in self._before.items()
                                                     if value is not None}


class HistoryStore:
    """Read confirmed receipts using short independent database sessions."""

    def __init__(self, engine=None, *, session=None):
        self.engine = engine if engine is not None else db.engine
        self.session = session

    @staticmethod
    def _receipt(row, receipt=None):
        if row.state not in _CONFIRMED_STATES or row.completed_at is None:
            return None
        if receipt is None:
            receipt = row.history_receipt
        if (not isinstance(receipt, dict) or type(receipt.get("version")) is not int or receipt["version"] != 1
                or receipt.get("confirmed") is not True or receipt.get("state") != row.state
                or type(receipt.get("workspace_id")) is not int or receipt["workspace_id"] != row.workspace_id
                or not isinstance(receipt.get("scope"), str) or not _SCOPE.fullmatch(receipt["scope"])
                or not isinstance(receipt.get("entries"), dict)):
            return None
        retained = receipt.get("retained_steps")
        if row.state == "failed" and (not isinstance(retained, list) or not retained
                                     or any(not isinstance(name, str) or not name for name in retained)):
            return None
        return receipt

    @staticmethod
    def _receipt_query(*, workspace_id=None, scope=None):
        receipt = JobExecution.journal["history"]
        query = select(
            JobExecution.id, JobExecution.workspace_id, JobExecution.state, JobExecution.completed_at,
            receipt.label("history_receipt"),
        ).where(
            JobExecution.kind.is_not(None), JobExecution.state.in_(_CONFIRMED_STATES),
            JobExecution.completed_at.is_not(None),
        ).order_by(JobExecution.completed_at.desc(), JobExecution.id.desc())
        if workspace_id is not None:
            query = query.where(JobExecution.workspace_id == workspace_id)
        if scope is not None:
            # The payload names the scope of any receipt that the operation may write (OperationRuntime.history).
            # Asking it leaves every other journal closed: routine runs alone can hold megabytes of them.
            query = query.where(JobExecution.payload["history"]["scope"].as_string() == scope)
        return query

    @classmethod
    def _rows(cls, session, **filters):
        return session.execute(cls._receipt_query(**filters))

    @classmethod
    def can_expire_receipt(cls, session, row):
        """Prove every entry (including clears) has a later confirmed receipt.

        Look up one successor per playlist. A missing or malformed successor
        keeps the old receipt, as does a pending command bound to this revision.
        """
        history = row.journal["history"]
        if not isinstance(history, dict) or cls._receipt(row, history) is None:
            return False
        entries = history.get("entries")
        if not entries or len(entries) > 100:
            return False
        receipt = JobExecution.journal["history"]
        for playlist_id in entries:
            newer = cls._receipt_query(workspace_id=row.workspace_id, scope=history["scope"]).where(
                (JobExecution.completed_at > row.completed_at)
                | ((JobExecution.completed_at == row.completed_at) & (JobExecution.id > row.id)),
                receipt["entries"][playlist_id].as_string().is_not(None),
            ).limit(1)
            later = session.execute(newer).first()
            confirmed = cls._receipt(later) if later is not None else None
            if (confirmed is None or confirmed["scope"] != history["scope"]
                    or playlist_id not in confirmed["entries"]):
                return False
            successor = confirmed["entries"][playlist_id]
            if not isinstance(successor, dict) or "entry" not in successor:
                return False
            try:
                _entry(successor["entry"])
            except HistoryError:
                return False
            captured = JobExecution.payload["history"]["revisions"][playlist_id]
            staged = receipt["entries"][playlist_id]["parent_revision"]
            pending = select(JobExecution.id).where(
                JobExecution.workspace_id == row.workspace_id,
                JobExecution.state.in_((*ACTIVE_STATES, "needs_attention")),
                or_(cast(captured.as_string(), String) == str(row.id),
                    cast(staged.as_string(), String) == str(row.id)),
            ).limit(1)
            if session.scalar(pending) is not None:
                return False
        return True

    def _load_many(self, workspace_id, scope, playlist_ids, legacy=None):
        """Resolve all requested targets from one scoped receipt projection."""
        _identity(workspace_id, scope)
        targets = _targets(playlist_ids)
        remaining = set(targets)
        entries, revisions = {}, {}
        legacy = legacy if isinstance(legacy, dict) else {}
        if remaining:
            with (nullcontext(self.session) if self.session is not None else Session(self.engine)) as session:
                for row in self._rows(session, workspace_id=workspace_id, scope=scope):
                    receipt = self._receipt(row)
                    if receipt is None or receipt["scope"] != scope:
                        continue
                    for playlist_id in remaining.intersection(receipt["entries"]):
                        change = receipt["entries"][playlist_id]
                        if not isinstance(change, dict) or "entry" not in change:
                            raise HistoryError("The confirmed playlist history is unavailable.")
                        entries[playlist_id], revisions[playlist_id] = _entry(change["entry"]), row.id
                    remaining.difference_update(entries)
                    if not remaining:
                        break
        for playlist_id in remaining:
            entries[playlist_id], revisions[playlist_id] = _entry(legacy.get(playlist_id)), None
        return entries, revisions

    def load(self, workspace_id, scope, playlist_id, legacy=None):
        """Return the latest confirmed entry and receipt ID, with a one-time legacy fallback.

        An explicit null entry is a durable clear: its nonnull revision prevents
        an older Flask-session entry from being imported again.
        """
        entries, revisions = self._load_many(workspace_id, scope, [playlist_id], {playlist_id: legacy})
        return entries[playlist_id], revisions[playlist_id]

    def capture(self, workspace_id, scope, playlist_ids, legacy=None):
        """Freeze revisions plus relevant legacy imports for an accepted command payload."""
        entries, revisions = self._load_many(workspace_id, scope, playlist_ids, legacy)
        imports = {key: value for key, value in entries.items() if revisions[key] is None and value is not None}
        return {"scope": scope, "imports": imports, "revisions": revisions}

    def assert_revision(self, workspace_id, scope, playlist_id, expected_revision):
        """Reject a stale Undo selection before dispatch, even when its URIs happen to match."""
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision <= 0):
            raise HistoryError("The selected history revision is unavailable.")
        _saved, current_revision = self.load(workspace_id, scope, playlist_id)
        if current_revision != expected_revision:
            raise StaleHistoryError("The selected saved version changed. Review the current history.")

    def session_for(self, workspace_id, scope, playlist_ids, legacy=None, expected_revisions=None):
        """Construct a detached mapping compatible with all existing StateService methods."""
        entries, revisions = self._load_many(workspace_id, scope, playlist_ids, legacy)
        for playlist_id in entries:
            if expected_revisions is not None:
                if playlist_id not in expected_revisions:
                    raise HistoryError("The command's saved history revision is unavailable.")
                expected = expected_revisions[playlist_id]
                if expected is not None and (type(expected) is not int or expected <= 0):
                    raise HistoryError("The selected history revision is unavailable.")
                if expected != revisions[playlist_id]:
                    raise StaleHistoryError("The selected saved version changed. Review the current history.")
        return HistorySession(workspace_id, scope, entries, revisions)

    def stage(self, journal, session, *, state, confirmed):
        """Stage a receipt for repository.finish; never independently commit history.

        Compensation publishes the most recent accepted child's mapping, or the
        original mapping when no child was accepted. A failed aggregate may
        publish only freshly verified, retained child history.
        """
        if confirmed is not True or state not in _CONFIRMED_STATES:
            raise HistoryError("Only verified terminal effects can confirm history.")
        if not isinstance(session, HistorySession) or not isinstance(journal, dict):
            raise HistoryError("History must be staged from its detached worker mapping.")
        _assert_confirmed_writes(journal, state)
        _identity(session.workspace_id, session.scope)
        current = session.get(PLAYLIST_STATES_KEY)
        if not isinstance(current, dict) or set(current) - set(session._before):
            raise HistoryError("History includes a playlist outside the command's target set.")
        retained = journal.get("boundaries", {}).get("accepted", [])
        publication = current
        if state in {"rolled_back", "failed"}:
            if retained:
                accepted_session = HistorySession(
                    session.workspace_id, session.scope, session.before, session.revisions
                )
                accepted_session.restore(journal.get("runtime", {}).get("accepted_history_working"))
                publication = accepted_session[PLAYLIST_STATES_KEY]
            elif state == "failed":
                raise HistoryError("A failed command has no accepted history to retain.")
            else:
                publication = session.before
        changes = {}
        for playlist_id, before in session._before.items():
            self.assert_revision(session.workspace_id, session.scope, playlist_id, session._revisions[playlist_id])
            after = _entry(publication.get(playlist_id))
            # Record an actual change, a first legacy import, or the deliberate
            # before-state of a command whose later step required compensation.
            if (after != before or _entry(current.get(playlist_id)) != before
                    or before is not None and session._revisions[playlist_id] is None):
                changes[playlist_id] = {
                    "entry": after,
                    "parent_revision": session._revisions[playlist_id],
                }
        result = deepcopy(journal)
        if changes:
            result["history"] = {"version": 1, "workspace_id": session.workspace_id, "scope": session.scope,
                                 "state": state, "confirmed": True, "entries": changes}
            if retained:
                result["history"]["retained_steps"] = [step["name"] for step in retained]
        else:
            result.pop("history", None)
        return result

    def protected_operation_ids(self):
        """Protect latest receipts, active work, and receipts referenced by that work."""
        protected, seen = set(), set()
        with Session(self.engine) as session:
            for row in self._rows(session):
                receipt = self._receipt(row)
                if receipt is None:
                    continue
                for playlist_id in receipt["entries"]:
                    key = (row.workspace_id, receipt["scope"], playlist_id)
                    if key not in seen:
                        protected.add(row.id)
                        seen.add(key)
            active = session.scalars(select(JobExecution).where(
                JobExecution.kind.is_not(None), JobExecution.state.in_(ACTIVE_STATES),
            ))
            for row in active:
                protected.add(row.id)
                binding = (row.payload or {}).get("history")
                references = binding.get("revisions", {}) if isinstance(binding, dict) else {}
                if isinstance(references, dict):
                    protected.update(value for value in references.values() if type(value) is int and value > 0)
                staged = (row.journal or {}).get("history")
                changes = staged.get("entries", {}) if isinstance(staged, dict) else {}
                if isinstance(changes, dict):
                    protected.update(change["parent_revision"] for change in changes.values()
                                     if isinstance(change, dict) and type(change.get("parent_revision")) is int
                                     and change["parent_revision"] > 0)
            # An unresolved child must keep both its original authority and its
            # own intent receipt; otherwise cleanup could permit a racing child.
            from raccoon.services.operations.restore_attempts import conclusively_no_dispatch

            children = session.scalars(select(JobExecution).where(JobExecution.kind == "operation_restore"))
            for child in children:
                try:
                    parent_id = child.payload["command"]["capture"]["operation_id"]
                except (KeyError, TypeError):
                    continue
                if type(parent_id) is not int or parent_id <= 0 or conclusively_no_dispatch(child):
                    continue
                parent = session.get(JobExecution, parent_id)
                if parent is None or parent.workspace_id != child.workspace_id:
                    continue
                document = parent.journal if isinstance(parent.journal, dict) else {}
                runtime = document.get("runtime", {})
                marker = runtime.get("restoration", {}) if isinstance(runtime, dict) else {}
                if child.state == "succeeded" and isinstance(marker, dict) and marker.get("operation_id") == child.id:
                    continue
                protected.update((parent.id, child.id))
        return protected
