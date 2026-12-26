"""Let the remaining linked routines go on after one of them is gone.

The caller already has the workspace lock, which every start of a run takes first, and owns the commit.
"""

from datetime import timedelta

from sqlalchemy import select

from raccoon.models.db import Schedule
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember, RoutineGraphRun
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.routine_draft import trigger_input
from raccoon.services.routine_graph_activation import _anchor_node, _arguments, _plan, _plan_nodes, current_members
from raccoon.services.workspace_control import read_control

PURPOSE = "raccoon.routine.graph.closing.v1"
# A run whose worker never comes back stays open. It must not keep its routines from being changed forever.
UNDER_WAY = timedelta(hours=24)


def run_under_way(storage, graph, now):
    """Whether a run of these routines is open whose remaining steps a change would drop."""
    if read_control(storage, graph.workspace_id).blocks_spotify:
        return False  # nothing continues it before the owner connects again, and then its time has passed
    return storage.scalar(select(RoutineGraphRun.id).where(
        RoutineGraphRun.graph_id == graph.id, RoutineGraphRun.state == "running",
        RoutineGraphRun.scheduled_for > now - UNDER_WAY,
    ).limit(1)) is not None


def _without(plan, kept):
    """The draft arguments of a plan with only these nodes. Each waits for what its removed ones waited for."""
    nodes = _plan_nodes(plan)

    def before(node):
        found = set()
        for parent in nodes[node]["depends_on"]:
            found |= {parent} if parent in kept else before(parent)
        return found

    return {"trigger": trigger_input(plan["trigger"]), "nodes": [
        {"id": node, "depends_on": sorted(before(node)), "steps": _arguments(plan, nodes[node])["steps"]}
        for node in nodes if node in kept
    ]}


def unchanged(storage, graph):
    """The nodes whose routine is still what its approval says."""
    current = current_members(storage, graph)
    return {row.node_id for row in storage.scalars(
        select(RoutineGraphMember).where(RoutineGraphMember.graph_id == graph.id))
        if current.get(row.node_id) and current[row.node_id][0] == row.revision}


def approvals(storage, graph, nodes=None):
    """``{node_id: approval}`` for these members, or for all of them, as they are now."""
    return {node: current[0] if current else None for node, current in current_members(storage, graph).items()
            if nodes is None or node in nodes}


def close_over(storage, graph, now, approved=None):
    """Link the routines that still exist in the same order, as the next revision of their graph.

    Returns that revision, or ``None`` when at most one routine is left, which then runs on its own. A member
    moves with the approval it has, so a routine changed since then stays blocked. ``approved`` gives new ones
    by node: those the owner has just confirmed, or those that a removed source is the only difference for.
    """
    members = {row.node_id: row for row in storage.scalars(
        select(RoutineGraphMember).join(Schedule, Schedule.id == RoutineGraphMember.schedule_id)
        .where(RoutineGraphMember.graph_id == graph.id, Schedule.workspace_id == graph.workspace_id)
        .order_by(RoutineGraphMember.node_id))}
    if not members:
        return None
    plan = _plan(_without(graph.plan, members.keys()))
    first = storage.get(Schedule, members[_anchor_node(plan)].schedule_id)
    if first.id != graph.anchor_id:
        # This timer is new. The scheduler must not catch up on a time before it.
        first.definition_changed_at = now
    if len(members) == 1:
        storage.delete(members[_anchor_node(plan)])
        storage.flush()
        return None
    for node, approval in (approved or {}).items():
        if approval is not None:
            members[node].revision = approval
    closed = RoutineGraph(
        workspace_id=graph.workspace_id, request_key=f"closed:{graph.id}", plan=plan, anchor_id=first.id,
        accepted_at=now, digest=fingerprint({
            "purpose": PURPOSE, "workspace_id": graph.workspace_id, "after": graph.digest, "plan": plan,
            "members": [[row.node_id, row.schedule_id, row.revision] for row in members.values()],
        }),
    )
    storage.add(closed)
    storage.flush()
    for row in members.values():
        row.graph_id = closed.id
    storage.flush()
    return closed
