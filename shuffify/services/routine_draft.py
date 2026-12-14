"""Transport-neutral, side-effect-free routine drafting.

A personal agent (or a later website assistant) turns natural language into the
structured arguments below; nothing here parses free text, reads a session or
database, calls a provider, or activates anything. ``draft_routine`` returns a
plain proposal; ``routine_definition`` returns a ``RoutineDefinition``-shaped
dict only for drafts that map exactly onto an existing saved job type.
"""

import re
from itertools import combinations

from shuffify.enums import JOB_STEPS, IntervalValue
from shuffify.schemas.playlist_setup_requests import DRIP_COUNT_RANGE
from shuffify.services.schedule_utils import NAMED_WEEKDAYS, TIME_RE, normalize_timing

INVALID_MESSAGE = "The routine draft arguments are invalid."
UNSUPPORTED_MESSAGE = "This routine draft needs additional execution support."

ALGORITHM_NAME = "BasicShuffle"
NEWEST_FIRST = "newest_first"
# Steps in the only order they may appear, each at most once.
ACTIONS = ("collect", "add", "shuffle")
# The executor step each action runs as, from JOB_STEPS.
EXECUTOR_STEPS = {"collect": "raid", "add": "drip", "shuffle": "shuffle"}
INTERVALS = tuple(value.value for value in IntervalValue)
MAX_STEPS = len(ACTIONS)

# Region/City style IANA names or UTC; offsets and abbreviations such as EST are ambiguous.
ZONE_PATTERN = r"^(UTC|[A-Za-z_]+(/[A-Za-z0-9_+-]+)+)$"
ZONE_MAX_LENGTH = 64
_ZONE_RE = re.compile(ZONE_PATTERN)

PREREQUISITES = (
    "select_target_playlist",
    "check_target_editable",
    "select_prerequisite_routine",
    "check_saved_sources",
    "check_existing_linked_collection",
    "check_linked_collection",
    "check_drip_enabled",
)
RUNS_AFTER = ("trigger", "prerequisite_routine_success", "previous_step_success")
REASONS = ("trigger_needs_execution_support", "step_combination_needs_execution_support")
SUPPORT = ("supported", "requires_additional_execution_support")


class InvalidRoutineDraft(ValueError):
    """Untrusted draft arguments were refused; the message is fixed and safe to show."""

    def __init__(self, message=INVALID_MESSAGE):
        super().__init__(message)


def object_schema(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties if required is None else required),
        "additionalProperties": False,
    }


_ZONE = {"type": "string", "pattern": ZONE_PATTERN, "maxLength": ZONE_MAX_LENGTH}
_TIME = {"type": "string", "pattern": TIME_RE.pattern}
_WEEKDAY = {"type": "string", "enum": list(NAMED_WEEKDAYS)}
_INTERVAL = {"type": "string", "enum": list(INTERVALS)}


def _kind(kind):
    return {"type": "string", "const": kind}


_COUNT = {
    "type": "integer",
    "minimum": DRIP_COUNT_RANGE[0],
    "maximum": DRIP_COUNT_RANGE[1],
    "description": "The most tracks moved per run. Fewer may move and exactly this many is never promised.",
}

_TIMING_PROPERTIES = {
    "weekly": {"kind": _kind("weekly"), "time": _TIME, "weekday": _WEEKDAY, "timezone": _ZONE},
    "daily": {"kind": _kind("daily"), "time": _TIME, "timezone": _ZONE},
    "interval": {"kind": _kind("interval"), "interval": _INTERVAL, "timezone": _ZONE},
}
_AFTER_SUCCESS = {"kind": _kind("after_success")}
_SCHEDULE_FIELDS = {
    "schedule_type": {"type": "string", "enum": ["cron", "interval"]},
    "schedule_value": {"type": "string", "maxLength": 100},
    "if_clock_repeats": {"type": "string", "enum": ["may_run_twice", "elapsed_interval"]},
}

TIMED_TRIGGER_INPUT_SCHEMA = {"oneOf": [object_schema(props) for props in _TIMING_PROPERTIES.values()]}
TIMED_TRIGGER_OUTPUT_SCHEMA = {
    "oneOf": [object_schema({**props, **_SCHEDULE_FIELDS}) for props in _TIMING_PROPERTIES.values()],
}
STEPS_INPUT_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "maxItems": MAX_STEPS,
    "uniqueItems": True,
    "description": (
        "An ordered subset of collect, add and shuffle with each used at most once. "
        "Effects are described on the tool."
    ),
    # Constrain action order even when repeated Adds would have different counts.
    "anyOf": [
        {
            "minItems": size, "maxItems": size,
            "prefixItems": [{"properties": {"action": _kind(action)}} for action in ordered],
        }
        for size in range(1, MAX_STEPS + 1)
        for ordered in combinations(ACTIONS, size)
    ],
    "items": {
        "oneOf": [
            object_schema({"action": _kind("collect")}),
            object_schema({"action": _kind("add"), "count": _COUNT}),
            object_schema({"action": _kind("shuffle")}),
            object_schema({"action": _kind("shuffle"), "method": _kind(NEWEST_FIRST)}),
        ],
    },
}

INPUT_SCHEMA = object_schema({
    "trigger": {"oneOf": [*TIMED_TRIGGER_INPUT_SCHEMA["oneOf"], object_schema(_AFTER_SUCCESS)]},
    "steps": STEPS_INPUT_SCHEMA,
})

_STEP_BASE = {
    "position": {"type": "integer", "minimum": 1, "maximum": MAX_STEPS},
    "runs_after": {"type": "string", "enum": list(RUNS_AFTER)},
}
# Machine-readable effect of each step as the existing executors run it (raid, drip, shuffle).
EFFECTS = {
    "collect": {
        "stages": "finds", "appends_to": "linked_collection_if_linked", "adds_to_target": False,
    },
    "add": {
        "count_is": "maximum", "source": "linked_collection", "skips_tracks_already_in_target": True,
        "placement": "start_of_target", "removes_selected_from_collection": True,
        "exactly_count_guaranteed": False, "limited_to_new_finds": False,
    },
    "shuffle": {"acts_on": "target", "limited_to_new_finds": False},
}


def _effect_schema(action):
    return object_schema({
        key: {"type": "boolean" if isinstance(value, bool) else "string", "const": value}
        for key, value in EFFECTS[action].items()
    })


STEP_OUTPUT_SCHEMA = {
    "oneOf": [
        object_schema({**_STEP_BASE, "action": _kind("collect"), "effect": _effect_schema("collect")}),
        object_schema({**_STEP_BASE, "action": _kind("add"), "count": _COUNT, "effect": _effect_schema("add")}),
        object_schema({**_STEP_BASE, "action": _kind("shuffle"), "effect": _effect_schema("shuffle")}),
        object_schema({**_STEP_BASE, "action": _kind("shuffle"), "method": _kind(NEWEST_FIRST),
                       "effect": _effect_schema("shuffle")}),
    ],
}
SAFETY = {
    "draft_only": True, "activated": False, "writes": False,
    "prerequisites_verified": False, "activation_available": False,
}
SAFETY_SCHEMA = object_schema({key: {"type": "boolean", "const": value} for key, value in SAFETY.items()})
PREREQUISITES_SCHEMA = {"type": "array", "uniqueItems": True, "items": {"type": "string", "enum": list(PREREQUISITES)}}
OUTPUT_SCHEMA = object_schema({
    "status": _kind("draft"),
    "safety": SAFETY_SCHEMA,
    "trigger": {"oneOf": [*TIMED_TRIGGER_OUTPUT_SCHEMA["oneOf"], object_schema(_AFTER_SUCCESS)]},
    "steps": {"type": "array", "minItems": 1, "maxItems": MAX_STEPS, "items": STEP_OUTPUT_SCHEMA},
    "prerequisites": PREREQUISITES_SCHEMA,
    "execution": object_schema({
        "support": {"type": "string", "enum": list(SUPPORT)},
        "job_type": {"type": ["string", "null"], "enum": [*(str(job.value) for job in JOB_STEPS), None]},
        "reasons": {"type": "array", "uniqueItems": True, "items": {"type": "string", "enum": list(REASONS)}},
    }),
})


def exact_keys(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise InvalidRoutineDraft()
    return value


def parse_trigger(raw):
    if not isinstance(raw, dict):
        raise InvalidRoutineDraft()
    if raw.get("kind") == "after_success":
        return exact_keys(raw, _AFTER_SUCCESS), None
    properties = _TIMING_PROPERTIES.get(raw.get("kind")) if isinstance(raw.get("kind"), str) else None
    if properties is None:
        raise InvalidRoutineDraft()
    timing = dict(exact_keys(raw, properties))
    zone = timing["timezone"]
    if not isinstance(zone, str) or len(zone) > ZONE_MAX_LENGTH or not _ZONE_RE.fullmatch(zone):
        raise InvalidRoutineDraft()
    try:
        fields = normalize_timing(timing)
    except (TypeError, ValueError) as error:
        raise InvalidRoutineDraft() from error
    return timing, {
        "schedule_type": str(fields["schedule_type"].value), "schedule_value": fields["schedule_value"],
        "if_clock_repeats": "elapsed_interval" if timing["kind"] == "interval" else "may_run_twice",
    }


def parse_steps(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_STEPS:
        raise InvalidRoutineDraft()
    steps, last = [], -1
    for item in raw:
        if not isinstance(item, dict) or item.get("action") not in ACTIONS:
            raise InvalidRoutineDraft()
        action = item["action"]
        if action == "add":
            count = exact_keys(item, ("action", "count"))["count"]
            if type(count) is not int or not DRIP_COUNT_RANGE[0] <= count <= DRIP_COUNT_RANGE[1]:
                raise InvalidRoutineDraft()
        elif action == "shuffle" and "method" in item:
            if exact_keys(item, ("action", "method"))["method"] != NEWEST_FIRST:
                raise InvalidRoutineDraft()
        else:
            exact_keys(item, ("action",))
        position = ACTIONS.index(action)
        if position <= last:  # repeated or out of order
            raise InvalidRoutineDraft()
        last = position
        steps.append(dict(item))
    return steps


def job_type_for(steps):
    wanted = tuple(EXECUTOR_STEPS[step["action"]] for step in steps)
    return next((job for job, executed in JOB_STEPS.items() if executed == wanted), None)


def prerequisites_for(trigger, steps):
    actions = {step["action"] for step in steps}
    needed = {"select_target_playlist", "check_target_editable"}
    if trigger["kind"] == "after_success":
        needed.add("select_prerequisite_routine")
    if "collect" in actions:
        needed.add("check_saved_sources")
        if "add" not in actions:  # Collect needs no collection, but any linked one must be distinct and editable
            needed.add("check_existing_linked_collection")
    if "add" in actions:  # Add needs a distinct editable linked collection with Drip enabled
        needed.update({"check_linked_collection", "check_drip_enabled"})
    return [name for name in PREREQUISITES if name in needed]


def numbered_steps(steps, first):
    """Steps with positions; step 1 runs after ``first``, later steps after the previous success."""
    return [
        {
            **step,
            "position": number,
            "runs_after": first if number == 1 else "previous_step_success",
            "effect": dict(EFFECTS[step["action"]]),
        }
        for number, step in enumerate(steps, 1)
    ]


def mark_target_selected(draft):
    for item in [draft, *draft.get("nodes", [])]:
        item["prerequisites"].remove("select_target_playlist")


def draft_routine(arguments):
    """Propose a routine from structured arguments; never activates or writes anything."""
    arguments = exact_keys(arguments, ("trigger", "steps"))
    trigger, schedule = parse_trigger(arguments["trigger"])
    steps = parse_steps(arguments["steps"])
    first = "trigger" if schedule else "prerequisite_routine_success"
    found = job_type_for(steps)
    job_type = found if schedule else None
    reasons = []
    if schedule is None:
        reasons.append("trigger_needs_execution_support")
    if found is None:
        reasons.append("step_combination_needs_execution_support")
    return {
        "status": "draft",
        "safety": dict(SAFETY),
        "trigger": {**trigger, **(schedule or {})},
        "steps": numbered_steps(steps, first),
        "prerequisites": prerequisites_for(trigger, steps),
        "execution": {
            "support": "requires_additional_execution_support" if reasons else "supported",
            "job_type": str(job_type.value) if job_type else None,
            "reasons": reasons,
        },
    }


def trigger_input(trigger):
    """Drop derived display fields before validating a proposed schedule as a command."""
    return {key: value for key, value in trigger.items() if key not in _SCHEDULE_FIELDS}


def routine_definition(arguments):
    """The RoutineDefinition dict for a draft that maps exactly onto one saved job type.

    Takes the same arguments as ``draft_routine``; a draft needing more execution support
    is refused whole, never converted to a subset of its steps.
    """
    draft = draft_routine(arguments)
    if draft["execution"]["support"] != "supported":
        raise InvalidRoutineDraft(UNSUPPORTED_MESSAGE)
    steps = {step["action"]: step for step in draft["steps"]}
    algorithm = ALGORITHM_NAME if "shuffle" in steps else None
    params = {"drip_count": steps["add"]["count"]} if "add" in steps else {}
    if steps.get("shuffle", {}).get("method") == NEWEST_FIRST:
        # The algorithm's default jitter randomizes groups of five.
        algorithm = "NewestFirstShuffle"
        params["jitter"] = 1
    return {
        "job_type": draft["execution"]["job_type"],
        "algorithm_name": algorithm,
        "algorithm_params": params,
        "timing": trigger_input(draft["trigger"]),
    }
