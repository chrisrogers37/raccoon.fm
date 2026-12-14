"""Transport-neutral, side-effect-free drafting of a routine as a small DAG of step groups.

One timed trigger starts a run; root nodes run at the trigger and every other node runs
only after ALL of its upstream nodes verified success in that same run. Node ids are local
labels inside one draft, never database ids. Nothing here reads a session or database,
calls a provider, schedules or activates anything; the scheduler cannot run a graph yet,
so every draft reports that it needs execution support.
"""

import heapq

from shuffify.services.routine_draft import (
    PREREQUISITES,
    PREREQUISITES_SCHEMA,
    SAFETY,
    SAFETY_SCHEMA,
    STEP_OUTPUT_SCHEMA,
    STEPS_INPUT_SCHEMA,
    TIMED_TRIGGER_INPUT_SCHEMA,
    TIMED_TRIGGER_OUTPUT_SCHEMA,
    InvalidRoutineDraft,
    exact_keys,
    numbered_steps,
    object_schema,
    parse_steps,
    parse_trigger,
    prerequisites_for,
)

MIN_NODES, MAX_NODES = 2, 12
UPSTREAM_RUNS_AFTER = "all_upstream_nodes_verified_success"
REASON = "graph_needs_execution_support"
RELEASE_RULE = "all_upstream_nodes_verified_success_in_same_run"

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
        "support": {"type": "string", "const": "requires_additional_execution_support"},
        "reasons": {"type": "array", "items": {"type": "string", "const": REASON}},
    }),
})


def _label(value):
    if type(value) is not int or not 1 <= value <= MAX_NODES:
        raise InvalidRoutineDraft()
    return value


def _order(dependencies):
    """Validate ``{id: depends_on}`` and return ids in deterministic topological order."""
    downstream = {node: [] for node in dependencies}
    for node, upstream in dependencies.items():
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


def draft_routine_graph(arguments):
    """Propose a routine DAG from structured arguments; never activates or writes anything."""
    arguments = exact_keys(arguments, ("trigger", "nodes"))
    trigger, schedule = parse_trigger(arguments["trigger"])
    if schedule is None:  # after_success triggers are not timed
        raise InvalidRoutineDraft()
    raw = arguments["nodes"]
    if not isinstance(raw, list) or not MIN_NODES <= len(raw) <= MAX_NODES:
        raise InvalidRoutineDraft()
    nodes = {}
    for item in raw:
        item = exact_keys(item, ("id", "depends_on", "steps"))
        if _label(item["id"]) in nodes:
            raise InvalidRoutineDraft()
        depends_on = item["depends_on"]
        nodes[item["id"]] = (depends_on, parse_steps(item["steps"]))
    order = _order({node: depends_on for node, (depends_on, _) in nodes.items()})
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
    return {
        "status": "draft",
        "safety": dict(SAFETY),
        "trigger": {**trigger, **schedule},
        "nodes": output,
        "prerequisites": [name for name in PREREQUISITES if name in needed],
        "release_rule": RELEASE_RULE,
        "execution": {"support": "requires_additional_execution_support", "reasons": [REASON]},
    }
