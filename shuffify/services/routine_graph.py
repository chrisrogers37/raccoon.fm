"""Transport-neutral, side-effect-free drafting of a routine as a small DAG of step groups.

One timed trigger starts a run; root nodes run at the trigger and every other node runs
only after ALL of its upstream nodes verified success in that same run. Node ids are local
labels inside one draft. A draft reports whether each node fits the scheduler's executor,
without reading storage or calling a provider. Activation requires a separate owner approval.
The durable scheduler uses ``ready_nodes`` to determine which children can start.
"""

import heapq

from shuffify.services.routine_draft import (
    PREREQUISITES,
    PREREQUISITES_SCHEMA,
    SAFETY,
    SAFETY_SCHEMA,
    STEP_OUTPUT_SCHEMA,
    STEPS_INPUT_SCHEMA,
    SUPPORT,
    TIMED_TRIGGER_INPUT_SCHEMA,
    TIMED_TRIGGER_OUTPUT_SCHEMA,
    InvalidRoutineDraft,
    exact_keys,
    job_type_for,
    numbered_steps,
    object_schema,
    parse_steps,
    parse_trigger,
    prerequisites_for,
)

MIN_NODES, MAX_NODES = 2, 12
UPSTREAM_RUNS_AFTER = "all_upstream_nodes_verified_success"
REASON = "step_combination_needs_execution_support"
RELEASE_RULE = "all_upstream_nodes_verified_success_in_same_run"
VERIFIED = "verified_success"  # the only outcome that releases downstream nodes

_ID = {"type": "integer", "minimum": 1, "maximum": MAX_NODES}
_DEPENDS_ON = {"type": "array", "uniqueItems": True, "maxItems": MAX_NODES - 1, "items": _ID}

INPUT_SCHEMA = object_schema({
    "trigger": TIMED_TRIGGER_INPUT_SCHEMA,
    "nodes": {
        "type": "array",
        "minItems": MIN_NODES,
        "maxItems": MAX_NODES,
        "description": (
            "Nodes have unique local ids and depends_on lists upstream ids with no self references or cycles. "
            "Several independent roots with an empty depends_on all start at the one shared schedule."
        ),
        "items": object_schema({"id": _ID, "depends_on": _DEPENDS_ON, "steps": STEPS_INPUT_SCHEMA}),
    },
})


def _graph_step(variant):
    runs_after = {"type": "string", "enum": ["trigger", UPSTREAM_RUNS_AFTER, "previous_step_success"]}
    return {**variant, "properties": {**variant["properties"], "runs_after": runs_after}}


OUTPUT_SCHEMA = object_schema({
    "status": {"type": "string", "const": "draft"},
    "safety": SAFETY_SCHEMA,
    "trigger": TIMED_TRIGGER_OUTPUT_SCHEMA,
    "nodes": {
        "type": "array",
        "minItems": MIN_NODES,
        "maxItems": MAX_NODES,
        "description": "Deterministic topological order, lowest id first among ready nodes.",
        "items": object_schema({
            "id": _ID,
            "depends_on": _DEPENDS_ON,
            "steps": {
                "type": "array",
                "minItems": 1,
                "items": {"oneOf": [_graph_step(variant) for variant in STEP_OUTPUT_SCHEMA["oneOf"]]},
            },
            "prerequisites": PREREQUISITES_SCHEMA,
        }),
    },
    "prerequisites": PREREQUISITES_SCHEMA,
    "release_rule": {"type": "string", "const": RELEASE_RULE},
    "execution": object_schema({
        "support": {"type": "string", "enum": list(SUPPORT)},
        "reasons": {"type": "array", "items": {"type": "string", "const": REASON}},
    }),
})


def _label(value):
    if type(value) is not int or not 1 <= value <= MAX_NODES:
        raise InvalidRoutineDraft()
    return value


def _order(dependencies, *, allow_single=False):
    """Validate ``{id: depends_on}`` and return ids in deterministic topological order."""
    minimum = 1 if allow_single else MIN_NODES
    if not isinstance(dependencies, dict) or not minimum <= len(dependencies) <= MAX_NODES:
        raise InvalidRoutineDraft()
    downstream = {node: [] for node in dependencies}
    for node, upstream in dependencies.items():
        _label(node)
        if not isinstance(upstream, list):
            raise InvalidRoutineDraft()
        for parent in upstream:  # validate every entry before hashing any of them
            if _label(parent) == node or parent not in dependencies:  # self reference or dangling
                raise InvalidRoutineDraft()
        if len(set(upstream)) != len(upstream):
            raise InvalidRoutineDraft()
        for parent in upstream:
            downstream[parent].append(node)
    waiting = {node: len(upstream) for node, upstream in dependencies.items()}
    heap = [node for node, count in waiting.items() if not count]
    heapq.heapify(heap)
    order = []
    while heap:
        node = heapq.heappop(heap)
        order.append(node)
        for child in downstream[node]:
            waiting[child] -= 1
            if not waiting[child]:
                heapq.heappush(heap, child)
    if len(order) != len(dependencies):  # a cycle never reaches zero
        raise InvalidRoutineDraft()
    return order


def draft_routine_graph(arguments, *, allow_single=False):
    """Propose a routine DAG from structured arguments; never activates or writes anything.

    ``allow_single`` lets activation of one new routine use the same shape; drafts keep two or more nodes.
    """
    arguments = exact_keys(arguments, ("trigger", "nodes"))
    trigger, schedule = parse_trigger(arguments["trigger"])
    if schedule is None:  # after_success triggers are not timed
        raise InvalidRoutineDraft()
    raw = arguments["nodes"]
    minimum = 1 if allow_single else MIN_NODES
    if not isinstance(raw, list) or not minimum <= len(raw) <= MAX_NODES:
        raise InvalidRoutineDraft()
    nodes = {}
    for item in raw:
        item = exact_keys(item, ("id", "depends_on", "steps"))
        if _label(item["id"]) in nodes:
            raise InvalidRoutineDraft()
        depends_on = item["depends_on"]
        nodes[item["id"]] = (depends_on, parse_steps(item["steps"]))
    order = _order({node: depends_on for node, (depends_on, _) in nodes.items()}, allow_single=allow_single)
    output = []
    for node in order:
        depends_on, steps = nodes[node]
        first = UPSTREAM_RUNS_AFTER if depends_on else "trigger"
        output.append({
            "id": node,
            "depends_on": sorted(depends_on),
            "steps": numbered_steps(steps, first),
            "prerequisites": prerequisites_for(trigger, steps),
        })
    needed = {name for node in output for name in node["prerequisites"]}
    supported = all(job_type_for(steps) is not None for _, steps in nodes.values())
    return {
        "status": "draft",
        "safety": dict(SAFETY),
        "trigger": {**trigger, **schedule},
        "nodes": output,
        "prerequisites": [name for name in PREREQUISITES if name in needed],
        "release_rule": RELEASE_RULE,
        "execution": {
            "support": "supported" if supported else "requires_additional_execution_support",
            "reasons": [] if supported else [REASON],
        },
    }


def _same(left, right):
    return type(left) is type(right) and left == right


def _sequence(value):
    return type(value) is int and value >= 1


def ready_nodes(plan, run, outcomes, admitted, *, allow_single=False):
    """Ids of unadmitted downstream nodes whose ancestors all verified success in ``run``.

    ``plan`` is a ``draft_routine_graph`` result; ``run`` is the trusted identity
    ``{"workspace_id", "revision", "run_id"}``; ``admitted`` the node ids already admitted
    for this run (roots are admitted by the trigger). ``outcomes`` are trusted
    ``{**run, "node_id", "result", "admitted_seq", "verified_seq"}`` records. Caller contract:
    the two sequences are positive integers from the run's durable event order (not
    timestamps, not list position or notification arrival), ``admitted_seq`` being when the
    node was admitted and ``verified_seq`` when its success was verified. Outcomes from any
    other identity are ignored. A node counts as verified only if it was admitted, has
    exactly one distinct evidence record (exact duplicates count once) that is
    ``verified_success`` with ``admitted_seq < verified_seq``, and each direct parent is
    verified with ``parent.verified_seq < node.admitted_seq``. Anything partial, uncertain,
    failed, stale, conflicting, malformed or out of order holds (a retry needs a new run
    id). Nodes that already have an outcome are never released again. Pure: nothing is
    stored, so durable de-duplication is the caller's job.
    """
    nodes = {node["id"]: node["depends_on"] for node in plan["nodes"]}
    order = _order(nodes, allow_single=allow_single)
    keys = ("workspace_id", "revision", "run_id")
    if not isinstance(run, dict) or set(run) != set(keys):
        raise InvalidRoutineDraft()
    results = {}
    for outcome in outcomes:
        if not all(key in outcome and _same(outcome[key], run[key]) for key in keys):
            continue
        node = outcome.get("node_id")
        if type(node) is not int or node not in nodes:
            raise InvalidRoutineDraft()
        evidence = tuple(outcome.get(key) for key in ("result", "admitted_seq", "verified_seq"))
        if not (isinstance(evidence[0], str) and _sequence(evidence[1]) and _sequence(evidence[2])):
            evidence = (None, None, None)  # malformed evidence can never advance
        results.setdefault(node, set()).add(evidence)
    try:
        admitted = list(admitted)
    except TypeError:
        raise InvalidRoutineDraft() from None
    if any(type(node) is not int or node not in nodes for node in admitted):  # before set(): True == 1
        raise InvalidRoutineDraft()
    admitted = set(admitted)
    verified = {}  # node -> (admitted_seq, verified_seq)
    for node in order:  # ancestors are always decided before descendants
        found = results.get(node, ())
        if node not in admitted or len(found) != 1:
            continue
        result, start, end = next(iter(found))
        if result == VERIFIED and start < end and all(
            parent in verified and verified[parent][1] < start for parent in nodes[node]
        ):
            verified[node] = (start, end)
    return [
        node for node in order
        if nodes[node] and node not in admitted and node not in results
        and all(parent in verified for parent in nodes[node])
    ]
