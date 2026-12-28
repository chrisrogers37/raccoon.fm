"""New-routine nodes of a routine graph: read-only review, then staged creation in the caller's transaction.

Review reuses ``RoutineActivationService.review`` per new node (real target editability, dependency and
option checks) and discards its signed intent: the graph digest binds the normalized definition, the
dependency revision, the private selection, the existing candidates and the creation intent instead, so
it is stable and holds no generated ID. Staging reuses the activation write helpers but never commits.
"""

import logging
from collections import Counter
from copy import deepcopy

from raccoon.enums import ActivityType
from raccoon.models.db import Schedule, Workspace, db
from raccoon.services.activity_log_service import ActivityLogService
from raccoon.services.connection_incidents import record_enabled_routine
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.commands.routine_capture import capture_proposed
from raccoon.services.playlist_service import PlaylistAccessError, PlaylistService
from raccoon.services.routine_activation_service import RoutineActivationService
from raccoon.services.routine_graph_activation import (
    _CAPTURE_ERRORS,
    GraphError,
    _definition,
    _frozen,
    _member,
    _plan_nodes,
    _value,
)
from raccoon.services.routine_policy import RoutinePolicyError, check_capacity, check_routine_write, check_timing
from raccoon.services.schedule_utils import DEFINITION_COLUMNS
from raccoon.spotify.exceptions import (
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyReadRejectedError,
    spotify_failure_of,
)

logger = logging.getLogger(__name__)
SELECTION_PURPOSE = "shuffify.routine.graph.new-selection.v1"
REVIEW_KEY = "graph-review"  # only labels the discarded per-node review; never stored
_REFUSALS = {
    "invalid_definition": "new_routine_invalid",
    "playlist_not_found": "target_unavailable",
    "access_denied": "target_unavailable",
}
_PERMANENT = (SpotifyNotFoundError, SpotifyForbiddenError, SpotifyReadRejectedError, PlaylistAccessError)


class TransientGraphError(GraphError):
    """A provider read failed for a reason that may pass: the caller may retry. Carries only a safe code."""


class ReadEvidence:
    """Request-local, read-only provider evidence: ``get_*`` reads are recorded once, then replayed offline.

    Recording happens before the workspace lock, so a real Spotify read never waits on it. After ``freeze()``
    the same review reads only this evidence: a read it never saw means the local definitions changed since,
    which is ``review_changed``. Nothing else is callable, and nothing is kept past the request.
    """

    def __init__(self, api):
        self._api, self._seen, self._frozen = api, {}, False

    def freeze(self):
        self._frozen = True

    def __getattr__(self, name):
        if name.startswith("_") or not name.startswith("get_"):
            raise AttributeError(name)  # only reads exist on this object
        target = getattr(self._api, name)

        def read(*args, **kwargs):
            key = (name, repr(args), repr(sorted(kwargs.items())))
            if key not in self._seen:
                if self._frozen:
                    raise GraphError("review_changed")
                try:
                    self._seen[key] = (True, target(*args, **kwargs))
                except Exception as error:
                    self._seen[key] = (False, error)
            ok, value = self._seen[key]
            if not ok:
                raise value
            return deepcopy(value)

        return read


def _failed_read(error, code):
    """A permanent refusal for true absence or denial, otherwise a retryable one. Never keeps the cause."""
    if isinstance(error, _PERMANENT) or spotify_failure_of(error) is not None:
        return GraphError(code)
    if not isinstance(error, GraphError):  # a review that changed since is no failure
        logger.warning("Linked routine review failed (%s)", type(error).__name__)
    return TransientGraphError(code)


def _reviewed(workspace, api, selection, wanted):
    request = {"request_key": REVIEW_KEY, "definition": deepcopy(wanted), "create_another": selection.create_another}
    try:
        payload, status = RoutineActivationService.review(api, workspace, selection.target_id, request)
    except Exception as error:  # provider and registered failures carry no safe detail for a graph refusal
        raise _failed_read(error, "prerequisites_unavailable") from None
    if status == 503 and payload.get("error_code") == "prerequisites_unavailable":
        raise TransientGraphError("prerequisites_unavailable")
    if status != 200:
        raise GraphError(_REFUSALS.get(payload.get("error_code"), "prerequisites_unavailable"))
    definition = payload["definition"]
    exact = (
        definition["job_type"] == wanted["job_type"] and definition["algorithm_name"] == wanted["algorithm_name"]
        and definition["algorithm_params"] == wanted["algorithm_params"] and definition["source_playlist_ids"] == []
    )
    if not exact:  # no silent substitution of what was proposed
        raise GraphError("schedule_mismatch")
    try:
        check_timing(_value(definition["schedule_type"]), definition["schedule_value"])
    except RoutinePolicyError as error:
        raise GraphError(error.code) from None
    return payload


def _check_archive(api, workspace, steps, frozen):
    """A Collect job reads its paired archive to exclude tracks: it must exist and be readable (fresh, no write)."""
    archive = (frozen.get("pair") or {}).get("archive_playlist_id")
    if not archive or "collect" not in {step["action"] for step in steps}:
        return
    try:
        # The executor reads it as owner or collaborative; item reads alone also admit listed collaborators.
        PlaylistService(api).validate_user_can_edit(
            archive, workspace.spotify_connection.spotify_id, lean=True)
        api.get_playlist_items_raw(archive, fields="total", limit=1)
    except Exception as error:  # nothing safe to tell the caller; only a passing failure is retryable
        raise _failed_read(error, "archive_unavailable") from None


def review_new(storage, workspace_id, api, plan, new):
    """``(public entries, private definitions, reserved targets)`` for the new nodes; writes nothing."""
    if api is None:
        raise GraphError("api_required")
    workspace = storage.get(Workspace, workspace_id)
    if workspace is None:
        raise GraphError("workspace_unavailable")
    try:
        check_capacity(storage, workspace_id, [selection.target_id for selection in new.values()])
    except RoutinePolicyError as error:
        raise GraphError(error.code, str(error)) from None
    nodes = _plan_nodes(plan)
    entries, private, targets, groups = [], {}, {}, Counter()
    for node_id in sorted(new):
        selection = new[node_id]
        wanted = _definition(plan, nodes[node_id])
        payload = _reviewed(workspace, api, selection, wanted)
        definition = payload["definition"]
        if payload["candidate_schedule_ids"] and not selection.create_another:
            raise GraphError("existing_candidates")
        try:
            command = capture_proposed(storage, workspace_id, definition)
        except _CAPTURE_ERRORS:
            raise GraphError("schedule_unusable") from None
        frozen, reserved = _frozen(command, nodes[node_id]["steps"])
        _check_archive(api, workspace, nodes[node_id]["steps"], frozen)
        groups[(selection.target_id, definition["job_type"])] += 1
        targets[node_id] = reserved
        private[node_id] = {"definition": definition, "steps": nodes[node_id]["steps"]}
        entries.append({
            "node_id": node_id, "job_type": definition["job_type"],
            "dependency_revision": payload["dependency_revision"],
            "candidate_schedule_ids": list(payload["candidate_schedule_ids"]),
            "create_another": selection.create_another,
            "selection": fingerprint({
                "purpose": SELECTION_PURPOSE, "workspace_id": workspace_id, "node_id": node_id,
                "target_id": selection.target_id, "create_another": selection.create_another,
            }),
            "definition": fingerprint(definition), "config": fingerprint(frozen),
        })
    for node_id in sorted(new):  # two new routines of one target and type need explicit intent each
        key = (new[node_id].target_id, private[node_id]["definition"]["job_type"])
        if groups[key] > 1 and not new[node_id].create_another:
            raise GraphError("existing_candidates")
    return entries, private, targets


def stage_new(storage, workspace_id, private):
    """Stage and flush enabled rows for the new nodes: ``{node_id: (member, schedule_id)}``.

    Never commits: the caller owns the transaction, its sorted configuration locks and the rollback.
    """
    created = {}
    for node_id in sorted(private):
        definition = private[node_id]["definition"]
        try:
            broken_grant = check_routine_write(
                workspace_id, definition["target_playlist_id"], _value(definition["schedule_type"]),
                definition["schedule_value"],
            )
        except RoutinePolicyError as error:
            raise GraphError(error.code, str(error)) from None
        schedule = Schedule(workspace_id=workspace_id)
        for name in DEFINITION_COLUMNS:
            setattr(schedule, name, definition.get(name))
        schedule.is_enabled = True
        db.session.add(schedule)
        db.session.flush()
        db.session.refresh(schedule)
        record_enabled_routine(db.session, broken_grant)
        ActivityLogService.log(
            workspace_id=workspace_id, activity_type=ActivityType.SCHEDULE_CREATE,
            description=f"Activated routine #{schedule.id} in a graph",
            playlist_id=definition["target_playlist_id"], playlist_name=definition["target_playlist_name"],
            metadata={"schedule_id": schedule.id}, commit=False,
        )
        member, _ = _member(storage, workspace_id, schedule, node_id, private[node_id]["steps"])
        created[node_id] = (member, schedule.id)
    return created
