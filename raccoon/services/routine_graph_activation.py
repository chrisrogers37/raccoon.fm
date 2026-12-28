"""Internal, server-side reviewed activation of a routine graph over already saved schedules.

``review_graph`` is read-only and builds an owner-private review. ``accept_reviewed_graph``
consumes an approval that a future trusted boundary already verified with the owner; the
digest is only optimistic concurrency, never authorization, so nothing here may be wired
straight to a request. Membership itself permanently suppresses a member's independent
timer: no schedule is disabled or otherwise edited. The caller owns the transaction.
"""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace

from flask import has_app_context
from pydantic import ValidationError
from sqlalchemy import select

from raccoon.enums import ConnectionStatus, ScheduleType
from raccoon.models.db import Schedule, SpotifyConnection, db
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember
from raccoon.schemas.playlist_setup_requests import RAID_COUNT_RANGE, is_playlist_id
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.live_review_scope import InvalidSettings, ReviewChanged
from raccoon.services.operations.commands.routine_capture import (
    CaptureNotFound,
    CaptureRejected,
    capture_schedule,
)
from raccoon.services.routine_draft import NEWEST_FIRST, InvalidRoutineDraft, routine_definition, trigger_input
from raccoon.services.routine_graph import draft_routine_graph
from raccoon.services.schedule_utils import NAMED_WEEKDAYS, normalize_timing, schedule_revision, serialize_timing
from raccoon.services.workspace_control import lock_control, read_control, require_current_grant
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked

PURPOSE = "shuffify.routine.graph.activation.v1"
BINDINGS_PURPOSE = "shuffify.routine.graph.bindings.v1"
BINDINGS_KEY = "bindings_fingerprint"
_CAPTURE_ERRORS = (CaptureNotFound, CaptureRejected, InvalidSettings, ReviewChanged, ValidationError, ValueError)


class GraphError(ValueError):
    """A refusal with a short, safe code and, for a limit, its sentence; never carries provider or user data."""

    def __init__(self, code, sentence=None):
        self.code = code
        self.sentence = sentence
        super().__init__(code)


@dataclass(frozen=True)
class NewRoutine:
    """Private selection of a routine to create for a node; never part of a plan, digest input or log."""

    target_id: str
    create_another: bool = False


def _positive(value):
    return type(value) is int and value >= 1


def _text(value, code="invalid_request"):
    if not isinstance(value, str) or not value:
        raise GraphError(code)
    return value


def _value(item):
    return str(getattr(item, "value", item))


def _lineage(nodes):
    """``{node: ancestors}`` for a plan's ``{node: depends_on}`` (already validated acyclic)."""
    ancestors = {}

    def collect(node):
        if node not in ancestors:
            found = set()
            for parent in nodes[node]:
                found |= {parent} | collect(parent)
            ancestors[node] = found
        return ancestors[node]

    for node in nodes:
        collect(node)
    return ancestors


def _arguments(plan, node):
    """The draft arguments for one node, rebuilt from a normalized plan."""
    trigger = trigger_input(plan["trigger"])
    steps = [{key: step[key] for key in ("action", "count", "method") if key in step} for step in node["steps"]]
    return {"trigger": trigger, "steps": steps}


def _timing(definition):
    try:
        return normalize_timing(definition["timing"])
    except (TypeError, ValueError):
        raise GraphError("invalid_graph") from None


def _simple_clock(kind, value, advanced):
    """``(kind, time, weekday)`` of a plain daily or weekly cron, else None. Only legacy numeric 0 is read as mon.

    Numeric 1-6 run under a different DST rule than named days (routine_policy.uses_advanced_cron), so they never match.
    """
    parts = str(value).split()
    if _value(kind) != "cron" or len(parts) != 5:
        return None
    if parts[4] == "0":
        parts[4] = NAMED_WEEKDAYS[0]
    shown = serialize_timing(SimpleNamespace(
        schedule_type=ScheduleType.CRON, schedule_value=" ".join(parts), advanced_cron=advanced, timezone=None,
    ))
    if shown["kind"] not in ("daily", "weekly"):
        return None
    return shown["kind"], shown["time"], shown.get("weekday")


def _same_timing(saved, wanted):
    if saved == wanted:
        return True
    (kind, value, zone, advanced), (want_kind, want_value, want_zone, want_advanced) = saved, wanted
    clock = _simple_clock(kind, value, advanced)
    return (
        clock is not None and zone == want_zone and advanced == want_advanced
        and clock == _simple_clock(want_kind, want_value, want_advanced)
    )


def _check_definition(schedule, definition, timing=None):
    """Exact match: nothing saved may be ignored by the graph and nothing proposed may be dropped."""
    saved = (
        _value(schedule.job_type), schedule.algorithm_name, schedule.algorithm_params or {},
        schedule.source_playlist_ids or [],
    )
    if saved != (definition["job_type"], definition["algorithm_name"], definition["algorithm_params"], []):
        raise GraphError("schedule_mismatch")
    if timing is not None:
        saved = (
            _value(schedule.schedule_type), schedule.schedule_value, schedule.timezone, bool(schedule.advanced_cron),
        )
        wanted = (
            _value(timing["schedule_type"]), timing["schedule_value"], timing["timezone"],
            bool(timing.get("advanced_cron")),
        )
        if not _same_timing(saved, wanted):
            raise GraphError("anchor_timing_mismatch")


_SOURCE_FIELDS = ("id", "source_type", "source_playlist_id", "search_query", "raid_count", "source_url")


def _pick(row, names):
    return {name: getattr(row, name) for name in names} if row is not None else None


def _usable_source(source):
    """The Collect executor's own source rules, so an approved graph cannot fail on a saved source."""
    kind, count = source.source_type, source.raid_count
    text = source.search_query if kind == "search_query" else source.source_playlist_id
    return (
        kind in {"own", "external", "search_query"}
        and type(count) is int and RAID_COUNT_RANGE[0] <= count <= RAID_COUNT_RANGE[1]
        and (source.id is None or (type(source.id) is int and source.id >= 1))
        and isinstance(text, str) and bool(text.strip())
    )


def _captured(storage, workspace_id, schedule, steps):
    """Frozen target configuration of one schedule, without pins, pending tracks or provider data."""
    try:
        command = capture_schedule(storage, workspace_id, schedule.id, triggered_by="scheduler")
    except _CAPTURE_ERRORS:
        raise GraphError("schedule_unusable") from None
    return _frozen(command, steps)


def _frozen(command, steps):
    """The frozen configuration and reserved targets of a captured (or proposed) command."""
    config, actions = command.config, {step["action"] for step in steps}
    if "collect" in actions:
        if not config.sources:
            raise GraphError("sources_required")
        if not all(_usable_source(source) for source in config.sources):
            raise GraphError("schedule_unusable")
    if "add" in actions and (config.link is None or not config.link.drip_enabled):
        raise GraphError("collection_required")
    link, pair = config.link, config.pair
    frozen = {
        "target": command.playlist_id,
        "reserved_targets": list(command.reserved_targets),
        "link": _pick(link, ("id", "raid_playlist_id", "drip_enabled", "drip_count")),
        "pair": _pick(pair, ("id", "archive_playlist_id")),
        "sources": [_pick(s, _SOURCE_FIELDS) for s in config.sources],
    }
    return frozen, list(command.reserved_targets)


def _approval(schedule, frozen, *, enabled=None):
    """The fingerprint an approval stores for one member, and every start of it is compared with."""
    return fingerprint({"schedule": schedule_revision(schedule, enabled=enabled), "config": frozen})


def _member(storage, workspace_id, schedule, node_id, steps):
    frozen, targets = _captured(storage, workspace_id, schedule, steps)
    return {
        "node_id": node_id,
        "schedule_id": schedule.id,
        "schedule_created_at": schedule.created_at.astimezone(timezone.utc).isoformat(),
        "revision": _approval(schedule, frozen),
        "config": frozen,
    }, targets


def _connection(storage, workspace_id):
    control = read_control(storage, workspace_id)
    if control.state != "active":
        raise GraphError("workspace_unavailable")
    row = storage.execute(select(
        SpotifyConnection.id, SpotifyConnection.credential_generation, SpotifyConnection.control_generation,
        SpotifyConnection.status,
    ).where(SpotifyConnection.workspace_id == workspace_id)).one_or_none()
    if row is None or row.status != ConnectionStatus.OK:
        raise GraphError("connection_unavailable")
    try:
        require_current_grant(
            row.id, row.credential_generation, row.control_generation, storage=storage, workspace_id=workspace_id,
        )
    except SpotifyDispatchBlocked:
        raise GraphError("connection_unavailable") from None
    return {"id": row.id, "credential_generation": row.credential_generation,
            "control_generation": row.control_generation}, control.generation


def _load(storage, workspace_id, ids):
    rows = storage.execute(
        select(Schedule).where(Schedule.id.in_(ids), Schedule.workspace_id == workspace_id).order_by(Schedule.id)
        .execution_options(populate_existing=True)
    ).scalars().all()
    if len(rows) != len(ids):  # missing or another workspace's: indistinguishable
        raise GraphError("schedule_unavailable")
    return {row.id: row for row in rows}


def _eligible(schedule):
    if not schedule.is_enabled:
        raise GraphError("schedule_paused")
    if schedule.starter_policy_version is not None:
        raise GraphError("schedule_is_starter")


def _plan_nodes(plan):
    return {node["id"]: node for node in plan["nodes"]}


def _members(storage, workspace_id, plan, schedules, saved):
    """Per-node frozen members of the saved nodes, and the targets each reserves."""
    nodes = _plan_nodes(plan)
    members, reserved = {}, {}
    for node_id in sorted(saved):
        schedule = schedules[saved[node_id]]
        _eligible(schedule)
        definition = _definition(plan, nodes[node_id])
        _check_definition(schedule, definition)
        members[node_id], reserved[node_id] = _member(storage, workspace_id, schedule, node_id, nodes[node_id]["steps"])
    return members, reserved


def _check_overlap(plan, reserved):
    """Refuse unordered nodes that would touch the same resource."""
    nodes = _plan_nodes(plan)
    ancestors = _lineage({node_id: node["depends_on"] for node_id, node in nodes.items()})
    for left in nodes:
        for right in nodes:
            ordered = left in ancestors[right] or right in ancestors[left]
            if left < right and not ordered and set(reserved[left]) & set(reserved[right]):
                raise GraphError("overlapping_targets")


def _definition(plan, node):
    try:
        return routine_definition(_arguments(plan, node))
    except InvalidRoutineDraft:
        raise GraphError("unsupported_node") from None


def _selection(value):
    if type(value) is NewRoutine:
        if type(value.create_another) is not bool or not is_playlist_id(value.target_id):
            raise GraphError("invalid_bindings")
        return True
    return _positive(value)


def _bindings(plan, bindings):
    nodes = {node["id"] for node in plan["nodes"]}
    if not isinstance(bindings, dict) or set(bindings) != nodes:
        raise GraphError("invalid_bindings")
    if not all(type(key) is int and _selection(value) for key, value in bindings.items()):
        raise GraphError("invalid_bindings")
    saved = _saved(bindings)
    if len(set(saved.values())) != len(saved):
        raise GraphError("invalid_bindings")
    if len(nodes) == 1 and len(saved) == 1:  # a lone node is only for a new routine
        raise GraphError("invalid_graph")
    return dict(bindings)


def _saved(bindings):
    return {node: value for node, value in bindings.items() if type(value) is not NewRoutine}


def _new(bindings):
    return {node: value for node, value in bindings.items() if type(value) is NewRoutine}


def _plan(arguments):
    try:
        return draft_routine_graph(arguments, allow_single=True)
    except InvalidRoutineDraft:
        raise GraphError("invalid_graph") from None


def _anchor_node(plan):
    return min(node["id"] for node in plan["nodes"] if not node["depends_on"])


def _check_anchor(plan, schedules, bindings):
    node = _plan_nodes(plan)[_anchor_node(plan)]
    definition = _definition(plan, node)
    _check_definition(schedules[bindings[node["id"]]], definition, _timing(definition))


def _require_flask_session(storage):
    """New selections stage through ``db.session``; any other session would lock, then deadlock on it."""
    try:
        same = has_app_context() and (storage is db.session or storage is db.session())
    except Exception:
        same = False
    if not same:
        raise GraphError("session_unsupported")


def _review(storage, workspace_id, arguments, bindings, api):
    """The review and its private data (new nodes' normalized definitions); read-only."""
    if not _positive(workspace_id):
        raise GraphError("invalid_request")
    plan = _plan(arguments)
    bindings = _bindings(plan, bindings)
    saved, new = _saved(bindings), _new(bindings)
    if new:
        _require_flask_session(storage)
    connection, control_generation = _connection(storage, workspace_id)
    schedules = _load(storage, workspace_id, sorted(saved.values())) if saved else {}
    linked = storage.scalar(select(RoutineGraphMember.schedule_id).where(
        RoutineGraphMember.schedule_id.in_(list(schedules))).limit(1)) if saved else None
    if linked is not None:
        raise GraphError("schedule_linked")
    anchor_node = _anchor_node(plan)
    if anchor_node in saved:
        _check_anchor(plan, schedules, saved)
    members, reserved = _members(storage, workspace_id, plan, schedules, saved)
    created, private = [], {}
    if new:
        from raccoon.services.routine_graph_creation import review_new

        created, private, targets = review_new(storage, workspace_id, api, plan, new)
        reserved.update(targets)
    _check_overlap(plan, reserved)
    replaced = [
        {
            "node_id": node_id, "schedule_id": saved[node_id],
            "cadence": {
                "schedule_type": _value(schedules[saved[node_id]].schedule_type),
                "schedule_value": schedules[saved[node_id]].schedule_value,
                "timezone": schedules[saved[node_id]].timezone,
            },
            "suppressed_when": "membership_confirmed",
        }
        for node_id in sorted(members) if node_id != anchor_node
    ]
    body = {
        "purpose": PURPOSE,
        "workspace_id": workspace_id,
        "plan": plan,
        "anchor_id": saved.get(anchor_node),  # None while the anchor is still to be created
        "members": [members[node_id] for node_id in sorted(members)],
        "replaced_timers": replaced,
        "connection": connection,
        "control_generation": control_generation,
        **({"new_nodes": created} if created else {}),
    }
    return {**body, "digest": fingerprint(body)}, private


def review_graph(storage, workspace_id, arguments, bindings, *, api=None):
    """Read-only, owner-private review of linking saved schedules, and creating new ones, in one graph.

    ``api`` is the server-provided setup API; it is required only for nodes bound to ``NewRoutine``.
    """
    return _review(storage, workspace_id, arguments, bindings, api)[0]


def _binding_repr(value):
    if type(value) is NewRoutine:
        return {"new": value.target_id, "create_another": value.create_another}
    return value


def _bindings_fingerprint(workspace_id, bindings):
    return fingerprint({
        "purpose": BINDINGS_PURPOSE, "workspace_id": workspace_id,
        "bindings": [[node, _binding_repr(bindings[node])] for node in sorted(bindings)],
    })


def _stored_plan(plan, workspace_id, bindings):
    """The immutable plan plus a one-way fingerprint of the private bindings; nodes stay intact."""
    return {**plan, BINDINGS_KEY: _bindings_fingerprint(workspace_id, bindings)}


def _same_graph(row, plan, bindings, members):
    stored = dict(row.plan)
    original = stored.pop(BINDINGS_KEY, None)
    if stored.get("execution") == {
        "support": "requires_additional_execution_support", "reasons": ["graph_needs_execution_support"],
    } and plan["execution"]["support"] == "supported":
        stored["execution"] = plan["execution"]
    if stored != plan:
        # Already accepted graphs may predate the two display hints. Only compare the exact
        # earlier shape on replay; never change a stored graph, digest or approval.
        earlier = deepcopy(plan)
        earlier["trigger"].pop("if_clock_repeats")
        for node in earlier["nodes"]:
            for step in node["steps"]:
                if step["action"] == "add":
                    step["effect"].pop("limited_to_new_finds")
        if stored != earlier:
            return False
    if original is None:  # a graph stored before the fingerprint existed
        return {m.node_id: m.schedule_id for m in members} == bindings
    return original == _bindings_fingerprint(row.workspace_id, bindings)


def accept_reviewed_graph(
    storage, workspace_id, arguments, bindings, *, request_key, approved_digest, now, api=None,
):
    """Store a graph already approved by a verified owner; flushes, never commits.

    Replays of the same workspace, key and digest return the stored graph. The digest is
    optimistic concurrency only: a trusted boundary must have verified owner approval. New nodes are
    created here, staged and flushed in the caller's transaction (sorted configuration locks, commit and
    rollback stay with the caller); a replay needs neither ``api`` nor any provider read.

    Caller scope: a graph with a new node must pass ``db.session`` (or its concrete session) inside the Flask
    app, because policy checks, logging and staging use it; otherwise ``GraphError("session_unsupported")``.
    Saved-only graphs accept any SQLAlchemy ``Session``.
    """
    if not _positive(workspace_id) or not isinstance(now, datetime) or now.tzinfo is None:
        raise GraphError("invalid_request")
    if not _text(request_key) or len(request_key) > 128:
        raise GraphError("invalid_request")
    if not isinstance(approved_digest, str) or len(approved_digest) != 64:
        raise GraphError("invalid_request")
    plan = _plan(arguments)
    bindings = _bindings(plan, bindings)
    if _new(bindings):  # before any lock: a foreign session would lock here, then wait on db.session
        _require_flask_session(storage)
    lock_control(storage, workspace_id)
    # Workspace first, then this workspace's schedules by id; fresh rows replace any identity-map copy.
    saved = _saved(bindings)
    if saved:
        storage.execute(select(Schedule).where(
            Schedule.id.in_(sorted(saved.values())), Schedule.workspace_id == workspace_id,
        ).order_by(Schedule.id).with_for_update().execution_options(populate_existing=True)).all()
    existing = storage.execute(select(RoutineGraph).where(
        RoutineGraph.workspace_id == workspace_id, RoutineGraph.request_key == request_key)).scalar_one_or_none()
    if existing is not None:
        members = storage.execute(select(RoutineGraphMember).where(
            RoutineGraphMember.graph_id == existing.id)).scalars().all()
        if existing.digest != approved_digest or not _same_graph(existing, plan, bindings, members):
            raise GraphError("request_conflict")
        return existing
    review, private = _review(storage, workspace_id, arguments, bindings, api)
    if review["digest"] != approved_digest:
        raise GraphError("review_changed")
    members, anchor_id = list(review["members"]), review["anchor_id"]
    if private:
        from raccoon.services.routine_graph_creation import stage_new

        created = stage_new(storage, workspace_id, private)
        members += [member for member, _ in created.values()]
        if anchor_id is None:
            anchor_id = created[_anchor_node(review["plan"])][1]
    graph = RoutineGraph(
        workspace_id=workspace_id, request_key=request_key, digest=review["digest"],
        plan=_stored_plan(review["plan"], workspace_id, bindings),
        anchor_id=anchor_id, accepted_at=now,
    )
    storage.add(graph)
    storage.flush()
    for member in members:
        storage.add(RoutineGraphMember(
            graph_id=graph.id, node_id=member["node_id"], schedule_id=member["schedule_id"],
            schedule_created_at=datetime.fromisoformat(member["schedule_created_at"]), revision=member["revision"],
        ))
    storage.flush()
    return graph


def validate_members(storage, graph):
    """Recheck every member against its frozen configuration; returns ``{node_id: Schedule}``.

    Needs no agent and no provider call. Removed, modified or ineligible members block the
    whole graph with a ``GraphError``.
    """
    plan = graph.plan
    nodes = _plan_nodes(plan)
    rows = storage.execute(select(RoutineGraphMember).where(
        RoutineGraphMember.graph_id == graph.id).order_by(RoutineGraphMember.node_id)).scalars().all()
    if {row.node_id for row in rows} != set(nodes):
        raise GraphError("member_removed")
    schedules = {
        s.id: s for s in storage.execute(select(Schedule).where(
            Schedule.id.in_([row.schedule_id for row in rows]), Schedule.workspace_id == graph.workspace_id,
        ).order_by(Schedule.id).execution_options(populate_existing=True)).scalars()
    }
    result = {}
    for row in rows:
        schedule = schedules.get(row.schedule_id)
        if schedule is None:
            raise GraphError("member_removed")
        if schedule.created_at.astimezone(timezone.utc) != row.schedule_created_at.astimezone(timezone.utc):
            raise GraphError("member_replaced")
        try:
            _eligible(schedule)
        except GraphError:
            raise GraphError("member_ineligible") from None
        node = nodes[row.node_id]
        _check_definition(schedule, _definition(plan, node))
        member, _ = _member(storage, graph.workspace_id, schedule, row.node_id, node["steps"])
        if member["revision"] != row.revision:
            raise GraphError("member_modified")
        result[row.node_id] = schedule
    anchor = result[_anchor_node(plan)]
    if anchor.id != graph.anchor_id:
        raise GraphError("member_modified")
    _check_anchor(plan, schedules, {node_id: s.id for node_id, s in result.items()})
    return result


def _does(config, steps):
    """What these steps do with this configuration, in words."""
    lines = []
    for step in steps:
        if step["action"] == "collect":
            lines += [f"Collect up to {source.raid_count} track{'s' * (source.raid_count != 1)} from "
                      f"{source.source_name or source.search_query or source.source_playlist_id}"
                      for source in config.sources]
        elif step["action"] == "add":
            lines.append(f"Add up to {step['count']} track{'s' * (step['count'] != 1)} from "
                         f"{config.link.raid_playlist_name or 'the collection'}")
        else:
            lines.append("Put the newest tracks first" if step.get("method") == NEWEST_FIRST
                         else "Shuffle the playlist")
    return lines


def current_members(storage, graph):
    """``{node_id: (approval, does)}`` for each member that still exists: what an approval of it as it is now
    would store, and what it does in words. ``None`` for one that no approval lets run as it is set up.

    A paused member counts as resumed, because an approval is always for a routine that runs.
    """
    nodes, found = _plan_nodes(graph.plan), {}
    for row, schedule in storage.execute(
        select(RoutineGraphMember, Schedule).join(Schedule, Schedule.id == RoutineGraphMember.schedule_id)
        .where(RoutineGraphMember.graph_id == graph.id, Schedule.workspace_id == graph.workspace_id)
        .execution_options(populate_existing=True)
    ).all():
        node = nodes[row.node_id]
        try:
            _check_definition(schedule, _definition(graph.plan, node))
            command = capture_schedule(storage, graph.workspace_id, schedule.id, triggered_by="scheduler")
            frozen, _ = _frozen(command, node["steps"])
        except (GraphError, *_CAPTURE_ERRORS):
            found[row.node_id] = None
            continue
        found[row.node_id] = (_approval(schedule, frozen, enabled=True), _does(command.config, node["steps"]))
    return found


def capture_member(storage, graph, schedule_id, *, triggered_by="scheduler"):
    """Capture a member's command and prove that exact command is what the graph approved.

    The member's saved row is locked first (the workspace is already held by admission), so its
    definition cannot move during the capture. The command's own frozen configuration and that
    row are then fingerprinted exactly as at approval and compared with the member's stored
    revision: the command returned is the approved one, or ``GraphError`` and nothing is enqueued.
    Pins are not part of the frozen configuration, so they stay dynamic.
    """
    plan = graph.plan
    member = storage.scalar(select(RoutineGraphMember).where(
        RoutineGraphMember.graph_id == graph.id, RoutineGraphMember.schedule_id == schedule_id))
    node = _plan_nodes(plan).get(member.node_id) if member is not None else None
    if node is None:
        raise GraphError("member_removed")
    schedule = storage.execute(select(Schedule).where(
        Schedule.id == schedule_id, Schedule.workspace_id == graph.workspace_id,
    ).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if schedule is None:
        raise GraphError("member_removed")
    if schedule.created_at.astimezone(timezone.utc) != member.schedule_created_at.astimezone(timezone.utc):
        raise GraphError("member_replaced")
    try:
        _eligible(schedule)
    except GraphError:
        raise GraphError("member_ineligible") from None
    _check_definition(schedule, _definition(plan, node))
    command = capture_schedule(storage, graph.workspace_id, schedule_id, triggered_by=triggered_by)
    frozen, _ = _frozen(command, node["steps"])
    if _approval(schedule, frozen) != member.revision:
        raise GraphError("member_modified")
    return command
