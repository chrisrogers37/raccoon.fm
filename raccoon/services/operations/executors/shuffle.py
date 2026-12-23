"""Prepare a routine shuffle once and apply its frozen ordered intent."""

from copy import deepcopy
from dataclasses import dataclass

from raccoon.schemas.requests import check_row_sources
from raccoon.services.agent_reorder_preview import (
    ReorderRejected,
    exact_order_digest,
    frozen_order_digest,
    preview_newest_first,
    preview_routine_order,
)
from raccoon.services.executors.base_executor import JobExecutionError, PlaylistVerificationError
from raccoon.services.live_review_scope import ReviewChanged
from raccoon.services.operations.commands.routine_capture import CaptureRejected, require_review
from raccoon.services.operations.commands.routine_schemas import (
    RoutineConfig,
    ScheduleRunCommand,
    preserves_reviewed_dates,
)
from raccoon.services.operations.planner import TRACK_ADDED_AT, content
from raccoon.services.shuffle_service import ShuffleService
from raccoon.services.track_lock_service import ObservedPinRows, TrackLockConflict, pin_slots_need_observation
from raccoon.services.workshop_commit_service import IncompletePlaylistRead, WorkshopCommitService
from raccoon.shuffle_algorithms.registry import ShuffleRegistry
from raccoon.shuffle_algorithms.utils import split_locked_indices
from raccoon.spotify.observation import current_observer

from .resources import protect_verified_resources, verify_resources


@dataclass(frozen=True)
class ShuffleConfig:
    workspace_id: int
    target_playlist_id: str
    algorithm_name: str
    algorithm_params: dict
    locked_positions: dict[int, str]
    captured_config: RoutineConfig | None = None
    command: ScheduleRunCommand | None = None


def validate_frozen_legacy_shuffle(prepared, target, locks, *, anchor, plans):
    """Prove that an undispatched shuffle preserves the rows held by its frozen baseline."""
    baseline = prepared["before"][target]
    before = content(baseline)["track_uris"]
    desired = content(prepared["desired"][target])["track_uris"]
    revision = baseline["snapshot_id"]
    if not isinstance(revision, str) or not revision:
        raise ValueError("The frozen shuffle has no playlist revision")
    if plans and anchor is None:
        raise ValueError("The journaled replacement has no baseline")
    if anchor is not None and (anchor["snapshot_id"] != revision or anchor["baseline"]["track_uris"] != before):
        raise ValueError("The frozen shuffle differs from its journal baseline")
    if len(plans) > 1 or any(
        plan["resource"] != target or plan["kind"] != "replace"
        or plan["baseline"]["track_uris"] != before or plan["desired"]["track_uris"] != desired
        for plan in plans
    ):
        raise ValueError("The journaled replacement differs from the frozen shuffle")

    pins = ObservedPinRows(({"uri": uri} for uri in before), revision).resolve_locks(locks)
    if desired == before and not any(plan["batches"] for plan in plans):
        return pins, revision  # A URI-order no-op issues no replacement.
    sources = prepared.get("sources")
    if not isinstance(sources, list) or len(before) != len(desired) or None in sources:
        raise ValueError("The frozen shuffle has no complete source mapping")
    check_row_sources(before, desired, sources)
    if any(sources[position] != position for position in pins):
        raise ValueError("The frozen shuffle moves a locked row")
    return pins, revision


def validate_frozen_exact_shuffle(prepared, command, plans):
    """Verify the approved method, ordering and dated source without re-planning a resumed run."""
    target = command.playlist_id
    method = command.exact_order_method
    digest = command.exact_order_digest
    if command.triggered_by == "scheduler" and command.definition.exact_newest_first:
        # Timers bind the dated permutation on the worker, never in an admission payload.
        method = prepared["config"]["exact_order_method"]
        digest = prepared["config"]["exact_order_digest"]
        if method not in ("move", "no_change", "replace"):
            raise ReviewChanged()
    baseline = prepared["before"][target]
    sources = prepared["sources"]
    desired = prepared["desired"][target]
    if (prepared["version"] != (2 if method else 1)
            or prepared["config"].get("exact_order_method") != method
            or prepared["config"].get("exact_order_digest") != digest
            or frozen_order_digest(baseline, sources, method) != digest):
        raise ReviewChanged()
    check_row_sources(baseline["track_uris"], desired["track_uris"], sources)
    positional = preserves_reviewed_dates(prepared["config"])
    if positional and desired[TRACK_ADDED_AT] != [baseline[TRACK_ADDED_AT][i] for i in sources]:
        raise ReviewChanged()
    if len(plans) > 1 or (method == "no_change" and plans) or any(
        plan["resource"] != target or plan["kind"] != ("move" if positional else "replace")
        or plan["baseline"] != content(baseline, occurrences=positional)
        or plan["desired"] != content(desired, occurrences=positional)
        for plan in plans
    ):
        raise ReviewChanged()


def prepare_shuffle(runtime, config, *, prepare_key):
    """Freeze authorized occurrence metadata and algorithm choices without local or Spotify writes."""
    target = config.target_playlist_id
    if config.workspace_id != runtime.workspace.id or target not in runtime.lease.targets:
        raise ValueError("The shuffle configuration differs from its execution lease")
    if config.algorithm_name not in ShuffleRegistry.get_available_algorithms():
        raise JobExecutionError("A known algorithm is required for shuffle")
    runtime.check_pending_control()
    identity = {"workspace_id": config.workspace_id, "target_playlist_id": target,
                "algorithm_name": config.algorithm_name,
                "algorithm_params": deepcopy(config.algorithm_params),
                "locked_positions": sorted([position, uri] for position, uri in config.locked_positions.items())}
    command = config.command
    reviewed = command if command and command.reviewed else None
    scheduled = command and command.triggered_by == "scheduler" and command.definition.exact_newest_first
    digest = reviewed.exact_order_digest if reviewed else None
    method = reviewed.exact_order_method if reviewed else None
    version = 2 if method else 1
    if digest:
        identity["exact_order_digest"] = digest
    if method:
        identity["exact_order_method"] = method
    captured = config.captured_config
    if captured is not None:
        for key in ("dated_locks", "revision_locks", "revision_lock_dates"):
            locks = getattr(captured, key)
            if locks:
                identity[key] = [list(lock) for lock in locks]

    def prepare():
        observed = WorkshopCommitService(runtime.api).read_complete(
            target, runtime.workspace.spotify_connection.spotify_id
        )
        runtime.read_lag.rows_read(target)
        baseline = runtime.read_resource(target)
        baseline_dates = baseline.get(TRACK_ADDED_AT)
        if (list(observed.track_uris) != baseline["track_uris"]
                or observed.snapshot_id != baseline["snapshot_id"]
                or (baseline_dates is not None and observed.track_added_at != baseline_dates)):
            raise IncompletePlaylistRead("Playlist changed during shuffle preparation")
        locked_positions = config.locked_positions
        if captured is not None and pin_slots_need_observation(captured.locks):
            pin_rows = ObservedPinRows(observed.tracks, observed.snapshot_id)
            try:
                pins = pin_rows.resolve_locks(captured.locks)
            except TrackLockConflict as error:
                if reviewed:
                    raise ReviewChanged() from None
                raise CaptureRejected("configuration_changed", str(error)) from None
            if reviewed:
                require_review(reviewed, pins=pins, snapshot_id=observed.snapshot_id)
            locked_positions = {position: uri for position, (uri, _, _) in pins.items()}
        tracks = [
            {**deepcopy(track), "artists": [artist.get("name", "") if isinstance(artist, dict) else artist
                                           for artist in track.get("artists", [])]}
            for track in observed.tracks
        ]
        result = {"tracks_added": 0, "tracks_total": len(tracks)}
        desired = list(observed.track_uris)
        sources = list(range(len(tracks)))
        frozen = identity
        if digest or scheduled:
            if baseline_dates is None or captured is None:
                raise ReviewChanged()
            try:
                if not scheduled and method is None:
                    # Previously accepted exact commands were positional at every size.
                    sources, _ = preview_newest_first(observed, captured.locks)
                    if exact_order_digest(observed, sources) != digest:
                        raise ReviewChanged()
                else:
                    order = preview_routine_order(observed, captured.locks)
                    if scheduled:
                        frozen = {**identity, "exact_order_method": order.method, "exact_order_digest": order.digest}
                    elif order.method != method or order.digest != digest:
                        raise ReviewChanged()
                    sources = order.sources
            except ReorderRejected as error:
                if scheduled:
                    raise CaptureRejected(error.code, "Review the playlist and pins before the next run.") from None
                raise ReviewChanged() from None
            desired = [observed.track_uris[index] for index in sources]
        elif tracks:
            _, free = split_locked_indices(tracks, locked_positions)
            if not free:
                result["skipped_reason"] = "all_tracks_locked"
            else:
                desired, sources = ShuffleService.execute_occurrences(
                    config.algorithm_name, tracks, deepcopy(config.algorithm_params),
                    locked_positions=locked_positions,
                )
        if len(sources) != len(tracks) or set(sources) != set(range(len(tracks))):
            raise JobExecutionError("The shuffle result must preserve every track occurrence")
        after = {**deepcopy(baseline), "track_uris": desired}
        if preserves_reviewed_dates(frozen):
            after[TRACK_ADDED_AT] = [baseline_dates[index] for index in sources]
        elif desired != baseline["track_uris"]:
            after.pop(TRACK_ADDED_AT, None)  # Spotify assigns new timestamps on replacement.
        return {"version": 2 if scheduled else version, "config": frozen,
                "before": {target: baseline}, "desired": {target: after},
                "result": result, "sources": sources,
                "choices": {"algorithm": config.algorithm_name, "params": deepcopy(config.algorithm_params)}}

    prepared = runtime.prepare(prepare_key, prepare)
    # Retain pre-upgrade v1 timers as frozen, including any partially dispatched replacement.
    if scheduled and prepared["version"] == 2:
        validate_frozen_exact_shuffle(prepared, command, [])
        version = 2
        for key in ("exact_order_method", "exact_order_digest"):
            identity[key] = prepared["config"][key]
    if prepared["version"] != version or prepared["config"] != identity:
        raise ValueError("The prepared shuffle configuration differs from its command")
    return prepared


def require_replacement_source(runtime, target, prepared):
    """Recheck the dated input after freezing the batches, only before the first possible write."""
    if prepared["config"].get("exact_order_method") != "replace" or runtime.journal.compensation_has_effects():
        return
    # Replacement batches fence by revision and URI. The first PUT also depends on the
    # dates that determined the approved order. A previous PUT may have reset them.
    observed = runtime.read_resource(target)
    baseline = prepared["before"][target]
    if any(observed.get(key) != baseline[key] for key in ("snapshot_id", "track_uris", TRACK_ADDED_AT)):
        raise ReviewChanged()


def execute_shuffle(runtime, config, *, prepare_key):
    """Return complete before/after resources and counts; the caller commits local effects."""
    prepared = prepare_shuffle(runtime, config, prepare_key=prepare_key)
    if current_observer() is not runtime.journal:
        raise JobExecutionError("Shuffle application requires its operation's journal observer")
    target = config.target_playlist_id
    baseline, desired = prepared["before"][target], prepared["desired"][target]["track_uris"]

    exact = "exact_order_digest" in prepared["config"]
    positional = preserves_reviewed_dates(prepared["config"])

    def apply():
        if positional:
            sources = prepared["sources"]
            if any(index != source for index, source in enumerate(sources)):
                runtime.journal.ensure_move(target, desired, sources, expected_baseline=baseline)
                runtime.api.reorder_playlist_tracks(target, desired, sources)
            # Includes an independent dated read on identity permutations. The journal defers stale reads.
            return verify_resources(runtime, prepared["desired"], "shuffle")[target]
        runtime.journal.ensure_replace(target, desired, expected_baseline=baseline)
        require_replacement_source(runtime, target, prepared)
        runtime.api.update_playlist_tracks(target, desired)
        # The proof just made holds the rows and their new dates. After a restart they have to be read again.
        observed = runtime.journal.proved_observation(target)
        if observed is None:
            if exact:
                return verify_resources(runtime, prepared["desired"], "shuffle")[target]
            observed = runtime.read_resource(target)
        expected = {**baseline, "track_uris": desired}
        if content(observed) != content(expected):
            raise PlaylistVerificationError(target, desired, observed["track_uris"],
                                            runtime.operation.schedule_id, "shuffle")
        protect_verified_resources(runtime)
        return observed

    after = runtime.step(prepare_key + ".apply", apply)
    applied = {"before": deepcopy(prepared["before"]), "after": {target: after},
               "result": deepcopy(prepared["result"]), "choices": deepcopy(prepared["choices"])}
    # Older plans did not freeze a row mapping. A URI-order no-op did not move any rows.
    sources = prepared.get("sources")
    if sources is not None and (exact or desired != baseline["track_uris"]):
        applied["lock_sources"] = sources
    return applied
