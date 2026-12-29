"""Fenced write-ahead plans with conservative recovery and separate compensation."""

import inspect
import math
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import SQLAlchemyError

from raccoon.spotify.answers import read_answer
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS
from raccoon.spotify.deadline import SpotifyDeadlineError, check_deadline
from raccoon.spotify.dispatch_guard import (
    SpotifyDispatchBlocked,
    SpotifyDispatchBlockedBeforeSend,
    SpotifyDispatchBusy,
    raised_by_dispatch_guard,
)
from raccoon.spotify.exceptions import (
    SpotifyAuthError,
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyPlaylistReadUnsettled,
    SpotifyRateLimitError,
    SpotifyWriteRejectedError,
    SpotifyWriteUnverifiedError,
)
from raccoon.spotify.http_client import _quota_exceeded, _retry_after
from raccoon.spotify.observation import observe_mutations

from .control import error_chain
from .planner import TRACK_ADDED_AT, advance, batch, content, is_move, plan, state_hash
from .recovery import CHANGED, CURRENT, STALE, STALE_READ, observation_verdict, reconcile_resource, walk

READ_DEFERRAL_LIMIT = 8
READ_DEFERRAL_WINDOW_SECONDS = 15 * 60
READ_DEADLINE_LIMIT = 3
# Spotify may serve the previous revision for over a minute after a move.
# Seven waits cover 255 seconds without increasing the number of attempts.
STALE_READ_DELAYS = (5, 10, 20, 40, 60)
# Successful reads release only their own budget, so reads that fail in turn
# could otherwise defer forever. Nothing but a new phase resets this total.
PHASE_DEFERRAL_LIMIT = 24
READ_BUDGET_FIELDS = ("attempts", "first_deferred_at", "deadline_expiries", "workspace_wait_seconds")
DISPATCH_FIELDS = ("state", "attempts", "dispatched_at", "snapshot_before")


class JournalError(RuntimeError):
    """The durable mutation cannot be matched to a frozen plan."""


class NeedsAttention(SpotifyWriteUnverifiedError):
    def __init__(self, reason, result=None):
        self.reason, self.result = reason, deepcopy(result)
        super().__init__(f"The operation needs review: {reason}")


class OperationDeferred(SpotifyRateLimitError):
    """A known rejection must wait durably, without occupying an HTTP retry loop."""

    def __init__(self, next_attempt_at):
        self.next_attempt_at = next_attempt_at
        retry_after = max(1, math.ceil((next_attempt_at - datetime.now(timezone.utc)).total_seconds()))
        super().__init__("Spotify asked this operation to retry later", retry_after=retry_after)


class OperationAborted(SpotifyWriteUnverifiedError):
    """A durable service failure forbids any further forward execution."""

    def __init__(self, reason, result=None):
        self.reason, self.result = reason, deepcopy(result)
        super().__init__(f"The operation was stopped: {reason}")


class ReadRetryExhausted(OperationAborted):
    """A persisted safe-read budget cannot authorize another deferral."""


def read_retry_exhausted():
    """The end of a run that Spotify could not answer within its budget, with its public result."""
    return ReadRetryExhausted("read_retry_exhausted", {
        "success": False, "error_code": "read_retry_exhausted", "category": "error",
        "message": "Spotify remained unavailable. The operation stopped; review its result before retrying.",
        "retryable": False,
    })


def _busy_dispatch(error):
    """The SpotifyDispatchBusy behind an error, if any: a request the workspace's lock kept from being sent."""
    return next((item for item in error_chain(error) if isinstance(item, SpotifyDispatchBusy)), None)


def _wait_for_workspace(busy):
    """Defer until a busy workspace's retry hint has passed: a busy workspace delays a run and never fails it."""
    return OperationDeferred(datetime.now(timezone.utc) + timedelta(seconds=busy.retry_after))


def pause_read_retry_for_workspace(document, now):
    """Record the first confirmed workspace wait only when this operation has outstanding read budgets."""
    retry = (document or {}).get("read_retry")
    if not retry or retry.get("exhausted") or "workspace_busy_since" in retry:
        return document
    return {**document, "read_retry": {**retry, "workspace_busy_since": now.isoformat()}}


def _resume_read_retry(retry, now):
    """Exclude the wait from every open read budget when the worker resumes."""
    if "workspace_busy_since" not in retry:
        return retry
    retry = deepcopy(retry)
    paused = datetime.fromisoformat(retry.pop("workspace_busy_since"))
    waited = max(0, (now - paused).total_seconds())
    for budget in (retry, *retry.get("parked", {}).values()):
        if "first_deferred_at" in budget:
            budget["workspace_wait_seconds"] = budget.get("workspace_wait_seconds", 0) + waited
    return retry


def _read_retry_cutoff(budget):
    first = datetime.fromisoformat(budget["first_deferred_at"])
    if first.tzinfo is None:
        raise JournalError("A retry start must include its timezone")
    return first + timedelta(seconds=READ_DEFERRAL_WINDOW_SECONDS + budget.get("workspace_wait_seconds", 0))


def _proof(state, snapshot):
    """What the journal keeps of a complete read: the revision, and a fingerprint of the list found under it."""
    return {"snapshot_id": snapshot, "state": state_hash(state)}


class DurableJournal:
    """Persist through injected fenced checkpoints; never hold a transaction over I/O."""

    def __init__(self, get_journal, checkpoint, read_resource, dispatch, settle_resource=None, read_metadata=None,
                 read_snapshot=None, *, diagnose=None, authorize_batch=None, read_lag=None, read_once=None):
        self.get_journal = get_journal
        self.checkpoint = checkpoint
        self.read_resource = read_resource
        self.dispatch = dispatch
        self.settle_resource = settle_resource
        self.read_metadata = read_metadata
        self.read_snapshot = read_snapshot
        self.authorize_batch = authorize_batch
        self.read_lag = read_lag  # Only a routine passes one: see _by_revision.
        self.read_once = read_once
        self.diagnose = diagnose
        self.active_batch = None
        self._prior_dispatch = None
        self.cursor = 0
        self._observation_depth = 0
        self._complete = {}  # This attempt's last complete read of each playlist.
        self.doc = self._document(get_journal())
        self._persisted_boundary_revision = self.doc.get("boundaries", {}).get("revision", 0)

    @staticmethod
    def _document(document):
        document = deepcopy(document or {})
        if document.get("version", 1) != 1:
            raise JournalError("Unsupported journal version")
        for key, value in {
            "version": 1, "phase": "forward", "status": "ready", "resources": {}, "plans": [],
            "compensation": [], "choices": {}, "recovery": {"available": False, "action": None, "reason": None},
        }.items():
            document.setdefault(key, deepcopy(value))
        return document

    def reload_latest(self):
        """Adopt an atomic local publication without replacing the active observer."""
        if self.active_batch is not None:
            raise JournalError("A journal cannot reload during an HTTP attempt")
        document = self._document(self.get_journal())
        if self.cursor > len(document["plans"]):
            raise JournalError("Reloaded journal lost an invocation plan")
        self.doc = document
        self._persisted_boundary_revision = document.get("boundaries", {}).get("revision", 0)
        return self

    def accepted_step(self, name):
        return next((deepcopy(item) for item in self.doc.get("boundaries", {}).get("accepted", [])
                     if item["name"] == name), None)

    def begin_step(self, name):
        """Persist a compensation boundary before this domain step's first effect."""
        if not isinstance(name, str) or not name or len(name) > 128:
            raise JournalError("A domain step requires a name of 1 to 128 characters")
        accepted = self.accepted_step(name)
        if accepted is not None:
            return accepted
        self.check_pending_control()
        if self.doc["phase"] != "forward" or self.doc["status"] == "needs_attention":
            raise JournalError("A blocked operation cannot begin another domain step")
        if "boundaries" not in self.doc and self.doc["plans"]:
            raise JournalError("Domain steps must begin before the first mutation plan")
        boundaries = self.doc.setdefault("boundaries", {"revision": 0, "accepted": [], "current": None})
        current = boundaries["current"]
        if current is not None:
            if current["name"] != name:
                raise JournalError("The preceding domain step has not been accepted")
            return deepcopy(current)
        if self._unfinished():
            raise JournalError("A domain step cannot skip unfinished mutation plans")
        latest = self.get_journal() or {}
        current = {"name": name, "state": "active", "start": len(self.doc["plans"]), "baselines": {},
                   "local_before": sorted(latest.get("runtime", {}).get("local_steps", {}))}
        boundaries["current"] = current
        boundaries["revision"] += 1
        self._save()
        return deepcopy(current)

    @staticmethod
    def step_proof(document, current):
        return state_hash({"name": current["name"], "start": current["start"], "end": len(document["plans"]),
                           "plans": document["plans"], "resources": document["resources"],
                           "baselines": current["baselines"],
                           "local_before": current["local_before"]})

    def expect_verification(self, action_count):
        """Persist the end of a frozen action list with its plans, before any dispatch.

        Each action creates one plan, possibly with multiple batches. A crash after
        the last acknowledgement must be distinguishable from a completed prefix.
        """
        current = self.doc.get("boundaries", {}).get("current")
        if not current or not action_count:
            return
        end = current["start"] + action_count
        if "verification_end" not in current:
            current["verification_end"] = end
            self.doc["boundaries"]["revision"] += 1
        elif current["verification_end"] != end:
            raise NeedsAttention("prepared_intent_changed")

    def _verifying(self):
        current = self.doc.get("boundaries", {}).get("current")
        if self._retry_phase() != "forward" or not current or current.get("verification_end") != len(self.doc["plans"]):
            return False
        batches = [item for step in self.doc["plans"][current["start"]:] for item in step["batches"]]
        return bool(batches) and all(item["state"] == "acknowledged" for item in batches)

    def verify_step(self, name, *, on_verified=None):
        """Freshly reconcile the complete ledger without dispatching forward work."""
        self.check_pending_control()
        current = self.doc.get("boundaries", {}).get("current")
        if current is None or current["name"] != name or self.doc["phase"] != "forward":
            raise JournalError("The domain step is not active")
        if any(item["state"] != "acknowledged" for step in self.doc["plans"][current["start"]:]
               for item in step["batches"]):
            raise JournalError("Unfinished mutation plans cannot be accepted")
        if self._reconcile(on_verified=on_verified, stage="spotify_verification"):
            raise NeedsAttention(self.doc["recovery"]["reason"])
        proof = self.step_proof(self.doc, current)
        current["verified"] = {"end": len(self.doc["plans"]), "proof": proof}
        self.doc["boundaries"]["revision"] += 1
        self._save()
        return proof

    @staticmethod
    def accept_step_document(document, name, *, proof, result=None):
        """Pure final publication for the fenced transaction containing mandatory DB effects."""
        document = DurableJournal._document(document)
        boundaries = document.get("boundaries", {})
        current = boundaries.get("current")
        if (current is None or current["name"] != name or document["phase"] != "forward"
                or document["status"] in {"needs_attention", "failed"} or document.get("abort")):
            raise JournalError("The domain step cannot be accepted")
        verified = current.get("verified", {})
        if (verified.get("proof") != proof or verified.get("end") != len(document["plans"])
                or DurableJournal.step_proof(document, current) != proof
                or any(item["state"] != "acknowledged" for step in document["plans"][current["start"]:]
                       for item in step["batches"])):
            raise JournalError("The domain step's verification is stale")
        receipts = document.get("runtime", {}).get("local_steps", {})
        accepted = {**current, "state": "accepted", "end": len(document["plans"]), "result": deepcopy(result),
                    "local_steps": sorted(set(receipts) - set(current["local_before"]))}
        accepted.pop("verified", None)
        accepted.pop("verification_end", None)
        boundaries["accepted"].append(accepted)
        boundaries["current"] = None
        boundaries["revision"] += 1
        return document

    def compensation_scope(self, document=None):
        """Describe only the failed unaccepted step; callers own any local compensation policy."""
        document = self.doc if document is None else document
        if document.get("phase") == "compensating" and document.get("compensation_scope") is not None:
            return deepcopy(document["compensation_scope"])
        boundaries = document.get("boundaries")
        current = boundaries.get("current") if boundaries else None
        start = current["start"] if current else len(document.get("plans", [])) if boundaries else 0
        receipts = document.get("runtime", {}).get("local_steps", {})
        local_steps = sorted(set(receipts) - set(current["local_before"])) if current else []
        return {"step": current["name"] if current else None, "start": start, "end": len(document.get("plans", [])),
                "retained_steps": [item["name"] for item in boundaries["accepted"]] if boundaries else [],
                "local_steps": local_steps}

    def compensation_has_effects(self, document=None):
        document = self.doc if document is None else document
        if document.get("phase") == "compensating":
            return bool(document.get("compensation"))
        scope = self.compensation_scope(document)
        return any(item.get("state") in {"dispatched", "acknowledged"}
                   for step in document.get("plans", [])[scope["start"]:scope["end"]] for item in step["batches"])

    @contextmanager
    def observe(self):
        if self._observation_depth == 0:
            self.cursor = 0
        self._observation_depth += 1
        try:
            with observe_mutations(self):
                yield self
        finally:
            self._observation_depth -= 1

    def skip_to(self, position):
        """Advance past plans covered by an already-checkpointed command step."""
        if type(position) is not int or not self.cursor <= position <= len(self.doc["plans"]):
            raise JournalError("Invalid command step plan range")
        if any(item["state"] != "acknowledged" for step in self.doc["plans"][self.cursor:position]
               for item in step["batches"]):
            raise JournalError("A command step cannot skip unfinished mutations")
        self.cursor = position

    def _plans(self):
        return self.doc["compensation"] if self.doc["phase"] == "compensating" else self.doc["plans"]

    def check_pending_control(self):
        self._check_publication(self.get_journal() or {})
        self._defer_if_needed()
        if self.doc.get("abort") and self.doc["phase"] == "forward":
            raise OperationAborted(**self.doc["abort"])
        if self.doc["status"] == "failed":
            raise OperationAborted("operation_failed")

    def request_abort(self, reason, result=None):
        self.doc.setdefault("abort", {"reason": reason, "result": deepcopy(result)})
        self._save()
        raise OperationAborted(**self.doc["abort"])

    def _defer_if_needed(self):
        now = datetime.now(timezone.utc)
        deadlines = []
        read_retry = self.doc.get("read_retry", {})
        resumed = _resume_read_retry(read_retry, now)
        if resumed and not resumed.get("exhausted"):
            cutoff = self._retry_cutoff(resumed)
            if cutoff is not None and now >= cutoff:
                self.doc["read_retry"] = resumed
                self._exhaust_read_retry()
        retry = read_retry.get("next_attempt_at")
        if retry:
            due = datetime.fromisoformat(retry)
            if due.tzinfo is None:
                raise JournalError("A retry deadline must include its timezone")
            if due > now:
                deadlines.append(due)
        deadlines += self._rejected_batch_deadlines(
            () if self.doc.get("compensation_retry_started") else self._plans(), now,
        )
        if deadlines:
            raise OperationDeferred(max(deadlines))
        if resumed is not read_retry:
            self.doc["read_retry"] = resumed
            self._save(retry=resumed)

    @staticmethod
    def _rejected_batch_deadlines(steps, now):
        deadlines = []
        for step in steps:
            for item in step["batches"]:
                if item["state"] == "rejected" and item.get("next_attempt_at"):
                    due = datetime.fromisoformat(item["next_attempt_at"])
                    if due.tzinfo is None:
                        raise JournalError("A retry deadline must include its timezone")
                    if due > now:
                        deadlines.append(due)
        return deadlines

    def _progress(self):
        batches = [item for step in self._plans() for item in step["batches"]]
        self.doc["progress"] = {
            "batches_done": sum(item["state"] == "acknowledged" for item in batches),
            "total_batches": len(batches), "phase": self.doc["phase"],
        }
        for step in self._plans():
            step["batches_done"] = sum(item["state"] == "acknowledged" for item in step["batches"])

    def defer_verification_io(self, error, *, retry=None):
        """Resume from the last committed checkpoint, never undo a completed write set for a DB outage."""
        if not self._verifying():
            return
        retry = retry or self.doc.get("read_retry", {})
        due = datetime.now(timezone.utc) + timedelta(seconds=5)
        if retry.get("next_attempt_at"):
            due = max(due, datetime.fromisoformat(retry["next_attempt_at"]))
        raise OperationDeferred(due) from error

    def _save(self, *, retry=None, acknowledging=False):
        try:
            self._write_checkpoint()
        except SQLAlchemyError as error:
            # Only the acknowledgement or retry checkpoint itself is eligible.
            # An unrelated pending retry must not mask proof publication failure.
            if retry or acknowledging:
                self.defer_verification_io(error, retry=retry)
            raise

    def _write_checkpoint(self):
        self._progress()
        owned = {"version", "phase", "status", "resources", "plans", "compensation", "compensation_resources",
                 "choices", "recovery", "observations", "progress", "abort", "boundaries",
                 "compensation_scope", "compensation_retry_started", "read_retry", "read_deferrals", "complete_reads"}
        latest = self.get_journal() or {}
        self._check_publication(latest)
        for key, value in latest.items():
            if key not in owned:
                self.doc[key] = deepcopy(value)
        # Only pass detached copies: a failed checkpoint cannot mutate the persisted document.
        self.checkpoint(deepcopy(self.doc))
        self._persisted_boundary_revision = self.doc.get("boundaries", {}).get("revision", 0)

    def _check_publication(self, latest):
        # Compare the loaded revision, never a proposed revision that local edits can increment.
        if latest.get("boundaries", {}).get("revision", 0) != self._persisted_boundary_revision:
            raise JournalError("An atomic domain publication requires reloading the journal")

    @staticmethod
    def _observed(raw):
        observed = {**deepcopy(raw), **content(raw)}
        if observed.get("scope") != "metadata" and (
                not isinstance(observed.get("snapshot_id"), str) or not observed["snapshot_id"]):
            raise JournalError("A complete observation requires a playlist snapshot")
        return observed

    def has_ambiguous_write(self, document=None):
        """A dispatched batch without an acknowledgement still requires complete reconciliation."""
        document = self.doc if document is None else document
        return any(item.get("state") == "dispatched"
                   for step in document.get("plans", []) + document.get("compensation", [])
                   for item in step.get("batches", []))

    def _unfinished(self):
        return any(item["state"] != "acknowledged" for step in self._plans() for item in step["batches"])

    def _retry_phase(self):
        # Compensation, including the reconciliation that plans it, owns a
        # budget separate from the forward direction's.
        if self.doc["phase"] == "compensating" or self.doc.get("compensation_retry_started"):
            return "compensation"
        return "forward"

    def _read_key(self, kind, *parts):
        return ":".join([self._retry_phase(), kind, *map(str, parts)])

    def _parked_verifications(self, retry):
        prefix = self._read_key("verify", "")
        return (budget for key, budget in retry.get("parked", {}).items() if key.startswith(prefix))

    def _retry_cutoff(self, retry):
        # Another read can temporarily own the retry while verification is still
        # pending. Its Retry-After must not extend that verification's window.
        budgets = (retry, *self._parked_verifications(retry))
        return min((_read_retry_cutoff(b) for b in budgets if b.get("first_deferred_at")), default=None)

    def defer_read(self, error, key=None, *, stage=None):
        """Persist a safe read's retry deadline without changing the mutation direction.

        Each failing read keeps its own budget, keyed by phase and resource or
        batch, until that same read succeeds. A failure raised outside a keyed
        read shares the phase's operation key.
        """
        from .control import read_retry_delay

        if isinstance(error, OperationDeferred):
            raise error
        if stage and self.diagnose:
            self.diagnose(stage, error)
        busy = _busy_dispatch(error)
        if busy is not None:
            paused = pause_read_retry_for_workspace(self.doc, busy.wait_started_at or datetime.now(timezone.utc))
            if paused is not self.doc:
                self.doc = paused
                self._save(retry=paused.get("read_retry"))
            raise _wait_for_workspace(busy) from error
        delay = read_retry_delay(error)
        if delay is None:
            raise error
        now = datetime.now(timezone.utc)
        key = key or self._read_key("operation")
        previous = _resume_read_retry(self.doc.get("read_retry", {}), now)
        parked = deepcopy(previous.get("parked", {}))
        held = {name: previous[name] for name in READ_BUDGET_FIELDS if name in previous}
        # A budget persisted before reads were keyed belongs to the next failing read.
        holder = previous.get("key", key)
        if held and holder != key:
            parked[holder] = held
            held = {}
        budget = held or parked.pop(key, {})
        attempts, deadlines = budget.get("attempts", 0), budget.get("deadline_expiries", 0)
        if type(attempts) is not int or attempts < 0 or type(deadlines) is not int or deadlines < 0:
            raise JournalError("A retry counter must be a nonnegative integer")
        if isinstance(error, SpotifyPlaylistReadUnsettled):
            delay = max(delay, STALE_READ_DELAYS[min(attempts, len(STALE_READ_DELAYS) - 1)])
        totals = self.doc.get("read_deferrals", {})
        deferrals = totals.get("count", 0) if totals.get("phase") == self._retry_phase() else 0
        if type(deferrals) is not int or deferrals < 0:
            raise JournalError("A retry counter must be a nonnegative integer")
        if any(isinstance(item, SpotifyDeadlineError) for item in error_chain(error)):
            deadlines += 1
        retry = {"key": key, "phase": self.doc["phase"], "attempts": attempts + 1,
                 "first_deferred_at": budget.get("first_deferred_at") or now.isoformat(),
                 "deadline_expiries": deadlines,
                 "error_code": "read_rate_limited" if isinstance(error, SpotifyRateLimitError)
                 else "read_temporarily_unavailable"}
        if "workspace_wait_seconds" in budget:
            retry["workspace_wait_seconds"] = budget["workspace_wait_seconds"]
        if parked:
            retry["parked"] = parked
        cutoff = self._retry_cutoff(retry)
        # Clamp before constructing a timedelta: even an enormous Retry-After
        # must not overflow or reserve this target beyond its durable window.
        due = now + timedelta(seconds=min(delay, max(0, (cutoff - now).total_seconds())))
        if previous.get("next_attempt_at"):
            due = min(cutoff, max(due, datetime.fromisoformat(previous["next_attempt_at"])))
        retry["next_attempt_at"] = due.isoformat()
        self.doc["read_retry"] = retry
        self.doc["read_deferrals"] = {"phase": self._retry_phase(), "count": deferrals + 1}
        if (attempts + 1 >= READ_DEFERRAL_LIMIT or deadlines >= READ_DEADLINE_LIMIT or now >= cutoff
                or deferrals + 1 >= PHASE_DEFERRAL_LIMIT):
            self._exhaust_read_retry()
        self._save(retry=retry)
        raise OperationDeferred(due) from error

    def _release_read_budget(self, key):
        """Release the budget of the read that just succeeded, and nothing else."""
        previous = self.doc.get("read_retry")
        if not previous:
            return
        retry = _resume_read_retry(previous, datetime.now(timezone.utc))
        # Failures raised outside a keyed read, and budgets persisted before
        # reads were keyed, cannot be matched to one read: any successful read
        # releases them. The phase total still bounds their deferrals.
        released = {key, self._read_key("operation")}
        parked = {name: budget for name, budget in retry.get("parked", {}).items() if name not in released}
        if retry.get("key", key) in released:
            remaining = {"parked": parked} if parked else None
        else:
            remaining = {name: value for name, value in retry.items() if name != "parked"}
            if parked:
                remaining["parked"] = parked
        if remaining == previous:
            return
        if remaining is None:
            self.doc.pop("read_retry")
        else:
            self.doc["read_retry"] = remaining
        self._save(retry=previous)

    def _exhaust_read_retry(self):
        retry = self.doc["read_retry"]
        retry["exhausted"] = True
        retry.pop("next_attempt_at", None)
        error = read_retry_exhausted()
        if self.doc["phase"] == "forward":
            self.doc.setdefault("abort", {"reason": "read_retry_exhausted", "result": deepcopy(error.result)})
        if self.diagnose:
            self.diagnose("read_retry", error)
        # Final verification precedes the verified step checkpoint. Persist the hold
        # with the abort so a restart cannot mistake it for permission to roll back.
        if self._verifying():
            self._attention("read_retry_exhausted", retry=retry)
        else:
            self._save()
        raise error

    def read_for_verification(self, resource, label, expected):
        """Only a fresh final observation clears this budget, never a successful reconciliation."""
        def read_current(playlist):
            observed = self.read_resource(playlist)
            verdict = self._expected_verdict(playlist, observed, expected, expected.get("snapshot_id"))
            if verdict == STALE:
                raise SpotifyPlaylistReadUnsettled("The playlist read lags the last acknowledged write")
            if verdict != CURRENT:
                raise NeedsAttention(label + "_verification_failed")
            return observed

        return self._read_call(read_current, resource, key=self._read_key("verify", label, resource),
                               stage="spotify_verification")

    def _read_call(self, read, resource, *, key=None, stage="spotify_read", release=True):
        self._defer_if_needed()
        key = key or self._read_key("resource", resource)
        try:
            check_deadline()
            result = read(resource)
        except Exception as error:
            self.defer_read(error, key, stage=stage)
        if release:
            self._release_read_budget(key)
        return result

    def _settle_lag(self, resource, reason, *, kind="stale", stage="spotify_read"):
        """Defer, within the read budget, a read that lags an acknowledged write."""
        key = self._read_key(kind, resource)
        if reason == STALE_READ:
            error = SpotifyPlaylistReadUnsettled("The playlist read lags the last acknowledged write")
            self.defer_read(error, key, stage=stage)
        self._release_read_budget(key)

    def settle_move_readback(self, resource, observed):
        """Defer known lag before Workshop checks the exact revision and dated rows.

        A successful reconciliation on resume must not reset the retry count for
        this read. None means Spotify did not give us one stable revision.
        """
        reason = STALE_READ
        if observed is not None:
            _, reason = reconcile_resource(*self._resource_ledger(resource), observed)
        self._settle_lag(resource, reason, kind="move-readback")

    def _compare(self, resource, observed, expected, snapshot=None, *, chain_snapshot=True):
        """Judge an observation against `expected` using the resource's own known snapshot chain.

        `snapshot` overrides the chain's expected snapshot for callers with a frozen expectation.
        """
        base, batches = self._resource_ledger(resource)
        chain_expected, chain, earlier, _ = walk(base, batches)
        if not chain_snapshot and chain:
            # The caller's snapshot may predate an acknowledged write; the latest one is as good.
            earlier = earlier + [(chain_expected, chain)]
        return observation_verdict(observed, expected, chain if chain_snapshot else snapshot, earlier)

    def _verdict(self, resource, observed, expected):
        verdict = self._compare(resource, observed, expected)
        self._settle_lag(resource, STALE_READ if verdict == STALE else None)
        return verdict

    def _expected_verdict(self, resource, observed, expected, snapshot):
        if resource not in self.doc["resources"]:
            current = content(observed) == content(expected) and (
                not snapshot or observed.get("snapshot_id") == snapshot)
            return CURRENT if current else CHANGED
        occurrences = TRACK_ADDED_AT in self.doc["resources"][resource]["baseline"]
        return self._compare(
            resource, observed, content(expected, occurrences=occurrences), snapshot, chain_snapshot=False,
        )

    def observation_is_current(self, resource, observed, expected, snapshot):
        """True when `observed` is the expected state of a resource this run wrote; defers a stale read."""
        verdict = self._expected_verdict(resource, observed, expected, snapshot)
        self._settle_lag(resource, STALE_READ if verdict == STALE else None)
        return verdict == CURRENT

    def _read(self, resource, *, scope=None, stage="spotify_read"):
        scope = scope or self.doc["resources"].get(resource, {}).get("scope", "tracks")
        if scope == "metadata":
            if self.read_metadata is None:
                raise JournalError("No authorized metadata reader is configured")
            return self._observed({**self._read_call(self.read_metadata, resource, stage=stage), "scope": "metadata"})
        observed = self._observed(self._read_call(self.read_resource, resource, stage=stage))
        self._complete[resource] = observed
        return observed

    def _by_revision(self):
        """True for a routine going forward: its checks go by the revision where they can.

        Its undo and all other commands go by the revision only right before a batch.
        """
        return self.read_lag is not None and self._retry_phase() == "forward"

    def _look(self, resource, *, scope=None, frozen=None, stage="spotify_read"):
        """Observe a playlist: by its revision alone where a complete read has proved its list, otherwise completely.

        The revision cannot show everything: for a moment after a change Spotify can return the old list under the new
        revision. So as long as anything is left to write, every playlist is read completely.
        """
        proved = self._proved(resource, frozen) if self._by_revision() and not self._unfinished() else None
        if proved is not None:
            # To the retry budget this request and a complete read after it are one read.
            observed = self._read_call(self.read_snapshot, resource, stage=stage, release=False)
            unchanged = self._unchanged(observed, *proved)
            if unchanged is not None:
                self._release_read_budget(self._read_key("resource", resource))
                return unchanged
        return self._read(resource, scope=scope, stage=stage)

    def _proved(self, resource, frozen=None):
        """Return the expected list and revision if a complete read has found both and nothing was sent since."""
        if resource not in self.doc["resources"]:
            return frozen
        expected, snapshot, _, _ = walk(*self._resource_ledger(resource))
        # A send removes the proof. The comparison finds one that a worker without this rule has kept across a send.
        kept = self.doc.get("complete_reads", {}).get(resource)
        return (expected, snapshot) if kept == _proof(expected, snapshot) else None

    def _remember(self, resource, observed):
        """Save the proof of a complete read that found the expected list and revision. One that lags proves nothing."""
        stored = self.doc["resources"][resource]
        if self._by_revision() and stored.get("scope") != "metadata" and TRACK_ADDED_AT not in stored["baseline"]:
            expected, snapshot, _, _ = walk(*self._resource_ledger(resource))
            if snapshot and observed.get("snapshot_id") == snapshot:
                self.doc.setdefault("complete_reads", {})[resource] = _proof(expected, snapshot)

    def proved_observation(self, resource):
        """Return this attempt's complete read behind the saved proof, with its rows' dates, or None."""
        observed = self._complete.get(resource)
        if observed is None or self._proved(resource) != (content(observed), observed["snapshot_id"]):
            return None
        return deepcopy(observed)

    @staticmethod
    def _unchanged(observed, state, snapshot):
        """Return `state` if the small request shows its revision, details and number of tracks, else None."""
        known = {"snapshot_id": snapshot, "metadata": state["metadata"], "track_count": len(state["track_uris"])}
        if not isinstance(observed, dict):
            observed = {**known, "snapshot_id": observed}  # A narrow injected reader provides only the revision.
        if any(observed.get(name) != value for name, value in known.items()):
            return None
        return {**deepcopy(state), "snapshot_id": snapshot}

    def _prior_state(self, step, item):
        """Return the state the next batch starts from, proved against the hashes frozen with it."""
        before, _, _, pending = walk(*self._resource_ledger(step["resource"]))
        if (pending is not item or state_hash(before) != item["before_hash"]
                or state_hash(advance(before, item)) != item["after_hash"]):
            raise JournalError("A batch no longer matches its frozen plan")
        return before

    def _before_batch(self, step, item):
        """Return the state `item` starts from and a fresh observation of its resource."""
        before = self._prior_state(step, item)
        resource = step["resource"]
        snapshot = self._expected_snapshot(resource)
        look = self.read_once if is_move(item) else self.read_snapshot
        if (look is not None and self.doc["resources"][resource].get("scope", "tracks") == "tracks"
                and item["path"].endswith("/items") and item["state"] in {"prepared", "rejected"}
                and snapshot and not any(batch["state"] == "dispatched" for batch in self._resource_batches(resource))):
            observed = self._read_call(look, resource)
            if is_move(item):
                # One look proves the expected rows, dates and revision, or nothing. A complete read decides the rest.
                if observed and self._compare(resource, observed, before) == CURRENT:
                    return before, observed
            else:
                unchanged = self._unchanged(observed, before, snapshot)
                if unchanged is not None:
                    return before, unchanged
        return before, self._read(resource)

    def _base(self, resource, *, scope="tracks", expected_baseline=None, occurrences=False):
        self.check_pending_control()
        if self.doc["status"] == "needs_attention" or self.doc["phase"] != "forward":
            raise NeedsAttention(self.doc["recovery"].get("reason") or "operation_blocked")
        if any(item["state"] == "dispatched" for step in self.doc["plans"] for item in step["batches"]):
            raise NeedsAttention("unfinished_dispatch")
        boundaries = self.doc.get("boundaries")
        if boundaries is not None and boundaries["current"] is None:
            raise JournalError("A new mutation requires an active domain step")
        stored = self.doc["resources"].get(resource)
        if stored and stored.get("scope") == "metadata" and scope != "metadata":
            raise NeedsAttention("metadata_scope_cannot_change_tracks")
        expected = content(expected_baseline, occurrences=occurrences) if expected_baseline is not None else None
        if occurrences and (expected is None or TRACK_ADDED_AT not in expected):
            self._attention("occurrence_identity_unavailable")
            raise NeedsAttention("occurrence_identity_unavailable")
        observed = None
        if resource not in self.doc["resources"]:
            frozen = None
            if expected is not None and not occurrences and scope != "metadata":
                frozen = expected, expected_baseline.get("snapshot_id")
            observed = self._look(resource, scope=scope, frozen=frozen)
            observed_content = content(observed, occurrences=occurrences)
            if occurrences and TRACK_ADDED_AT not in observed_content:
                self._attention("occurrence_identity_unavailable", {resource: observed})
                raise NeedsAttention("occurrence_identity_unavailable")
            if expected is not None and (observed_content != expected
                    or scope != "metadata" and expected_baseline.get("snapshot_id") != observed.get("snapshot_id")):
                self._attention("prepared_baseline_changed", {resource: observed})
                raise NeedsAttention("prepared_baseline_changed")
            self.doc["resources"][resource] = {
                "baseline": observed_content, "snapshot_id": observed.get("snapshot_id"), "scope": scope,
            }
            self._remember(resource, observed)  # The preparation read a frozen baseline completely.
        previous = [step for step in self.doc["plans"] if step["resource"] == resource]
        baseline = deepcopy(previous[-1]["desired"] if previous else self.doc["resources"][resource]["baseline"])
        unfinished = any(item["state"] != "acknowledged" for step in previous for item in step["batches"])
        if expected_baseline is not None:
            if expected != baseline:
                self._attention("prepared_baseline_changed")
                raise NeedsAttention("prepared_baseline_changed")
            if not unfinished:
                observed = observed or self._look(resource, scope=scope)
                if not self.observation_is_current(resource, observed, baseline, expected_baseline.get("snapshot_id")):
                    self._attention("prepared_baseline_changed", {resource: observed})
                    raise NeedsAttention("prepared_baseline_changed")
        if boundaries is not None and resource not in boundaries["current"]["baselines"]:
            snapshot = observed.get("snapshot_id") if observed is not None else self._expected_snapshot(resource)
            if observed is not None and expected_baseline is not None and scope != "metadata":
                # The observation was proved current against the expectation; a lagging
                # read must not replace the acknowledged snapshot as the boundary's anchor.
                snapshot = expected_baseline.get("snapshot_id") or snapshot
            boundaries["current"]["baselines"][resource] = {
                "baseline": deepcopy(baseline), "snapshot_id": snapshot, "scope": scope,
            }
            boundaries["revision"] += 1
        return baseline

    def observe_resource(self, resource, *, expected_baseline, scope="tracks", occurrences=False):
        """Fence a complete read-only input without creating a mutation or rollback target."""
        if (scope not in ("tracks", "metadata")
                or (expected_baseline.get("scope") == "metadata") != (scope == "metadata")):
            raise JournalError("The observation scope must match its frozen baseline")
        self.check_pending_control()
        if self.doc['phase'] != 'forward' or self.doc['status'] == 'needs_attention':
            raise NeedsAttention('operation_blocked')
        current = self.doc.get('boundaries', {}).get('current')
        stored = self.doc['resources'].get(resource)
        if stored is None or current is not None and resource not in current['baselines']:
            self._base(resource, scope=scope, expected_baseline=expected_baseline, occurrences=occurrences)
            self._save()
            return deepcopy(expected_baseline)
        anchor = current['baselines'][resource] if current is not None else stored
        if (content(expected_baseline, occurrences=occurrences) != anchor['baseline']
                or scope != "metadata" and expected_baseline.get('snapshot_id') != anchor.get('snapshot_id')):
            self._attention('prepared_baseline_changed')
            raise NeedsAttention('prepared_baseline_changed')
        observed = self._look(resource)
        baseline, batches = self._resource_ledger(resource)
        _, reason = reconcile_resource(baseline, batches, observed)
        self._settle_lag(resource, reason)
        if reason not in {None, 'replay_settled'}:
            self._attention(reason, {resource: observed})
            raise NeedsAttention(reason)
        return observed

    def _freeze(self, kind, resource, *, expected_baseline=None, **options):
        scope = "metadata" if kind == "details" and self.read_metadata and resource not in self.doc["resources"] else (
            self.doc["resources"].get(resource, {}).get("scope", "tracks"))
        baseline = self._base(resource, scope=scope if kind == "details" else "tracks",
                              expected_baseline=expected_baseline, occurrences=kind == "move")
        snapshot_bound = options.pop("snapshot_bound", False)
        desired, batches = plan(kind, resource, baseline, **options)
        if snapshot_bound:
            for item in batches:
                item["snapshot_bound"] = True
        plan_id = len(self.doc["plans"])
        self.doc["plans"].append({
            "id": plan_id, "kind": kind, "resource": resource, "baseline": baseline,
            **({"baseline_snapshot_id": expected_baseline["snapshot_id"]} if kind == "move" else {}),
            "desired": desired, "batches": batches, "batches_done": 0,
            "intent": self._intent(kind, {"resource": resource, "track_uris": options.get("uris", []),
                                          "position": options.get("position"), "details": options.get("details", {}),
                                          "sources": options.get("sources")}),
        })
        self.doc["status"] = "ready"
        self._save()
        return plan_id

    def freeze_replace(self, resource, track_uris, *, expected_baseline=None):
        return self._freeze("replace", resource, uris=deepcopy(list(track_uris)), expected_baseline=expected_baseline)

    def freeze_add(self, resource, track_uris, position=None, *, expected_baseline=None):
        return self._freeze("add", resource, uris=deepcopy(list(track_uris)), position=position,
                            expected_baseline=expected_baseline)

    def freeze_remove(self, resource, track_uris, *, expected_baseline=None):
        return self._freeze("remove", resource, uris=deepcopy(list(track_uris)), expected_baseline=expected_baseline)

    def freeze_move(self, resource, track_uris, sources, *, expected_baseline=None):
        return self._freeze("move", resource, uris=list(track_uris), sources=list(sources),
                            expected_baseline=expected_baseline)

    def freeze_details(self, resource, *, expected_baseline=None, **details):
        return self._freeze("details", resource, details=details, expected_baseline=expected_baseline)

    def ensure_replace(self, resource, track_uris, *, expected_baseline):
        return self._ensure("replace", resource, expected_baseline, track_uris=track_uris)

    def ensure_move(self, resource, track_uris, sources, *, expected_baseline):
        return self._ensure("move", resource, expected_baseline, track_uris=track_uris, sources=sources)

    def ensure_details(self, resource, *, expected_baseline, **details):
        return self._ensure("details", resource, expected_baseline, details=details)

    def ensure_add(self, resource, track_uris, position=None, *, expected_baseline):
        return self._ensure("add", resource, expected_baseline, track_uris=track_uris, position=position)

    def ensure_remove(self, resource, track_uris, *, expected_baseline, snapshot_bound=False):
        return self._ensure("remove", resource, expected_baseline, track_uris=track_uris, snapshot_bound=snapshot_bound)

    def _ensure(self, kind, resource, expected_baseline, **values):
        self.check_pending_control()
        if self.cursor < len(self.doc["plans"]):
            stored = self.doc["plans"][self.cursor]
            intent = self._intent(kind, {"resource": resource, **values})
            stored_baseline = stored["baseline"]
            occurrences = stored_baseline is not None and TRACK_ADDED_AT in stored_baseline
            if (stored.get("intent") != intent
                    or stored_baseline != content(expected_baseline, occurrences=occurrences)
                    or kind == "remove" and any(
                        item.get("snapshot_bound", False) != values["snapshot_bound"] for item in stored["batches"]
                    )
                    or occurrences and stored.get("baseline_snapshot_id") != expected_baseline.get("snapshot_id")):
                self._attention("prepared_intent_changed")
                raise NeedsAttention("prepared_intent_changed")
            return self.cursor
        options = {"uris": values["track_uris"]} if kind != "details" else values
        if kind == "add":
            options["position"] = values["position"]
        if kind == "move":
            options["sources"] = values["sources"]
        if kind == "remove":
            options["snapshot_bound"] = values["snapshot_bound"]
        return self._freeze(kind, resource, expected_baseline=expected_baseline, **options)

    def ensure_create(self, name, public=False, description=""):
        self.check_pending_control()
        intent = self._intent("create", {"name": name, "public": public, "description": description})
        if self.cursor < len(self.doc["plans"]):
            if self.doc["plans"][self.cursor].get("intent") != intent:
                self._attention("prepared_intent_changed")
                raise NeedsAttention("prepared_intent_changed")
            return self.cursor
        return self.freeze_create(name, public=public, description=description)

    def freeze_create(self, name, public=False, description=""):
        self.check_pending_control()
        if self.doc["status"] == "needs_attention" or self.doc["phase"] != "forward":
            raise NeedsAttention("operation_blocked")
        if any(item["state"] == "dispatched" for step in self.doc["plans"] for item in step["batches"]):
            raise NeedsAttention("unfinished_dispatch")
        if self.doc.get("boundaries") is not None and self.doc["boundaries"]["current"] is None:
            raise JournalError("A new creation requires an active domain step")
        plan_id = len(self.doc["plans"])
        desired = {"track_uris": [], "metadata": {"name": name, "public": public, "description": description}}
        self.doc["plans"].append({
            "id": plan_id, "kind": "create", "resource": None, "baseline": None, "desired": desired,
            "batches": [batch("POST", "/me/playlists", desired["metadata"], {}, desired)], "batches_done": 0,
            "intent": self._intent("create", {"name": name, "public": public, "description": description}),
        })
        self.doc["status"] = "ready"
        self._save()
        return plan_id

    def _attention(self, reason, observations=None, *, retry=None):
        self.doc["status"] = "needs_attention"
        # Restoring a move by replacing URIs would assign new added_at values.
        available = (not any(step["kind"] == "move" for step in self.doc["plans"])
                     and bool(self.restore_plan()["resources"]))
        self.doc["recovery"] = {"available": available, "action": "restore" if available else None, "reason": reason}
        if observations:
            self.doc["observations"] = deepcopy(observations)
        self._save(retry=retry)
        return self.outcome()

    def outcome(self):
        self._progress()
        return {"state": self.doc["status"], "progress": deepcopy(self.doc["progress"]),
                "recovery": deepcopy(self.doc["recovery"])}

    def _resource_batches(self, resource):
        return [item for step in self._plans() if step["resource"] == resource for item in step["batches"]]

    def _resource_ledger(self, resource):
        if self.doc["phase"] == "forward":
            return self.doc["resources"][resource], self._resource_batches(resource)
        forward = [item for step in self.doc["plans"] if step["resource"] == resource for item in step["batches"]]
        if resource in self.doc["compensation_resources"]:
            # A compensation starts where its forward chain ended, so it carries the points before that end,
            # derived from the frozen plans.
            _, _, earlier, _ = walk(self.doc["resources"][resource], forward)
            stored = {**self.doc["compensation_resources"][resource], "earlier": earlier}
            return stored, self._resource_batches(resource)
        # Accepted resources still guard recovery, even though no compensation may touch them.
        if any(item["state"] != "acknowledged" for item in forward):
            raise JournalError("An unfinished resource was omitted from compensation")
        expected, snapshot, _, _ = walk(self.doc["resources"][resource], forward)
        return {"baseline": expected, "snapshot_id": snapshot}, []

    def _reconcile(self, *, on_verified=None, final_snapshot_resource=None, stage="spotify_read"):
        observations, updates = {}, []
        for step in self._plans():
            if step["kind"] == "create" and step["batches"][0]["state"] == "dispatched":
                return self._attention("unidentified_creation")
        if self._by_revision() and self._unfinished():
            # Before the first of these reads, not between them: the time until the write is time for another change.
            # To the retry budget the wait is a part of that first read.
            first = min(self.doc["resources"])
            self._read_call(lambda _: self.read_lag.wait(self.doc["resources"]), first, stage=stage, release=False)
        # Read every resource before acknowledging or dispatching any resumed work.
        for resource, stored in sorted(self.doc["resources"].items()):
            base, batches = self._resource_ledger(resource)
            ambiguous = any(item["state"] == "dispatched" for item in batches)
            if ambiguous and self.settle_resource and stored.get("scope", "tracks") == "tracks":
                observed = self._observed(self._read_call(self.settle_resource, resource, stage=stage))
            else:
                observed = self._look(resource, stage=stage)
            observations[resource] = observed
            acknowledgements, reason = reconcile_resource(base, batches, observed)
            if reason is None and resource == final_snapshot_resource:
                _, final_snapshot, _, _ = walk(base, batches)
                if observed.get("snapshot_id") != final_snapshot:
                    # The general journal accepts final content under a known earlier
                    # snapshot. Starter proof waits for the acknowledged revision.
                    reason = STALE_READ
            self._settle_lag(resource, reason, stage=stage)
            if reason and reason != "replay_settled":
                if self.diagnose and stage == "spotify_verification":
                    self.diagnose(stage, NeedsAttention(reason))
                return self._attention(reason, observations)
            updates.append((resource, acknowledgements, reason))
        for resource, acknowledgements, reason in updates:
            for item in acknowledgements:
                item.update(state="acknowledged", snapshot_id=observations[resource].get("snapshot_id"), inferred=True)
            if reason == "replay_settled":
                _, batches = self._resource_ledger(resource)
                pending = next(item for item in batches if item["state"] != "acknowledged")
                pending["state"] = "prepared"
            _, batches = self._resource_ledger(resource)
            acknowledged = [item for item in batches if item["state"] == "acknowledged"]
            if acknowledged and acknowledged[-1].get("snapshot_id") is None:
                acknowledged[-1]["snapshot_id"] = observations[resource].get("snapshot_id")
            self._remember(resource, observations[resource])
        # Local publication can fail after every resource was freshly proved.
        # Let the runtime retain that boundary before the first checkpoint.
        if on_verified is not None:
            on_verified()
        if updates:
            self._save()
        return None

    def _expected_snapshot(self, resource):
        if self.doc["resources"][resource].get("scope") == "metadata":
            return None
        resources = self.doc["resources"] if self.doc["phase"] == "forward" else self.doc["compensation_resources"]
        base = resources[resource]
        snapshot = base["snapshot_id"]
        for item in self._resource_batches(resource):
            if item["state"] != "acknowledged":
                break
            snapshot = item.get("snapshot_id")
        return snapshot

    def _ack(self, step, item, response, *, direct=False):
        if item["state"] == "acknowledged":
            return
        if step["kind"] == "create":
            if not isinstance(response, dict) or not isinstance(response.get("id"), str) or not response["id"]:
                raise SpotifyWriteUnverifiedError("Playlist creation has no confirmed identity")
            step["result"] = deepcopy(response)
            item["created_id"] = response["id"]
        elif item["path"].endswith("/items"):
            snapshot = response.get("snapshot_id") if isinstance(response, dict) else None
            if not isinstance(snapshot, str) or not snapshot:
                raise SpotifyWriteUnverifiedError("The playlist write has no confirmed snapshot")
            if is_move(item):
                _, before, earlier, _ = walk(*self._resource_ledger(step["resource"]))
                if snapshot == before or any(snapshot == known for _, known in earlier):
                    raise SpotifyWriteUnverifiedError("The positional write did not confirm a new snapshot")
        snapshot = response.get("snapshot_id") if isinstance(response, dict) else None
        item.update(state="acknowledged", snapshot_id=snapshot)
        if direct:
            item["direct_ack"] = True
        self._save(acknowledging=True)

    def resume(self, *, on_verified=None):
        if self.doc["status"] in {"needs_attention", "failed"}:
            return self.outcome()
        self.check_pending_control()
        if any(item.get("terminal_rejection") for step in self._plans() for item in step["batches"]):
            if self.doc["phase"] == "compensating":
                return self._attention("compensation_rejected")
            raise OperationAborted("quota_exceeded", {
                "success": False, "error_code": "write_rejected", "category": "error",
                "message": "Spotify rejected the write because its quota is exhausted.", "retryable": False,
            })
        conflict = self._reconcile(on_verified=on_verified)
        if conflict:
            return conflict
        self.doc["status"] = "running"
        sent = False
        for step in self._plans():
            for position, item in enumerate(step["batches"]):
                if item["state"] == "acknowledged":
                    continue
                prior_dispatch = self._dispatch_evidence(item)
                batch_key = self._read_key("batch", step["id"], position)
                resource = step["resource"]
                if resource is not None:
                    # Membership may require several pages. Check the playlist revision last.
                    if self.authorize_batch is not None:
                        self._read_call(self.authorize_batch, resource, key=self._read_key("access", resource))
                    before, observed = self._before_batch(step, item)
                    if self._verdict(resource, observed, before) != CURRENT:
                        return self._attention("external_edit", {resource: observed})
                    item["snapshot_before"] = observed.get("snapshot_id")
                try:
                    check_deadline()
                except SpotifyDeadlineError as error:
                    self.defer_read(error, batch_key)
                prior_attempts = item["attempts"]
                item.update(state="dispatched", dispatched_at=datetime.now(timezone.utc).isoformat())
                # No saved journal holds a proof older than a send. A retry has to read what reached Spotify.
                self.doc.get("complete_reads", {}).pop(resource, None)
                self._save()
                self.active_batch = (step, item)
                self._prior_dispatch = prior_dispatch
                try:
                    with self.observe():
                        response = self.dispatch(item["method"], item["path"], self._wire_body(item))
                    self._ack(step, item, response)
                except SpotifyDispatchBlocked as error:
                    if isinstance(error, SpotifyDispatchBlockedBeforeSend):
                        self._restore_unsent(item)
                    raise
                except SpotifyDeadlineError as error:
                    if raised_by_dispatch_guard(error) or item["attempts"] == prior_attempts:
                        self._restore_unsent(item)
                        self.defer_read(error, batch_key)
                    raise
                except (SpotifyAuthError, SpotifyForbiddenError, SpotifyNotFoundError,
                        SpotifyRateLimitError, SpotifyWriteRejectedError):
                    if item["state"] != "acknowledged":
                        item["state"] = "rejected"
                        self._save()
                    raise
                except Exception as error:
                    if raised_by_dispatch_guard(error):
                        # The guard stopped the request before it was written: the batch keeps its evidence, and the
                        # run waits to send it when the error is transient, as a busy workspace or a database error is.
                        self._restore_unsent(item)
                        self.defer_read(error, batch_key)
                    raise
                finally:
                    self.active_batch = None
                    self._prior_dispatch = None
                self._release_read_budget(batch_key)
                sent = True
        if sent or not self._by_revision():
            # A routine that sent nothing has just looked at everything.
            conflict = self._reconcile(on_verified=on_verified)
            if conflict:
                return conflict
        self.doc["status"] = "rolled_back" if self.doc["phase"] == "compensating" else "succeeded"
        self.doc["recovery"] = {"available": False, "action": None, "reason": None}
        self._save()
        return self.outcome()

    def verify_terminal(self, *, on_verified=None, final_snapshot_resource=None):
        """Reconcile terminal candidates without forward execution or compensation."""
        self._check_publication(self.get_journal() or {})
        self._defer_if_needed()
        if self.doc['status'] == 'needs_attention':
            return self.outcome()
        conflict = self._reconcile(
            on_verified=on_verified, final_snapshot_resource=final_snapshot_resource, stage="spotify_verification",
        )
        return conflict or self.outcome()

    def compensate(self):
        if self.doc["phase"] == "compensating":
            self._defer_if_needed()
            return self.resume()
        if self.doc["status"] == "needs_attention":
            return self.outcome()
        # A rejected forward batch's retry hint fences rollback I/O too: wait
        # for it before any compensation read or write.
        pending = self._rejected_batch_deadlines(self.doc["plans"], datetime.now(timezone.utc))
        if pending:
            raise OperationDeferred(max(pending))
        # Compensation starts its own bounded outage window. Persist this
        # transition before reconciling so a deferred reconciliation keeps its
        # compensation budget across worker replacement.
        if not self.doc.get("compensation_retry_started"):
            self.doc.pop("read_retry", None)
            self.doc.pop("read_deferrals", None)
            self.doc["compensation_retry_started"] = True
            self._save()
        self._defer_if_needed()
        conflict = self._reconcile()
        if conflict:
            return conflict
        scope = self.compensation_scope()
        boundaries = self.doc.get("boundaries")
        if boundaries is not None and not self.compensation_has_effects():
            self.doc.update(status="failed", compensation_scope=scope)
            self.doc.pop("compensation_retry_started", None)
            self._save()
            return self.outcome()
        selected = self.doc["plans"][scope["start"]:scope["end"]]
        if any(step["kind"] == "move" and any(item["state"] in {"dispatched", "acknowledged"}
                                              for item in step["batches"]) for step in selected):
            # Only a replace could undo a move, and a replace gives every row a new added_at.
            return self._attention("move_compensation_unsupported", {
                resource: self._read(resource) for resource in sorted(
                    {step["resource"] for step in selected if step["resource"] is not None})})
        targets = {step["resource"] for step in selected if step["resource"] is not None}
        originals = boundaries["current"]["baselines"] if boundaries is not None else self.doc["resources"]
        if any(step["kind"] == "create" for step in selected):
            return self._attention("created_playlist_requires_review")
        resources, adds, rewrites, leaving = {}, [], [], set()
        for resource in sorted(targets):
            original = originals[resource]
            observed = self._read(resource)
            # The second observation protects compensation from an edit after reconciliation.
            base, batches = self._resource_ledger(resource)
            _, reason = reconcile_resource(base, batches, observed)
            self._settle_lag(resource, reason)
            if reason:
                return self._attention(reason, {resource: observed})
            baseline = content(observed)
            forward, forward_snapshot, _, _ = walk(base, batches)
            # The forward chain's own snapshot is the truth; a lagging read must not replace it.
            snapshot = forward_snapshot if baseline == forward and forward_snapshot else observed.get("snapshot_id")
            for name, value in baseline["metadata"].items():
                prior = original["baseline"]["metadata"].get(name)
                if value != prior and prior is None:
                    return self._attention("baseline_metadata_unavailable", {resource: observed})
            resources[resource] = {"baseline": baseline, "snapshot_id": snapshot}
            if original.get("scope") == "metadata":
                desired, replacement = baseline, []
            else:
                rows, present = original["baseline"]["track_uris"], set(baseline["track_uris"])
                # Playlists are rewritten one after the other. What an earlier rewrite takes out of its playlist is
                # added here first, if there is room, so a track that moved is in at least one after every rewrite.
                back = [uri for uri in dict.fromkeys(rows) if uri in leaving and uri not in present]
                if back and len(baseline["track_uris"]) + len(back) <= MAX_PLAYLIST_TRACKS:
                    after, batches = plan("add", resource, baseline, uris=back)
                    adds.append({"kind": "add", "resource": resource, "baseline": baseline, "desired": after,
                                 "batches": batches, "batches_done": 0})
                    baseline = after
                leaving |= present.difference(rows)
                desired, replacement = plan("replace", resource, baseline, uris=rows)
            desired, metadata = plan("details", resource, desired, details=original["baseline"]["metadata"])
            rewrites.append({"kind": "compensate", "resource": resource, "baseline": baseline, "desired": desired,
                             "batches": replacement + metadata, "batches_done": 0})
        steps = [{"id": number, **step} for number, step in enumerate(adds + rewrites)]
        self.doc.update(phase="compensating", status="ready", compensation=steps, compensation_resources=resources,
                        compensation_scope=scope)
        self.doc.pop("compensation_retry_started", None)
        self._save()
        return self.resume()

    def restore_plan(self):
        boundaries = self.doc.get("boundaries")
        if boundaries is None:
            written = {step['resource'] for step in self.doc['plans'] if step['resource'] is not None}
            originals = {resource: stored for resource, stored in self.doc['resources'].items() if resource in written}
        elif boundaries["current"] is None:
            originals = {}
        else:
            current = boundaries["current"]
            resources = {step["resource"] for step in self.doc["plans"][current["start"]:]
                         if step["resource"] is not None}
            originals = {resource: current["baselines"][resource] for resource in resources}
        return {"version": 1, "requires_review": True, "resources": [
            {"resource": resource, "desired": deepcopy(stored["baseline"]),
             "baseline_snapshot_id": stored["snapshot_id"],
             "observed": deepcopy(self.doc.get("observations", {}).get(resource))}
            for resource, stored in sorted(originals.items())
        ], "unresolved_creates": [step["id"] for step in self.doc["plans"]
                                   if step["kind"] == "create" and not step.get("result")]}

    @staticmethod
    def _intent(kind, values):
        if kind == "create":
            return {"kind": kind, **{key: deepcopy(values[key]) for key in ("name", "public", "description")}}
        intent = {"kind": kind, "resource": values["resource"]}
        if kind == "details":
            intent["details"] = {key: deepcopy(value) for key, value in values["details"].items()
                                 if key in ("name", "public", "description")}
        else:
            intent["track_uris"] = list(values["track_uris"])
            if kind == "add":
                intent["position"] = values["position"]
            if kind == "move":
                intent["sources"] = list(values["sources"])
        return intent

    def mutate(self, api, kind, *args, **kwargs):
        self.check_pending_control()
        if self.doc["phase"] != "forward":
            raise NeedsAttention("operation_compensating")
        if "playlist_id" in kwargs:
            kwargs["resource"] = kwargs.pop("playlist_id")
        freeze = getattr(self, f"freeze_{kind}")
        bound = inspect.signature(freeze).bind(*args, **kwargs)
        bound.apply_defaults()
        intent = self._intent(kind, bound.arguments)
        if self.cursor < len(self.doc["plans"]):
            plan_id = self.cursor
            if self.doc["plans"][plan_id].get("intent") != intent:
                self._attention("replayed_intent_changed")
                raise NeedsAttention("replayed_intent_changed")
        else:
            if self._unfinished():
                raise NeedsAttention("unfinished_plan")
            plan_id = freeze(*args, **kwargs)
        self.cursor += 1
        try:
            outcome = self.resume()
        finally:
            if kind == "create":
                cache, user_id = getattr(api, "_cache", None), getattr(api, "_user_id", None)
                if cache and user_id:
                    cache.invalidate_user_playlists(user_id)
            else:
                api._invalidate_playlist_write_cache(intent["resource"])
        if outcome["state"] == "needs_attention":
            raise NeedsAttention(outcome["recovery"]["reason"])
        if kind == "create":
            return deepcopy(self.doc["plans"][plan_id]["result"])
        if kind != "details":
            return True

    def _wire_body(self, item):
        """Attach the verified preflight snapshot to version-bound batches."""
        body = deepcopy(item["body"])
        if is_move(item) or item.get("snapshot_bound"):
            body["snapshot_id"] = item.get("snapshot_before")
        return body

    @staticmethod
    def _dispatch_evidence(item):
        return {key: item[key] for key in DISPATCH_FIELDS if key in item}

    def _restore_unsent(self, item):
        """Give a batch whose request was never written the evidence it had before this attempt."""
        if self._prior_dispatch is not None:
            for key in DISPATCH_FIELDS:
                item.pop(key, None)
            item.update(self._prior_dispatch)
            self._save()

    def before_http(self, method, path, body):
        if self.active_batch is None:
            raise JournalError("A Spotify write has no frozen batch")
        step, item = self.active_batch
        if (method, path, body) != (item["method"], item["path"], self._wire_body(item)):
            raise JournalError("The HTTP mutation differs from its frozen batch")
        if item["attempts"] and step["resource"] is not None:
            before, observed = self._before_batch(step, item)
            bound = is_move(item) or item.get("snapshot_bound")
            if (self._verdict(step["resource"], observed, before) == CHANGED
                    or bound and observed.get("snapshot_id") != item["snapshot_before"]):
                self._attention("external_edit", {step["resource"]: observed})
                raise NeedsAttention("external_edit")
        # The first attempt inherits the write-ahead checkpoint's prior evidence.
        # An HTTP retry starts from the evidence left by the previous response.
        if self._prior_dispatch is None:
            self._prior_dispatch = self._dispatch_evidence(item)
        item["state"] = "dispatched"
        item["attempts"] += 1
        self._save()
        return step, item

    def after_http(self, ticket, response):
        step, item = ticket
        self._prior_dispatch = None
        item["last_http_status"] = response.status_code
        if 200 <= response.status_code < 300:
            try:
                body = read_answer(response) if response.content else None
            except (ValueError, AttributeError):
                body = None
            self._ack(step, item, body, direct=True)
        elif 400 <= response.status_code < 500:
            item["state"] = "rejected"
            quota = response.status_code == 429 and _quota_exceeded(response)
            if response.status_code == 429:
                retry_after = _retry_after(response)
                item["retry_after"] = retry_after
                if quota:
                    # A terminal refusal survives a crash before the caller can
                    # record failure. Its Retry-After also fences rollback I/O.
                    item["terminal_rejection"] = "quota_exceeded"
                if not quota or retry_after is not None:
                    delay = max(1, 60 if retry_after is None else retry_after)
                    due = datetime.now(timezone.utc) + timedelta(seconds=delay)
                    item["next_attempt_at"] = due.isoformat()
            self._save()
            if response.status_code == 429 and (not quota or retry_after is not None):
                raise OperationDeferred(due)
        else:
            self._save()

    def http_failed(self, ticket, error):
        _step, item = ticket
        self._prior_dispatch = None
        item["transport_error"] = type(error).__name__
        self._save()
