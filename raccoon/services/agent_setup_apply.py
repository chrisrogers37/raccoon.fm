"""Preview and stage one confirmed playlist setup change or routine activation.

The transport owns confirmation, single use, and the receipt transaction.
Only that boundary may pass the private JSON plan back to ``apply``.
"""

from contextlib import ExitStack
from dataclasses import dataclass
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import TypeAdapter
from sqlalchemy import text

from raccoon.enums import ActivityType, JobType
from raccoon.models.db import Schedule, db
from raccoon.schemas.playlist_setup_requests import SetupChange
from raccoon.services import agent_grants, routine_draft, routine_graph
from raccoon.services import agent_playlist_targets as targets
from raccoon.services import agent_setup_draft as draft
from raccoon.services import playlist_setup_service as setup
from raccoon.services.activity_log_service import ActivityLogService
from raccoon.services.agent_playlist_match import MatchError, confirm_owned
from raccoon.services.agent_read import ToolError, make_ref, utc_text
from raccoon.services.connection_incidents import record_enabled_routine
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.live_review_scope import drip_forced, fresh_reads
from raccoon.services.playlist_lock import _playlist_lock_key, lock_configuration_targets, playlist_lock
from raccoon.services.routine_graph_activation import GraphError, NewRoutine, accept_reviewed_graph, review_graph
from raccoon.services.routine_graph_creation import ReadEvidence, TransientGraphError, review_new
from raccoon.services.routine_policy import (
    MAX_PER_WORKSPACE,
    NEWEST_FIRST_NOTICE,
    ROUTINE_LIMITS,
    RoutinePolicyError,
    check_routine_write,
)
from raccoon.services.schedule_utils import DEFINITION_COLUMNS, serialize_timing
from raccoon.services.scheduler_service import LinkedRunUnderWay
from raccoon.services.track_lock_service import TrackLockService
from raccoon.services.workshop_commit_service import WorkshopCommitService

_CHANGES = TypeAdapter(list[SetupChange])
_ADDITIONS = ("add_playlist_source", "add_search_source")
_STALE = {"not_found", "invalid_input", "setup_prerequisites", "existing_routine", "review_changed"}


class RoutineLimit(ToolError):
    """A limit of routines is reached. A new review can't change that, so it is named and never "review_changed"."""

    def __init__(self, limit, sentence):
        super().__init__("setup_prerequisites", next_action=sentence)
        self.limit = limit


def _grant_binding(context):
    return [context.workspace_id, context.grant_id, context.generation, context.write_version]


def _connection_binding(owner, binding):
    return [owner, *binding[:-1], utc_text(binding[-1])]


def _require_write_context(context):
    if not context.write_enabled or agent_grants.SCOPE_READ not in context.scopes:
        raise ToolError("scope_denied")


def _state(context, target_id):
    return setup.read_state(context.workspace_id, target_id)


def _pins(context, target_id, position):
    if position is None:
        return []
    with fresh_reads():
        return TrackLockService.get_locks_for_playlist(context.workspace_id, target_id)


def _pin_revision(pins):
    return fingerprint(sorted([
        [row.id, row.position, row.track_uri, utc_text(row.occurrence_added_at),
         row.occurrence_snapshot_id, utc_text(row.expires_at)] for row in pins
    ]))


def _routine_arguments(raw, proposal):
    if not raw:
        return None
    if "nodes" in raw:
        return raw
    if proposal.routine["execution"]["support"] != "supported":
        raise ToolError("unsupported_change")
    # Both paths use the same new-node definition and dependency review.
    return {"trigger": raw["trigger"], "nodes": [{"id": 1, "depends_on": [], "steps": raw["steps"]}]}


def _bindings(plan):
    return {
        node["id"]: NewRoutine(plan["target_id"], create_another=plan.get("create_another", False))
        for node in plan["routine"]["nodes"]
    }


def _graph_failure(error):
    if isinstance(error, TransientGraphError):
        return ToolError("unavailable", retryable=True)
    if error.code in ROUTINE_LIMITS:
        return RoutineLimit(error.code, error.sentence)
    if error.code in {"unsupported_node", "overlapping_targets", "invalid_graph"}:
        return ToolError("unsupported_change")
    if error.code in {"workspace_unavailable", "connection_unavailable"}:
        return ToolError("unavailable")
    return ToolError("setup_prerequisites")


@dataclass(frozen=True)
class _Observation:
    digest: str
    setup_review: setup._Review | None = None
    affected_ids: tuple[int, ...] = ()
    affected_routines: tuple[dict, ...] = ()
    linked_note: str | None = None
    stopped: frozenset[int] = frozenset()
    definition: dict | None = None
    graph_digest: str | None = None
    evidence: ReadEvidence | None = None


def _effect_types(routine, change, *, adding_on):
    """Describe the setup changes this tool supports without copying web review text."""
    steps = setup._steps(routine)
    if "raid" in steps:
        if change.op in _ADDITIONS:
            yield "collect_source_added"
        elif change.op == "remove_source" or (
            change.op == "remove_routine_source" and change.playlist_id in setup._ids(routine)
        ):
            yield "collect_source_removed"
        elif change.op == "set_source_count":
            yield "collect_source_limit_changed"
        elif change.op == "unlink_collection":
            yield "collect_destination_unlinked"
        elif change.op in ("pair_archive", "replace_archive"):
            yield "archived_discoveries_excluded"
        elif change.op == "unpair_archive":
            yield "archived_discoveries_no_longer_excluded"
        elif change.op in ("link_collection", "replace_collection"):
            yield "collect_destination_changed"
    if "rotate" in steps:
        if change.op in ("pair_archive", "replace_archive"):
            yield "rotation_destination_changed"
        elif change.op == "unpair_archive":
            yield "rotation_missing_archive"
    if "drip" in steps:
        if change.op in ("link_collection", "replace_collection"):
            yield "add_collection_changed"
        elif change.op == "unlink_collection":
            yield "add_skipped_until_linked"
        elif change.op == "set_drip":
            forced = drip_forced(setup._params(routine))
            if change.drip_enabled is not None and not forced:
                yield "automatic_add_enabled" if change.drip_enabled else "automatic_add_disabled"
            if change.drip_count is not None and setup._own_drip_count(routine) is setup._SHARED_COUNT:
                yield "add_limit_changed" if adding_on or forced else "add_limit_when_enabled"


def _safe_timing(routine):
    timing = serialize_timing(SimpleNamespace(**routine))
    safe = {key: timing[key] for key in ("kind", "time", "weekday", "interval") if key in timing}
    zone = timing["timezone"]
    if isinstance(zone, str) and len(zone) <= routine_draft.ZONE_MAX_LENGTH and routine_draft._ZONE_RE.fullmatch(zone):
        try:
            safe["timezone"] = ZoneInfo(zone).key
        except ZoneInfoNotFoundError:
            pass
    return safe


def _routine_impacts(review, changes, linked_note, stopped):
    adding_on = bool((review.work["collection"] or {}).get("drip_enabled"))
    ids, details = [], []
    for ordinal, routine in enumerate(review.before["routines"], 1):
        effects = {}
        for index, change in changes:
            if routine["id"] in stopped:  # only the sentence speaks for it
                types = ["linked_see_consequences"] if linked_note else []
            else:
                types = _effect_types(routine, change, adding_on=adding_on)
            for effect in types:
                effects.setdefault(effect, []).append(index + 1)
        if effects:
            if len(details) == MAX_PER_WORKSPACE:
                raise ToolError("unsupported_change")
            ids.append(routine["id"])
            details.append({
                "ordinal": ordinal,
                "job_type": JobType(routine["job_type"]).value,
                "enabled": bool(routine["is_enabled"]),
                "timing": _safe_timing(routine),
                "effects": [{"type": effect, "change_indexes": indexes} for effect, indexes in effects.items()],
            })
    return tuple(ids), tuple(details)


def still_true(observation, *steps):
    """Whether a general line about saved runs, or about those with one of ``steps``, is still true of any routine.

    It is false for linked routines that don't simply go on. Only the linked sentence speaks for those.
    """
    return not observation.stopped or any(
        row["id"] not in observation.stopped and (not steps or set(steps) & set(setup._steps(row)))
        for row in observation.setup_review.before["routines"])


def for_other_runs(observation, line, *steps):
    """Such a line in a list, about the other routines if some have stopped, or an empty list if it is true of none."""
    if not still_true(observation, *steps):
        return []
    return [f"Other {line[0].lower()}{line[1:]}" if observation.stopped else line]


def _date_notices(routine):
    for node in routine.get("nodes", [routine]):
        steps = node["steps"]
        if len(steps) == 1 and steps[0].get("method") == "newest_first":
            return [NEWEST_FIRST_NOTICE]
    return []


def _observe(api, workspace, owner, state, pins, plan):
    target_id = plan["target_id"]
    evidence = ReadEvidence(api)
    confirm_owned(evidence, owner, target_id)
    if plan["routine"]:
        position = plan["keep_position"]
        pin_evidence = None
        if position is not None:
            if not pins:
                raise ToolError("setup_prerequisites")
            observed = WorkshopCommitService(api).read_complete(target_id, owner, require_owner=True)
            if position > len(observed.tracks) or targets._pin_check(observed, pins, position - 1) != "verified":
                raise ToolError("setup_prerequisites")
            pin_evidence = [observed.snapshot_id, _pin_revision(pins)]
        bindings = _bindings(plan)
        notices = _date_notices(plan["routine"])
        try:
            if len(bindings) == 1:
                (node_id,) = bindings
                routine = routine_graph.draft_routine_graph(plan["routine"], allow_single=True)
                entries, definitions, _ = review_new(db.session, workspace.id, evidence, routine, bindings)
                return _Observation(fingerprint([entries, pin_evidence, *notices]),
                                    definition=definitions[node_id]["definition"])
            graph = review_graph(db.session, workspace.id, plan["routine"], bindings, api=evidence)
        except GraphError as error:
            if len(bindings) == 1 and error.code == "existing_candidates":
                raise ToolError("existing_routine") from None
            raise _graph_failure(error) from None
        evidence.freeze()
        return _Observation(fingerprint([graph["digest"], pin_evidence, *notices]), graph_digest=graph["digest"],
                            evidence=evidence)

    for playlist_id in plan["owned_inputs"]:
        confirm_owned(evidence, owner, playlist_id)
    changes = _CHANGES.validate_python(plan["changes"])
    # Changing a setting on an existing collection still requires a usable link.
    if any(change.op == "set_drip" for change in changes) and not any(
        change.op in ("link_collection", "replace_collection") for change in changes
    ):
        if state.link is None:
            raise ToolError("setup_prerequisites")
        confirm_owned(evidence, owner, state.link.raid_playlist_id)
    target_name = setup._target_name(evidence, workspace, target_id)
    # The web review's metadata lookup normally permits cached source metadata.
    review_api = SimpleNamespace(
        get_playlist=lambda playlist_id: api.get_playlist(playlist_id, skip_cache=True),
        get_playlist_summary=evidence.get_playlist_summary,
    )
    ordered = setup._normalized(changes)
    review = setup._Review(review_api, workspace, target_id, target_name, state).run(ordered)
    if review.errors:
        raise ToolError("setup_prerequisites")
    linked_note, stopped = setup.linked_change(review)
    ids, details = _routine_impacts(review, ordered, linked_note, stopped)
    if plan.get("watch") and not plan["auto_schedule"]:
        # Saved sources are read by every Collect run. A plain watch does not edit legacy routine IDs.
        for before, after in zip(review.before["routines"], review.work["routines"], strict=True):
            after["source_playlist_ids"] = before["source_playlist_ids"]
    facts = [setup._revision_sections(review.work), list(zip(ids, details, strict=True)), linked_note]
    definition = None
    if plan.get("watch_timing"):
        from raccoon.services.routine_activation_service import DefinitionError, _normalize

        # Review the prospective state without writing, using the normal editor's timer and prerequisite rules.
        prospective = SimpleNamespace(link=state.link, sources=[
            SimpleNamespace(**source) for source in review.work["sources"]
        ])
        try:
            definition = _normalize(
                evidence, workspace, target_id, {"job_type": JobType.RAID, "timing": plan["watch_timing"]},
                None, prospective, target_name,
            )
        except DefinitionError as error:
            code = "invalid_input" if error.path.startswith("definition.timing") else "setup_prerequisites"
            raise ToolError(code) from None
        facts.append(definition)
    return _Observation(
        fingerprint(facts), setup_review=review, affected_ids=ids, affected_routines=details, definition=definition,
        linked_note=linked_note, stopped=stopped,
    )


def _guarded(context, workspace, owner, binding, state, pins, plan, *, stale=False):
    try:
        return targets.guarded_read(
            context, workspace, binding,
            lambda api: _observe(api, workspace, owner, state, pins, plan), write=True,
        )
    except agent_grants.AgentAuthError as error:
        raise ToolError("scope_denied" if error.kind == "scope" else "not_found") from None
    except ToolError as error:
        if stale and error.code in _STALE and not isinstance(error, RoutineLimit):
            raise ToolError("review_changed") from None
        raise


def _safe_summary(playlist_ref, proposal, observation, *, create_another):
    public = {"status": "preview", "playlist_ref": playlist_ref, "spotify_write_now": False}
    if proposal.routine:
        routine = proposal.routine
        public["routine"] = {key: routine[key] for key in
                             ("trigger", "steps", "nodes", "prerequisites", "release_rule") if key in routine}
        if create_another:
            public["create_another"] = True
            public["consequences"] = ["Confirmation creates and enables a separate routine in raccoon.fm."]
        else:
            public["consequences"] = ["Confirmation saves and enables this recurring work in raccoon.fm."]
        public["consequences"].extend(_date_notices(routine))
        if len(routine.get("nodes", [])) > 1:
            public["consequences"].extend([
                "Each downstream routine waits for all its upstream routines to verify success in the same run.",
                "Later setup or routine edits may require the graph to be reviewed again.",
            ])
        if proposal.pin:
            public["pin"] = {**proposal.pin, "verified": True}
            public["consequences"].append(
                "The existing pin stays in place at activation. Future shuffles honor active pins."
            )
            if "check_drip_enabled" in routine["prerequisites"]:
                public["consequences"].append("Adding tracks at the front can shift the pinned copy's position.")
        return public

    review = observation.setup_review
    collection = review.work["collection"]
    public.update({
        "changes": [
            {**{key: item[key] for key in ("op", "enabled", "playlist_ref", "source_ref") if key in item},
             "index": index,
             **({"count": setup.NEW_SOURCE_RAID_COUNT} if item["op"] in _ADDITIONS
                else {"count": item["count"]} if "count" in item else {})}
            for index, item in enumerate(proposal.items, 1)
        ],
        "saved_source_count": len(review.work["sources"]),
        "collection_linked": collection is not None,
        "automatic_add": bool(collection and collection["drip_enabled"]),
        "automatic_add_count": collection["drip_count"] if collection else None,
        "affected_routine_count": len(observation.affected_ids),
        "affected_routine_ordinals": [row["ordinal"] for row in observation.affected_routines],
        "affected_routines": list(observation.affected_routines),
        "consequences": [
            " ".join(["Confirmation saves playlist settings.", *for_other_runs(
                observation, "Saved routines may use the new settings on future runs.")]),
            *([observation.linked_note] if observation.linked_note else []),
        ],
    })
    return public


def prepare(context, args):
    """Return (private JSON plan, model-safe review) without staging a confirmed change."""
    _require_write_context(context)
    if not isinstance(args, dict):
        raise ToolError("invalid_input")
    draft_args = dict(args)
    create_another = draft_args.pop("create_another", False)
    if type(create_another) is not bool:
        raise ToolError("invalid_input")
    try:
        playlist_ref, proposal = draft.parse_arguments(draft_args)
    except (KeyError, TypeError, ValueError, MatchError):
        raise ToolError("invalid_input") from None

    raw = args.get("routine")
    if (
        (proposal.items and (raw or proposal.pin))
        or (proposal.pin and (not raw or proposal.pin["action"] != "keep"))
    ):
        raise ToolError("unsupported_change")
    if not (proposal.items or raw):
        raise ToolError("invalid_input")
    routine = _routine_arguments(raw, proposal)
    if "create_another" in args and (routine is None or len(routine["nodes"]) != 1):
        raise ToolError("invalid_input")
    if proposal.pin and "shuffle" not in {
        step["action"] for node in routine["nodes"] for step in node["steps"]
    }:
        raise ToolError("unsupported_change")

    workspace, owner, binding = targets.current_binding(context)
    target_id = targets.open_reference(context, binding, playlist_ref)
    state = _state(context, target_id)
    revision = setup.configuration_revision(state)
    try:
        changes = proposal.resolve(state, lambda ref, role: targets.open_reference(context, binding, ref, role=role))
    except (KeyError, TypeError, ValueError, MatchError):
        raise ToolError("invalid_input") from None
    if any(
        item["op"] in _ADDITIONS and item.get("count", setup.NEW_SOURCE_RAID_COUNT) != setup.NEW_SOURCE_RAID_COUNT
        for item in proposal.items
    ):
        raise ToolError("unsupported_change")
    position = proposal.pin["position"] if proposal.pin else None
    plan = {
        "version": 1, "grant": _grant_binding(context), "connection": _connection_binding(owner, binding),
        "target_id": target_id, "revision": revision, "routine": routine, "keep_position": position,
        "create_another": create_another,
        "changes": [change.model_dump(mode="json") for change in changes],
        "owned_inputs": sorted({change.playlist_id for change, item in zip(changes, proposal.items, strict=True)
                                if "playlist_ref" in item}),
    }
    pins = _pins(context, target_id, position)
    pin_revision = _pin_revision(pins)
    observation = _guarded(context, workspace, owner, binding, state, pins, plan)
    _check_local(context, plan, pin_revision)
    return {**plan, "digest": observation.digest}, _safe_summary(
        playlist_ref, proposal, observation, create_another=create_another,
    )


def _check_local(context, plan, pin_revision):
    state = _state(context, plan["target_id"])
    if (setup.configuration_revision(state) != plan["revision"]
            or _pin_revision(_pins(context, plan["target_id"], plan["keep_position"])) != pin_revision):
        raise ToolError("review_changed")
    return state


def _stage_setup(state, observation):
    review = observation.setup_review
    try:
        setup._apply(state, review)
    except LinkedRunUnderWay as error:
        raise ToolError("playlist_busy", retryable=True, next_action=str(error)) from None
    except RoutinePolicyError:
        raise ToolError("setup_prerequisites") from None
    ActivityLogService.log(
        workspace_id=state.workspace_id, activity_type=ActivityType.PLAYLIST_SETUP_SAVE,
        description="Saved playlist settings from a confirmed agent preview",
        playlist_id=state.target_id, playlist_name=review.target_name,
        metadata={"changes": [entry["summary"] for entry in review.entries],
                  "affected_schedule_ids": list(observation.affected_ids)},
        commit=False,
    )
    return {"status": "applied", "changes": len(review.entries), "affected_routines": len(observation.affected_ids)}


def _stage_standalone(context, definition, *, workspace, request_key, reviewed_digest):
    """Stage a normal Schedule so the web editor and ordinary cadence keep working."""
    try:
        broken_grant = check_routine_write(
            context.workspace_id, definition["target_playlist_id"], definition["schedule_type"],
            definition["schedule_value"],
        )
    except RoutinePolicyError as error:
        if error.code in ROUTINE_LIMITS:
            raise RoutineLimit(error.code, str(error)) from None
        raise ToolError("setup_prerequisites") from None
    schedule = Schedule(
        workspace_id=context.workspace_id, is_enabled=True,
        **{column: definition.get(column) for column in DEFINITION_COLUMNS},
    )
    db.session.add(schedule)
    db.session.flush()
    record_enabled_routine(db.session, broken_grant)
    ActivityLogService.log(
        workspace_id=context.workspace_id, activity_type=ActivityType.SCHEDULE_CREATE,
        description="Activated a routine from a confirmed agent preview",
        playlist_id=schedule.target_playlist_id, playlist_name=schedule.target_playlist_name,
        metadata={"schedule_id": schedule.id}, commit=False,
    )
    from raccoon.services.owner.activation import record_standalone

    record_standalone(context, request_key, workspace, schedule, reviewed_digest)
    return {"status": "activated", "routine_ref": make_ref("routine", context.workspace_id, schedule.id),
            "routines": 1, "accepted_at": utc_text(schedule.created_at)}


def _lock_setup_execution(locks, target_id):
    """Share the worker's execution key and keep it through the PostgreSQL receipt commit."""
    if db.session.get_bind().dialect.name == "postgresql":
        return db.session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _playlist_lock_key(target_id)})
    return locks.enter_context(playlist_lock(target_id, timeout_s=0))


def apply(context, private_dict, request_key, *, prior_receipt=None):
    """Recheck and stage the confirmed change in db.session. Caller commits or rolls back.

    No workspace lifecycle lock may be held on entry: fresh Spotify reads run
    before taking it. On PostgreSQL the target and grant locks last through
    caller commit, so the transport can check and consume the preview there.
    """
    _require_write_context(context)
    if not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 128:
        raise ToolError("invalid_input")
    plan = private_dict
    if not isinstance(plan, dict) or plan.get("version") != 1 or plan.get("grant") != _grant_binding(context):
        raise ToolError("review_changed")

    with ExitStack() as locks:
        target_id = plan["target_id"]
        if not plan["routine"] and not _lock_setup_execution(locks, target_id):
            raise ToolError("unavailable", retryable=True)
        if not lock_configuration_targets(locks, [target_id], session=db.session):
            raise ToolError("unavailable", retryable=True)
        try:
            workspace, owner, binding = targets.current_binding(context)
        except ToolError:
            raise ToolError("review_changed") from None
        if _connection_binding(owner, binding) != plan["connection"]:
            raise ToolError("review_changed")
        state = _state(context, plan["target_id"])
        if setup.configuration_revision(state) != plan["revision"]:
            if prior_receipt is not None:
                # A concurrent successful confirmation itself changes the reviewed setup.
                agent_grants.require_write(db.session, context)
                previous = prior_receipt()
                if previous is not None:
                    return previous
            raise ToolError("review_changed")
        pins = _pins(context, plan["target_id"], plan["keep_position"])
        pin_revision = _pin_revision(pins)
        observation = _guarded(context, workspace, owner, binding, state, pins, plan, stale=True)
        if prior_receipt is not None:
            previous = prior_receipt()
            if previous is not None:
                return previous
        current = _check_local(context, plan, pin_revision)
        if observation.digest != plan["digest"]:
            raise ToolError("review_changed")
        if not plan["routine"]:
            receipt = (_stage_setup(current, observation) if observation.setup_review.entries else
                       {"status": "applied", "changes": 0, "affected_routines": 0})
            if observation.definition is not None:
                activation = _stage_standalone(
                    context, observation.definition, workspace=workspace, request_key=request_key,
                    reviewed_digest=observation.digest,
                )
                receipt.update(activation)
            return receipt
        if observation.definition is not None:
            return _stage_standalone(context, observation.definition, workspace=workspace, request_key=request_key,
                                     reviewed_digest=observation.digest)
        from raccoon.services.owner.activation import activation_key

        try:
            graph = accept_reviewed_graph(
                db.session, context.workspace_id, plan["routine"], _bindings(plan), api=observation.evidence,
                request_key=activation_key(context, request_key, workspace),
                approved_digest=observation.graph_digest, now=agent_grants.utcnow(),
            )
        except GraphError as error:
            if error.code in ("review_changed", "request_conflict"):
                raise ToolError("review_changed") from None
            raise _graph_failure(error) from None
        return {"status": "activated", "graph_ref": make_ref("graph", context.workspace_id, graph.id),
                "routines": len(plan["routine"]["nodes"]), "accepted_at": utc_text(graph.accepted_at)}
