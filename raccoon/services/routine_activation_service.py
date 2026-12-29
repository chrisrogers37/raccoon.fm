"""Reviewed, exact-ID routine activation and desired-state changes."""

import logging
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy.exc import IntegrityError, NoResultFound, OperationalError

from raccoon.enums import ActivityType, JobType, RotationMode
from raccoon.models.db import RoutineActivationReceipt, Schedule, db
from raccoon.schemas.playlist_setup_requests import DRIP_COUNT_RANGE, is_playlist_id
from raccoon.services import signed_digest
from raccoon.services.activity_log_service import ActivityLogService
from raccoon.services.api_response import busy_error
from raccoon.services.base import lock_not_available
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident
from raccoon.services.connection_incidents import record_enabled_routine
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.playlist_lock import playlist_configuration_lock, playlist_lock
from raccoon.services.playlist_service import PlaylistAccessError, PlaylistNotFoundError, PlaylistService
from raccoon.services.playlist_setup_service import (
    PlaylistSetupService,
    configuration_revision,
    read_state,
    source_is_complete,
)
from raccoon.services.routine_policy import (
    NEWEST_FIRST_NOTICE,
    RoutinePolicyError,
    check_routine_definition_edit,
    check_routine_write,
    check_timing,
)
from raccoon.services.schedule_utils import (
    DEFINITION_COLUMNS,
    NAMED_WEEKDAYS,
    normalize_timing,
    running_days,
    schedule_revision,
    serialize_timing,
    stored_definition,
)
from raccoon.services.starter_policy import (
    STARTER_POLICY_VERSION,
    starter_offer_enabled,
    starter_unavailable,
)
from raccoon.services.track_lock_service import TrackLockConflict, TrackLockService
from raccoon.services.workshop_commit_service import (
    IncompletePlaylistRead,
    UnsupportedPlaylistItems,
    WorkshopCommitService,
)
from raccoon.services.workspace_control import (
    lock_control,
    read_control,
    require_current_grant,
    require_retained_grant,
)
from raccoon.shuffle_algorithms.newest_first import exact_newest_first
from raccoon.shuffle_algorithms.registry import ShuffleRegistry
from raccoon.shuffle_algorithms.utils import split_locked_tracks
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy, check_spotify_under_lock
from raccoon.spotify.exceptions import (
    SpotifyAuthError,
    SpotifyError,
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyRateLimitError,
    SpotifyReadRejectedError,
    SpotifyRefreshUnavailable,
    spotify_failure_of,
)

logger = logging.getLogger(__name__)

INTENT_PURPOSE = "shuffify.routine.activation.v1"
INTENT_AGE_S = 24 * 60 * 60
RECEIPT_RETENTION = timedelta(days=7)
LOCK_WAIT_S = 2.0
STARTER_MOVABLE_TRACKS_REQUIRED = "Choose a playlist with at least two different movable tracks."
DEFINITION_FIELDS = frozenset(DEFINITION_COLUMNS) - {"advanced_cron"}
# Each routine state's code and its label, the text the routine pages show for it.
ROUTINE_STATES = {
    "active": "Active",
    "paused": "Paused",
    "workspace_paused": "Workspace paused",
    "needs_attention": "Saved—registration needs attention",
    "deleted": "Deleted",
}


def _error(code, status, message, field=None, **extra):
    payload = {"success": False, "error_code": code, "message": message, **extra}
    if field is not None:
        payload["field_errors"] = [{"path": field, "message": message}]
    return payload, status


def _prerequisite_failure(error):
    """Use the registered provider response for account problems and specific request refusals."""
    if failure := spotify_failure_of(error):
        raise failure
    if isinstance(error, (
        SpotifyAuthError, SpotifyForbiddenError, SpotifyNotFoundError, SpotifyRateLimitError,
        SpotifyReadRejectedError, SpotifyRefreshUnavailable, SpotifyDispatchBusy,
    )):
        raise error
    logger.warning("Routine playlist check failed (%s)", type(error).__name__)
    report_blocking_incident(BlockingIncident.SPOTIFY_UNAVAILABLE)
    return _error("prerequisites_unavailable", 503, "Playlist settings could not be checked. Try again.")


def _target_error(error):
    if isinstance(error, PlaylistNotFoundError):
        return _error("playlist_not_found", 404, "That playlist doesn't exist or was deleted.")
    if isinstance(error, PlaylistAccessError):
        return _error("access_denied", 403, "You can only set up routines on playlists you can edit.")
    return _prerequisite_failure(error)


def _target_context(api, workspace, target_id, *, prove_editor=False):
    """The target's setup context and rows, or a refusal reply.

    Saving a routine takes one of the playlist's places, so review and activation pass ``prove_editor``.
    The routine page and Resume do not: they work on places already taken.
    """
    try:
        context, state = PlaylistSetupService.get_context_and_state(
            workspace, target_id, api, prove_editor=prove_editor,
        )
        return context, state, None
    except (PlaylistNotFoundError, PlaylistAccessError, SpotifyError) as error:
        return None, None, _target_error(error)


def _target_access_error(api, workspace, target_id):
    """The refusal ``_target_context`` would give, from the same reads and without the saved setup."""
    try:
        PlaylistSetupService.check_target(workspace, target_id, api, prove_editor=True)
    except (PlaylistNotFoundError, PlaylistAccessError, SpotifyError) as error:
        return _target_error(error)
    return None


def _receipt(workspace_id, key):
    cutoff = datetime.now(timezone.utc) - RECEIPT_RETENTION
    return RoutineActivationReceipt.query.filter_by(workspace_id=workspace_id, request_key=key).filter(
        RoutineActivationReceipt.accepted_at >= cutoff
    ).first()


def _review_error(workspace_id, target_id, request):
    """Why the signed review cannot be activated, or None. It reads no saved setup and nothing from Spotify."""
    intent = request["intent"]
    token = {key: value for key, value in intent.items() if key != "starter"}
    binding = _intent_payload(workspace_id, target_id, request)
    reason = signed_digest.verify(INTENT_PURPOSE, binding, token, max_age_s=INTENT_AGE_S)
    if reason:
        code = "intent_expired" if reason == "expired" else "invalid_intent"
        return _error(code, 409, "This activation review expired. Review it again." if reason == "expired" else
                      "These are not the reviewed changes. Review them again.", "intent")
    if (intent.get("starter") is not None or request.get("starter_policy_version")) and not starter_offer_enabled():
        return starter_unavailable()
    return None


def _payload_hash(workspace_id, target_id, request):
    return fingerprint({
        "purpose": INTENT_PURPOSE, "workspace_id": workspace_id, "target_id": target_id,
        "request_key": request["request_key"], "definition": request["definition"],
        "dependency_revision": request["dependency_revision"],
        "schedule_id": request.get("schedule_id"),
        "expected_revision": request.get("expected_revision"),
        "desired_enabled": request.get("desired_enabled"),
        "create_another": request.get("create_another", False),
        **({"rebind_target": True} if request.get("rebind_target") else {}),
        **({"starter_mode": request["starter_policy_version"]} if request.get("starter_policy_version") else {}),
        **({"starter": request["intent"]["starter"]} if "starter" in request.get("intent", {}) else {}),
    })


def _shows_date_notice(definition):
    return exact_newest_first(definition.get("job_type"), definition.get("algorithm_name"),
                              definition.get("algorithm_params"))


def _intent_payload(workspace_id, target_id, request):
    return {
        **({"date_notice": NEWEST_FIRST_NOTICE} if _shows_date_notice(request["definition"]) else {}),
        "workspace_id": workspace_id, "target_id": target_id,
        "request_key": request["request_key"],
        "payload_hash": _payload_hash(workspace_id, target_id, request),
        "dependency_revision": request["dependency_revision"],
        "schedule_id": request.get("schedule_id"),
        "expected_revision": request.get("expected_revision"),
        "desired_enabled": request.get("desired_enabled"),
        "create_another": request.get("create_another", False),
    }


def _positive_int(value, path, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise DefinitionError(path, f"Enter a whole number of at least {minimum}.")
    return value


class DefinitionError(ValueError):
    def __init__(self, path, message):
        super().__init__(message)
        self.path = path


def _validate_options(job_type, algorithm, params, *, stored_params=None):
    """Refuse invalid routine options; ``stored_params`` are the saved options of the exact routine, if any."""
    if not isinstance(params, dict):
        raise DefinitionError("definition.algorithm_params", "Routine options must be an object.")
    if params.get("force"):
        raise DefinitionError("definition.algorithm_params.force", "Scheduled Drip needs its saved enabled setting.")
    if job_type in (JobType.SHUFFLE, JobType.RAID_AND_SHUFFLE):
        if algorithm not in ShuffleRegistry.get_available_algorithms():
            raise DefinitionError("definition.algorithm_name", "Choose an available shuffle algorithm.")
        permitted = ShuffleRegistry.get_algorithm(algorithm)().parameters
        for key, value in params.items():
            path = f"definition.algorithm_params.{key}"
            rule = permitted.get(key)
            if rule is None:
                raise DefinitionError(path, "This shuffle option is unavailable for the selected algorithm.")
            if rule["type"] == "integer":
                _positive_int(value, path, minimum=rule.get("min", 0))
                if "max" in rule and value > rule["max"]:
                    raise DefinitionError(path, f"Enter a value no greater than {rule['max']}.")
            elif rule["type"] == "float":
                if type(value) not in (int, float) or not rule.get("min", float("-inf")) <= value <= rule.get(
                    "max", float("inf")
                ):
                    raise DefinitionError(path, "Enter a percentage in the allowed range.")
            elif rule["type"] == "string" and value not in rule.get("options", ()):
                raise DefinitionError(path, "Choose an available option.")
    elif algorithm is not None:
        raise DefinitionError("definition.algorithm_name", "This routine does not use a shuffle algorithm.")
    if job_type == JobType.ROTATE:
        unknown = set(params) - {"rotation_mode", "rotation_count", "target_size", "protect_count"}
        if unknown:
            raise DefinitionError(f"definition.algorithm_params.{sorted(unknown)[0]}", "Unknown rotation option.")
        if params.get("rotation_mode", RotationMode.SWAP) not in tuple(RotationMode):
            raise DefinitionError("definition.algorithm_params.rotation_mode", "Choose an available rotation mode.")
        _positive_int(params.get("target_size"), "definition.algorithm_params.target_size", minimum=1)
        for key, minimum in (("rotation_count", 1), ("protect_count", 0)):
            if key in params:
                _positive_int(params[key], f"definition.algorithm_params.{key}", minimum=minimum)
    if job_type in (JobType.DRIP, JobType.RAID_AND_DRIP) and "drip_count" in params:
        count = params["drip_count"]
        low, high = DRIP_COUNT_RANGE
        # A count above the range is refused only when new or changed: a saved routine keeps its own count.
        unchanged = isinstance(stored_params, dict) and stored_params.get("drip_count") == count
        if type(count) is not int or count < low or (count > high and not unchanged):
            raise DefinitionError(
                "definition.algorithm_params.drip_count", f"Enter a whole number from {low} to {high}."
            )
    if job_type in (JobType.DRIP, JobType.RAID_AND_DRIP):
        unknown = set(params) - {"drip_count"}
        if unknown:
            raise DefinitionError(f"definition.algorithm_params.{sorted(unknown)[0]}", "Unknown Drip option.")
    if job_type == JobType.RAID and params:
        raise DefinitionError("definition.algorithm_params", "Collection uses its saved source settings.")


def _editable_asset(api, workspace, playlist_id, cache):
    """One fresh lean verdict per distinct asset within this request/lock."""
    if playlist_id not in cache:
        try:
            PlaylistService(api).validate_user_can_edit(playlist_id, workspace.spotify_connection.spotify_id, lean=True)
            cache[playlist_id] = True
        except (PlaylistAccessError, SpotifyError) as error:
            cache[playlist_id] = spotify_failure_of(error) or error
    result = cache[playlist_id]
    if isinstance(result, Exception):
        raise result


def _validate_dependencies(api, workspace, target_id, state, job_type, *, extra_source_ids=(), editable_cache=None):
    cache = editable_cache if editable_cache is not None else {}
    if job_type in (JobType.RAID, JobType.RAID_AND_SHUFFLE, JobType.RAID_AND_DRIP):
        if not state.sources and not extra_source_ids:
            raise DefinitionError("definition.job_type", "Save at least one source before scheduling collection.")
        if not isinstance(extra_source_ids, list) or any(not is_playlist_id(value) for value in extra_source_ids):
            raise DefinitionError("definition.source_playlist_ids", "A legacy routine source ID is invalid.")
        for source in state.sources:
            if not source_is_complete(source):
                raise DefinitionError("definition.job_type", "A saved source is incomplete. Update sources first.")
        if state.link is not None:
            if state.link.raid_playlist_id == target_id:
                raise DefinitionError("definition.job_type", "The collection must be distinct from the target.")
            try:
                _editable_asset(api, workspace, state.link.raid_playlist_id, cache)
            except PlaylistAccessError as error:
                raise DefinitionError("definition.job_type", "The linked collection cannot be edited.") from error
    if job_type in (JobType.DRIP, JobType.RAID_AND_DRIP):
        link = state.link
        if link is None or link.raid_playlist_id == target_id:
            raise DefinitionError("definition.job_type", "Link a distinct collection before scheduling Drip.")
        if not link.drip_enabled:
            raise DefinitionError("definition.job_type", "Enable Drip on the linked collection first.")
        try:
            _editable_asset(api, workspace, link.raid_playlist_id, cache)
        except PlaylistAccessError as error:
            raise DefinitionError("definition.job_type", "The linked collection cannot be edited.") from error
    if job_type == JobType.ROTATE:
        pair = state.pair
        if pair is None or pair.archive_playlist_id == target_id:
            raise DefinitionError("definition.job_type", "Pair a distinct archive before scheduling rotation.")
        try:
            _editable_asset(api, workspace, pair.archive_playlist_id, cache)
        except PlaylistAccessError as error:
            raise DefinitionError("definition.job_type", "The paired archive cannot be edited.") from error


def _normalize(api, workspace, target_id, supplied, existing, state, target_name):
    if not isinstance(supplied, dict):
        raise DefinitionError("definition", "Routine definition must be an object.")
    if set(supplied) - {"job_type", "algorithm_name", "algorithm_params", "timing"}:
        raise DefinitionError("definition", "The routine definition has unsupported fields.")
    base = stored_definition(existing) if existing else {}
    job_type = supplied.get("job_type", base.get("job_type"))
    if job_type not in tuple(JobType):
        raise DefinitionError("definition.job_type", "Choose an available routine operation.")
    algorithm = supplied.get("algorithm_name", base.get("algorithm_name"))
    params = supplied.get("algorithm_params", base.get("algorithm_params", {}))
    if params is None:
        params = {}
    _validate_options(job_type, algorithm, params, stored_params=base.get("algorithm_params"))
    _validate_dependencies(
        api, workspace, target_id, state, job_type,
        extra_source_ids=base.get("source_playlist_ids", []), editable_cache={},
    )
    timing = supplied.get("timing")
    if timing is not None:
        if not isinstance(timing, dict):
            raise DefinitionError("definition.timing", "Timing must be an object.")
        fields = {
            "interval": {"kind", "interval", "timezone"},
            "daily": {"kind", "time", "timezone"},
            "weekly": {"kind", "time", "weekday", "timezone"},
            "advanced": {"kind", "expression", "timezone"},
        }.get(timing.get("kind"))
        if fields is None:
            raise DefinitionError("definition.timing.kind", "Choose a timing kind.")
        unknown = set(timing) - fields
        if unknown:
            raise DefinitionError(f"definition.timing.{sorted(unknown)[0]}", "Unknown timing field.")
        try:
            timing_fields = normalize_timing(timing, saved=base.get("schedule_value"))
        except (TypeError, ValueError) as error:
            raise DefinitionError("definition.timing", str(error)) from error
    elif existing:
        timing_fields = {key: base[key] for key in ("schedule_type", "schedule_value", "timezone")}
        if base.get("advanced_cron"):
            timing_fields["advanced_cron"] = True
        try:
            check_timing(base["schedule_type"], base["schedule_value"])
        except RoutinePolicyError as error:
            raise DefinitionError("definition.timing", str(error)) from error
    else:
        raise DefinitionError("definition.timing", "Choose when this routine should run.")
    return {
        "job_type": job_type,
        "target_playlist_id": target_id,
        "target_playlist_name": target_name[:255],
        # The executor reads all current saved sources, including search-only
        # rows, plus legacy routine-only IDs. Edits preserve those extras;
        # new routines cannot submit a source subset.
        "source_playlist_ids": base.get("source_playlist_ids", []),
        "algorithm_name": algorithm,
        "algorithm_params": params,
        **timing_fields,
    }


def _validate_submitted(definition, target_id):
    if not isinstance(definition, dict) or definition.keys() - {"advanced_cron"} != DEFINITION_FIELDS:
        raise DefinitionError("definition", "Use the complete normalized definition from review.")
    if "advanced_cron" in definition and (
        definition["advanced_cron"] is not True or definition["schedule_type"] != "cron"
    ):
        raise DefinitionError("definition.timing", "Use the reviewed cron timing.")
    if definition["target_playlist_id"] != target_id:
        raise DefinitionError("definition.target_playlist_id", "The reviewed target changed.")
    sources = definition["source_playlist_ids"]
    if not isinstance(sources, list) or any(not is_playlist_id(source_id) for source_id in sources):
        raise DefinitionError("definition.source_playlist_ids", "Use the reviewed legacy source IDs.")


def _grant_scope(connection):
    return {
        "connection_id": connection.id,
        "credential_generation": connection.credential_generation,
        "control_generation": connection.control_generation,
    }


def _check_scope(workspace_id, scope):
    require_current_grant(
        scope["connection_id"], scope["credential_generation"], scope["control_generation"],
        storage=db.session, workspace_id=workspace_id,
    )


def _starter_selection(definition, existing, explicit, rebind):
    """Preserve starter policy for supported edits and remove it when replacing the routine."""
    if not explicit and not getattr(existing, "starter_policy_version", None):
        return None
    is_starter_operation = (
        not rebind and definition["job_type"] == JobType.SHUFFLE and definition["algorithm_name"] == "BasicShuffle"
    )
    if explicit and (not is_starter_operation or (existing and not existing.starter_policy_version)):
        raise DefinitionError("definition", "Choose Basic Shuffle for the starter.")
    if not is_starter_operation:
        return None
    if definition["algorithm_params"].get("keep_first", 0) != 0 or definition["source_playlist_ids"]:
        raise DefinitionError("definition", "Use Basic Shuffle without extra settings or sources for the starter.")
    if not definition["timezone"] or serialize_timing(SimpleNamespace(**definition))["kind"] not in ("daily", "weekly"):
        raise DefinitionError("definition.timing", "Choose a daily or weekly local time for the starter.")
    return STARTER_POLICY_VERSION


def read_starter_playlist(api, workspace, target_id):
    """Read a complete owned target and split its pinned and movable occurrences."""
    try:
        playlist = WorkshopCommitService(api).read_complete(
            target_id, workspace.spotify_connection.spotify_id, require_owner=True,
        )
    except (PlaylistAccessError, UnsupportedPlaylistItems) as exc:
        raise DefinitionError(
            "definition.target_playlist_id", "Choose an owned playlist raccoon.fm can reorder."
        ) from exc
    try:
        positions = TrackLockService.get_observed_locked_positions(
            workspace.id, target_id, playlist.tracks, playlist.snapshot_id,
        )
    except TrackLockConflict as error:
        raise DefinitionError("definition.target_playlist_id", str(error)) from error
    locked, movable = split_locked_tracks(playlist.tracks, positions)
    return playlist, locked, movable


def starter_tracks_are_viable(movable):
    return len({track["uri"] for track in movable}) >= 2


def _require_viable_starter_playlist(api, workspace, target_id):
    _, _, movable = read_starter_playlist(api, workspace, target_id)
    if not starter_tracks_are_viable(movable):
        raise DefinitionError("definition.target_playlist_id", STARTER_MOVABLE_TRACKS_REQUIRED)


def _starter_intent(api, workspace, target_id, definition, existing, request):
    from raccoon.services.scheduled_admission import starter_next_due

    policy = _starter_selection(
        definition, existing, request.get("starter_policy_version"), request.get("rebind_target"),
    )
    if not policy and not getattr(existing, "starter_policy_version", None):
        return None
    first_due = None
    if policy:
        _require_viable_starter_playlist(api, workspace, target_id)
        timing = ("schedule_type", "schedule_value", "timezone")
        if existing is None or any(definition[key] != getattr(existing, key) for key in timing):
            next_due = starter_next_due(
                SimpleNamespace(**definition, starter_policy_version=policy, starter_first_due_at=None),
                datetime.now(timezone.utc),
            )
            first_due = next_due.isoformat()
    return {
        "policy_version": policy,
        "first_due_at": first_due,
        "grant": fingerprint(_grant_scope(workspace.spotify_connection)),
    }


def _schedule_payload(schedule, registration=None, link=None, anchor_registration=None):
    from raccoon.scheduler import get_schedule_registration
    from raccoon.services.routine_graph_registration import apply_graph, graph_links
    from raccoon.services.scheduler_service import CLOSE_PURPOSE, DELETE_PURPOSE, closing_facts, deletion_facts

    if registration is None:
        link = graph_links(db.session, [schedule]).get(schedule.id)
        if schedule.starter_policy_version is not None:
            registration = get_schedule_registration(schedule, include_starter_timing=True)
        else:
            registration = get_schedule_registration(schedule)
        if link is not None and link["role"] == "linked":
            # It has no timer of its own: its state is that of the first routine in its chain, as in the list.
            anchor = db.session.get(Schedule, link["anchor_id"])
            anchor_registration = anchor and get_schedule_registration(anchor)
    graph = None
    if link is not None:
        registration, graph = apply_graph(registration, link, anchor_registration)
    if registration["status"] == "workspace_paused":
        code = "workspace_paused"
    elif registration["status"] == "registered" and schedule.is_enabled:
        code = "active"
    elif registration["status"] == "paused" and not schedule.is_enabled:
        code = "paused"
    else:
        code = "needs_attention"
    facts = deletion_facts(schedule, link and link["_membership"])
    if link is not None and "_approves" in link:
        graph["close_intent"] = signed_digest.issue(CLOSE_PURPOSE, closing_facts(facts, link["_approves"]))
    payload = {
        "schedule_id": schedule.id, "schedule": schedule.to_dict(),
        "definition": stored_definition(schedule), "schedule_revision": schedule_revision(schedule),
        "delete_intent": signed_digest.issue(DELETE_PURPOSE, facts),
        "timing": serialize_timing(schedule, effective_timezone=registration["effective_timezone"]),
        "registration": registration, "state": code,
    }
    if graph is not None:
        payload["graph"] = graph
    return payload


def schedule_payloads(schedules):
    from raccoon.scheduler import get_schedule_registrations
    from raccoon.services.routine_graph_registration import graph_links

    schedules = list(schedules)
    registrations = get_schedule_registrations(schedules, include_starter_timing=True)
    links = graph_links(db.session, schedules)
    return [
        _schedule_payload(row, registrations[row.id], links.get(row.id), registrations.get(
            links[row.id]["anchor_id"]) if row.id in links else None)
        for row in schedules
    ]


def routine_days(payloads):
    """``{schedule_id: running_days}`` for all ``schedule_payloads`` of a workspace.

    A linked routine runs with the first one of its chain, whatever its own timing says.
    """
    by_id = {payload["schedule_id"]: payload for payload in payloads}
    days = {}
    for schedule_id, payload in by_id.items():
        graph = payload.get("graph") or {}
        first = by_id.get(graph["anchor_id"]) if graph.get("role") == "linked" else payload
        days[schedule_id] = (list(NAMED_WEEKDAYS), False) if first is None else running_days(
            first["timing"], first["registration"]["next_run_at"])
    return days


def _replay_receipt(workspace_id, target_id, receipt, payload_hash):
    if receipt.payload_hash != payload_hash:
        return _error("request_key_conflict", 409, "This request key belongs to different changes.", "request_key")
    if receipt.connection_id is not None:
        try:
            _check_scope(workspace_id, {field: getattr(receipt, field) for field in (
                "connection_id", "credential_generation", "control_generation",
            )})
        except SpotifyDispatchBlocked:
            return _error("activation_grant_changed", 409, "The Spotify connection changed. Start a fresh review.")
    if receipt.rejection_code is not None:
        return _starter_due_elapsed()
    return _accepted_locked(workspace_id, target_id, receipt, replayed=True)


def _starter_due_elapsed():
    return _error("starter_due_elapsed", 409, "The reviewed time passed. Review the next run.", "intent")


def _accepted_locked(workspace_id, target_id, receipt, *, replayed):
    """Sync and report the current exact row while its target lock is held."""
    from raccoon.scheduler import sync_schedule_registration

    db.session.expire_all()
    schedule = Schedule.query.filter_by(id=receipt.schedule_id, workspace_id=workspace_id).first()
    same_incarnation = schedule is not None and schedule.created_at == receipt.schedule_created_at
    if same_incarnation:
        sync_schedule_registration(schedule)
        db.session.expire_all()
        schedule = Schedule.query.filter_by(id=receipt.schedule_id, workspace_id=workspace_id).first()
        same_incarnation = schedule is not None and schedule.created_at == receipt.schedule_created_at
    revision = configuration_revision(read_state(workspace_id, target_id))
    if not same_incarnation:
        return {
            "success": True, "accepted": True, "replayed": replayed,
            "schedule_id": receipt.schedule_id, "accepted_at": receipt.accepted_at.isoformat(),
            "dependency_revision": revision, "state": "deleted", "schedule": None,
        }, 200
    return {
        "success": True, "accepted": True, "replayed": replayed,
        "accepted_at": receipt.accepted_at.isoformat(), "dependency_revision": revision,
        **_schedule_payload(schedule),
    }, 200


def _rebind_selection(workspace_id, request):
    """Only an exact, currently unbound routine can use the target-only save."""
    schedule = Schedule.query.filter_by(id=request.get("schedule_id"), workspace_id=workspace_id).first()
    if schedule is None:
        return None, _error("routine_not_found", 404, "This exact routine is unavailable.", "schedule_id")
    if schedule.target_playlist_id or schedule_revision(schedule) != request.get("expected_revision"):
        return None, _error("routine_changed", 409, "This routine changed. Review it again.", "expected_revision")
    return schedule, None


def _with_target(schedule, target_id, name):
    return {**stored_definition(schedule), "target_playlist_id": target_id, "target_playlist_name": name[:255]}


def validate_resume(api, workspace, schedule, state):
    """Recheck the exact stored options and dependent playlists before resuming."""
    target_id = schedule.target_playlist_id
    params = schedule.algorithm_params or {}
    _validate_options(schedule.job_type, schedule.algorithm_name, params, stored_params=params)
    _validate_dependencies(
        api, workspace, target_id, state, schedule.job_type,
        extra_source_ids=schedule.source_playlist_ids or [], editable_cache={},
    )


def stage_state_change(schedule, enabled, broken_grant):
    """Stage the validated state transition and Activity entry in the caller's transaction."""
    if not enabled:
        # Enable already takes this lock in check_routine_write.
        # An old pause request must not add history after erasure.
        control = lock_control(db.session, schedule.workspace_id)
        if control.blocks_spotify:
            raise SpotifyDispatchBlocked()
        check_spotify_under_lock(db.session)
    schedule.is_enabled = enabled
    if schedule.is_enabled:
        record_enabled_routine(db.session, broken_grant)
    ActivityLogService.log(
        workspace_id=schedule.workspace_id, activity_type=ActivityType.SCHEDULE_TOGGLE,
        description=f"{'Resumed' if schedule.is_enabled else 'Paused'} routine #{schedule.id}",
        playlist_id=schedule.target_playlist_id, metadata={"schedule_id": schedule.id}, commit=False,
    )


@dataclass(frozen=True)
class ActivationEvidence:
    """Validated provider facts. The caller retains target locks through staging and commit."""

    existing: Schedule | None
    scope: dict
    policy: int | None
    due: datetime | None


class RoutineActivationService:
    @staticmethod
    def context(api, workspace, target_id):
        setup, state, error = _target_context(api, workspace, target_id)
        if error:
            return error
        capabilities = {}
        editable_cache = {}
        for job_type in JobType:
            try:
                _validate_dependencies(
                    api, workspace, target_id, state, job_type,
                    extra_source_ids=[], editable_cache=editable_cache,
                )
                capabilities[job_type] = {"available": True, "reason": None}
            except DefinitionError as exc:
                capabilities[job_type] = {"available": False, "reason": str(exc)}
            except SpotifyError as error:
                return _prerequisite_failure(error)
        return {
            "success": True, "target": setup["target"], "prerequisites": setup,
            "dependency_revision": configuration_revision(state),
            "routines": schedule_payloads(state.schedules),
            "algorithms": ShuffleRegistry.list_algorithms(), "capabilities": capabilities,
        }, 200

    @staticmethod
    def review(api, workspace, target_id, request):
        if request.get("starter_policy_version"):
            if not starter_offer_enabled():
                return starter_unavailable()
            if read_control(db.session, workspace.id).state != "active":
                return _error("workspace_paused", 409, "Resume new work before setting up this routine.")
        rebind = request.get("rebind_target", False)
        existing = None
        if rebind:
            if request["definition"] or request.get("desired_enabled") is True or request.get("create_another"):
                return _error("invalid_definition", 400, "Review only the new target for this routine.")
            existing, error = _rebind_selection(workspace.id, request)
            if error:
                return error
        setup, state, error = _target_context(api, workspace, target_id, prove_editor=True)
        if error:
            return error
        schedule_id = request.get("schedule_id")
        if not rebind:
            existing = next((row for row in state.schedules if row.id == schedule_id), None)
        if schedule_id is not None and existing is None:
            return _error("routine_not_found", 404, "This exact routine is unavailable.", "schedule_id")
        if existing:
            if request.get("expected_revision") != schedule_revision(existing):
                return _error("routine_changed", 409, "This routine changed. Review it again.", "expected_revision")
        elif request.get("expected_revision") is not None:
            return _error("invalid_definition", 400, "A new routine has no expected revision.", "expected_revision")
        if not existing and request.get("desired_enabled") is False:
            return _error("invalid_definition", 400, "Activate a new routine as enabled.", "desired_enabled")
        try:
            if existing is not None:
                check_routine_definition_edit(db.session, workspace.id, existing.id)
            name = setup["target"]["name"]
            definition = (
                _with_target(existing, target_id, name) if rebind
                else _normalize(api, workspace, target_id, request["definition"], existing, state, name)
            )
            starter = _starter_intent(api, workspace, target_id, definition, existing, request)
        except IncompletePlaylistRead as error:
            logger.warning("Routine playlist check failed (%s)", type(error).__name__)
            return _error("starter_playlist_unavailable", 503, "The playlist could not be read completely. Try again.")
        except RoutinePolicyError as exc:
            return _error(exc.code, exc.status, str(exc))
        except DefinitionError as exc:
            return _error("invalid_definition", 422, str(exc), exc.path)
        except SpotifyError as error:
            return _prerequisite_failure(error)
        revision = configuration_revision(state)
        reviewed = {**request, "definition": definition, "dependency_revision": revision}
        if starter is not None:
            reviewed["intent"] = {"starter": starter}
        binding = _intent_payload(workspace.id, target_id, reviewed)
        intent = signed_digest.issue(INTENT_PURPOSE, binding)
        if starter is not None:
            intent["starter"] = starter
        saved_playlist_ids = {source.source_playlist_id for source in state.sources if source.source_playlist_id}
        routine_only_ids = [
            playlist_id for playlist_id in definition["source_playlist_ids"]
            if playlist_id not in saved_playlist_ids
        ]
        candidates = (
            [row.id for row in state.schedules if row.job_type == definition["job_type"]]
            if not existing else []
        )
        warnings = []
        if candidates and not request.get("create_another"):
            warnings.append("Choose an exact routine or Create another routine before activation.")
        if _shows_date_notice(definition):
            warnings.append(NEWEST_FIRST_NOTICE)
        return {
            "success": True, "definition": definition,
            "resource_scope": {
                "target_id": target_id, "source_ids": [source.id for source in state.sources],
                "routine_only_source_playlist_ids": routine_only_ids,
                "collection_id": state.link.raid_playlist_id if state.link else None,
                "archive_id": state.pair.archive_playlist_id if state.pair else None,
            },
            "dependency_revision": revision,
            "schedule_revision": schedule_revision(existing) if existing else None,
            "candidate_schedule_ids": candidates,
            "warnings": warnings,
            "intent": intent,
        }, 200

    @staticmethod
    def activate(api, workspace, target_id, request):
        try:
            _validate_submitted(request["definition"], target_id)
        except DefinitionError as exc:
            return _error("invalid_definition", 422, str(exc), exc.path)
        payload_hash = _payload_hash(workspace.id, target_id, request)
        # Everyone who edits the playlist shares its locks, so an account that cannot is refused before it takes
        # one. The locked validation checks again. A replay or an unusable review is answered without Spotify.
        if (_receipt(workspace.id, request["request_key"]) is None
                and _review_error(workspace.id, target_id, request) is None):
            error = _target_access_error(api, workspace, target_id)
            if error:
                return error
        with ExitStack() as locks:
            # Existing routine definitions may be read by a running executor.
            # Acquire execution first, then configuration, so those edits
            # cannot race the executor or invert the setup lock order.
            targets = {target_id}
            if request.get("rebind_target"):
                # Match the legacy update/delete lock for a row without a target.
                targets.add(f"unbound-schedule:{request.get('schedule_id')}")
            if request.get("schedule_id") is not None or request.get("starter_policy_version"):
                for target in sorted(targets):
                    if not locks.enter_context(playlist_lock(target, timeout_s=LOCK_WAIT_S)):
                        return busy_error()
            for target in sorted(targets):
                if not locks.enter_context(playlist_configuration_lock(target, timeout_s=LOCK_WAIT_S)):
                    return busy_error()
            return RoutineActivationService._activate_locked(api, workspace, target_id, request, payload_hash)

    @staticmethod
    def _activate_locked(api, workspace, target_id, request, payload_hash):
        receipt = _receipt(workspace.id, request["request_key"])
        if receipt:
            return _replay_receipt(workspace.id, target_id, receipt, payload_hash)
        evidence = RoutineActivationService.validate_activation(api, workspace, target_id, request)
        if not isinstance(evidence, ActivationEvidence):
            return evidence
        try:
            receipt = RoutineActivationService.stage_activation(workspace, target_id, request, evidence)
            if not isinstance(receipt, RoutineActivationReceipt):
                return receipt
            db.session.commit()
        except RoutinePolicyError as exc:
            # A create on another target can accept this key while we wait for
            # the owner's last slot. Its durable receipt takes precedence.
            winner = _receipt(workspace.id, request["request_key"])
            if winner:
                return _replay_receipt(workspace.id, target_id, winner, payload_hash)
            return _error(exc.code, exc.status, str(exc))
        except SpotifyDispatchBlocked:
            db.session.rollback()
            return _error("spotify_not_connected", 409, "Reload the current Spotify connection.")
        except IntegrityError as exc:
            db.session.rollback()
            winner = _receipt(workspace.id, request["request_key"])
            if winner is None:
                logger.warning("Routine save failed (%s)", type(exc).__name__)
                return _error("activation_failed", 503, "Activation could not be saved. Try the same request key.")
            return _replay_receipt(workspace.id, target_id, winner, payload_hash)
        except Exception as exc:
            db.session.rollback()
            logger.warning("Routine save failed (%s)", type(exc).__name__)
            return _error("activation_failed", 503, "Activation could not be saved. Try the same request key.")
        if receipt.rejection_code:
            return _starter_due_elapsed()
        return _accepted_locked(workspace.id, target_id, receipt, replayed=False)

    @staticmethod
    def validate_activation(api, workspace, target_id, request):
        """Verify the signed review, current definition, resources and provider permissions under target locks."""
        error = _review_error(workspace.id, target_id, request)
        if error:
            return error
        starter = request["intent"].get("starter")
        rebind = request.get("rebind_target", False)
        setup, state, error = _target_context(api, workspace, target_id, prove_editor=True)
        if error:
            return error
        schedule_id = request.get("schedule_id")
        if rebind:
            existing, error = _rebind_selection(workspace.id, request)
            if error:
                return error
        else:
            existing = next((row for row in state.schedules if row.id == schedule_id), None)
        if schedule_id is not None and existing is None:
            return _error("routine_not_found", 404, "This exact routine is unavailable.", "schedule_id")
        if existing and schedule_revision(existing) != request.get("expected_revision"):
            return _error("routine_changed", 409, "This routine changed. Review it again.", "expected_revision")
        if getattr(existing, "starter_policy_version", None) and starter is None:
            return _error("routine_changed", 409, "This routine changed. Review it again.", "intent")
        if configuration_revision(state) != request["dependency_revision"]:
            return _error("prerequisites_changed", 409, "Playlist settings changed. Review the routine again.",
                          "dependency_revision")
        if not existing and request.get("desired_enabled") is False:
            return _error("invalid_definition", 400, "Activate a new routine as enabled.", "desired_enabled")
        try:
            definition = request["definition"]
            name = setup["target"]["name"]
            if rebind:
                if definition != _with_target(existing, target_id, name):
                    raise DefinitionError("definition", "The reviewed target or routine changed. Review again.")
            else:
                _validate_options(
                    definition["job_type"], definition["algorithm_name"], definition["algorithm_params"],
                    stored_params=existing.algorithm_params if existing else None,
                )
                expected_sources = stored_definition(existing)["source_playlist_ids"] if existing else []
                if definition["source_playlist_ids"] != expected_sources:
                    raise DefinitionError("definition.source_playlist_ids", "Routine sources changed. Review it again.")
                _validate_dependencies(
                    api, workspace, target_id, state, definition["job_type"],
                    extra_source_ids=expected_sources, editable_cache={},
                )
                if definition["target_playlist_name"] != name[:255]:
                    raise DefinitionError("definition.target_playlist_name", "The playlist name changed. Review again.")
            policy = _starter_selection(definition, existing, request.get("starter_policy_version"), rebind)
            scope = _grant_scope(workspace.spotify_connection)
            if starter is not None:
                if starter["policy_version"] != policy or starter["grant"] != fingerprint(scope):
                    return _error("routine_changed", 409, "The Spotify connection changed. Review the routine again.")
                if policy:
                    _require_viable_starter_playlist(api, workspace, target_id)
            due = datetime.fromisoformat(starter["first_due_at"]) if starter and starter["first_due_at"] else None
            if not existing:
                candidates = [row.id for row in state.schedules if row.job_type == definition["job_type"]]
                if candidates and not request.get("create_another", False):
                    return _error("existing_candidates", 409, "Choose an exact routine or Create another routine.",
                                  "create_another", candidate_schedule_ids=candidates)
        except IncompletePlaylistRead as error:
            logger.warning("Routine playlist check failed (%s)", type(error).__name__)
            return _error("starter_playlist_unavailable", 503, "The playlist could not be read completely. Try again.")
        except DefinitionError as exc:
            return _error("invalid_definition", 422, str(exc), exc.path)
        except SpotifyError as error:
            return _prerequisite_failure(error)
        return ActivationEvidence(existing, scope, policy, due)

    @staticmethod
    def stage_activation(workspace, target_id, request, evidence):
        """Stage the exact validated activation, audit entry and durable receipt. The caller owns commit."""
        payload_hash = _payload_hash(workspace.id, target_id, request)
        existing, scope, policy, due = evidence.existing, evidence.scope, evidence.policy, evidence.due
        starter = request["intent"].get("starter")
        definition = request["definition"]
        schedule_id = request.get("schedule_id")
        rebind = request.get("rebind_target", False)
        broken_grant = check_routine_write(
            workspace.id, target_id, definition["schedule_type"], definition["schedule_value"],
            existing_id=schedule_id, definition_edit=True,
        )
        # Use one acceptance time after all provider reads and admission lock waits.
        if starter is not None:
            _check_scope(workspace.id, scope)
            if read_control(db.session, workspace.id).state != "active":
                return _error("workspace_paused", 409, "Resume new work before saving this routine.")
        accepted_at = datetime.now(timezone.utc)
        # The unique key is reusable after its outcome expires. Reclaim it
        # in the same transaction for both acceptance and cutoff refusal.
        RoutineActivationReceipt.query.filter(
            RoutineActivationReceipt.accepted_at < accepted_at - RECEIPT_RETENTION,
        ).delete(synchronize_session=False)
        if due is not None and accepted_at >= due:
            receipt = RoutineActivationReceipt(
                workspace_id=workspace.id, request_key=request["request_key"], payload_hash=payload_hash,
                accepted_at=accepted_at, target_playlist_id=target_id, rejection_code="starter_due_elapsed",
                **scope,
            )
            db.session.add(receipt)
            return receipt
        if rebind:
            # The workspace lock held by check_routine_write fences this
            # write against account control changes and the local scrub.
            db.session.refresh(existing)
            if existing.target_playlist_id or schedule_revision(existing) != request["expected_revision"]:
                return _error("routine_changed", 409, "This routine changed. Review it again.", "expected_revision")
            schedule = existing
            schedule.target_playlist_id = target_id
            schedule.target_playlist_name = definition["target_playlist_name"]
            schedule.is_enabled = False
        else:
            schedule = existing or Schedule(workspace_id=workspace.id)
            for name in DEFINITION_COLUMNS:
                setattr(schedule, name, definition.get(name))
            desired = request.get("desired_enabled")
            schedule.is_enabled = desired if desired is not None else (existing.is_enabled if existing else True)
        if starter is not None:
            schedule.starter_policy_version = policy
            if due is not None or policy is None:
                schedule.starter_first_due_at = due
            if due is not None:
                schedule.definition_changed_at = accepted_at
            if not existing:
                schedule.created_at = accepted_at
        db.session.add(schedule)
        db.session.flush()
        if schedule.is_enabled:
            record_enabled_routine(db.session, broken_grant)
        now = accepted_at if starter is not None else datetime.now(timezone.utc)
        receipt = RoutineActivationReceipt(
            workspace_id=workspace.id, request_key=request["request_key"], payload_hash=payload_hash,
            accepted_at=now, schedule_id=schedule.id, schedule_created_at=schedule.created_at,
            target_playlist_id=target_id, **scope,
        )
        db.session.add(receipt)
        ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SCHEDULE_UPDATE if existing else ActivityType.SCHEDULE_CREATE,
            description=f"{'Updated' if existing else 'Activated'} routine #{schedule.id}",
            playlist_id=target_id, playlist_name=definition["target_playlist_name"],
            metadata={"schedule_id": schedule.id, "request_key": request["request_key"]}, commit=False,
        )
        return receipt

    @staticmethod
    def lookup_receipt(workspace, target_id, key):
        unresolved = {"success": True, "status": "unresolved"}
        connection = workspace.spotify_connection
        if connection is None or not workspace.user.is_active:
            return unresolved, 200
        scope = _grant_scope(connection)
        try:
            control = lock_control(db.session, workspace.id, shared=True, nowait=True)
            if control.blocks_spotify:
                return unresolved, 200
            require_retained_grant(**scope, storage=db.session, workspace_id=workspace.id)
        except (NoResultFound, SpotifyDispatchBlocked):
            return unresolved, 200
        except OperationalError as error:
            if not lock_not_available(error):
                raise
            db.session.rollback()
            return unresolved, 200
        receipt = _receipt(workspace.id, key)
        if receipt is None or receipt.target_playlist_id != target_id:
            return unresolved, 200
        if any(getattr(receipt, field) != value for field, value in scope.items()):
            return unresolved, 200
        if receipt.rejection_code is not None:
            return {"success": True, "status": "rejected", "error_code": receipt.rejection_code}, 200
        schedule = db.session.get(Schedule, receipt.schedule_id)
        current = (
            schedule is not None and schedule.workspace_id == workspace.id
            and schedule.created_at == receipt.schedule_created_at
        )
        return {
            "success": True, "status": "accepted_current" if current else "accepted_deleted",
            "schedule_id": receipt.schedule_id, "accepted_at": receipt.accepted_at.isoformat(),
        }, 200

    @staticmethod
    def set_state(api, workspace, schedule_id, request):
        schedule = Schedule.query.filter_by(id=schedule_id, workspace_id=workspace.id).first()
        if schedule is None:
            return _error("routine_not_found", 404, "This exact routine is unavailable.", "schedule_id")
        target_id = schedule.target_playlist_id
        if not target_id:
            return _error("routine_target_required", 409, "Choose a Spotify target before enabling this routine.")
        with playlist_configuration_lock(target_id, timeout_s=LOCK_WAIT_S) as acquired:
            if not acquired:
                return busy_error()
            db.session.expire_all()
            schedule = Schedule.query.filter_by(id=schedule_id, workspace_id=workspace.id).first()
            if schedule is None:
                return _error("routine_not_found", 404, "This exact routine is unavailable.", "schedule_id")
            if schedule.target_playlist_id != target_id:
                return _error("routine_changed", 409, "This routine changed. Review it again.", "expected_revision")
            if schedule_revision(schedule) != request["expected_revision"]:
                return _error("routine_changed", 409, "This routine changed. Review it again.", "expected_revision")
            broken_grant = None
            if request["desired_enabled"]:
                setup, state, error = _target_context(api, workspace, target_id)
                if error:
                    return error
                try:
                    validate_resume(api, workspace, schedule, state)
                    broken_grant = check_routine_write(
                        workspace.id, target_id, schedule.schedule_type, schedule.schedule_value,
                        existing_id=schedule_id,
                    )
                except RoutinePolicyError as exc:
                    return _error(exc.code, exc.status, str(exc))
                except DefinitionError as exc:
                    return _error("invalid_definition", 422, str(exc), exc.path)
                except SpotifyError as error:
                    return _prerequisite_failure(error)
            if schedule.is_enabled != request["desired_enabled"]:
                try:
                    stage_state_change(schedule, request["desired_enabled"], broken_grant)
                    db.session.commit()
                except SpotifyDispatchBlocked:
                    db.session.rollback()
                    return _error("spotify_not_connected", 409, "Reload the current Spotify connection.")
                except Exception as exc:
                    db.session.rollback()
                    logger.warning("Routine state save failed (%s)", type(exc).__name__)
                    return _error("state_failed", 503, "The routine state could not be saved.")
            from raccoon.scheduler import sync_schedule_registration

            sync_schedule_registration(schedule)
            db.session.expire_all()
            schedule = Schedule.query.filter_by(id=schedule_id, workspace_id=workspace.id).first()
            return {"success": True, **_schedule_payload(schedule)}, 200
