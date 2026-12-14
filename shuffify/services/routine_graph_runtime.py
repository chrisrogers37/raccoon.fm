"""Durable runtime for approved routine graphs.

``check_timer`` guards the one timer a graph keeps (its anchor), ``record_anchor`` opens a
run in the transaction that durably admits that timer's job, and ``advance_graphs`` settles
finished node jobs and admits ready children. A node releases its dependents only when its
own queue job for this exact slot succeeded with complete, finished, certain evidence;
``routine_graph.ready_nodes`` decides readiness from the stored sequences. Nothing here
touches a provider, a request or the originating client, and a child never goes through an
old timer. Lock order is always fire, workspace, then run.
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from shuffify.models.db import DeferredScheduleFire, JobExecution, RoutineActivationReceipt
from shuffify.models.routine_graph import (
    RoutineGraph,
    RoutineGraphMember,
    RoutineGraphNodeRun,
    RoutineGraphRun,
)
from shuffify.services.execution_result_service import serialize_execution_detail
from shuffify.services.operations.commands.routine_capture import CaptureNotFound, CaptureRejected
from shuffify.services.operations.repository import (
    ACTIVE_STATES,
    BusyOperation,
    OutstandingOperationLimit,
    PlaylistNeedsReview,
    RequestKeyConflict,
)
from shuffify.services.routine_graph import VERIFIED, ready_nodes
from shuffify.services.routine_graph_activation import GraphError, _connection, capture_member, validate_members
from shuffify.services.scheduled_admission import AdmissionSkipped, eligibility_floor, utc
from shuffify.services.workspace_control import WorkspaceAdmissionBlocked, lock_control, read_control

PURPOSE = "shuffify.routine.graph.node.v1"
_FAILED = ("failed", "blocked")
_CERTAIN = {"complete", "not_required"}


def _require_current(storage, workspace_id, due):
    """The workspace is active, the provider connection usable and the slot not older than a control change."""
    _connection(storage, workspace_id)
    changed = read_control(storage, workspace_id).changed_at
    if changed is not None and due < utc(changed):
        raise GraphError("eligibility_changed")


def _require_child_floor(storage, schedule, due):
    """A child whose own definition, pause or activation moved after this slot cannot run it late."""
    activation = storage.scalar(select(func.max(RoutineActivationReceipt.accepted_at)).where(
        RoutineActivationReceipt.schedule_id == schedule.id,
        RoutineActivationReceipt.workspace_id == schedule.workspace_id,
        RoutineActivationReceipt.schedule_created_at == schedule.created_at,
    ))
    if due < eligibility_floor(schedule, activation):
        raise GraphError("eligibility_changed")


def check_timer(storage, schedule, due):
    """The graph a timer anchors, ``None`` for a standalone schedule; ``GraphError`` when it must not fire."""
    member = storage.scalar(select(RoutineGraphMember).where(RoutineGraphMember.schedule_id == schedule.id))
    if member is None:
        return None
    graph = storage.get(RoutineGraph, member.graph_id)
    if graph is None or graph.workspace_id != schedule.workspace_id:
        raise GraphError("graph_unavailable")
    if schedule.id != graph.anchor_id:
        raise GraphError("secondary_timer")
    due = utc(due)
    if due < utc(graph.accepted_at):
        raise GraphError("stale_due")
    existing = storage.scalar(select(JobExecution).where(
        JobExecution.schedule_id == schedule.id, JobExecution.scheduled_for == due,
    ))
    if existing is not None:
        if not _matches_intent(existing, anchor_intent(graph, due)) or storage.scalar(
            select(RoutineGraphRun.id).where(RoutineGraphRun.graph_id == graph.id, RoutineGraphRun.scheduled_for == due)
        ) is None:
            raise GraphError("standalone_replay")
        return graph  # replay the accepted fire even if the schedule or connection has changed
    _require_current(storage, graph.workspace_id, due)
    validate_members(storage, graph)
    return graph


def anchor_intent(graph, due):
    return {"purpose": PURPOSE, "graph_id": graph.id, "scheduled_for": utc(due).isoformat()}


def _node_intent(graph, run, node_id):
    return {"purpose": PURPOSE, "graph_id": graph.id, "run_id": run.id, "node_id": node_id}


def _matches_intent(job, intent):
    return isinstance(job.payload, dict) and job.payload.get("intent") == intent


def record_anchor(storage, graph, due, operation_id=None):
    """Open the run for an anchor job admitted in this same transaction; idempotent, returns the run id.

    Without ``operation_id`` the anchor's valid slot is busy and deferred: the run opens with the
    anchor still waiting so the graph's other roots need not wait for its bounded retry. A later
    admission of that same slot attaches its job to the waiting anchor.
    """
    due = utc(due)
    if due < utc(graph.accepted_at):
        raise GraphError("stale_due")
    lock_control(storage, graph.workspace_id)
    if operation_id is not None:
        job = storage.get(JobExecution, operation_id)
        owner = ("schedule_run", graph.workspace_id, graph.anchor_id)
        if job is None or (job.kind, job.workspace_id, job.schedule_id) != owner or job.scheduled_for is None:
            raise GraphError("operation_mismatch")
        if utc(job.scheduled_for) != due or not _matches_intent(job, anchor_intent(graph, due)):
            raise GraphError("operation_mismatch")
    run = storage.scalar(select(RoutineGraphRun).where(
        RoutineGraphRun.graph_id == graph.id, RoutineGraphRun.scheduled_for == due).with_for_update())
    anchor = storage.scalar(select(RoutineGraphMember.node_id).where(
        RoutineGraphMember.graph_id == graph.id, RoutineGraphMember.schedule_id == graph.anchor_id))
    if run is not None:
        row = storage.scalar(select(RoutineGraphNodeRun).where(
            RoutineGraphNodeRun.run_id == run.id, RoutineGraphNodeRun.node_id == anchor).with_for_update())
        if operation_id is None or row.operation_id == operation_id:
            return run.id
        if row.state != "waiting" or row.operation_id is not None:  # its deferral already ended
            raise GraphError("deferral_ended")
        run.seq += 1
        row.state, row.operation_id, row.admitted_seq = "admitted", operation_id, run.seq
        storage.flush()
        return run.id
    run = RoutineGraphRun(graph_id=graph.id, scheduled_for=due, state="running", seq=1)
    storage.add(run)
    storage.flush()
    for node in graph.plan["nodes"]:
        root = node["id"] == anchor and operation_id is not None
        storage.add(RoutineGraphNodeRun(
            run_id=run.id, node_id=node["id"], state="admitted" if root else "waiting",
            operation_id=operation_id if root else None, admitted_seq=1 if root else None,
        ))
    storage.flush()
    return run.id


def skip_anchor(storage, schedule_id, due, code):
    """A deferred anchor's slot ended without a job: block it, and with it everything downstream."""
    run_id = storage.scalar(
        select(RoutineGraphRun.id).join(RoutineGraph, RoutineGraph.id == RoutineGraphRun.graph_id)
        .where(RoutineGraph.anchor_id == schedule_id, RoutineGraphRun.scheduled_for == utc(due),
               RoutineGraphRun.state == "running"))
    locked = None if run_id is None else _lock(storage, run_id)
    if locked is None:
        return
    run, graph, rows = locked
    anchor = next((n for n, s in _members(storage, graph).items() if s == schedule_id), None)
    if anchor in rows and rows[anchor].state == "waiting" and rows[anchor].operation_id is None:
        rows[anchor].state, rows[anchor].reason = "blocked", str(code)[:64]
        _settle_run(run, graph, rows)
        storage.flush()


def _verified(job):
    """Only a succeeded job whose own stored result is complete, finished and fully certain."""
    if job.state != "succeeded" or job.completed_at is None:
        return False
    detail = serialize_execution_detail(job.result_json)
    if detail["detail_status"] != "available" or detail["execution_id"] != job.id:
        return False
    if detail["outcome"] != "complete" or detail.get("run_state") != "finished":
        return False
    if detail.get("execution_record") != "complete" or any(step["status"] != "complete" for step in detail["steps"]):
        return False
    facts = [fact for step in detail["steps"] for fact in step["resources"] + step["bookkeeping"]]
    journal = job.journal if isinstance(job.journal, dict) else {}
    batches = [b for key in ("plans", "compensation") for plan in journal.get(key) or []
               if isinstance(plan, dict) for b in plan.get("batches") or [] if isinstance(b, dict)]
    return all(fact["status"] in _CERTAIN for fact in facts) and all(b.get("state") != "dispatched" for b in batches)


def _observe(storage, graph, run, node, schedule_id):
    """``None`` while the node's job is active, else ``(state, reason)`` from that job alone."""
    job = storage.get(JobExecution, node.operation_id)
    if job is None:
        return "failed", "operation_missing"
    if (job.kind, job.workspace_id, job.schedule_id) != ("schedule_run", graph.workspace_id, schedule_id) or (
        job.scheduled_for is None or utc(job.scheduled_for) != utc(run.scheduled_for)
    ):
        return "failed", "operation_mismatch"
    intent = anchor_intent(graph, run.scheduled_for) if schedule_id == graph.anchor_id else _node_intent(
        graph, run, node.node_id,
    )
    if not _matches_intent(job, intent):
        return "failed", "operation_mismatch"
    if job.state in ACTIVE_STATES:
        return None
    if _verified(job):
        return "succeeded", None
    return "failed", f"operation_{job.state}" if job.state != "succeeded" else "unverified_result"


def _lock(storage, run_id):
    run = storage.scalar(select(RoutineGraphRun).where(RoutineGraphRun.id == run_id).with_for_update())
    if run is None or run.state != "running":
        return None
    graph = storage.get(RoutineGraph, run.graph_id)
    if graph is None or read_control(storage, graph.workspace_id).state in {"withdrawn", "disconnected"}:
        return None  # withdrawal can be deleting the run's node rows in pages
    rows = storage.scalars(select(RoutineGraphNodeRun).where(RoutineGraphNodeRun.run_id == run_id)
                           .order_by(RoutineGraphNodeRun.node_id).with_for_update()).all()
    return run, graph, {row.node_id: row for row in rows}


def _candidates(storage, graph, run, rows):
    """Unadmitted waiting nodes: ready downstream nodes from ``ready_nodes`` plus roots not yet admitted.

    The anchor is never one: only its own timer's admission path may start it, however long it waits."""
    anchor = next((n for n, s in _members(storage, graph).items() if s == graph.anchor_id), None)
    identity = {"workspace_id": graph.workspace_id, "revision": graph.digest, "run_id": run.id}
    outcomes = [
        {**identity, "node_id": node, "result": VERIFIED if row.state == "succeeded" else row.state,
         "admitted_seq": row.admitted_seq, "verified_seq": row.verified_seq}
        for node, row in rows.items() if row.admitted_seq is not None
    ]
    admitted = [node for node, row in rows.items() if row.admitted_seq is not None or row.operation_id is not None]
    roots = {node["id"] for node in graph.plan["nodes"] if not node["depends_on"]}
    ready = set(ready_nodes(graph.plan, identity, outcomes, admitted, allow_single=True)) | roots
    return sorted(node for node in ready
                  if node != anchor and rows[node].state == "waiting" and rows[node].operation_id is None)


def _settle_run(run, graph, rows):
    """Block everything downstream of a failure, then close the run once every node is terminal."""
    changed = True
    while changed:
        changed = False
        for node in graph.plan["nodes"]:
            row = rows[node["id"]]
            if row.state == "waiting" and any(rows[parent].state in _FAILED for parent in node["depends_on"]):
                row.state, row.reason, changed = "blocked", "upstream_failed", True
    states = {row.state for row in rows.values()}
    if states <= {"succeeded", "failed", "blocked"}:
        run.state = "succeeded" if states == {"succeeded"} else "blocked"


def _members(storage, graph):
    return dict(storage.execute(select(RoutineGraphMember.node_id, RoutineGraphMember.schedule_id).where(
        RoutineGraphMember.graph_id == graph.id)).all())


def _settle(repository, run_id, due, anchor_id, is_leader):
    """Reconcile finished jobs of one run; returns ``[(node_id, schedule_id)]`` still to admit."""
    with repository.scheduled_fire_transaction(anchor_id, due) as storage:
        locked = _lock(storage, run_id) if is_leader() else None
        if locked is None:
            return []
        run, graph, rows = locked
        members = _members(storage, graph)
        for node_id, row in rows.items():
            if row.state == "waiting" and node_id not in members:  # a deleted schedule can never be admitted
                row.state, row.reason = "blocked", "member_removed"
            elif row.state == "waiting" and row.operation_id is None and members[node_id] == graph.anchor_id and (
                storage.get(DeferredScheduleFire, (graph.anchor_id, due)) is None
            ):  # the anchor's retry is gone and no job ever took the slot
                row.state, row.reason = "blocked", "deferral_ended"
            if row.state != "admitted":
                continue
            if node_id in members:
                seen = _observe(storage, graph, run, row, members[node_id])
            else:  # its job may still be running; once it ends nothing can verify it
                job = storage.get(JobExecution, row.operation_id)
                seen = None if job is not None and job.state in ACTIVE_STATES else ("failed", "member_removed")
            if seen is None:
                continue
            row.state, row.reason = seen
            if row.state == "succeeded":
                run.seq += 1
                row.verified_seq = run.seq
        _settle_run(run, graph, rows)
        storage.flush()
        if not is_leader():
            storage.rollback()
            return []
        if run.state != "running":
            return []
        return [(node, members[node]) for node in _candidates(storage, graph, run, rows)]


def _enqueue(repository, storage, graph, run, node_id, schedule_id, is_leader):
    """``(job, None)`` admitted, ``(None, None)`` wait, ``(None, code)`` a terminal block."""
    def guard():
        if not is_leader():
            raise AdmissionSkipped("leadership_lost")

    def capture(session):
        guard()
        command = capture_member(session, graph, schedule_id)
        guard()
        return command.reserved_targets, {"version": 1, "command": command.model_dump(mode="json")}

    try:
        schedules = validate_members(storage, graph)
        _require_current(storage, graph.workspace_id, utc(run.scheduled_for))
        _require_child_floor(storage, schedules[node_id], utc(run.scheduled_for))
        job = repository.enqueue(
            kind="schedule_run", workspace_id=graph.workspace_id, schedule_id=schedule_id,
            scheduled_for=run.scheduled_for, intent=_node_intent(graph, run, node_id),
            command_factory=capture, storage=storage, before_insert=guard,
        )
    except GraphError as error:
        return None, error.code
    except WorkspaceAdmissionBlocked as blocked:
        return None, blocked.code
    except PlaylistNeedsReview:
        return None, "needs_attention"
    except (BusyOperation, OutstandingOperationLimit, AdmissionSkipped):
        return None, None
    except RequestKeyConflict:
        return None, "fire_conflict"
    except (CaptureNotFound, CaptureRejected):
        return None, "invalid_schedule"
    return job, None


def _admit(repository, run_id, node_id, schedule_id, due, is_leader):
    """One candidate child in its own transaction, rechecked against current data; 1 if a job was admitted."""
    with repository.scheduled_fire_transaction(schedule_id, due) as storage:
        locked = _lock(storage, run_id) if is_leader() else None
        if locked is None:
            return 0
        run, graph, rows = locked
        if node_id not in _candidates(storage, graph, run, rows):
            return 0
        job, reason = _enqueue(repository, storage, graph, run, node_id, schedule_id, is_leader)
        if job is None and reason is None:
            return 0
        node = rows[node_id]
        if job is None:
            node.state, node.reason = "blocked", reason
            _settle_run(run, graph, rows)
        else:
            run.seq += 1
            node.state, node.operation_id, node.admitted_seq = "admitted", job.id, run.seq
        storage.flush()
        if not is_leader():
            storage.rollback()
            return 0
        return int(job is not None)


def advance_graphs(repository, *, is_leader=lambda: True):
    """Settle every running graph run and admit ready children; returns the number of new jobs."""
    with Session(repository.engine) as reader:
        slots = reader.execute(
            select(RoutineGraphRun.id, RoutineGraphRun.scheduled_for, RoutineGraph.anchor_id)
            .join(RoutineGraph, RoutineGraph.id == RoutineGraphRun.graph_id)
            .where(RoutineGraphRun.state == "running").order_by(RoutineGraphRun.id)
        ).all()
    admitted = 0
    for run_id, due, anchor_id in slots:
        for node_id, schedule_id in _settle(repository, run_id, utc(due), anchor_id, is_leader):
            if not is_leader():
                return admitted
            admitted += _admit(repository, run_id, node_id, schedule_id, utc(due), is_leader)
    return admitted
