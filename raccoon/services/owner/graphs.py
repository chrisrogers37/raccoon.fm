"""Project immutable graphs and their worker-settled slots, separate from manual runs."""

from sqlalchemy import and_, func, select

from raccoon.models.db import JobExecution, Schedule, db
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember, RoutineGraphNodeRun, RoutineGraphRun
from raccoon.schemas.owner.graphs import Graph, GraphGet, GraphHistory, GraphPage, Member, NodeResult, Slot
from raccoon.services import agent_read
from raccoon.services.owner import history_access
from raccoon.services.owner.routines import _next_cursor, _page_bounds, _page_key, parse
from raccoon.services.routine_graph_activation import GraphError, validate_members
from raccoon.services.routine_graph_registration import REASONS
from raccoon.services.workspace_control import read_control

_REASONS = frozenset(REASONS) | {
    "deferral_ended", "upstream_failed", "eligibility_changed", "operation_mismatch", "unverified_result",
    "operation_failed", "operation_rolled_back", "operation_needs_attention", "operation_missing",
    "workspace_paused", "missing_connection", "playlist_needs_review", "busy", "invalid_graph",
}


def _find(context, query):
    wid = context.workspace_id
    statement = select(RoutineGraph).where(RoutineGraph.workspace_id == wid)
    if query.graph_ref:
        statement = statement.where(RoutineGraph.id == agent_read.parse_ref("graph", wid, query.graph_ref))
    else:
        routine_id = agent_read.parse_ref("routine", wid, query.routine_ref)
        statement = statement.join(RoutineGraphMember).where(RoutineGraphMember.schedule_id == routine_id)
    graph = db.session.scalar(statement)
    if not graph:
        raise agent_read.ToolError("not_found")
    return graph


def get_graph(context, arguments):
    graph = _find(context, parse(GraphGet, arguments))
    wid = graph.workspace_id
    current = dict(db.session.execute(
        select(RoutineGraphMember.node_id, Schedule.id).join(
            Schedule, and_(Schedule.id == RoutineGraphMember.schedule_id, Schedule.workspace_id == wid,
                           Schedule.created_at == RoutineGraphMember.schedule_created_at),
        ).where(RoutineGraphMember.graph_id == graph.id)
    ).all())
    reason = None
    try:
        validate_members(db.session, graph)
    except GraphError as exc:
        reason = exc.code if exc.code in REASONS else "invalid_graph"
    members = []
    for node in graph.plan["nodes"]:
        schedule_id = current.get(node["id"])
        members.append(Member(
            node_id=node["id"], depends_on=node["depends_on"], anchor=schedule_id == graph.anchor_id,
            routine_ref=agent_read.make_ref("routine", wid, schedule_id) if schedule_id else None,
            actions=[step["action"] for step in node["steps"]],
        ))
    return Graph(
        graph_ref=agent_read.make_ref("graph", wid, graph.id), revision=graph.digest,
        approved_at=agent_read.utc_text(graph.accepted_at), members=members, blocked_reason=reason,
        manual_scope="anchor_only",
    ).model_dump(mode="json")


def list_graph_history(context, arguments):
    query = parse(GraphHistory, arguments)
    graph = _find(context, query)
    wid = graph.workspace_id
    access = history_access.snapshot(context)
    if not access.history_visible:
        raise agent_read.ToolError("not_found")
    key = _page_key(context, query, read_control(db.session, wid))
    same_graph = RoutineGraphRun.graph_id == graph.id
    highest = db.session.scalar(select(func.max(RoutineGraphRun.id)).where(same_graph)) or 0
    before, maximum = _page_bounds(query, key, highest)
    stmt = select(RoutineGraphRun).where(same_graph, RoutineGraphRun.id <= maximum)
    if before:
        stmt = stmt.where(RoutineGraphRun.id < before)
    rows = db.session.scalars(stmt.order_by(RoutineGraphRun.id.desc()).limit(query.limit + 1)).all()
    nodes = {run.id: [] for run in rows[:query.limit]}
    # A node outlives its execution. Do not offer a link to a retired operation or a different workspace.
    outcomes = db.session.execute(
        select(RoutineGraphNodeRun, JobExecution.id).outerjoin(JobExecution, and_(
            JobExecution.id == RoutineGraphNodeRun.operation_id, JobExecution.workspace_id == wid,
            JobExecution.kind == "schedule_run",
        )).where(RoutineGraphNodeRun.run_id.in_(nodes)).order_by(RoutineGraphNodeRun.node_id)
    )
    for node, operation_id in outcomes:
        reason = node.reason if node.reason in _REASONS or node.reason is None else "unavailable"
        state = node.state if node.state in ("waiting", "admitted", "succeeded", "failed", "blocked") else "unknown"
        nodes[node.run_id].append(NodeResult(
            node_id=node.node_id, state=state, reason=reason,
            run_ref=agent_read.make_ref("run", wid, operation_id) if operation_id else None,
        ))
    items = [Slot(
        scheduled_for=agent_read.utc_text(run.scheduled_for), nodes=nodes[run.id],
        state=run.state if run.state in ("running", "succeeded", "blocked") else "unknown",
    ) for run in rows[:query.limit]]
    cursor = _next_cursor(key, rows[query.limit - 1].id, maximum) if len(rows) > query.limit else None
    return history_access.checked(context, access, GraphPage(items=items, next_cursor=cursor))
