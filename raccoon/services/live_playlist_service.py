"""Verified direct track actions; session history is confirmed after Spotify."""

import logging
from collections import Counter
from copy import deepcopy
from dataclasses import asdict

from raccoon.enums import ActivityType, SnapshotType
from raccoon.models.playlist import Playlist
from raccoon.services.live_operation_service import (
    DirectFailure,
    LiveOperation,
    book_not_required,
    direct_rejected_result,
    direct_response_payload,
    operation_result,
)
from raccoon.services.live_review_bindings import (
    REVIEW_CHANGED,
    require_bindings,
    shuffle_scope,
    snapshot_bindings,
    undo_bindings,
    undo_scope,
)
from raccoon.services.playlist_service import PlaylistAccessError, PlaylistService
from raccoon.services.shuffle_service import InvalidAlgorithmError, ShuffleService
from raccoon.services.state_service import (
    AlreadyAtOriginalError,
    NoHistoryError,
    StaleHistoryError,
    StateError,
    StateService,
)
from raccoon.services.workshop_commit_service import _TRACK_URI, UnsupportedPlaylistItems
from raccoon.services.workshop_save_plan import rows_to_move
from raccoon.spotify.exceptions import (
    SpotifyAuthError,
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyPartialBatchError,
    SpotifyQuotaExceededError,
    SpotifyWriteRejectedError,
)

logger = logging.getLogger(__name__)


def track_mutation_type(desired, current):
    """track_order when ``desired`` keeps every occurrence of ``current``, else track_membership."""
    return "track_order" if Counter(desired) == Counter(current) else "track_membership"


class LivePlaylistService:
    def __init__(self, api):
        self.api = api

    def shuffle(self, playlist_id, workspace, session, *, algorithm, params, runtime, reviewed=None):
        def select(before):
            # A reviewed run compares inside the lock, before any algorithm or write.
            if reviewed is not None:
                require_bindings(reviewed, {"reviewed_scope": shuffle_scope(playlist_id, algorithm, params)})
            if not before.track_uris:
                raise DirectFailure(400, "empty_playlist", "The playlist contains no tracks.")
            # Each occurrence retains its own added_at, including duplicate URIs.
            desired = ShuffleService.execute(algorithm, deepcopy(list(before.tracks)), dict(params or {}), api=self.api)
            if Counter(desired) != Counter(before.track_uris):
                raise DirectFailure(502, "invalid_shuffle_result", "The shuffle could not be safely applied.")
            return desired, None, None

        return self._execute("shuffle", playlist_id, workspace, session, select, runtime, algorithm=algorithm)

    def undo(self, playlist_id, workspace, session, *, runtime, selected, reviewed=None):
        def select(before):
            selection = StateService.peek_undo(session, playlist_id)
            sources = rows_to_move(before, selection.desired_uris)
            if reviewed is not None:
                # The server still selects the order; these only prove it is the reviewed one, saved the reviewed way.
                moving = reviewed["reviewed_scope"] == undo_scope(playlist_id, moving=True)
                require_bindings(reviewed, undo_bindings(playlist_id, selection, before.track_uris, moving=moving))
                if not moving:
                    sources = None
                elif sources is None:
                    raise DirectFailure(409, "review_changed", REVIEW_CHANGED)
            StateService.assert_undo_selection(session, playlist_id, selected)
            return list(selection.desired_uris), selection, sources

        return self._execute("undo", playlist_id, workspace, session, select, runtime)

    def restore_snapshot(self, snapshot, workspace, session, *, runtime, reviewed=None):
        if snapshot.workspace_id != workspace.id:
            return direct_rejected_result(
                "snapshot_restore", error_code="snapshot_not_found", http_status=404, message="Snapshot not found."
            )
        playlist_id, desired = snapshot.playlist_id, list(snapshot.track_uris)
        if not desired:
            return direct_rejected_result(
                "snapshot_restore", error_code="empty_snapshot", http_status=400, message="Snapshot contains no tracks."
            )
        snapshot_data = deepcopy(snapshot.to_dict())
        snapshot_id = snapshot.id

        def select(before):
            # A reviewed restore compares inside the lock, before any auto-snapshot, write or history.
            if reviewed is not None:
                require_bindings(reviewed, snapshot_bindings(playlist_id, snapshot_id, desired, before.track_uris))
            return desired, None, None

        result = self._execute("snapshot_restore", playlist_id, workspace, session, select, runtime)
        result.update(playlist_id=playlist_id, snapshot=snapshot_data)
        return result

    @staticmethod
    def _propagate_control(error):
        from raccoon.services.operations.control import propagate_control

        propagate_control(error)

    def _check_restore_access(self, runtime, playlist_id, metadata, owner):
        from raccoon.services.workshop_commit_service import require_library_access

        # Preserve the journal's ability to reconcile earlier sends. The runtime
        # separately authorizes each outstanding batch before marking it dispatched.
        if not any(batch.get("state") in ("dispatched", "acknowledged")
                   for step in runtime.journal.doc.get("plans", []) for batch in step.get("batches", [])):
            require_library_access(self.api, playlist_id, metadata, owner)

    def _execute(self, kind, playlist_id, workspace, session, select, runtime, *, algorithm=None):
        """Freeze original observations once; replay only the journaled target effect."""
        from raccoon.services.operations.bookkeeping import OperationBookkeeping, with_missing_snapshot
        from raccoon.services.state_service import UndoSelection
        from raccoon.services.workshop_commit_service import IncompletePlaylistRead, ObservedPlaylist

        operation = LiveOperation(kind, self.api, workspace)
        try:
            def prepare():
                before = operation.read(playlist_id)
                fresh = PlaylistService(self.api).validate_user_can_edit(
                    playlist_id, workspace.spotify_connection.spotify_id, skip_cache=True
                )
                if fresh.get("snapshot_id") != before.snapshot_id:
                    raise IncompletePlaylistRead("Playlist changed during preparation")
                desired, selection, sources = select(before)
                desired = list(desired)
                self.validate_order(desired)
                return {"before": asdict(before), "metadata": fresh, "desired": desired,
                        "selection": selection.state_dict() if selection is not None else None,
                        "sources": sources, "changed": desired != list(before.track_uris)}

            prepared = runtime.prepare("direct.action.v1", prepare)
            metadata, desired = prepared["metadata"], prepared["desired"]
            if kind == "snapshot_restore":
                self._check_restore_access(runtime, playlist_id, metadata, workspace.spotify_connection.spotify_id)
            raw = prepared["before"]
            before = ObservedPlaylist(raw["name"], tuple(raw["track_uris"]), tuple(raw["tracks"]),
                                      raw["loaded_at"], raw["snapshot_id"])
            chosen = prepared["selection"]
            selection = (UndoSelection(tuple(tuple(uris) for uris in chosen["states"]), chosen["current_index"])
                         if chosen else None)
            operation.observed[playlist_id] = before
            resource = operation.plan(playlist_id, desired, kind,
                                      mutation_type=track_mutation_type(desired, before.track_uris))
            changed, sources = prepared["changed"], prepared.get("sources")
            saved = None
            if changed and kind != "undo":
                def snapshot(db_session):
                    bookkeeping = OperationBookkeeping(db_session, workspace.id, runtime.operation.id)
                    return bookkeeping.optional(lambda: bookkeeping.snapshot(
                        playlist_id, before.name, list(before.track_uris),
                        SnapshotType.AUTO_PRE_SHUFFLE if kind == "shuffle" else SnapshotType.AUTO_PRE_COMMIT,
                        f"Before {algorithm or 'snapshot restore'}", auto=True,
                    ), fallback={"status": "failed", "error_code": "snapshot_failed"})

                # Said in the message only. The page reads a failed bookkeeping entry as a change left unresolved.
                saved = runtime.local_step("direct.snapshot.v1", snapshot)
            if changed:
                resource.pop("current_track_uris", None)
                resource.pop("loaded_at", None)
                resource.update(dispatched=True, status="unknown", affected_count=None)

            count = (sum(a != b for a, b in zip(before.track_uris, desired))
                     + abs(len(before.track_uris) - len(desired))) if kind == "shuffle" else (
                         sum((Counter(desired) - Counter(before.track_uris)).values())
                         + sum((Counter(before.track_uris) - Counter(desired)).values()))
            verified_resource = deepcopy(resource)
            verified_resource.update(status="complete" if changed else "not_required", affected_count=count,
                                     current_track_uris=list(desired), error_code=None, retryable=False)
            verified_resource.pop("loaded_at", None)
            verified_body = {"status": "success", "http_status": 200,
                             "message": "Playlist contents were verified on Spotify.",
                             "operation": operation_result(kind, resources=[verified_resource], bookkeeping=[{
                                 "kind": "session_history", "resource": playlist_id, "step": kind,
                                 "status": "unknown", "affected_count": None, "error_code": None,
                             }] if changed or selection is not None else [])}

            def retain_verified(after):
                operation.observed[playlist_id] = after
                resource.update(status="complete" if changed else "not_required", affected_count=count,
                                current_track_uris=list(after.track_uris), loaded_at=after.loaded_at,
                                error_code=None, retryable=False)
                body = {"status": "success", "http_status": 200,
                        "message": self._success_message(kind, changed, selection),
                        "playlist": self._playlist(playlist_id, metadata, after), "operation": operation.outcome()}
                runtime.protect_verified("direct.publication.v1", direct_response_payload(body, kind)[0])

            def apply():
                if changed:
                    expected = {"track_uris": list(before.track_uris), "snapshot_id": before.snapshot_id,
                                "metadata": {key: metadata.get(key) for key in ("name", "public", "description")}}
                    if sources:
                        expected["track_added_at"] = before.track_added_at
                        runtime.journal.ensure_move(playlist_id, desired, sources, expected_baseline=expected)
                        self.api.reorder_playlist_tracks(playlist_id, desired, sources)
                    else:
                        runtime.journal.ensure_replace(playlist_id, desired, expected_baseline=expected)
                        self.api.update_playlist_tracks(playlist_id, desired)
                after = operation.reader.read_complete(playlist_id, workspace.spotify_connection.spotify_id)
                if list(after.track_uris) != desired:
                    from raccoon.services.executors.base_executor import PlaylistVerificationError

                    raise PlaylistVerificationError(playlist_id, desired, list(after.track_uris), None, kind)
                runtime.protect_verified("direct.publication.v1", verified_body)
                retain_verified(after)
                return asdict(after)

            after_raw = runtime.step("direct.target.v1", apply)
            after = ObservedPlaylist(after_raw["name"], tuple(after_raw["track_uris"]), tuple(after_raw["tracks"]),
                                     after_raw["loaded_at"], after_raw["snapshot_id"])
            retain_verified(after)
            result = {"playlist": self._playlist(playlist_id, metadata, after)}

            def confirm():
                self._confirm_history(operation, playlist_id, session, before, after, selection, changed, result,
                                      runtime=runtime)
                return {"playlist_state": result.get("playlist_state"), "bookkeeping": operation.bookkeeping,
                        "error_code": operation.error_code}

            history = runtime.step("direct.history.v1", confirm)
            operation.bookkeeping, operation.error_code = history["bookkeeping"], history["error_code"]
            if history["error_code"] is None:
                result["playlist_state"] = history["playlist_state"]
            else:
                result.pop("playlist_state", None)
            if history["playlist_state"] is not None and any(
                    item["kind"] == "session_history" and item["status"] == "complete"
                    for item in operation.bookkeeping):
                histories = dict(session.get("playlist_states", {}))
                histories[playlist_id] = deepcopy(history["playlist_state"])
                session["playlist_states"], session.modified = histories, True
            if changed and kind != "undo":
                def activity(db_session):
                    bookkeeping = OperationBookkeeping(db_session, workspace.id, runtime.operation.id)
                    return bookkeeping.optional(lambda: bookkeeping.activity(
                        ActivityType.SHUFFLE if kind == "shuffle" else ActivityType.SNAPSHOT_RESTORE,
                        f"{kind.replace('_', ' ').capitalize()} completed on '{after.name}'",
                        playlist_id=playlist_id, playlist_name=after.name,
                        metadata={"action": kind, "algorithm": algorithm, "track_count": len(after.track_uris)},
                    ))

                runtime.local_step("direct.activity.v1", activity)
            outcome = operation.outcome()
            complete = outcome["aggregate_status"] == "complete"
            message = (self._success_message(kind, changed, selection) if complete else
                       "Playlist contents are verified; saved history needs attention.")
            return {**result, "status": "success" if complete else "failed", "success": complete,
                    "http_status": 200 if complete else 502, "message": with_missing_snapshot(message, saved),
                    "category": "success" if changed else "info", "operation": outcome}
        except Exception as error:
            from raccoon.services.operations.journal import NeedsAttention

            runtime.fail_if_verified(error)
            if isinstance(error, NeedsAttention) and operation.resources:
                error.result = direct_response_payload(self._failure(operation, error), kind)[0]
            self._propagate_control(error)
            batches = [item for step in runtime.journal.doc["plans"] for item in step["batches"]]
            if (self._write_rejection(error) is not None and batches
                    and not any(item["state"] == "acknowledged" for item in batches)
                    and any(item["state"] == "rejected" for item in batches)):
                operation.error_code, operation.retryable = "write_rejected", True
                for item in operation.resources:
                    item.update(status="failed", affected_count=0, retryable=True, error_code="write_rejected")
            return self._failure(operation, error)

    @staticmethod
    def _success_message(kind, changed, selection):
        if kind == "shuffle":
            return "Playlist shuffled successfully." if changed else "Shuffle did not change the playlist order."
        if changed or selection is not None:
            return "Playlist restored successfully."
        return "This order is already on Spotify."

    @staticmethod
    def _confirm_history(operation, playlist_id, session, before, after, selection, changed, result, runtime):
        initial = deepcopy(session.get("playlist_states", {}).get(playlist_id))
        if not changed and selection is None:
            book_not_required("session_history", playlist_id, operation)
            result["playlist_state"] = initial
            return
        try:
            state = (
                StateService.confirm_undo(session, playlist_id, selection)
                if selection is not None
                else StateService.record_verified_change(
                    session, playlist_id, before_uris=before.track_uris, after_uris=after.track_uris
                )
            )
            result["playlist_state"] = deepcopy(state.to_dict())
            operation.book("session_history", "complete", resource=playlist_id, affected_count=1)
        except Exception as error:
            LivePlaylistService._propagate_control(error)
            runtime.mark_history_unconfirmed()
            logger.warning("Direct action history confirmation failed", exc_info=True)
            unchanged = session.get("playlist_states", {}).get(playlist_id) == initial
            operation.book(
                "session_history",
                "failed" if unchanged else "unknown",
                resource=playlist_id,
                error_code="history_confirmation_failed",
            )
            operation.error_code = "history_confirmation_failed"

    @staticmethod
    def _playlist(playlist_id, metadata, observed):
        return Playlist(
            id=playlist_id,
            name=observed.name,
            owner_id=metadata["owner"]["id"],
            description=metadata.get("description"),
            public=metadata.get("public"),
            total_tracks=len(observed.track_uris),
            tracks=deepcopy(list(observed.tracks)),
        ).to_dict()

    @staticmethod
    def validate_order(desired):
        if any(not isinstance(uri, str) or not _TRACK_URI.fullmatch(uri) for uri in desired):
            raise DirectFailure(400, "invalid_track_order", "The saved track order cannot be safely restored.")

    @staticmethod
    def preflight_failure(error):
        if isinstance(error, DirectFailure):
            return error.status, error.code, error.message, error.retryable
        if isinstance(error, SpotifyNotFoundError) or (
            isinstance(error, PlaylistAccessError) and isinstance(error.__cause__, SpotifyNotFoundError)
        ):
            return 404, "playlist_not_found", "Playlist not found.", False
        if isinstance(error, (PlaylistAccessError, SpotifyForbiddenError)):
            return 403, "playlist_access_denied", "You cannot modify this playlist.", False
        if isinstance(error, SpotifyAuthError):
            return 401, "authentication_required", "Please log in again before continuing.", True
        if isinstance(error, StaleHistoryError):
            # A fresh request must not silently select a different saved version.
            # Retrying this case requires an explicit history review.
            return 409, "history_changed", "The selected saved version changed. Review the current history.", False
        if isinstance(error, AlreadyAtOriginalError):
            return 400, "already_at_original", "Already at original playlist state.", False
        if isinstance(error, (NoHistoryError, StateError)):
            return 400, "history_unavailable", "No usable saved playlist history is available in this session.", False
        if isinstance(error, InvalidAlgorithmError):
            return 400, "invalid_algorithm", "Choose a valid shuffle method.", False
        if isinstance(error, UnsupportedPlaylistItems):
            return (
                409,
                "unsupported_playlist_items",
                "This playlist contains items that cannot be safely changed.",
                False,
            )
        return 502, "preflight_failed", "The playlist could not be checked. This attempt applied no changes.", True

    @staticmethod
    def _write_rejection(error):
        if isinstance(error, SpotifyPartialBatchError):
            if error.completed_batches:
                return None
            error = error.cause
        if isinstance(error, SpotifyAuthError):
            return 401, "Spotify rejected this action. Please log in again before trying again."
        if isinstance(error, SpotifyForbiddenError):
            return 403, "Spotify rejected this action. Check your access to this playlist before trying again."
        if isinstance(error, SpotifyNotFoundError):
            return 404, "Spotify could not find this playlist. Check that it is available before trying again."
        if isinstance(error, SpotifyQuotaExceededError):
            return 429, "Spotify's request quota has been reached. Try again after the quota resets."
        if isinstance(error, SpotifyWriteRejectedError):
            return 502, "Spotify rejected this action before applying changes. Review the action before trying again."
        return None

    def _failure(self, operation, error):
        logger.warning("Direct %s action did not complete", operation.kind, exc_info=True)
        resources = operation.resources
        dispatched = any(r["dispatched"] for r in resources)
        if dispatched:
            operation.error_code = operation.error_code or "write_unverified"
            outcome = operation.outcome()
            # The journal's batch states prove zero effects before retry is enabled.
            # An exception's type alone cannot establish that, especially after a
            # partial batch or when a typed rejection occurs during verification
            # of a write.
            rejection = self._write_rejection(error) if outcome["retryable"] else None
            message = "The action did not complete. Review the playlist result before another attempt."
            status, message = rejection or (502, message)
            return {
                "status": "failed",
                "http_status": status,
                "message": message,
                "error": message,
                "operation": outcome,
            }
        status, code, message, retryable = self.preflight_failure(error)
        operation.error_code, operation.retryable = code, retryable
        for resource in resources:
            resource.update(status="failed", affected_count=0, retryable=retryable, error_code=code)
        return {
            "status": "failed",
            "http_status": status,
            "message": message,
            "error": message,
            "operation": operation.outcome(),
        }

    def inspect_tracks(self, playlist_id, workspace, *, desired_track_uris=None):
        operation = LiveOperation("track_inspection", self.api, workspace)
        try:
            desired = None if desired_track_uris is None else list(desired_track_uris)
            if desired is not None:
                self.validate_order(desired)
            observed = operation.read(playlist_id)
            resource = operation.plan(
                playlist_id,
                desired if desired is not None else observed.track_uris,
                "track_inspection",
                mutation_type="track_order",
            )
            # An observation has no pre-write baseline to report.
            resource.pop("baseline_track_uris", None)
            matches = desired is not None and desired == list(observed.track_uris)
            if not matches:
                code = "intent_unavailable" if desired is None else "intent_not_observed"
                resource.update(status="unknown", affected_count=None, error_code=code)
                operation.error_code = code
                if desired is None:
                    resource.pop("desired_track_uris", None)
            return {
                "status": "success" if matches else "failed",
                "http_status": 200 if matches else 502,
                "inspection_only": True,
                "operation": operation.outcome(),
                "message": "Current contents match the retained order."
                if matches
                else "Current contents do not establish the earlier action's outcome.",
            }
        except Exception as error:
            status, code, message, _ = self.preflight_failure(error)
            return {
                **direct_rejected_result(
                    "track_inspection", http_status=status, error_code=code, message=message, unknown=True
                ),
                "inspection_only": True,
            }
