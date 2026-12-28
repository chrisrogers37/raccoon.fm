"""Let linked routines go on after a change of the sources, the collection or the archive they share."""

from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import select

from raccoon.models.db import RaidPlaylistLink, Schedule
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember
from raccoon.services.workspace_control import lock_control


def linked_on(storage, workspace_id, target_id):
    """The graphs of the linked routines on this playlist."""
    return storage.scalars(select(RoutineGraph).where(
        RoutineGraph.workspace_id == workspace_id,
        RoutineGraph.id.in_(
            select(RoutineGraphMember.graph_id).join(Schedule, Schedule.id == RoutineGraphMember.schedule_id)
            .where(Schedule.workspace_id == workspace_id, Schedule.target_playlist_id == target_id)),
    ).order_by(RoutineGraph.id)).all()


@contextmanager
def approvals_follow(storage, workspace_id, target_id, *, commit=True):
    """Renew the approvals that only the change made inside sets apart from their routines.

    The caller has the playlist's configuration lock, stages the change and commits after this. A routine that
    differed from its approval before keeps the old one, so nothing else is approved along with the change. An
    approval is not renewed while one of its graph's routines can't run at all: undoing the change then makes all
    of them match again. A change that stops them is refused while they run, because it would drop the other steps.
    With ``commit=False`` the caller stages several changes and has this round all of them.
    """
    if not commit:
        yield
        return
    # Approving reads the setup, whose services import this module.
    from raccoon.services.routine_graph_closing import approvals, run_under_way, unchanged
    from raccoon.services.scheduler_service import LinkedRunUnderWay

    # Before any row, as every start of a run takes it. A run sees the old settings and approvals, or the new ones.
    lock_control(storage, workspace_id)
    before = [(graph, unchanged(storage, graph)) for graph in linked_on(storage, workspace_id, target_id)]
    yield
    if not before:
        return
    storage.flush()
    for graph, matched in before:
        after = approvals(storage, graph)
        if None in after.values():
            if len(matched) == len(graph.plan["nodes"]) and run_under_way(storage, graph, datetime.now(timezone.utc)):
                storage.rollback()
                raise LinkedRunUnderWay()
            continue
        for member in storage.scalars(select(RoutineGraphMember).where(RoutineGraphMember.graph_id == graph.id)):
            if member.node_id in matched:
                member.revision = after[member.node_id]
    storage.flush()


# What a change does to linked routines, by its kind: SETTINGS for sources, the archive or another collection,
# COUNT for the tracks added per run, OFF and ON for adding alone, STOP for losing adding with anything else.
SETTINGS, COUNT, OFF, ON, STOP = KINDS = ("settings", "count", "off", "on", "stop")


def _stop(*needs):
    # A new source or collection is another one than the approvals name.
    return f"They stop. To start them again, {', '.join(needs)} and choose “Let them go on” in Routines."


_ADDING = "switch adding on for a linked collection"
_GO_ON = "They go on with the change."
_RUNNING = {
    SETTINGS: _GO_ON,
    COUNT: "They keep their own number of tracks per run.",
    OFF: "They stop, and go on by themselves when adding is on again.",
    ON: _GO_ON,
    STOP: _stop(_ADDING),
}
_SIMPLY_ON = {_GO_ON, _RUNNING[COUNT]}
# A change can put a setting back as the approvals have it, and then they need nothing more. A playlist that is taken
# out and put in again is a new row, which no approval names.
_STOPPED = "They have stopped already. After this change they may still need “Let them go on” in Routines."
_ADDING_OFF = {
    ON: ("They go on by themselves if nothing else was changed. Otherwise they may also need “Let them go on” in "
         "Routines."),
    STOP: _STOPPED,
}
_ADDING_OFF_CHANGED = (
    "They are stopped while adding is off. After this change they may also need “Let them go on” in Routines.")


def _sentences(storage, graph, adding, no_source):
    """``{kind: sentence}`` for one graph. ``adding`` is None without a collection, else whether it is on."""
    from raccoon.services.routine_graph_activation import GraphError, validate_members

    actions = {step["action"] for node in graph.plan["nodes"] for step in node["steps"]}
    try:
        validate_members(storage, graph)
        running = True
    except GraphError:
        running = False
    if running and no_source and "collect" in actions:
        does = {kind: _stop("add a source", *([_ADDING] if "add" in actions and kind in (OFF, STOP) else []))
                for kind in KINDS}
    elif running:
        does = _RUNNING if "add" in actions else dict.fromkeys(KINDS, _GO_ON)
    elif "add" in actions and adding is False:
        does = {kind: _ADDING_OFF.get(kind, _ADDING_OFF_CHANGED) for kind in KINDS}
    else:
        does = dict.fromkeys(KINDS, _STOPPED)
    return does


def _changes(storage, workspace_id, target_id, no_source):
    """``(graph, {kind: sentence})`` for the linked routines on this playlist, unless they only shuffle."""
    graphs = [graph for graph in linked_on(storage, workspace_id, target_id)
              if any(step["action"] != "shuffle" for node in graph.plan["nodes"] for step in node["steps"])]
    if not graphs:
        return []
    adding = storage.scalar(select(RaidPlaylistLink.drip_enabled).where(
        RaidPlaylistLink.workspace_id == workspace_id, RaidPlaylistLink.target_playlist_id == target_id))
    return [(graph, _sentences(storage, graph, adding, no_source)) for graph in graphs]


def _note(found, kind):
    return " ".join(f"{len(graph.plan['nodes'])} linked routines use this too. {does[kind]}" for graph, does in found)


def linked_notes(storage, workspace_id, target_id, *, no_source=False):
    """What each kind of change does to the linked routines on this playlist, in words, or None without any.

    ``no_source`` is a change that takes the last source as well.
    """
    found = _changes(storage, workspace_id, target_id, no_source)
    return {kind: _note(found, kind) for kind in KINDS} if found else None


def linked_change(storage, workspace_id, target_id, kind, *, no_source=False):
    """``(note, IDs)``: what one kind of change does in words, and the linked routines that don't simply go on after it.

    Only the note may speak for those: a line about their runs would be false. ``kind`` is None for a change that no
    approval covers. It has no note, and the IDs are those that have stopped already.
    """
    found = _changes(storage, workspace_id, target_id, no_source)
    stopped = [graph.id for graph, does in found if does[kind or SETTINGS] not in _SIMPLY_ON]
    ids = storage.scalars(select(RoutineGraphMember.schedule_id).where(RoutineGraphMember.graph_id.in_(stopped)))
    return _note(found, kind) if kind and found else None, frozenset(ids)
