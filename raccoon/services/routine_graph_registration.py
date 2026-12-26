"""Owner-list view of approved routine graphs: linked rows and the anchor's one real timer.

Only the anchor of an approved graph keeps a scheduler timer; every other member starts after
its upstream routines. This module reads membership and revalidates it (no provider call) so
the Routines list never shows a member's missing independent timer as a registration fault,
and never shows a next run for a graph that would not start.
"""

from sqlalchemy import select

from raccoon.models.db import Schedule
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember
from raccoon.services.execution_result_service import GRAPH_SKIP_REASONS
from raccoon.services.routine_graph_activation import GraphError, current_members, validate_members

REASONS = {
    **{code: GRAPH_SKIP_REASONS[code] for code in (
        "member_removed", "member_replaced", "member_modified", "member_ineligible", "invalid_graph",
    )},
    "graph_unverified": "This graph could not be checked right now.",
}


def _members(storage, graph):
    # Include only surviving schedules even on local SQLite databases without FK cascades.
    return dict(storage.execute(
        select(RoutineGraphMember.node_id, RoutineGraphMember.schedule_id)
        .join(Schedule, Schedule.id == RoutineGraphMember.schedule_id)
        .where(RoutineGraphMember.graph_id == graph.id, Schedule.workspace_id == graph.workspace_id)
    ).all())


def _binding(graph, by_node):
    # The immutable graph digest alone cannot tell us if another member was deleted.
    return [graph.id, graph.digest, graph.anchor_id, sorted(by_node.values())]


def linked_graph(storage, row, *, lock=False):
    query = select(RoutineGraph).join(RoutineGraphMember).where(
        RoutineGraph.workspace_id == row.workspace_id, RoutineGraphMember.schedule_id == row.id,
    )
    return storage.scalar(query.with_for_update(of=RoutineGraph) if lock else query)


def linked_schedules(storage, graph):
    """The routines of a graph that still exist, in the order in which they run."""
    by_node = _members(storage, graph)
    rows = {row.id: row for row in storage.scalars(select(Schedule).where(Schedule.id.in_(by_node.values())))}
    return [rows[by_node[node["id"]]] for node in graph.plan["nodes"] if node["id"] in by_node]


def schedule_membership(storage, row, *, lock=False):
    """Serialize reviewed deletions of siblings before reading the remaining membership."""
    graph = linked_graph(storage, row, lock=lock)
    return _binding(graph, _members(storage, graph)) if graph else None


# What becomes of the routines linked with one that is deleted. "changed" waits for the owner's approval, and
# "unusable" for a setup that lets every one of them run.
CONTINUES, CHANGED, UNUSABLE = "continue", "changed", "unusable"


def _others(node, revisions, current):
    rest = [other for other in revisions if other != node]
    if len(rest) < 2:
        return CONTINUES  # an ordinary routine needs no approval
    if any(current.get(other) is None for other in rest):
        return UNUSABLE
    return CONTINUES if all(current[other][0] == revisions[other] for other in rest) else CHANGED


def _revisions(storage, graph):
    return dict(storage.execute(
        select(RoutineGraphMember.node_id, RoutineGraphMember.revision)
        .join(Schedule, Schedule.id == RoutineGraphMember.schedule_id)
        .where(RoutineGraphMember.graph_id == graph.id, Schedule.workspace_id == graph.workspace_id)
    ).all())


def others_after(storage, graph, schedule):
    """Whether the routines linked with this one run on once it is deleted."""
    node = next(node for node, ident in _members(storage, graph).items() if ident == schedule.id)
    return _others(node, _revisions(storage, graph), current_members(storage, graph))


def graph_links(storage, schedules):
    """``{schedule_id: graph info}`` for listed schedules that belong to an approved graph."""
    ids = [row.id for row in schedules]
    if not ids:
        return {}
    workspaces = {row.workspace_id for row in schedules}
    graphs = storage.execute(
        select(RoutineGraph).where(
            RoutineGraph.workspace_id.in_(workspaces),
            RoutineGraph.id.in_(
                select(RoutineGraphMember.graph_id).where(RoutineGraphMember.schedule_id.in_(ids))
            ),
        )
    ).scalars().all()
    links = {}
    for graph in graphs:
        by_node = _members(storage, graph)
        membership = _binding(graph, by_node)
        try:
            validate_members(storage, graph)
            reason = None
        except GraphError as error:
            reason = error.code if error.code in REASONS else "invalid_graph"
        except Exception:  # noqa: BLE001 - a list must still load when membership cannot be read
            reason = "graph_unverified"
        known = reason is not None and reason != "graph_unverified"
        current, revisions = (current_members(storage, graph), _revisions(storage, graph)) if known else ({}, {})
        # A new approval helps if one is missing or differs, and if each of them can run as it is set up now.
        # The reason names only the first one that fails, which can be a paused one ahead of these.
        repairable = bool(current) and all(current.values()) and (
            len(current) < len(graph.plan["nodes"]) or any(current[node][0] != revisions[node] for node in current))
        for position, node in enumerate(graph.plan["nodes"], 1):
            schedule_id = by_node.get(node["id"])
            if schedule_id is None:
                continue
            links[schedule_id] = {
                "_membership": membership,
                "position": position,
                "role": "anchor" if schedule_id == graph.anchor_id else "linked",
                "anchor_id": graph.anchor_id,
                "upstream_ids": sorted(by_node[parent] for parent in node["depends_on"] if parent in by_node),
                "reason": reason,
                "reason_label": REASONS[reason] if reason else None,
                "others": _others(node["id"], revisions, current),
            }
            if repairable:
                links[schedule_id]["does"] = current[node["id"]][1]
                links[schedule_id]["_approves"] = {other: current[other][0] for other in by_node}
    return links


def apply_graph(registration, link, anchor_registration):
    """Return ``(registration, graph)`` for one row; paused and workspace-paused rows keep their own."""
    graph = dict(link)
    graph.pop("_membership")
    graph.pop("_approves", None)
    status = registration["status"]
    if status in ("paused", "workspace_paused"):
        return registration, graph
    if link["reason"] is not None:
        return {**_untimed(registration), "status": "needs_attention"}, graph
    if link["role"] == "linked":  # no timer of its own: it is only as registered as its anchor
        anchor_status = (anchor_registration or {}).get("status")
        shown = anchor_status if anchor_status in ("registered", "unavailable") else "needs_attention"
        return {**_untimed(registration), "status": shown}, graph
    return registration, graph


def _untimed(registration):
    return {key: value for key, value in registration.items() if key not in ("next_run_at", "starter_timing")} | {
        "next_run_at": None,
    }
