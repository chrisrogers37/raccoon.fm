"""Lease-owned command execution with graceful draining and durable interruption state."""

import argparse
import json
import logging
import signal
import threading
from collections import Counter
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError

from raccoon.enums import ConnectionStatus
from raccoon.error_reporting import report_failure
from raccoon.models.db import Workspace, db
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident
from raccoon.services.operations.control import has_open_read_retry, propagate_control, read_retry_delay
from raccoon.services.operations.diagnostics import log_attempt, log_failure, note_attempt
from raccoon.services.operations.first_check import FIRST_CHECK_SECONDS, FIRST_READS, AccessWaits, check_access
from raccoon.services.operations.journal import NeedsAttention, OperationAborted, OperationDeferred, ReadRetryExhausted
from raccoon.services.operations.repository import LeaseLost, OperationRepository, ParkedWorkspace
from raccoon.services.operations.runtime import OperationResult, OperationRuntime, spotify_client
from raccoon.services.operations.starter_proof import (
    durable_starter_rollback,
    has_durable_starter_terminal,
    is_scheduled_starter,
    starter_readback_candidate,
)
from raccoon.services.workspace_control import (
    ended_before_write,
    nonblocking_workspace_dispatch,
    reserve_operation_dispatch,
)
from raccoon.spotify.deadline import fresh_spotify_deadline, spotify_deadline
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, guard_spotify_dispatch, guard_spotify_wire
from raccoon.spotify.observation import observe_mutations

logger = logging.getLogger(__name__)
TERMINAL_RECOVERY_LIMIT = 3
IDLE_POLL_SECONDS = 5  # Upper bound on how long a lost wake notification can delay queued work.
QUEUE_RETRY_SECONDS = 0.1  # First wait after a database error in the queue loop; it doubles up to IDLE_POLL_SECONDS.
# Queue loop iterations that fail for this long in a row end the process with a non-zero status, so the deployment's
# ON_FAILURE policy runs it again and a lasting failure ends in a failed deployment. A process whose first claim query
# has not returned ends at its first failure, so those runs fail fast.
QUEUE_FAILURE_SECONDS = 600
# A lease is given up when this many renewals in a row fail with a database error. That many heartbeat
# intervals, plus the time the failed calls take, must stay well inside the lease: 30 s of 60 s by default.
HEARTBEAT_ATTEMPTS = 3


class TerminalPending(RuntimeError):
    """A settled external outcome awaits a retry of its fenced local publication."""


class OperationWorker:
    """Run accepted commands while retaining every target lock across commits."""

    def __init__(self, app, *, repository=None, handlers=None, api_factory=None,
                 heartbeat_interval=10, operation_timeout=240):
        self.app = app
        with app.app_context():
            self.repository = repository or OperationRepository()
        self.handlers = dict(handlers or {})
        self.api_factory = api_factory
        self.heartbeat_interval = heartbeat_interval
        self.operation_timeout = operation_timeout
        self._access_waits = AccessWaits()
        self._stopping = threading.Event()
        self._wake = threading.Event()
        self._scheduler_controller = self._control_server = None
        self._serving = False
        self._queue_errors = 0  # Queue loop iterations in a row that ended in a database error.
        self._queue_checked = False  # Whether a claim query has returned in this process.

    def request_stop(self):
        """Prevent new claims; the active command retains its lease until it settles."""
        self._stopping.set()
        if self._scheduler_controller is not None:
            self._scheduler_controller.request_stop()
        self._wake.set()

    def wake(self):
        self._wake.set()

    @contextmanager
    def _heartbeat(self, lease):
        finished, lost = threading.Event(), threading.Event()

        def renew():
            failures = 0
            while not finished.wait(self.heartbeat_interval):
                try:
                    self.repository.renew(lease)
                    failures = 0
                except Exception as error:
                    failures += 1
                    if isinstance(error, SQLAlchemyError) and failures < HEARTBEAT_ATTEMPTS:
                        logger.warning("Operation %s lease renewal failed (%s); retrying",
                                       lease.operation_id, type(error).__name__)
                        continue
                    lost.set()
                    report_failure(logger.warning, error, "Operation %s lost its lease heartbeat (%s)",
                                   lease.operation_id, type(error).__name__)
                    if isinstance(error, SQLAlchemyError):
                        with self.app.app_context():
                            report_blocking_incident(BlockingIncident.OPERATION_UNAVAILABLE)
                    return

        thread = None
        if self.heartbeat_interval > 0:
            thread = threading.Thread(target=renew, name="operation-heartbeat", daemon=True)
            thread.start()
        try:
            yield lost
        finally:
            finished.set()
            if thread is not None:
                thread.join(timeout=5)

    def run_once(self, operation_id=None):
        """Claim one command; process interruptions deliberately leave a recoverable lease."""
        completed, _claimed = self._run_one(operation_id)
        return completed

    def _run_one(self, operation_id=None, *, parked_workspaces=None):
        """Distinguish deferred work from an empty queue so other targets can drain."""
        if self._stopping.is_set():
            return False, False
        with self.app.app_context(), ExitStack() as stack:
            lease = self.repository.claim(operation_id=operation_id, exclude_workspaces=parked_workspaces or ())
            self._queue_checked = True
            if lease is None:
                return False, False
            if isinstance(lease, ParkedWorkspace):
                if parked_workspaces is not None:
                    parked_workspaces.add(lease.workspace_id)
                return False, True
            try:
                row = self.repository.get(lease.operation_id)
                if row is None:
                    raise LeaseLost("The claimed operation no longer exists.")
                if has_open_read_retry(row.journal):
                    stack.enter_context(nonblocking_workspace_dispatch())
                try:
                    self.repository.check_dispatch(lease, row)
                except SpotifyDispatchBlocked:
                    return self._settle_revoked(lease), True
                stack.enter_context(guard_spotify_dispatch(
                    lambda: self.repository.check_dispatch(lease, row),
                    under_lock=lambda storage: self.repository.check_dispatch(lease, row, storage=storage),
                ))
                stack.enter_context(guard_spotify_wire(
                    partial(reserve_operation_dispatch, self.repository.engine, row.workspace_id),
                ))
                # One run at a time per Spotify connection. The refresh token needs no lock here:
                # every refresh locks the connection row in its own short transaction, so a web
                # refresh never waits for a run.
                locks = set(lease.targets)
                connection = self.repository.connection(row.workspace_id)
                if connection is not None:
                    locks.add(f"credential:{connection.id}")
                # A run that hasn't started needs a connection that can act; a recovering one
                # holds its journal and recovers as before.
                app_broken = not lease.recovering and (connection is None or connection.status != ConnectionStatus.OK)
                api_factory, conflict, attempt = self.api_factory, None, log_attempt(lease)
                if row.kind in FIRST_READS and not (row.journal or lease.recovering or app_broken):
                    # The locks and the turn keep out everyone who edits these playlists, so a run asks Spotify
                    # about its own access before it takes them. A run that has to wait anyway asks nothing yet.
                    conflict = self.repository.turn_conflict(row)
                    if conflict is None:
                        # The attempt starts here, so its last line also counts what this check asks Spotify.
                        stack.enter_context(attempt)
                        attempt = nullcontext()
                        api_factory = self._first_check(lease, row, stack) or api_factory
                if conflict != "busy":
                    acquired = stack.enter_context(self.repository.target_locks(sorted(locks)))
                    conflict = self.repository.begin_execution(lease, row) if acquired else "busy"
            except LeaseLost:
                return False, True
            except SpotifyDispatchBlocked:
                return self._settle_revoked(lease), True
            except OperationDeferred as deferred:
                # The run has not started: it goes back to the queue without a turn.
                with suppress(LeaseLost):
                    self.repository.defer(lease, delay_seconds=self._seconds_until(deferred))
                    note_attempt(outcome="deferred")
                return False, True
            except SQLAlchemyError:
                # Nothing has run yet, so the claim goes back to the queue now instead of at lease expiry.
                with suppress(LeaseLost):
                    self.repository.defer(lease)
                    note_attempt(outcome="deferred")
                raise
            if conflict == "busy":
                with suppress(LeaseLost):
                    self.repository.defer(lease)
                    note_attempt(outcome="deferred")
                return False, True
            with self._heartbeat(lease) as lost, spotify_deadline(self.operation_timeout), attempt:
                return self._execute(
                    lease, lost, api_factory, needs_review=(conflict == "needs_attention"), app_broken=app_broken,
                ), True

    @staticmethod
    def _seconds_until(deferred):
        return max(0.001, (deferred.next_attempt_at - datetime.now(timezone.utc)).total_seconds())

    @staticmethod
    def _answered(client=None, error=None):
        """An ``api_factory`` that gives a run the client, or the failure, its first check got."""
        def factory(_workspace):
            if error is not None:
                raise error
            return client

        return factory

    def _first_check(self, lease, row, stack):
        """Check the run's access to its playlists before it has a turn, and return the ``api_factory`` it goes on with.

        Raises OperationDeferred while Spotify cannot answer. None leaves the whole answer to the handler.
        ``stack`` closes the client when the run ends.
        """
        def unavailable(error):
            log_failure(lease, "access_check", error)
            return self._access_waits.wait(lease.operation_id, error)

        targets = sorted(set(row.targets))
        try:
            with (self._heartbeat(lease),
                  spotify_deadline(min(self.operation_timeout, FIRST_CHECK_SECONDS * len(targets)))):
                workspace = db.session.get(Workspace, row.workspace_id)
                if workspace is None:
                    raise SpotifyDispatchBlocked()
                try:
                    client = spotify_client(workspace, self.api_factory)
                except (LeaseLost, SpotifyDispatchBlocked, SQLAlchemyError):
                    raise
                except Exception as error:
                    # The handler gets this same failure. A second try could not name it any more once this one
                    # has marked the connection broken.
                    refusal = unavailable(error) if read_retry_delay(error) is not None else error
                    api_factory = self._answered(error=refusal)
                else:
                    stack.callback(client.close)
                    account = workspace.spotify_connection.spotify_id
                    api_factory = self._answered(check_access(client, account, row.kind, targets, unavailable))
            self._access_waits.settle(lease.operation_id)
            return api_factory
        except (LeaseLost, OperationDeferred, SpotifyDispatchBlocked, SQLAlchemyError):
            raise
        except Exception as error:
            self._access_waits.settle(lease.operation_id)
            log_failure(lease, "access_check", error)
            return None
        finally:
            db.session.rollback()  # The run loads its workspace again under the locks.

    def _execute(self, lease, lost, api_factory, *, needs_review=False, app_broken=False):
        runtime = None
        loading_recovery = lease.recovering
        try:
            runtime = OperationRuntime(self.repository, lease, api_factory=api_factory, lease_lost=lost)
            note_attempt(runtime=runtime)
            if app_broken:
                logger.warning(
                    "Operation %s for workspace %s did not run: its Spotify connection can't act",
                    lease.operation_id, runtime.operation.workspace_id,
                )
                return self._refuse(
                    lease, runtime, "app_broken", "This didn't run because the workspace's Spotify app needs fixing."
                )
            if needs_review:
                return self._refuse(
                    lease, runtime, "playlist_needs_review", "In Workshop, open Tools and select Review playlist hold."
                )
            handler = self.handlers.get(runtime.operation.kind)
            if handler is None:
                report_blocking_incident(BlockingIncident.OPERATION_UNAVAILABLE)
                self._finish(lease, runtime, "failed", result={
                    "success": False, "error_code": "unsupported_operation", "category": "error",
                    "message": "This worker cannot run this operation.", "retryable": False,
                })
                return True
            with runtime.journal.observe():
                if lease.recovering:
                    document = runtime.get_journal()
                    loading_recovery = False
                    terminal = document.get("runtime", {}).get("terminal_finalization")
                    if terminal is not None:
                        self._recover_terminal(lease, runtime, terminal)
                        return True
                    current = document.get("boundaries", {}).get("current")
                    if (document.get("abort", {}).get("reason") == "read_retry_exhausted"
                            and document.get("phase") == "forward" and current is not None
                            and current.get("verified") and current["start"] < len(document.get("plans", []))
                            and self._all_acknowledged(document)):
                        # The abort and persisted verification can outlive the
                        # runtime's sticky proof. Exhausted reads cannot turn
                        # that publication boundary into rollback permission.
                        result = self._attention(
                            self._recovered_public_result(runtime, document, current), invalidate_all=True,
                        )
                        self._finish(lease, runtime, "needs_attention", result=result)
                        return True
                    failure = document.get("runtime", {}).get("failure")
                    if failure is not None:
                        return self._record_failure(lease, runtime, result=failure["result"])
                    if document.get("abort"):
                        return self._record_failure(lease, runtime, result=document["abort"].get("result"))
                    runtime.check_pending_control()
                    check_replay = getattr(handler, "check_forward_replay", None)
                    if check_replay is not None:
                        refused = check_replay(runtime, document)
                        if refused is not None:
                            return self._record_failure(lease, runtime, result=refused)
                    self._protect_recovery(runtime, document)
                    recovered = runtime.journal.resume(
                        on_verified=lambda: self._retain_recovered_proof(runtime),
                    )
                    if recovered["state"] == "needs_attention":
                        self._finish(lease, runtime, "needs_attention", result=self._attention())
                        return True
                    if recovered["state"] == "rolled_back":
                        self._finish(lease, runtime, "rolled_back", result={
                            "success": False, "error_code": "operation_rolled_back", "category": "error",
                            "message": "The interrupted operation's changes were verified as restored.",
                            "retryable": False,
                        })
                        return True
                outcome = handler(runtime)
                if runtime.verified_step_failure is not None:
                    if isinstance(outcome, OperationResult) and outcome.state == "needs_attention":
                        body = (self._attention(outcome.result, invalidate_all=True)
                                if runtime.verified_step_conflicted else outcome.result)
                        self._finish(lease, runtime, "needs_attention", result=body)
                        return True
                    return self._record_failure(lease, runtime)
                runtime.check_pending_control()
                if isinstance(outcome, OperationResult):
                    state, result = outcome.state, outcome.result
                else:
                    result = outcome
                    state = "succeeded" if result.get("success", True) else "failed"
                if state == "failed":
                    return self._record_failure(lease, runtime, result=result)
                if state == "succeeded" and self._all_acknowledged(runtime.journal.doc):
                    # The handler has finished every provider batch. Persist its
                    # terminal direction before another reconciliation checkpoint.
                    try:
                        self._save_terminal(runtime, state, result, done=False)
                        self._recover_terminal(lease, runtime, {"state": state, "result": result, "done": False})
                    except (LeaseLost, OperationDeferred, SpotifyDispatchBlocked, TerminalPending):
                        raise
                    except Exception as error:
                        with observe_mutations(None):
                            propagate_control(error)
                        raise TerminalPending() from error
                    return True
                reconciled = runtime.journal.resume() if state == "succeeded" else {"state": state}
            if reconciled["state"] == "needs_attention" and state != "needs_attention":
                state, result = "needs_attention", self._attention(result)
            self._finish(lease, runtime, state, result=result)
            return True
        except SpotifyDispatchBlocked:
            return self._settle_revoked(lease)
        except TerminalPending:
            logger.warning("Operation %s awaits terminal database publication", lease.operation_id)
            return False
        except OperationDeferred as deferred:
            try:
                self.repository.check_dispatch(lease, runtime.operation)
                delay = self._seconds_until(deferred)
                self.repository.defer(lease, delay_seconds=delay)
                note_attempt(outcome="deferred")
                return False
            except SpotifyDispatchBlocked:
                return self._settle_revoked(lease)
            except LeaseLost:
                return False
        except LeaseLost:
            logger.warning("Operation %s stopped after losing its lease", lease.operation_id)
            return False
        except Exception as error:
            if runtime is None and isinstance(error, SQLAlchemyError):
                log_failure(lease, "runtime_load", error)
            if loading_recovery and isinstance(error, SQLAlchemyError):
                # No recovery decision is safe until the previous worker's
                # journal can be read. Leave the original direction intact.
                with suppress(LeaseLost):
                    self.repository.defer(lease, delay_seconds=5)
                    note_attempt(outcome="deferred")
                return False
            report_failure(logger.warning, error, "Operation %s did not complete (%s)",
                           lease.operation_id, type(error).__name__)
            try:
                if runtime is not None:
                    self.repository.check_dispatch(lease, runtime.operation)
                if (runtime is not None and read_retry_delay(error) is not None
                        and not runtime.journal.has_ambiguous_write()):
                    try:
                        runtime.journal.defer_read(error)
                    except ReadRetryExhausted as exhausted:
                        error = exhausted
                verified_abort = verified_attention = False
                try:
                    with observe_mutations(None):
                        propagate_control(error)
                except OperationAborted as aborted:
                    # A read budget cannot revoke sticky, freshly verified
                    # publication protection merely to force compensation.
                    verified_abort = not isinstance(aborted, ReadRetryExhausted)
                except NeedsAttention:
                    verified_attention = True
                result = getattr(error, "result", None)
                return self._record_failure(lease, runtime, result=result, verified_abort=verified_abort,
                                            verified_attention=verified_attention)
            except SpotifyDispatchBlocked:
                return self._settle_revoked(lease)
            except TerminalPending:
                logger.warning("Operation %s awaits terminal database publication", lease.operation_id)
                return False
            except OperationDeferred as deferred:
                try:
                    delay = self._seconds_until(deferred)
                    self.repository.defer(lease, delay_seconds=delay)
                    note_attempt(outcome="deferred")
                    return False
                except LeaseLost:
                    return False
            except LeaseLost:
                logger.warning("Operation %s lost its lease while reporting failure", lease.operation_id)
                return False
        finally:
            if runtime is not None:
                runtime.close()

    def _settle_revoked(self, lease):
        """Publish local evidence from a withdrawn generation without re-entering its command."""
        row = self.repository.get(lease.operation_id)
        if row is None:
            return False
        document = row.journal or {}
        terminal = document.get("runtime", {}).get("terminal_finalization")
        if (terminal is not None and terminal.get("done")
                and (not is_scheduled_starter(row) or has_durable_starter_terminal(document, terminal["state"]))):
            state, result = terminal["state"], terminal["result"]
        elif self._has_dispatched(document):
            state = "needs_attention"
            result = dict(
                self._attention(), error_code="spotify_access_ended", target_status="unknown",
                message="Outcome unknown. Spotify access ended before the final playlist state could be verified.",
                confirmed_batches=sum(
                    batch.get("state") == "acknowledged"
                    for plan in document.get("plans", []) + document.get("compensation", [])
                    for batch in plan.get("batches", [])
                ),
            )
        else:
            state, result = "failed", ended_before_write()
        try:
            self.repository.finish(lease, state, result=result, error_message=self._error_message(state, result))
        except LeaseLost:
            return False
        note_attempt(outcome=state)
        if result.get("target_status") == "unknown":
            report_blocking_incident(BlockingIncident.OPERATION_OUTCOME_UNKNOWN)
        return True

    def _refuse(self, lease, runtime, code, message):
        """Finish a run refused before its handler: failed, with nothing written."""
        self._finish(lease, runtime, "failed", result={
            "success": False, "error_code": code, "category": "error",
            "target_status": "not_written", "confirmed_batches": 0, "total_batches": 0,
            "message": message, "retryable": False,
        })
        return True

    def _record_failure(self, lease, runtime, *, result=None, verified_abort=False, verified_attention=False):
        if runtime is not None and runtime.verified_step_failure is not None and not verified_abort:
            applied = runtime.verified_step_failure.applied
            public = applied.get("public_result") if isinstance(applied, dict) else None
            if verified_attention or runtime.verified_step_conflicted:
                self._finish(lease, runtime, "needs_attention",
                             result=self._attention(result or public, invalidate_all=True))
                return True
            self._finish(lease, runtime, "needs_attention", result={
                **(deepcopy(public) if isinstance(public, dict) else {}),
                "success": False, "status": "unknown", "error_code": "verified_step_publication_failed",
                "category": "error",
                "message": "Playlist changes were verified, but their local records could not be confirmed. "
                           "Review the result before another operation.",
                "retryable": False,
            })
            return True
        journal = runtime.get_journal() if runtime is not None else {}
        if result is None:
            result = journal.get("runtime", {}).get("failure", {}).get("result")
        if result is None and journal.get("abort"):
            result = journal["abort"].get("result")
        if journal.get("status") == "needs_attention":
            self._finish(lease, runtime, "needs_attention", result=self._attention(result))
            return True
        state = "failed"
        result = result if result is not None else {
            "success": False, "error_code": "operation_failed", "category": "error",
            "message": "The operation did not complete.", "retryable": False,
        }
        has_effects = self._has_dispatched(journal)
        if runtime is not None and journal.get("boundaries") is not None:
            has_effects = runtime.journal.compensation_has_effects(journal)
        if runtime is not None:
            recorded_failure = journal.setdefault("runtime", {}).get("failure")
            if recorded_failure is None:
                journal["runtime"]["failure"] = {"result": result}
                # Recovery must retain the abort direction even if planning its rollback is interrupted.
                self.repository.checkpoint(
                    lease, journal, state="compensating" if has_effects else None,
                )
            else:
                result = recorded_failure["result"]
        if runtime is not None and (has_effects or journal.get("boundaries") is not None):
            try:
                with fresh_spotify_deadline(self.operation_timeout):
                    compensated = runtime.journal.compensate()
                state = compensated["state"]
            except (LeaseLost, OperationDeferred, SpotifyDispatchBlocked):
                raise
            except Exception as error:
                report_failure(logger.warning, error, "Operation %s compensation needs attention (%s)",
                               lease.operation_id, type(error).__name__)
                state = "needs_attention"
            if state == "needs_attention":
                result = self._attention(result)
        self._finish(lease, runtime, state, result=result)
        return True

    @staticmethod
    def _all_acknowledged(document):
        return all(item["state"] == "acknowledged" for plan in document.get("plans", [])
                   for item in plan["batches"])

    def _protect_recovery(self, runtime, document):
        """Retain freshly proved recovered effects until their own acceptance."""
        boundaries = document.get("boundaries", {})
        current = boundaries.get("current")
        accepted = boundaries.get("accepted", [])
        if current is not None and (
            not current.get("verified") or current["start"] >= len(document.get("plans", []))
        ):
            return
        boundary = current or (accepted[-1] if accepted else None)
        if (document.get("phase") != "forward" or not document.get("plans")
                or boundary is None or not self._all_acknowledged(document)):
            return
        public = self._recovered_public_result(runtime, document, boundary)
        runtime.journal.verify_terminal(on_verified=lambda: runtime.protect_verified(
            boundary["name"], public, resuming=True,
        ))

    def _retain_recovered_proof(self, runtime):
        """Retain this attempt's complete proof before its database checkpoint."""
        document = runtime.journal.doc
        current = document.get("boundaries", {}).get("current")
        if (document.get("phase") != "forward" or current is None
                or current["start"] >= len(document.get("plans", []))
                or not self._all_acknowledged(document)):
            return
        runtime.protect_verified(
            current["name"], self._recovered_public_result(runtime, document, current), resuming=True,
        )

    @staticmethod
    def _recovered_public_result(runtime, document, boundary):
        """Project the freshly reconciled ledger without database or provider I/O."""
        resources = []
        for resource, stored in sorted(document.get("resources", {}).items()):
            plans = [item for item in document["plans"] if item["resource"] == resource]
            desired = plans[-1]["desired"] if plans else stored["baseline"]
            metadata = stored.get("scope") == "metadata"
            mutation = ("metadata" if metadata else "track_order"
                        if Counter(desired["track_uris"]) == Counter(stored["baseline"]["track_uris"])
                        else "track_membership")
            fact = {
                "resource": resource, "resource_name": desired.get("metadata", {}).get("name"),
                "step": boundary["name"], "mutation_type": mutation,
                "status": "complete" if plans else "not_required", "dispatched": any(p["batches"] for p in plans),
                "affected_count": None if plans else 0, "error_code": None, "retryable": False,
                "verification": "metadata" if metadata else "ordered",
            }
            fact["current_metadata" if metadata else "current_track_uris"] = deepcopy(
                desired.get("metadata", {}) if metadata else desired["track_uris"],
            )
            resources.append(fact)
        return {"operation": {
            "kind": runtime.operation.kind, "aggregate_status": "unknown", "resources": resources,
            "bookkeeping": [], "error_code": "verified_step_publication_failed", "retryable": False,
        }}

    def _finish(self, lease, runtime, state, *, result, starter_changed_positions=None):
        """Finalize local effects, then publish history and the settled result together.

        A terminal candidate is durable before any callback. Persistence errors
        deliberately leave its lease recoverable and must never enter failure
        compensation solely because a verified outcome could not be published.
        """
        try:
            if runtime is not None:
                runtime.ensure_lease()
                state, result = self._finalize(
                    runtime, state, result, starter_changed_positions=starter_changed_positions,
                )
                retained = state == "failed" and bool(runtime.get_journal().get("boundaries", {}).get("accepted"))
                if state in {"succeeded", "rolled_back"} or state == "failed" and retained:
                    from raccoon.services.operations.history import HistoryError

                    try:
                        runtime.stage_history(state)
                    except HistoryError as error:
                        report_failure(logger.warning, error, "Operation %s could not confirm its history",
                                       lease.operation_id)
                        state = "needs_attention"
                        result = dict(result, success=False, error_code="history_confirmation_failed", category="error",
                                      message="The playlist was verified, but its saved history needs review.",
                                      retryable=False)
                        # The changed terminal state needs its own domain receipt;
                        # cached success can never erase this downgrade on restart.
                        state, result = self._finalize(runtime, state, result)
            operation = result.get("operation")
            if (result.get("target_status") == "unknown" or result.get("creation_unknown") is True
                    or (runtime is not None and state == "needs_attention"
                        and self._has_dispatched(runtime.get_journal()))):
                report_blocking_incident(BlockingIncident.OPERATION_OUTCOME_UNKNOWN)
            code = (result.get("error_code") or result.get("skipped_reason")
                    or (operation.get("error_code") if isinstance(operation, dict) else None))
            legacy_status = "skipped" if (state == "failed" and result.get("status") == "skipped"
                                          and code == "drip_disabled") else None
            self.repository.finish(lease, state, result=result, legacy_status=legacy_status,
                                   error_message=self._error_message(state, result),
                                   tracks_added=self._count(result.get("tracks_added")),
                                   tracks_total=self._count(result.get("tracks_total")))
            note_attempt(outcome=state)
        except (LeaseLost, OperationDeferred, SpotifyDispatchBlocked):
            raise
        except Exception as error:
            report_failure(logger.warning, error, "Operation %s terminal publication is pending (%s)",
                           lease.operation_id, type(error).__name__)
            raise TerminalPending() from error

    def _recover_terminal(self, lease, runtime, terminal):
        """Revalidate a terminal candidate without ever re-entering failure compensation."""
        from raccoon.services.playlist_service import PlaylistAccessError
        from raccoon.services.workshop_commit_service import UnsupportedPlaylistItems
        from raccoon.spotify.exceptions import SpotifyAuthError, SpotifyForbiddenError, SpotifyNotFoundError

        try:
            state, result = terminal["state"], terminal["result"]
            starter_target = starter_changed = None
            if state in {"succeeded", "rolled_back"} and is_scheduled_starter(runtime.operation):
                document = runtime.get_journal()
                if has_durable_starter_terminal(document, state):
                    self._finish(lease, runtime, state, result=result)
                    return
                if state == "succeeded":
                    candidate = starter_readback_candidate(runtime.operation, document)
                    starter_target, starter_changed = candidate or (None, None)
            try:
                recovered = (runtime.journal.verify_terminal() if starter_target is None
                             else runtime.journal.verify_terminal(final_snapshot_resource=starter_target))
            except ReadRetryExhausted:
                changed = self._attention(terminal["result"], invalidate_all=True)
                self._save_terminal(runtime, "needs_attention", changed, done=False)
                self._finish(lease, runtime, "needs_attention", result=changed)
                return
            except (LeaseLost, OperationDeferred, SpotifyDispatchBlocked):
                raise
            except Exception as error:
                with observe_mutations(None):
                    propagate_control(error)
                permanent = isinstance(error, (
                    PlaylistAccessError, SpotifyNotFoundError, SpotifyForbiddenError,
                    SpotifyAuthError, UnsupportedPlaylistItems,
                ))
                if not permanent:
                    document = runtime.get_journal()
                    attempts = document.setdefault("runtime", {}).get("terminal_recovery_attempts", 0) + 1
                    document["runtime"]["terminal_recovery_attempts"] = attempts
                    runtime.checkpoint(document)
                    if attempts < TERMINAL_RECOVERY_LIMIT:
                        raise
                # An inaccessible resource or bounded unknown failure cannot retain
                # a busy target indefinitely or authorize another Spotify write.
                changed = self._attention(terminal["result"], invalidate_all=True)
                self._save_terminal(runtime, "needs_attention", changed, done=False)
                self._finish(lease, runtime, "needs_attention", result=changed)
                return

            if (recovered["state"] == "needs_attention"
                    or state == "succeeded" and (runtime.journal.doc.get("phase") != "forward"
                                                  or not self._all_acknowledged(runtime.journal.doc))):
                changed = self._attention(result, invalidate_all=True)
                if state != "needs_attention" or changed != result:
                    # Fresh reconciliation can invalidate resource facts even
                    # when the candidate already required local-record review.
                    # Domain receipts remain idempotent; the public projection
                    # must be finalized from this newly verified uncertainty.
                    self._save_terminal(runtime, "needs_attention", changed, done=False)
                state, result = "needs_attention", changed
            elif state == "succeeded":
                document = runtime.get_journal()
                if document.get("status") != "succeeded":
                    # A verified no-op can still have a ready journal. Publish
                    # its settled state without dispatching a forward plan.
                    document.update(status="succeeded", phase="forward",
                                    recovery={"available": False, "action": None, "reason": None})
                    runtime.checkpoint(document)
            self._finish(lease, runtime, state, result=result,
                         starter_changed_positions=starter_changed)
        except (LeaseLost, OperationDeferred, SpotifyDispatchBlocked, TerminalPending):
            raise
        except Exception as error:
            report_failure(logger.warning, error, "Operation %s terminal verification is pending (%s)",
                           lease.operation_id, type(error).__name__)
            raise TerminalPending() from error

    @staticmethod
    def _count(value):
        return value if type(value) is int and value >= 0 else None

    @staticmethod
    def _error_message(state, result):
        if state != "succeeded":
            for name in ("error", "message"):
                value = result.get(name)
                if isinstance(value, str) and value:
                    return value
        return None

    @staticmethod
    def _json_result(result):
        if not isinstance(result, dict):
            raise ValueError("A terminal finalizer must return a result object.")
        return json.loads(json.dumps(result, allow_nan=False))

    def _save_terminal(self, runtime, state, result, *, done, starter_changed_positions=None):
        terminal = {"state": state, "result": self._json_result(result), "done": done}
        if done and state == "succeeded" and starter_changed_positions is not None:
            runtime.save_starter_terminal(terminal, starter_changed_positions)
            return
        document = runtime.get_journal()
        if (done and state == "rolled_back" and is_scheduled_starter(runtime.operation)
                and document.get("phase") == "compensating" and document.get("status") == "rolled_back"):
            runtime.save_starter_terminal(terminal)
            return
        document.setdefault("runtime", {})["terminal_finalization"] = terminal
        # Do not use forward Runtime.local_step/control: failed and aborted
        # journals still require their independent, DB-only terminal receipts.
        self.repository.checkpoint(runtime.lease, document)

    def _finalize(self, runtime, state, result, *, starter_changed_positions=None):
        document = runtime.get_journal()
        marker = document.get("runtime", {}).get("terminal_finalization")
        if marker is not None and marker["state"] == state:
            result = self._json_result(marker["result"])
            if marker["done"]:
                if (state == "rolled_back" and is_scheduled_starter(runtime.operation)
                        and not durable_starter_rollback(document)):
                    # A recovered terminal marker from older code gains the
                    # receipt after fresh reconciliation, under the current grant.
                    self._save_terminal(runtime, state, result, done=True)
                return state, result
        else:
            self._save_terminal(runtime, state, result, done=False)
        original = self._json_result(result)
        callback = getattr(self.handlers.get(runtime.operation.kind), "finalize", None)
        if callback is not None:
            try:
                # Trusted domain finalizers perform DB work only. They use
                # repository.local_step(lease, state-qualified name, callback)
                # for replay-safe records and never construct or use Spotify.
                outcome = callback(runtime, state, deepcopy(original))
                if (not isinstance(outcome, OperationResult)
                        or outcome.state not in {state, "needs_attention"}):
                    raise ValueError("A terminal finalizer may only retain state or require attention.")
                result = self._json_result(outcome.result)
                state = outcome.state
            except (LeaseLost, OperationDeferred):
                raise
            except Exception as error:
                report_failure(logger.warning, error, "Operation %s local finalization needs review (%s)",
                               runtime.operation.id, type(error).__name__)
                state, result = "needs_attention", self._finalization_attention(original)
        self._save_terminal(runtime, state, result, done=True, starter_changed_positions=starter_changed_positions)
        return state, result

    @staticmethod
    def _finalization_attention(result):
        """Local record failure cannot invalidate already verified Spotify facts."""
        retained = deepcopy(result)
        if isinstance(retained.get("operation"), dict):
            retained["operation"].update(aggregate_status="unknown", error_code="terminal_finalization_failed",
                                         retryable=False)
        return {**retained, "success": False, "error_code": "terminal_finalization_failed", "category": "error",
                "message": "The operation's local records could not be confirmed. Its playlist result is retained.",
                "retryable": False}

    @staticmethod
    def _has_dispatched(journal):
        return any(
            batch.get("state") in {"dispatched", "acknowledged"}
            for plan in journal.get("plans", []) + journal.get("compensation", [])
            for batch in plan.get("batches", [])
        )

    @staticmethod
    def _attention(result=None, *, invalidate_all=False):
        retained = deepcopy(result) if isinstance(result, dict) else {}
        operation = retained.get("operation")
        if isinstance(operation, dict):
            operation.update(aggregate_status="unknown", error_code="needs_attention", retryable=False)
            for resource in operation.get("resources", []):
                if resource.get("dispatched"):
                    resource.update(status="unknown", affected_count=None, retryable=False)
                if resource.get("dispatched") or invalidate_all:
                    for name in ("current_track_uris", "current_metadata", "loaded_at"):
                        resource.pop(name, None)
            for entry in operation.get("bookkeeping", []):
                if entry.get("kind") == "session_history":
                    entry.update(status="unknown", affected_count=None, error_code="needs_attention")
        if invalidate_all:
            for name in ("current_track_uris", "current_tracks", "saved_track_uris", "loaded_at", "playlist_state",
                         "playlist", "public"):
                retained.pop(name, None)
            if "target_status" in retained:
                retained["target_status"] = "unknown"
        return {**retained,
            "success": False, "error_code": "needs_attention", "category": "error",
            "message": "Review the playlist's current state before another operation.", "retryable": False,
        }

    def drain(self):
        """Finish currently available commands, then yield to an event or known deadline."""
        count = 0
        parked_workspaces = set()
        while not self._stopping.is_set():
            completed, claimed = self._run_one(parked_workspaces=parked_workspaces)
            if completed:
                count += 1
            if not claimed:
                break
        return count

    def serve(self):
        """Own queue, memory scheduler and private control until graceful drain ends."""
        from raccoon.services.account_maintenance import account_maintenance
        from raccoon.services.operations.wake import PostgresWakeListener
        from raccoon.services.worker_control import WorkerControlServer
        from raccoon.services.worker_scheduler import WorkerScheduler

        if self._stopping.is_set():
            return
        controller = WorkerScheduler(self.app, self.repository, wake_callback=self.wake)
        self._scheduler_controller = controller
        self._control_server = WorkerControlServer(
            controller, self._control_status, token=self.app.config.get("WORKER_CONTROL_TOKEN"),
            host=self.app.config.get("WORKER_CONTROL_HOST", "127.0.0.1"),
            port=self.app.config["WORKER_CONTROL_PORT"], wake_callback=self.wake,
        )
        self._serving = True
        try:
            with controller, self._control_server, account_maintenance(self.app), PostgresWakeListener(
                self.repository, self.wake, schedule_callback=controller.request_refresh,
                completion_callback=controller.blockers_finished,
            ):
                self._serve_waiting()
        finally:
            self._serving = False
            controller.close()

    def _control_status(self):
        return {"running": self._serving, "stopping": self._stopping.is_set(),
                "scheduler_enabled": bool(self.app.config.get("SCHEDULER_ENABLED", True)),
                "queue_checked": self._queue_checked, "queue_errors": self._queue_errors}

    def _serve_waiting(self):
        """Wake hints trigger durable reads; lease deadlines and a bounded poll cover lost hints."""
        self._wake.set()
        timeout, retry, failing_since = IDLE_POLL_SECONDS, QUEUE_RETRY_SECONDS, None
        while not self._stopping.is_set():
            self._wake.wait(timeout=timeout)
            self._wake.clear()
            if not self._stopping.is_set():
                try:
                    self.drain()
                    ready_at = self.repository.next_ready_at()
                except SQLAlchemyError as error:
                    # Repository calls and _run_one's app context roll back their sessions as the error leaves them.
                    self._queue_errors += 1
                    with self.app.app_context():
                        report_blocking_incident(BlockingIncident.OPERATION_UNAVAILABLE)
                    now = monotonic()
                    if failing_since is None:
                        failing_since = now
                    # Database errors can embed passwords, DSNs and hostnames; log only their type.
                    if not self._queue_checked or now - failing_since >= QUEUE_FAILURE_SECONDS:
                        # Nothing runs between iterations, and a claim that the failed iteration left in place
                        # is recovered when its lease expires.
                        logger.error("Operation queue unavailable (%s); exiting", type(error).__name__)
                        raise SystemExit(1)
                    logger.warning("Operation queue unavailable (%s); retrying in %.1f s", type(error).__name__, retry)
                    timeout, retry = retry, min(IDLE_POLL_SECONDS, retry * 2)
                    continue
                if self._queue_errors:
                    # A database outage may have prevented the first alert from being persisted.
                    with self.app.app_context():
                        report_blocking_incident(BlockingIncident.OPERATION_UNAVAILABLE)
                self._queue_errors, retry, failing_since = 0, QUEUE_RETRY_SECONDS, None
                timeout = IDLE_POLL_SECONDS
                if ready_at:
                    timeout = min(timeout, max(0, (ready_at - datetime.now(timezone.utc)).total_seconds()))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Drain currently available operations and exit")
    args = parser.parse_args(argv)
    from raccoon import create_app

    app = create_app()
    from raccoon.services.operations.commands.registry import COMMAND_HANDLERS

    runner = OperationWorker(app, handlers=COMMAND_HANDLERS)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: runner.request_stop())
    logger.info("Operation worker started")
    runner.drain() if args.once else runner.serve()


if __name__ == "__main__":
    main()
