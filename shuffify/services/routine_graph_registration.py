"""Owner-list view of approved routine graphs: linked rows and the anchor's one real timer.

Only the anchor of an approved graph keeps a scheduler timer; every other member starts after
its upstream routines. This module reads membership and revalidates it (no provider call) so
the Routines list never shows a member's missing independent timer as a registration fault,
and never shows a next run for a graph that would not start.
"""

from sqlalchemy import select

from shuffify.models.db import Schedule
from shuffify.models.routine_graph import RoutineGraph, RoutineGraphMember
from shuffify.services.routine_graph_activation import GraphError, validate_members

REASONS = {
    "member_removed": "A routine in this graph was deleted.",
    "member_replaced": "A routine in this graph was replaced.",
    "member_modified": "A routine in this graph was edited after approval.",
    "member_ineligible": "A routine in this graph is paused or no longer eligible.",
    "invalid_graph": "This graph's saved dependencies are no longer valid.",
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


def schedule_membership(storage, row, *, lock=False):
    """Serialize reviewed deletions of siblings before reading the remaining membership."""
    query = select(RoutineGraph).join(RoutineGraphMember).where(
        RoutineGraph.workspace_id == row.workspace_id, RoutineGraphMember.schedule_id == row.id,
    )
    graph = storage.scalar(query.with_for_update(of=RoutineGraph) if lock else query)
    return _binding(graph, _members(storage, graph)) if graph else None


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
        for node in graph.plan["nodes"]:
            schedule_id = by_node.get(node["id"])
            if schedule_id is None:
                continue
            links[schedule_id] = {
                "_membership": membership,
                "role": "anchor" if schedule_id == graph.anchor_id else "linked",
                "anchor_id": graph.anchor_id,
                "upstream_ids": sorted(by_node[parent] for parent in node["depends_on"] if parent in by_node),
                "reason": reason,
                "reason_label": REASONS[reason] if reason else None,
            }
    return links


def apply_graph(registration, link, anchor_registration):
    """Return ``(registration, graph)`` for one row; paused and workspace-paused rows keep their own."""
    graph = dict(link)
    graph.pop("_membership")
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
