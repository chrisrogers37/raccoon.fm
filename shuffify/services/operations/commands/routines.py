"""Queued routine orchestration: frozen child choices and atomic acceptance, one execution identity."""

import logging
from datetime import datetime, timezone

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from shuffify.enums import ActivityType, SnapshotType
from shuffify.models.db import ActivityLog, Schedule
from shuffify.schemas.playlist_setup_requests import DRIP_COUNT_RANGE
from shuffify.services.live_review_bindings import REVIEW_CHANGED
from shuffify.services.live_review_scope import (
    InvalidSettings,
    ReviewChanged,
    drip_forced,
    effective_drip_count,
    rotation_settings,
)
from shuffify.services.operations.bookkeeping import OperationBookkeeping, verified_lock_rows
from shuffify.services.operations.control import propagate_control
from shuffify.services.operations.executors.collect_storage import (
    apply_drip_local,
    apply_raid_local,
    capture_pending_rows,
    capture_pending_uris,
)
from shuffify.services.operations.executors.drip import DripConfig, PendingRow, execute_drip, prepare_drip
from shuffify.services.operations.executors.raid import RaidConfig, RaidSource, execute_raid, prepare_raid
from shuffify.services.operations.executors.resources import observe_resources
from shuffify.services.operations.executors.rotate import RotateConfig, execute_rotate, prepare_rotate
from shuffify.services.operations.executors.shuffle import (
    ShuffleConfig,
    execute_shuffle,
    prepare_shuffle,
    require_replacement_source,
    validate_frozen_exact_shuffle,
    validate_frozen_legacy_shuffle,
)
from shuffify.services.operations.planner import TRACK_ADDED_AT
from shuffify.services.operations.runtime import OperationResult, VerifiedStepError
from shuffify.services.state_service import StateService
from shuffify.services.track_lock_service import (
    ObservedPinRows,
    TrackLockConflict,
    has_occurrence_pins,
    pin_slots_need_observation,
)
from shuffify.services.workshop_commit_service import WorkshopCommitService
from shuffify.spotify.exceptions import (
    SpotifyAuthError,
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyPartialBatchError,
    SpotifyRateLimitError,
    SpotifyWriteRejectedError,
    SpotifyWriteUnverifiedError,
    spotify_failure_of,
)
from shuffify.spotify.observation import observe_mutations

from .envelope import validate_command
from .routine_capture import (
    DIRECT_MODELS,
    CaptureNotFound,
    CaptureRejected,
    assert_revalidated,
    command_scope,
    recapture,
    require_review,
)
from .routine_facts import BINDING_KEY, build_result, input_key, plan_key
from .routine_schemas import (
    DripNowCommand,
    RaidAndDripCommand,
    RaidNowCommand,
    ScheduleRunCommand,
    preserves_reviewed_dates,
)

logger = logging.getLogger(__name__)

EXECUTORS = {
    "raid": (prepare_raid, execute_raid),
    "drip": (prepare_drip, execute_drip),
    "rotate": (prepare_rotate, execute_rotate),
    "shuffle": (prepare_shuffle, execute_shuffle),
}
SNAPSHOTS = {
    "raid": SnapshotType.AUTO_PRE_RAID,
    "drip": SnapshotType.AUTO_PRE_DRIP,
    "rotate": SnapshotType.AUTO_PRE_ROTATE,
    "shuffle": SnapshotType.AUTO_PRE_SHUFFLE,
}


class RequiredCommitError(RuntimeError):
    pass


class VerifiedHistoryError(RuntimeError):
    pass


def _terminal_control(error):
    # Terminal DB callbacks intentionally run through a settled abort/failed state.
    # Inspect the exception chain without invoking the observer's forward-only guard.
    with observe_mutations(None):
        propagate_control(error)


def _review_binds_pins(command):
    return (
        command.reviewed is not None and "shuffle" in command.steps
        and pin_slots_need_observation(command.config.locks)
    )


def _require_pin_review(command, tracks, snapshot_id):
    try:
        pins = ObservedPinRows(tracks, snapshot_id).resolve_locks(command.config.locks)
    except TrackLockConflict:
        raise ReviewChanged() from None
    require_review(command, pins=pins, snapshot_id=snapshot_id)


def _require_collect_review(command, target):
    """Verify the exact target observation that gates a reviewed composite's Collect."""
    if not _review_binds_pins(command):
        return
    uris, dates = target.get("track_uris"), target.get(TRACK_ADDED_AT)
    if not isinstance(uris, list) or not isinstance(dates, list) or len(uris) != len(dates):
        raise ReviewChanged()
    rows = ({"uri": uri, "added_at": date} for uri, date in zip(uris, dates, strict=True))
    _require_pin_review(command, rows, target.get("snapshot_id"))


def _require_frozen_shuffle_review(command, pins, snapshot_id):
    try:
        require_review(command, pins=pins, snapshot_id=snapshot_id)
    except ReviewChanged:
        # An older review hashed the last saved claim per slot. Its effective holds must
        # agree with every hold proved by this baseline before it can authorize a write.
        saved = {lock.position: lock.track_uri for lock in command.config.locks}
        if has_occurrence_pins(command.config.locks) or any(
            saved.get(position) != uri for position, (uri, _, _) in pins.items()
        ):
            raise
        try:
            if command_scope(command) == command.reviewed["reviewed_scope"]:
                return
        except InvalidSettings:
            pass
        raise


def _initial_binding(runtime, command):
    def capture():
        with Session(runtime.repository.engine) as storage:
            current = recapture(storage, runtime.workspace.id, command)
            if isinstance(command, ScheduleRunCommand) and command.triggered_by == "scheduler":
                enabled = storage.scalar(
                    select(Schedule.is_enabled).where(
                        Schedule.id == command.definition.schedule_id,
                        Schedule.workspace_id == runtime.workspace.id,
                    )
                )
                if not enabled:
                    raise CaptureRejected("schedule_disabled", "This scheduled routine is paused.")
        if _review_binds_pins(current):
            observed = WorkshopCommitService(runtime.api).read_complete(
                current.playlist_id, runtime.workspace.spotify_connection.spotify_id,
            )
            _require_pin_review(current, observed.tracks, observed.snapshot_id)
        else:
            require_review(current)
        return {"command": current.model_dump(mode="json"), "run_started": True}

    return type(command).model_validate(runtime.prepare(BINDING_KEY, capture)["command"])


def _step_inputs(runtime, command, name):
    document = runtime.get_journal()
    values = document.get("runtime", {}).get("prepared", {})
    key = input_key(name)
    if plan_key(name) not in values and key in values:
        with Session(runtime.repository.engine) as storage:
            current = recapture(storage, runtime.workspace.id, command, steps=(name,))
        if name == "shuffle":
            saved = ScheduleRunCommand.model_validate(values[key]["command"])
            assert_revalidated(saved, current, steps=(name,))
            if (
                (not saved.config.dated_locks and current.config.dated_locks)
                or (not saved.config.revision_locks and current.config.revision_locks)
                or (not saved.config.revision_lock_dates and current.config.revision_lock_dates)
                or (not saved.config.legacy_lock_creation_times and current.config.legacy_lock_creation_times)
            ):
                # Persist newly available proof before freezing the plan.
                values[key]["command"]["config"]["locks"] = current.config.model_dump(mode="json")["locks"]
                runtime.checkpoint(document)

    def capture():
        with Session(runtime.repository.engine) as storage:
            current = recapture(storage, runtime.workspace.id, command, steps=(name,))
            value = {"command": current.model_dump(mode="json")}
            if name == "raid":
                value["pending_track_uris"] = list(
                    capture_pending_uris(storage, runtime.workspace.id, command.playlist_id)
                )
            elif name == "drip":
                value["pending_rows"] = [
                    row.__dict__
                    for row in capture_pending_rows(
                        storage,
                        runtime.workspace.id,
                        command.playlist_id,
                    )
                ]
            return value

    return runtime.prepare(key, capture)


def _config(runtime, name, values, *, bound_command=None):
    raw = values["command"]
    schema = (
        ScheduleRunCommand
        if raw["definition"]["schedule_id"] is not None
        else DIRECT_MODELS[raw["definition"]["job_type"]]
    )
    command = schema.model_validate(raw)
    config, definition, target = command.config, command.definition, command.playlist_id
    workspace_id = runtime.workspace.id
    link, pair = config.link, config.pair
    params = definition.algorithm_params or {}
    if name == "raid":
        return RaidConfig(
            workspace_id,
            target,
            link.raid_playlist_id if link else None,
            pair.archive_playlist_id if pair else None,
            sources=tuple(RaidSource(**source.model_dump()) for source in config.sources),
            extra_source_playlist_ids=tuple(definition.source_playlist_ids or []),
            pending_track_uris=tuple(values["pending_track_uris"]),
        )
    if name == "drip":
        if link is None:
            raise CaptureRejected("link_required", "No raid playlist link found. Create a raid link first.")
        forced = drip_forced(params)
        count = effective_drip_count(params, link) if forced or link.drip_enabled else 1
        low, high = DRIP_COUNT_RANGE
        if not low <= count <= high:
            # The routine API refuses only new or changed counts outside the range; a saved one runs as saved.
            logger.warning(
                "Drip count outside %s to %s: %s (schedule_id=%s)", low, high, count, definition.schedule_id
            )
        return DripConfig(
            workspace_id,
            target,
            link.raid_playlist_id,
            count,
            link.drip_enabled,
            forced,
            tuple(PendingRow(**row) for row in values["pending_rows"]),
        )
    if name == "rotate":
        if pair is None:
            raise CaptureRejected("pair_required", "No archive playlist is linked to this target.")
        mode, count, cap, protect = rotation_settings(params)
        return RotateConfig(
            workspace_id,
            target,
            pair.archive_playlist_id,
            mode,
            count,
            cap,
            protect,
            tuple(lock.track_uri for lock in config.locks),
        )
    return ShuffleConfig(
        workspace_id, target, definition.algorithm_name, params,
        {lock.position: lock.track_uri for lock in config.locks},
        captured_config=config,
        reviewed_command=bound_command if bound_command is not None and bound_command.reviewed else None,
    )


def _snapshots(runtime, name, prepared):
    def commit(storage):
        bookkeeping = OperationBookkeeping(storage, runtime.workspace.id, runtime.operation.id)
        destinations = {runtime.operation.payload["command"]["playlist_id"]}
        if name in {"raid", "drip"}:
            collection = prepared["config"].get("collection_playlist_id")
            if collection:
                destinations.add(collection)
        resources = [(key, before.get("metadata", {}).get("name") or key, before["track_uris"])
                     for key, before in prepared["before"].items() if key in destinations]
        # Each step owns one snapshot set and one durable receipt, including when capacity refuses the set.
        failures = [{"status": "failed", "error_code": "snapshot_failed"} if uris else None for _, _, uris in resources]
        return bookkeeping.optional(
            lambda: bookkeeping.auto_snapshots(resources, SNAPSHOTS[name], f"Before {name}"), fallback=failures,
        )

    # A read-only/gated/no-op step does not need mutation snapshots.
    changing = any(
        value["track_uris"] != prepared["before"][resource]["track_uris"]
        for resource, value in prepared["desired"].items()
    )
    return runtime.local_step(f"routine.{name}.snapshots.v1", commit) if changing else []


def _apply(runtime, command, name):
    values = _step_inputs(runtime, command, name)
    config = _config(runtime, name, values, bound_command=command)
    prepare, execute = EXECUTORS[name]
    first_prepare = plan_key(name) not in runtime.get_journal().get("runtime", {}).get("prepared", {})
    prepared = prepare(runtime, config, prepare_key=plan_key(name))
    if name == "raid":
        _require_collect_review(command, prepared["before"][command.playlist_id])
    if first_prepare:
        if name == "shuffle":
            command = ScheduleRunCommand.model_validate(values["command"])
        with Session(runtime.repository.engine) as storage:
            recapture(storage, runtime.workspace.id, command, steps=(name,))
    # Includes read-only target/archive exclusions, before Rotate's archive purge.
    if name == "shuffle" and preserves_reviewed_dates(prepared["config"]):
        runtime.journal.observe_resource(
            command.playlist_id, expected_baseline=prepared["before"][command.playlist_id], occurrences=True,
        )
    else:
        observe_resources(runtime, prepared["before"])
    snapshots = _snapshots(runtime, name, prepared)
    applied = execute(runtime, config, prepare_key=plan_key(name))
    applied["snapshots"] = snapshots
    reported = applied["result"]
    if reported.get("status") in {"failed", "failed_rolled_back", "skipped"} and reported.get("success") is not False:
        reported.update(success=False, error_code="producer_result_inconsistent")
    return applied


def _record_history(runtime, applied):
    """Prepare history only after the journal has proved this child's effects."""
    history = runtime.history
    if history is not None:
        try:
            for resource, after in applied["after"].items():
                before = applied["before"][resource]["track_uris"]
                if before != after["track_uris"]:
                    StateService.record_verified_change(
                        history, resource, before_uris=before, after_uris=after["track_uris"]
                    )
        except Exception as error:
            _terminal_control(error)
            try:
                runtime.mark_history_unconfirmed()
            except Exception as marker_error:
                _terminal_control(marker_error)
                raise VerifiedHistoryError("The verified playlist history could not be saved") from marker_error
            raise VerifiedHistoryError("The verified playlist history could not be saved") from error


def _history_failure(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, VerifiedHistoryError):
            return True
        error = error.__cause__ or error.__context__
    return False


def _commit(runtime, name, storage, applied):
    try:
        before, after = applied["before"], applied["after"]
        book = OperationBookkeeping(storage, runtime.workspace.id, runtime.operation.id)
        linked = book.prepared_lock_rows(plan_key(name), before, after) if name != "shuffle" else {}
        if name == "raid":
            receipt = apply_raid_local(
                storage,
                runtime.workspace.id,
                applied["local_actions"]["pending_stage"]["target_playlist_id"],
                applied["local_actions"],
                routine_origin=(runtime.operation.payload["command"].get("triggered_by", "manual")
                                if runtime.operation.kind == "schedule_run" else None),
            )
        elif name == "drip":
            target = applied["local_actions"]["pending_promotion"]["target_playlist_id"]
            receipt = apply_drip_local(
                storage, runtime.workspace.id, target, applied["local_actions"],
                row_identity=linked.pop(target, None),
            )
        else:
            target = runtime.operation.payload["command"]["playlist_id"]
            identity = (
                verified_lock_rows(before[target], after[target], sources=applied.get("lock_sources"))
                if name == "shuffle" else linked.pop(target, None)
            )
            updated = 0 if identity is None else book.reconcile_locks(target, after[target]["track_uris"], **identity)
            receipt = {"lock_reconcile": {"status": "complete", "affected_count": updated}}
        if linked:
            receipt["linked_lock_reconcile"] = book.reconcile_linked_locks(after, linked)
        return {**applied, "receipt": receipt}
    except Exception as error:
        _terminal_control(error)
        raise RequiredCommitError("The verified playlist bookkeeping could not be committed") from error


class RoutineHandler:
    def __init__(self, schema):
        self.schema = schema

    def check_forward_replay(self, runtime, document):
        """Check frozen routine intent before recovery can send a batch."""
        current = document.get("boundaries", {}).get("current")
        if self.schema is not ScheduleRunCommand or document.get("phase") != "forward" or current is None:
            return None
        prepared = document.get("runtime", {}).get("prepared", {})
        if current["name"] == "shuffle":
            return self._check_shuffle_replay(runtime, document, current, prepared)
        if current["name"] != "raid" or not any(
            batch["state"] != "acknowledged" for plan in document["plans"][current["start"]:]
            for batch in plan["batches"]
        ):
            return None
        command = self.schema.model_validate(prepared[BINDING_KEY]["command"])
        if not _review_binds_pins(command):
            return None
        target = prepared.get(plan_key("raid"), {}).get("before", {}).get(command.playlist_id, {})
        anchor = current["baselines"].get(command.playlist_id, {})
        try:
            _require_collect_review(command, target)
            if target["snapshot_id"] != anchor.get("snapshot_id"):
                raise ReviewChanged()
        except ReviewChanged:
            return build_result(runtime, command, "failed", error_code="review_changed", http_status=409,
                                message=REVIEW_CHANGED)
        return None

    def _check_shuffle_replay(self, runtime, document, current, prepared):
        # An accepted Collect is outside this child's dispatch boundary.
        scope = runtime.journal.compensation_scope(document)
        plans = document["plans"][scope["start"]:scope["end"]]
        frozen = prepared.get(plan_key("shuffle"))
        if frozen is None and not plans:
            return None
        command = self.schema.model_validate(prepared[BINDING_KEY]["command"])
        if command.exact_order_digest is not None:
            try:
                validate_frozen_exact_shuffle(frozen, command, plans)
                if plans:
                    require_replacement_source(runtime, command.playlist_id, frozen)
            except (ReviewChanged, KeyError, TypeError, IndexError, ValueError):
                return build_result(runtime, command, "failed", error_code="review_changed", http_status=409,
                                    message=REVIEW_CHANGED)
            return None
        # A definitive rejection has no target effect. Recheck before sending its retry.
        if runtime.journal.compensation_has_effects(document):
            return None
        inputs = self.schema.model_validate(prepared[input_key("shuffle")]["command"])
        if not any(pin_slots_need_observation(locks) and not has_occurrence_pins(locks)
                   for locks in (command.config.locks, inputs.config.locks)):
            return None
        try:
            assert_revalidated(command, inputs, steps=("shuffle",))
            if has_occurrence_pins(inputs.config.locks):
                raise ValueError("The legacy shuffle acquired an occurrence pin before preparation")
            target = command.playlist_id
            pins, revision = validate_frozen_legacy_shuffle(
                frozen, target, inputs.config.locks, anchor=current["baselines"].get(target), plans=plans,
            )
            _require_frozen_shuffle_review(command, pins, revision)
        except (ReviewChanged, TrackLockConflict, KeyError, TypeError, ValueError):
            if command.reviewed is not None:
                return build_result(runtime, command, "failed", error_code="review_changed", http_status=409,
                                    message=REVIEW_CHANGED)
            return build_result(runtime, command, "failed", error_code="configuration_changed", http_status=409,
                                message="The saved Shuffle cannot prove that it keeps the locked rows in place.")
        return None

    def __call__(self, runtime):
        try:
            command = validate_command(runtime, self.schema)
        except (ValueError, TypeError):
            # A detached/deleted schedule still has its accepted queue identity.
            # Re-parse only to project the refusal; the guard failure never grants effects.
            command = self.schema.model_validate(runtime.operation.payload["command"])
            if (
                not isinstance(command, ScheduleRunCommand)
                or command.definition.schedule_id == runtime.operation.schedule_id
            ):
                raise
            return OperationResult(
                "failed",
                build_result(
                    runtime,
                    command,
                    "failed",
                    error_code="configuration_changed",
                    http_status=409,
                ),
            )
        phase = "coordination_failed"
        try:
            command = _initial_binding(runtime, command)
            phase = "execution_failed"
            for name in command.steps:
                child = runtime.composite_step(
                    name,
                    lambda name=name: _apply(runtime, command, name),
                    lambda storage, applied, name=name: _commit(runtime, name, storage, applied),
                    after_verify=lambda applied: _record_history(runtime, applied),
                )
                code = child["result"].get("error_code")
                if child["result"].get("success") is False or child["result"].get("skipped_reason") == "drip_disabled":
                    code = code or child["result"]["skipped_reason"]
                    return OperationResult(
                        "failed",
                        build_result(runtime, command, "failed", error_code=code, retryable=code == "drip_disabled"),
                    )
            return OperationResult("succeeded", build_result(runtime, command, "succeeded"))
        except (RequiredCommitError, VerifiedHistoryError, VerifiedStepError) as error:
            code = "history_confirmation_failed" if _history_failure(error) else "required_bookkeeping_failed"
            document = runtime.get_journal()
            document.setdefault("runtime", {})["routine_db_failure"] = {
                "step": document.get("boundaries", {}).get("current", {}).get("name"),
                "error_code": code,
            }
            runtime.checkpoint(document)
            return OperationResult(
                "needs_attention",
                build_result(
                    runtime,
                    command,
                    "needs_attention",
                    error_code=code,
                    message="The playlist was verified, but its local records need review.",
                ),
            )
        except Exception as error:
            cause = error.cause if isinstance(error, SpotifyPartialBatchError) else error
            # A failure the app acts on (the app refused, access revoked, the
            # user not on the app's list) is named, wherever it was wrapped.
            failure = spotify_failure_of(error)
            rejected = isinstance(
                cause,
                (
                    SpotifyAuthError,
                    SpotifyForbiddenError,
                    SpotifyNotFoundError,
                    SpotifyRateLimitError,
                    SpotifyWriteRejectedError,
                ),
            )
            code = (
                "review_changed"
                if isinstance(error, ReviewChanged)
                else failure.code
                if failure is not None
                else "write_rejected"
                if rejected
                else "write_unverified"
                if isinstance(cause, SpotifyWriteUnverifiedError)
                else "configuration_changed"
                if isinstance(error, ValidationError)
                else "database_read_failed"
                if isinstance(error, SQLAlchemyError)
                else error.code
                if isinstance(error, CaptureRejected)
                else "configuration_changed"
                if isinstance(error, CaptureNotFound)
                else phase
            )
            status = (
                409
                if code in {"review_changed", "configuration_changed"}
                else 400
                if isinstance(
                    error,
                    (CaptureRejected, CaptureNotFound),
                )
                else 502
            )
            body = build_result(
                runtime,
                command,
                "failed",
                error_code=code,
                http_status=status,
                retryable=isinstance(error, SQLAlchemyError),
                message=REVIEW_CHANGED
                if isinstance(error, ReviewChanged)
                else error.message
                if isinstance(error, CaptureRejected)
                else None,
            )
            error.result = body
            propagate_control(error)
            # The worker records abort direction and compensates only the current unaccepted step.
            return OperationResult("failed", body)

    def finalize(self, runtime, state, result):
        try:
            command = validate_command(runtime, self.schema)
        except (ValueError, TypeError):
            return OperationResult(state, result)
        code = result.get("error_code") or result.get("operation", {}).get("error_code")
        body = build_result(
            runtime,
            command,
            state,
            error_code=code,
            message=result.get("message"),
            http_status=result.get("http_status"),
            retryable=result.get("retryable", False),
        )
        document = runtime.get_journal()
        if BINDING_KEY not in document.get("runtime", {}).get("prepared", {}):
            return OperationResult(state, body)
        receipts = document.get("runtime", {}).get("local_steps", {})
        activity_id = next(
            (
                value.get("activity_id")
                for key, value in receipts.items()
                if key.startswith("routine.finalize.") and value.get("activity_id")
            ),
            None,
        )

        def commit(storage):
            with observe_mutations(None):
                effects = any(
                    entry.get("dispatched") and entry["status"] in {"complete", "restored"}
                    for entry in body["operation"]["resources"]
                ) or any(
                    entry["kind"] in {"pending_stage", "pending_promotion"}
                    and entry["status"] == "complete"
                    and entry.get("affected_count", 0) > 0
                    for entry in body["operation"]["bookkeeping"]
                )
                recorded = activity_id
                if effects or activity_id is not None:
                    bookkeeping = OperationBookkeeping(storage, runtime.workspace.id, runtime.operation.id)

                    def activity():
                        metadata = {
                            "execution_id": runtime.operation.id,
                            "schedule_id": runtime.operation.schedule_id,
                            "triggered_by": command.triggered_by,
                            "status": body["status"],
                            "aggregate_status": body["operation"]["aggregate_status"],
                            "result_detail": body["result_detail"],
                            "tracks_added": body["tracks_added"],
                            "tracks_total": body["tracks_total"],
                        }
                        previous = storage.get(ActivityLog, activity_id) if activity_id is not None else None
                        if previous is not None:
                            if (previous.workspace_id != runtime.workspace.id
                                    or previous.playlist_id != command.playlist_id):
                                raise ValueError("The previous run activity belongs to another operation")
                            previous.metadata_json = metadata
                            previous.activity_type = (
                                ActivityType.SCHEDULE_RUN_ROLLED_BACK
                                if state == "rolled_back"
                                else ActivityType.SCHEDULE_RUN
                            )
                            previous.description = body["message"]
                            storage.flush()
                            return previous.id
                        return bookkeeping.activity(
                            ActivityType.SCHEDULE_RUN_ROLLED_BACK
                            if state == "rolled_back"
                            else ActivityType.SCHEDULE_RUN,
                            body["message"],
                            playlist_id=command.playlist_id,
                            playlist_name=command.definition.target_playlist_name,
                            metadata=metadata,
                        )["id"]

                    activity_receipt = bookkeeping.optional(
                        lambda: {"status": "complete", "activity_id": activity()},
                        fallback={"status": "failed", "error_code": "activity_log_failed", "activity_id": activity_id},
                    )
                    recorded = activity_receipt["activity_id"]
                if command.definition.schedule_id is not None:
                    schedule = storage.scalar(
                        select(Schedule).where(
                            Schedule.id == command.definition.schedule_id, Schedule.workspace_id == runtime.workspace.id
                        )
                    )
                    if schedule is None:
                        raise CaptureNotFound("The run schedule is unavailable")
                    schedule.last_run_at = datetime.now(timezone.utc)
                    schedule.last_status = body["status"]
                    schedule.last_error = body.get("error")
                return {
                    "activity_id": recorded,
                    "status": body["status"],
                    "activity": activity_receipt
                    if effects or activity_id is not None
                    else {"status": "not_required", "activity_id": None},
                }

        try:
            runtime.repository.local_step(runtime.lease, f"routine.finalize.{state}.v1", commit)
            return OperationResult(state, body)
        except Exception as error:
            _terminal_control(error)
            return OperationResult(
                "needs_attention",
                build_result(
                    runtime,
                    command,
                    "needs_attention",
                    error_code="terminal_finalization_failed",
                    message="The playlist result is retained, but its run records need review.",
                ),
            )


schedule_run = RoutineHandler(ScheduleRunCommand)
raid_now = RoutineHandler(RaidNowCommand)
drip_now = RoutineHandler(DripNowCommand)
raid_and_drip = RoutineHandler(RaidAndDripCommand)
