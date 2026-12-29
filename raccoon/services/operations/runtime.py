"""Fenced operation state and authenticated resources supplied to command handlers."""

import json
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import Workspace, db
from raccoon.services.operations.diagnostics import log_failure
from raccoon.services.operations.read_lag import ReadLag
from raccoon.services.operations.repository import TERMINAL_STATES, LeaseLost
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, before_spotify_send, check_spotify_dispatch

# The runs that check an unchanged playlist by its revision alone. Other commands do so only right before a batch.
ROUTINE_KINDS = frozenset(("schedule_run", "raid_now", "drip_now", "raid_and_drip"))


class VerifiedStepError(RuntimeError):
    """Verified provider effects have no confirmed local acceptance receipt.

    ``applied`` is detached private data for a domain-specific projection. It is
    deliberately not exposed as a public ``result`` attribute.
    """

    def __init__(self, step_name, applied):
        self.step_name = step_name
        self.applied = deepcopy(applied)
        super().__init__("Verified playlist changes require local record review.")


@dataclass(frozen=True)
class OperationResult:
    """A command's explicit terminal state and existing public service result."""

    state: str
    result: dict

    def __post_init__(self):
        if self.state not in TERMINAL_STATES:
            raise ValueError("A command result requires a terminal operation state")


def spotify_client(workspace, api_factory=None):
    """The client a run acts with: ``api_factory``'s, or one that refreshes from the workspace's stored token."""
    if api_factory is not None:
        return api_factory(workspace)
    from raccoon.services.executors.base_executor import JobExecutorService

    return JobExecutorService._get_spotify_api(workspace)


class OperationRuntime:
    """Keep randomized choices and step results durable before later effects."""

    # Absent until this instance prepares a fresh positional move.
    _move_read = None

    def __init__(self, repository, lease, *, api_factory=None, lease_lost=None):
        self.repository = repository
        self.lease = lease
        self.operation = repository.get(lease.operation_id)
        if self.operation is None:
            raise LeaseLost("The claimed operation no longer exists.")
        self.workspace = db.session.get(Workspace, self.operation.workspace_id)
        if self.workspace is None:
            raise SpotifyDispatchBlocked()
        self._api_factory = api_factory
        self._api = None
        self._journal = None
        self._lease_lost = lease_lost
        self._history = None
        self._history_loaded = False
        self._verified_step = None
        self._verified_resume = None
        self._verified_conflict = False
        self._routine = self.operation.kind in ROUTINE_KINDS
        self.read_lag = ReadLag(current_app.config["SPOTIFY_READ_LAG_SECONDS"] if self._routine else 0)

    @property
    def accepted_steps(self):
        """Count the steps that this and earlier attempts finished, without a database read. None before the
        journal is loaded."""
        if self._journal is None:
            return None
        return len(self._journal.doc.get("boundaries", {}).get("accepted", []))

    @property
    def verified_step_failure(self):
        """Inspect an unaccepted verified boundary without another database read."""
        if self._verified_step is None:
            return None
        return VerifiedStepError(self._verified_step["name"], self._verified_step["applied"])

    @property
    def verified_step_conflicted(self):
        """Inspect a fresh conflict even if persisting it failed."""
        return (self._verified_conflict
                or self._journal is not None and self._journal.doc.get("status") == "needs_attention")

    def protect_verified(self, name, public_result, *, resuming=False):
        """Retain a service's fresh desired-state proof before any local publication.

        Callers must already have authorized and freshly verified the complete
        provider state. This setter performs no database or provider reads.
        The enclosing composite acceptance clears the retained proof. Recovery
        permits cached accepted prefixes and only the matching current boundary.
        """
        self.ensure_lease()
        if not isinstance(name, str) or not name or len(name) > 120:
            raise ValueError("A verified publication name must contain 1 to 120 characters.")
        self._verified_step = {"name": name, "applied": {"public_result": deepcopy(public_result)}}
        self._verified_resume = name if resuming else None

    def fail_if_verified(self, error):
        """Preserve controls and verified facts without consulting a failed database."""
        if self._verified_step is None:
            return
        self._verified_conflict = self.verified_step_conflicted
        from raccoon.services.operations.control import propagate_control
        from raccoon.spotify.observation import observe_mutations

        with observe_mutations(None):
            propagate_control(error)
        raise self.verified_step_failure from error

    @property
    def history(self):
        """Load this browser scope's authoritative history without authenticating Spotify."""
        self.ensure_lease()
        if not self._history_loaded:
            from raccoon.services.operations.history import HistoryError, HistoryStore

            binding = (self.operation.payload or {}).get("history")
            if binding is not None:
                if not isinstance(binding, dict) or not isinstance(binding.get("revisions"), dict):
                    raise HistoryError("The command's saved history binding is unavailable.")
                self._history = HistoryStore(self.repository.engine).session_for(
                    self.workspace.id, binding.get("scope"), self.operation.targets or [],
                    legacy=binding.get("imports"), expected_revisions=binding["revisions"],
                )
                working = self.get_journal().get("runtime", {}).get("history_working")
                if working is not None:
                    self._history.restore(working)
            self._history_loaded = True
        return self._history

    def assert_history_revision(self, playlist_id):
        """Revalidate the captured Undo revision while the command holds all target locks."""
        from raccoon.services.operations.history import HistoryError, HistoryStore

        mapping = self.history
        if mapping is None or playlist_id not in mapping.revisions:
            raise HistoryError("The command's saved history revision is unavailable.")
        HistoryStore(self.repository.engine).assert_revision(
            self.workspace.id, mapping.scope, playlist_id, mapping.revisions[playlist_id],
        )

    def history_working(self, document):
        """Checkpoint the working mapping with its command step's output, preserving frozen before-state."""
        document = deepcopy(document)
        if self._history is not None:
            document.setdefault("runtime", {})["history_working"] = deepcopy(dict(self._history))
        return document

    def stage_history(self, state, *, confirmed=True):
        """Stage verified history for the same fenced transaction that completes this operation."""
        from raccoon.services.operations.history import HistoryError, HistoryStore

        document = self.get_journal()
        if document.get("runtime", {}).get("history_unconfirmed"):
            raise HistoryError("The verified playlist's saved history could not be confirmed.")
        retained = bool(document.get("boundaries", {}).get("accepted"))
        if (state not in {"succeeded", "rolled_back"} and not (state == "failed" and retained)
                or self.history is None):
            return None
        document = HistoryStore(self.repository.engine).stage(
            document, self.history, state=state, confirmed=confirmed,
        )
        return self.checkpoint(document)

    def mark_history_unconfirmed(self):
        """Keep a history failure durable without reversing verified Spotify changes."""
        document = self.get_journal()
        document.setdefault("runtime", {})["history_unconfirmed"] = True
        return self.checkpoint(document)

    def ensure_lease(self):
        """Stop before another effect when an independent heartbeat lost ownership."""
        if self._lease_lost is not None and self._lease_lost.is_set():
            raise LeaseLost("Operation lease was lost")

    @property
    def api(self):
        """Refresh credentials only in the worker, on the first Spotify operation."""
        self.ensure_lease()
        check_spotify_dispatch()
        if self._api is None:
            self._api = spotify_client(self.workspace, self._api_factory)
        return self._api

    def _diagnose(self, stage, error):
        # A standalone executor can use the journal without a claimed operation.
        if getattr(self.lease, "operation_id", None) is None:
            return
        log_failure(self.lease, stage, error, proof_retained=self._verified_step is not None)

    @contextmanager
    def _journal_io(self, stage):
        """A DB outage before verification must not undo a complete set of writes."""
        self.ensure_lease()
        try:
            yield
        except SQLAlchemyError as error:
            self._diagnose(stage, error)
            # Once verified, keep the existing local publication failure policy.
            if self._journal is not None and self._verified_step is None:
                self._journal.defer_verification_io(error)
            raise

    def get_journal(self):
        with self._journal_io("journal_read"):
            # The repository already returns a detached, private row.
            return self.repository.get(self.lease.operation_id).journal or {}

    def checkpoint(self, document):
        state = "compensating" if document.get("phase") == "compensating" else None
        with self._journal_io("journal_checkpoint"):
            return self.repository.checkpoint(self.lease, document, state=state).journal

    def prepare(self, name, calculate):
        """Freeze JSON command choices; a resumed command reuses the stored value."""
        document = self.get_journal()
        prepared = document.setdefault("runtime", {}).setdefault("prepared", {})
        if name not in prepared:
            self.read_lag.restart()  # What it reads from here on is what the step writes from.
            value = calculate()
            # Reject accidental models, credentials objects, NaN, or mutable aliases.
            prepared[name] = json.loads(json.dumps(value, allow_nan=False))
            self.checkpoint(document)
        return deepcopy(prepared[name])

    def check_pending_control(self):
        """Propagate a deferred or aborted service action before caching an outcome."""
        self.ensure_lease()
        check_spotify_dispatch()
        self.journal.check_pending_control()

    def local_step(self, name, callback, *, journal_update=None):
        """Commit local database effects and their receipt in one fenced transaction."""
        self.check_pending_control()
        if journal_update is None:
            return self.repository.local_step(self.lease, name, callback)
        try:
            result = self.repository.local_step(self.lease, name, callback, journal_update=journal_update)
        except Exception as error:
            self._diagnose("local_publication", error)
            raise
        if self._journal is not None:
            self._journal.reload_latest()
        return result

    def composite_step(self, name, apply, commit, *, after_verify=None):
        """Accept a verified child and its local effects before a later child begins.

        ``apply`` may use prepared choices and journaled Spotify steps. The final
        ``commit(storage, applied)`` performs only local database work and returns
        its rich JSON outcome. Its receipt and accepted boundary commit together.
        Optional ``after_verify(applied)`` prepares local/history state only after
        the fresh proof, using a separate copy from the original commit facts.
        """
        if not isinstance(name, str) or not name or len(name) > 120:
            raise ValueError("A composite step name must contain 1 to 120 characters.")
        pending = self.verified_step_failure
        if pending is not None and self._verified_resume is None:
            raise pending
        self.check_pending_control()
        accepted = self.journal.accepted_step(name)
        if accepted is not None:
            self.journal.skip_to(accepted["end"])
            if self._verified_resume == name:
                self._verified_step = self._verified_resume = None
            return deepcopy(accepted.get("result"))
        if pending is not None:
            if self._verified_resume != name:
                raise pending
            self._verified_resume = None
        history = self.history
        self.journal.begin_step(name)
        applied = json.loads(json.dumps(apply(), allow_nan=False))
        self.check_pending_control()

        def retain_verified():
            self._verified_step = {"name": name, "applied": deepcopy(applied)}

        def accept(document, value):
            document = self.history_working(document)
            if history is not None:
                document["runtime"]["accepted_history_working"] = deepcopy(document["runtime"]["history_working"])
            return self.journal.accept_step_document(
                document, name, proof=proof, result=value,
            )

        try:
            proof = self.journal.verify_step(name, on_verified=retain_verified)
            if after_verify is not None:
                try:
                    after_verify(deepcopy(applied))
                except Exception as error:
                    self._diagnose("verified_history", error)
                    raise
            result = self.local_step("accept." + name, lambda storage: commit(storage, deepcopy(applied)),
                                     journal_update=accept)
            if self.journal.accepted_step(name) is None:
                error = ValueError("The child step's local receipt has no accepted boundary.")
                self._diagnose("local_publication", error)
                raise error
        except Exception as error:
            from raccoon.services.operations.control import propagate_control
            from raccoon.spotify.observation import observe_mutations

            # Keep a fresh conflict even if its checkpoint failed and a later
            # receipt reload must adopt the older persisted document.
            self._verified_conflict = self.verified_step_conflicted
            # Inspect causes without a second observer DB read masking the failure.
            with observe_mutations(None):
                propagate_control(error)
            if self._verified_step is None:
                raise
            try:
                latest = self.journal.reload_latest().doc
                accepted = self.journal.accepted_step(name)
                receipts = latest.get("runtime", {}).get("local_steps", {})
                key = "accept." + name
                if (accepted is not None and key in receipts
                        and json.dumps(accepted.get("result"), sort_keys=True, allow_nan=False)
                        == json.dumps(receipts[key], sort_keys=True, allow_nan=False)):
                    self.journal.skip_to(accepted["end"])
                    self._verified_step = None
                    return deepcopy(receipts[key])
            except Exception as read_error:
                with observe_mutations(None):
                    propagate_control(read_error)
            # An absent proof or unreadable acknowledgement retains the sticky
            # boundary. The worker must not compensate merely for local failure.
            raise VerifiedStepError(name, applied) from error
        self._verified_step = None
        return result

    def step(self, name, execute):
        """Persist a command step's output for an idempotent continuation."""
        self.check_pending_control()
        document = self.get_journal()
        runtime = document.setdefault("runtime", {})
        outputs = runtime.setdefault("steps", {})
        if name in outputs:
            plan_range = runtime.get("step_plan_ranges", {}).get(name)
            if plan_range is not None:
                self.journal.skip_to(plan_range["end"])
            elif document.get("plans"):
                from raccoon.services.operations.journal import NeedsAttention

                raise NeedsAttention("step_plan_range_missing")
            return deepcopy(outputs[name])
        start = self.journal.cursor
        value = execute()
        self.check_pending_control()
        # The step can checkpoint its own mutations, so re-read before adding its output.
        document = self.get_journal()
        runtime = document.setdefault("runtime", {})
        runtime.setdefault("steps", {})[name] = json.loads(json.dumps(value, allow_nan=False))
        runtime.setdefault("step_plan_ranges", {})[name] = {"start": start, "end": self.journal.cursor}
        try:
            self.checkpoint(self.history_working(document))
        except Exception as error:
            if self._verified_step is not None:
                from raccoon.services.operations.control import propagate_control
                from raccoon.spotify.observation import observe_mutations

                with observe_mutations(None):
                    propagate_control(error)
                try:
                    persisted = self.get_journal().get("runtime", {})
                    if (name in persisted.get("steps", {})
                            and json.dumps(persisted["steps"][name], sort_keys=True, allow_nan=False)
                            == json.dumps(value, sort_keys=True, allow_nan=False)
                            and persisted.get("step_plan_ranges", {}).get(name)
                            == {"start": start, "end": self.journal.cursor}):
                        return deepcopy(persisted["steps"][name])
                except Exception as read_error:
                    with observe_mutations(None):
                        propagate_control(read_error)
                self.fail_if_verified(error)
            raise
        return deepcopy(value)

    def save_starter_terminal(self, terminal, changed_positions=None):
        """Commit forward or rollback read-back only while the captured grant still holds."""
        from raccoon.services.operations.starter_proof import (
            STARTER_ROLLBACK_STEP,
            STARTER_TERMINAL_STEP,
            starter_grant_current,
        )

        if terminal["state"] == "rolled_back":
            step, receipt = STARTER_ROLLBACK_STEP, True
        else:
            step, receipt = STARTER_TERMINAL_STEP, changed_positions

        def record(storage):
            if not starter_grant_current(storage, self.operation):
                raise SpotifyDispatchBlocked()
            return receipt

        def finalize(document, _receipt):
            document.setdefault("runtime", {})["terminal_finalization"] = terminal
            return document

        # The terminal marker and the bounded receipt must share the grant-fenced commit.
        # Like other terminal checkpoints, this runs independently of the forward observer.
        return self.repository.local_step(
            self.lease, step, record, journal_update=finalize,
        )

    def read_metadata_resource(self, playlist_id):
        """Authorize stable uncached metadata without reading any playlist items."""
        from raccoon.services.playlist_service import PlaylistService
        from raccoon.services.workshop_commit_service import IncompletePlaylistRead

        reader = PlaylistService(self.api)
        account = self.workspace.spotify_connection.spotify_id
        first = reader.validate_user_can_edit(playlist_id, account, skip_cache=True)
        second = reader.validate_user_can_edit(playlist_id, account, skip_cache=True)
        fields = ("name", "public", "description")
        if any(first.get(name) != second.get(name) for name in fields):
            raise IncompletePlaylistRead("Playlist metadata changed during reconciliation")
        return {"snapshot_id": second.get("snapshot_id"), "metadata": {name: second.get(name) for name in fields}}

    def read_snapshot(self, playlist_id):
        """Authorize one small uncached response: the revision, the number of tracks and the details."""
        from raccoon.services.playlist_service import PlaylistService
        from raccoon.services.workshop_commit_service import IncompletePlaylistRead
        from raccoon.spotify.api import playlist_item_count

        metadata = PlaylistService(self.api).validate_user_can_edit(
            playlist_id, self.workspace.spotify_connection.spotify_id, revision=True,
        )
        snapshot = metadata.get("snapshot_id")
        if not isinstance(snapshot, str) or not snapshot:
            raise IncompletePlaylistRead("Playlist snapshot is unavailable")
        return {"snapshot_id": snapshot, "track_count": playlist_item_count(metadata, default=None),
                "metadata": {name: metadata.get(name) for name in ("name", "public", "description")}}

    def start_move_checks(self, playlist_id, before):
        """Use the current attempt's preparation scan to start the pre-write checks."""
        from raccoon.services.workshop_commit_service import ObservedPlaylist

        self._move_read = (playlist_id, ObservedPlaylist(
            **{**before, "track_uris": tuple(before["track_uris"]), "tracks": tuple(before["tracks"])},
        ))

    def read_once(self, playlist_id):
        """Authorize one complete uncached read. None means that the playlist changed while it was being read."""
        from raccoon.services.workshop_commit_service import PlaylistChangedDuringRead, WorkshopCommitService

        self._move_read = None  # Entering the per-batch checks ends pre-write sharing.
        reader = WorkshopCommitService(self.api)
        try:
            return reader.read_complete(playlist_id, self.workspace.spotify_connection.spotify_id).journal_observation()
        except PlaylistChangedDuringRead:
            return None

    def read_resource(self, playlist_id):
        """Verify a pair of complete uncached reads with a stable snapshot and occurrence order.

        For a newly prepared Workshop move only, consecutive pairs overlap:
        prepare + freeze, then freeze + open dispatch. Each stage still scans
        all pages and rechecks access. Never carry a read past a failed pair.

        Right after a write Spotify's reads can briefly disagree with each other. That
        disagreement between the paired reads is a transient read failure, retried
        within the journal's read budget, not a hard incomplete read.
        """
        from raccoon.services.workshop_commit_service import PlaylistChangedDuringRead, WorkshopCommitService
        from raccoon.spotify.exceptions import SpotifyPlaylistReadUnsettled

        reader = WorkshopCommitService(self.api)
        account = self.workspace.spotify_connection.spotify_id
        previous, self._move_read = self._move_read, None
        sharing = previous is not None and previous[0] == playlist_id
        try:
            first = previous[1] if sharing else reader.read_complete(playlist_id, account)
            self.read_lag.between_halves(playlist_id)
            second = reader.read_complete(playlist_id, account)
        except PlaylistChangedDuringRead as error:
            raise SpotifyPlaylistReadUnsettled("The playlist changed while it was being read") from error
        if (first.snapshot_id != second.snapshot_id or first.track_uris != second.track_uris
                or first.track_added_at != second.track_added_at):
            raise SpotifyPlaylistReadUnsettled("The playlist changed while it was being read")
        metadata = self.api.get_playlist(playlist_id, skip_cache=True)
        if metadata.get("snapshot_id") != second.snapshot_id:
            raise SpotifyPlaylistReadUnsettled("The playlist changed while it was being read")
        if sharing:
            self._move_read = (playlist_id, second)
        return {
            "track_uris": list(second.track_uris), "snapshot_id": second.snapshot_id,
            "track_added_at": second.track_added_at,
            "metadata": {name: metadata.get(name) for name in ("name", "public", "description")},
        }

    def _authorize_restore_batch(self, playlist_id):
        from raccoon.services.playlist_service import PlaylistService
        from raccoon.services.workshop_commit_service import require_library_access

        owner = self.workspace.spotify_connection.spotify_id
        metadata = PlaylistService(self.api).validate_user_can_edit(playlist_id, owner, skip_cache=True)
        require_library_access(self.api, playlist_id, metadata, owner)

    def dispatch(self, method, path, body):
        """Send a journaled batch through the authenticated transport."""
        self._move_read = None  # Even a lost response must be reconciled with two new scans.
        self.ensure_lease()
        with before_spotify_send():
            api = self.api
        return api.dispatch_journaled_batch(method, path, body)

    @property
    def journal(self):
        if self._journal is None:
            from raccoon.services.operations.journal import DurableJournal

            self._journal = DurableJournal(
                self.get_journal, self.checkpoint, self.read_resource, self.dispatch,
                read_metadata=self.read_metadata_resource, read_snapshot=self.read_snapshot, diagnose=self._diagnose,
                authorize_batch=self._authorize_restore_batch if self.operation.kind == "snapshot_restore" else None,
                read_lag=self.read_lag if self._routine else None, read_once=self.read_once,
            )
            if self._journal.doc.get("boundaries", {}).get("current"):
                from raccoon.services.operations.executors.resources import recover_verification_boundary

                recover_verification_boundary(self._journal)
        return self._journal

    def close(self):
        if self._api is not None:
            self._api.close()
