"""Durable Workshop target commit; HTTP admission performs no Spotify work."""

from dataclasses import asdict

from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.history import HistoryError
from raccoon.services.operations.runtime import OperationResult, VerifiedStepError
from raccoon.services.track_lock_service import TrackLockService
from raccoon.services.workshop_commit_service import WorkshopCommitService, WorkshopTargetResult

from .direct import publication_failure
from .envelope import validate_command
from .schemas import WorkshopCommitCommand


def _prepare_commit(runtime, service, command):
    pin_revision = command.reviewed_pin_revision
    if pin_revision is not None:
        from raccoon.services.agent_reorder_review import pin_evidence

        # The worker holds the target's execution lock through preparation and writing.
        pins = TrackLockService.get_locks_for_playlist(runtime.workspace.id, command.playlist_id)
        if fingerprint(pin_evidence(pins)) != pin_revision:
            return {"initial_result": asdict(WorkshopTargetResult(
                "not_written", "Playlist pins changed after approval. Preview the reorder again.",
                409, "review_changed", requires_refresh=True,
            ))}
    prepared = service.prepare_commit(
        command.playlist_id, runtime.workspace, command.baseline_track_uris, command.track_uris,
        sources=command.sources, positional=True, baseline_added_at=command.baseline_added_at,
        preserve_occurrences=command.preserve_dated_order or command.agent_reorder_pin_revision is not None,
        baseline_snapshot_id=command.baseline_snapshot_id, reviewed_mode=command.reviewed_mode,
    )
    # Only this callback has actually read the playlist. A resumed preparation
    # loaded from the journal cannot supply the first half of a fresh pair.
    if prepared["mode"] == "move" and prepared["changed"]:
        runtime.start_move_checks(command.playlist_id, prepared["before"])
    return prepared


def workshop_commit(runtime):
    """Replay one frozen target action with authoritative scoped history."""
    command = validate_command(runtime, WorkshopCommitCommand)
    runtime.check_pending_control()
    history = runtime.history
    if history is None:
        raise HistoryError("The command's saved history binding is unavailable.")
    service = WorkshopCommitService(runtime.api)
    prepared = runtime.prepare("direct.action.v1", lambda: _prepare_commit(runtime, service, command))

    def apply():
        try:
            result = service.apply_prepared(prepared, runtime.workspace, history, execution=runtime)
            runtime.check_pending_control()
            if result.http_status != 200 and runtime.verified_step_failure is None:
                # Persist the failure direction before a process interruption can
                # resume the forward plan. The worker alone owns compensation.
                runtime.journal.request_abort(result.error_code or "workshop_commit_failed", result=result.to_dict())
            return asdict(result)
        except Exception as error:
            runtime.fail_if_verified(error)
            raise

    try:
        raw = runtime.composite_step("direct.publication.v1", lambda: runtime.step("direct.apply.v1", apply),
                                     lambda storage, value: value)
    except VerifiedStepError as error:
        body = (error.applied["public_result"] if "public_result" in error.applied
                else WorkshopTargetResult(**error.applied).to_dict())
        return publication_failure(body)
    result = WorkshopTargetResult(**raw)
    runtime.check_pending_control()
    return OperationResult("succeeded" if result.http_status == 200 else "failed", result.to_dict())
