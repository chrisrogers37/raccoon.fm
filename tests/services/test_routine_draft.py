"""Routine drafting: structured arguments in, a side-effect-free proposal out."""

import copy
import json

import jsonschema
import pytest

from shuffify.schemas.routine_requests import RoutineDefinition
from shuffify.services.routine_draft import (
    EFFECTS,
    INPUT_SCHEMA,
    INVALID_MESSAGE,
    OUTPUT_SCHEMA,
    InvalidRoutineDraft,
    draft_routine,
    routine_definition,
)
from shuffify.services.schedule_utils import normalize_timing

WEEKLY = {"kind": "weekly", "time": "08:00", "weekday": "fri", "timezone": "America/New_York"}
DAILY = {"kind": "daily", "time": "07:30", "timezone": "UTC"}
COLLECT, ADD, SHUFFLE = {"action": "collect"}, {"action": "add", "count": 5}, {"action": "shuffle"}


def args(trigger=WEEKLY, *steps):
    return {"trigger": trigger, "steps": list(steps)}


def test_collect_checks_any_existing_collection_while_add_requires_one():
    base = ["select_target_playlist", "check_target_editable"]
    assert draft_routine(args(WEEKLY, COLLECT))["prerequisites"] == [
        *base, "check_saved_sources", "check_existing_linked_collection",
    ]
    assert draft_routine(args(WEEKLY, COLLECT, SHUFFLE))["prerequisites"] == [
        *base, "check_saved_sources", "check_existing_linked_collection",
    ]
    assert draft_routine(args(WEEKLY, SHUFFLE))["prerequisites"] == base
    assert draft_routine(args(WEEKLY, ADD))["prerequisites"] == [
        *base, "check_linked_collection", "check_drip_enabled",
    ]


def test_weekly_three_step_draft_is_explicit_and_needs_execution_support():
    arguments = args(WEEKLY, COLLECT, ADD, SHUFFLE)
    before = copy.deepcopy(arguments)
    draft = draft_routine(arguments)
    assert arguments == before
    json.dumps(draft)
    assert draft["status"] == "draft"
    assert draft["safety"] == {
        "draft_only": True, "activated": False, "writes": False,
        "prerequisites_verified": False, "activation_available": False,
    }
    assert draft["trigger"] == {
        **WEEKLY, "schedule_type": "cron", "schedule_value": "0 8 * * fri", "if_clock_repeats": "may_run_twice",
    }
    assert draft["steps"] == [
        {"action": "collect", "position": 1, "runs_after": "trigger", "effect": EFFECTS["collect"]},
        {"action": "add", "count": 5, "position": 2, "runs_after": "previous_step_success",
         "effect": EFFECTS["add"]},
        {"action": "shuffle", "position": 3, "runs_after": "previous_step_success", "effect": EFFECTS["shuffle"]},
    ]
    assert draft["prerequisites"] == [
        "select_target_playlist", "check_target_editable", "check_saved_sources",
        "check_linked_collection", "check_drip_enabled",
    ]
    assert draft["execution"] == {
        "support": "requires_additional_execution_support",
        "job_type": None,
        "reasons": ["step_combination_needs_execution_support"],
    }
    with pytest.raises(InvalidRoutineDraft):
        routine_definition(arguments)


def test_daily_collect_and_add_maps_to_saved_job_type_and_reviewable_definition():
    arguments = args(DAILY, COLLECT, ADD)
    draft = draft_routine(arguments)
    assert draft["execution"] == {"support": "supported", "job_type": "raid_and_drip", "reasons": []}
    definition = routine_definition(arguments)
    assert definition == {
        "job_type": "raid_and_drip",
        "algorithm_name": None,
        "algorithm_params": {"drip_count": 5},
        "timing": DAILY,
    }
    RoutineDefinition(**definition)
    assert normalize_timing(definition["timing"])["schedule_value"] == "30 7 * * *"


@pytest.mark.parametrize(
    ("steps", "job_type", "name", "params"),
    [
        ([COLLECT], "raid", None, {}),
        ([SHUFFLE], "shuffle", "BasicShuffle", {}),
        ([COLLECT, SHUFFLE], "raid_and_shuffle", "BasicShuffle", {}),
        ([ADD], "drip", None, {"drip_count": 5}),
    ],
)
def test_other_compatible_groups(steps, job_type, name, params):
    definition = routine_definition(args(WEEKLY, *steps))
    assert (definition["job_type"], definition["algorithm_name"], definition["algorithm_params"]) == (
        job_type, name, params,
    )
    assert definition["timing"] == WEEKLY
    RoutineDefinition(**definition)


def test_add_then_shuffle_is_valid_draft_but_not_convertible():
    draft = draft_routine(args(WEEKLY, ADD, SHUFFLE))
    assert draft["execution"]["support"] == "requires_additional_execution_support"
    assert draft["execution"]["job_type"] is None
    with pytest.raises(InvalidRoutineDraft):
        routine_definition(args(WEEKLY, ADD, SHUFFLE))


def test_interval_trigger():
    draft = draft_routine(args({"kind": "interval", "interval": "every_6h", "timezone": "Europe/London"}, SHUFFLE))
    assert draft["trigger"]["schedule_type"] == "interval"
    assert draft["trigger"]["schedule_value"] == "every_6h"
    assert draft["execution"]["support"] == "supported"


def test_after_success_names_no_routine_and_needs_execution_support():
    arguments = args({"kind": "after_success"}, COLLECT)
    draft = draft_routine(arguments)
    assert draft["trigger"] == {"kind": "after_success"}
    assert draft["steps"][0]["runs_after"] == "prerequisite_routine_success"
    assert "select_prerequisite_routine" in draft["prerequisites"]
    assert draft["execution"] == {
        "support": "requires_additional_execution_support",
        "job_type": None,
        "reasons": ["trigger_needs_execution_support"],
    }
    with pytest.raises(InvalidRoutineDraft):
        routine_definition(arguments)


BAD_TRIGGERS = [
    {"kind": "daily", "time": "07:30"},  # missing zone
    {"kind": "daily", "time": "07:30", "timezone": ""},
    {"kind": "daily", "time": "07:30", "timezone": "EST"},  # ambiguous abbreviation
    {"kind": "daily", "time": "07:30", "timezone": "+05:00"},
    {"kind": "daily", "time": "07:30", "timezone": "Mars/Base"},
    {"kind": "daily", "time": "07:30", "timezone": 5},
    {"kind": "daily", "time": "7:30", "timezone": "UTC"},
    {"kind": "daily", "time": "24:00", "timezone": "UTC"},
    {"kind": "daily", "time": "07:30", "weekday": "fri", "timezone": "UTC"},
    {"kind": "weekly", "time": "08:00", "timezone": "UTC"},
    {"kind": "weekly", "time": "08:00", "weekday": "friday", "timezone": "UTC"},
    {"kind": "interval", "interval": "every_6h"},
    {"kind": "interval", "interval": "hourly", "timezone": "UTC"},
    {"kind": "advanced", "expression": "* * * * *", "timezone": "UTC"},
    {"kind": "after_success", "routine": "Weekly mix"},
    {"kind": "after_success", "timezone": "UTC"},
    {"timezone": "UTC"},
    {"kind": ["daily"], "time": "07:30", "timezone": "UTC"},
    "daily",
    None,
]


@pytest.mark.parametrize("trigger", BAD_TRIGGERS)
def test_bad_triggers_are_refused_with_fixed_message(trigger):
    with pytest.raises(InvalidRoutineDraft) as error:
        draft_routine(args(trigger, COLLECT))
    assert str(error.value) == INVALID_MESSAGE


BAD_STEPS = [
    [],
    [COLLECT, ADD, SHUFFLE, COLLECT],
    [COLLECT, COLLECT],
    [SHUFFLE, COLLECT],
    [ADD, COLLECT],
    [SHUFFLE, ADD],
    [{"action": "add"}],
    [{"action": "add", "count": True}],
    [{"action": "add", "count": 5.0}],
    [{"action": "add", "count": "5"}],
    [{"action": "add", "count": 0}],
    [{"action": "add", "count": 51}],
    [{"action": "collect", "count": 5}],
    [{"action": "shuffle", "algorithm": "Balanced"}],
    [{"action": "shuffle", "playlist_id": "abc"}],
    [{"action": "rotate"}],
    [{"action": ["collect"]}],
    [{}],
    ["collect"],
    "collect",
    None,
]


@pytest.mark.parametrize("steps", BAD_STEPS)
def test_bad_steps_are_refused_without_echo(steps):
    with pytest.raises(InvalidRoutineDraft) as error:
        draft_routine({"trigger": WEEKLY, "steps": steps})
    assert str(error.value) == INVALID_MESSAGE
    assert "abc" not in str(error.value)


@pytest.mark.parametrize(
    "arguments",
    [None, [], "x", {}, {"trigger": WEEKLY}, {"steps": [COLLECT]}, {**args(WEEKLY, COLLECT), "name": "Mine"}],
)
def test_arguments_accept_only_trigger_and_steps(arguments):
    with pytest.raises(InvalidRoutineDraft):
        draft_routine(arguments)


@pytest.mark.parametrize("count", [1, 50])
def test_count_range_edges(count):
    assert draft_routine(args(WEEKLY, {"action": "add", "count": count}))["steps"][0]["count"] == count


def test_schemas_are_closed_inlined_json():
    def walk(node):
        if isinstance(node, dict):
            assert "$ref" not in node and "$defs" not in node and "definitions" not in node
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for schema in (INPUT_SCHEMA, OUTPUT_SCHEMA):
        walk(schema)
        json.dumps(schema)
    steps = INPUT_SCHEMA["properties"]["steps"]
    assert (steps["minItems"], steps["maxItems"]) == (1, 3)
    assert {option["properties"]["action"]["const"] for option in steps["items"]["oneOf"]} == {
        "collect", "add", "shuffle",
    }
    assert {option["properties"]["kind"]["const"] for option in INPUT_SCHEMA["properties"]["trigger"]["oneOf"]} == {
        "weekly", "daily", "interval", "after_success",
    }


def test_output_matches_its_schema():
    jsonschema = pytest.importorskip("jsonschema")
    for arguments in (
        args(WEEKLY, COLLECT, ADD, SHUFFLE),
        args(DAILY, COLLECT, ADD),
        args({"kind": "after_success"}, SHUFFLE),
    ):
        jsonschema.validate(arguments, INPUT_SCHEMA)
        jsonschema.validate(draft_routine(arguments), OUTPUT_SCHEMA)


def test_step_effects_match_the_executors_and_never_promise_exactly_n():
    steps = draft_routine(args(WEEKLY, COLLECT, ADD, SHUFFLE))["steps"]
    collect, add, shuffle = (step["effect"] for step in steps)
    assert collect == {"stages": "finds", "appends_to": "linked_collection_if_linked", "adds_to_target": False}
    assert add["count_is"] == "maximum" and add["exactly_count_guaranteed"] is False
    assert add["source"] == "linked_collection" and add["placement"] == "start_of_target"
    assert add["skips_tracks_already_in_target"] is True and add["removes_selected_from_collection"] is True
    assert shuffle == {"acts_on": "target", "limited_to_new_finds": False}
    steps[1]["effect"]["count_is"] = "exact"  # a returned effect is a copy
    assert EFFECTS["add"]["count_is"] == "maximum"
    validator = jsonschema.Draft202012Validator(OUTPUT_SCHEMA)
    validator.validate(draft_routine(args(WEEKLY, COLLECT, ADD, SHUFFLE)))
    forged = draft_routine(args(WEEKLY, ADD))
    forged["steps"][0]["effect"]["count_is"] = "exact"
    assert not validator.is_valid(forged)


def test_web_definition_is_unaffected_by_effects():
    definition = routine_definition(args(DAILY, COLLECT, ADD))
    assert set(definition) == {"job_type", "algorithm_name", "algorithm_params", "timing"}
    assert "effect" not in json.dumps(definition)


def test_repeated_wall_clock_and_collection_scope_are_explicit():
    trigger = {"kind": "daily", "time": "01:30", "timezone": "America/New_York"}
    draft = draft_routine(args(trigger, COLLECT, ADD))
    assert draft["trigger"]["if_clock_repeats"] == "may_run_twice"
    assert draft["steps"][1]["effect"]["limited_to_new_finds"] is False


@pytest.mark.parametrize("steps", [[SHUFFLE, COLLECT], [ADD, {**ADD, "count": 2}]])
def test_schema_and_parser_both_reject_invalid_step_sequences(steps):
    request = args(WEEKLY, *steps)
    assert not jsonschema.Draft202012Validator(INPUT_SCHEMA).is_valid(request)
    with pytest.raises(InvalidRoutineDraft):
        draft_routine(request)


def test_newest_first_is_exact_in_drafts_definitions_and_graphs():
    from shuffify.services import routine_graph

    step = {"action": "shuffle", "method": "newest_first"}
    request = args(WEEKLY, COLLECT, step)
    jsonschema.validate(request, INPUT_SCHEMA)
    draft = draft_routine(request)
    jsonschema.validate(draft, OUTPUT_SCHEMA)
    assert draft["steps"][-1]["method"] == "newest_first"
    saved = routine_definition(request)
    assert saved["algorithm_name"] == "NewestFirstShuffle"
    assert saved["algorithm_params"] == {"jitter": 1}
    graph = {"trigger": WEEKLY, "nodes": [
        {"id": 1, "depends_on": [], "steps": [ADD]},
        {"id": 2, "depends_on": [1], "steps": [step]},
    ]}
    jsonschema.validate(graph, routine_graph.INPUT_SCHEMA)
    result = routine_graph.draft_routine_graph(graph)
    jsonschema.validate(result, routine_graph.OUTPUT_SCHEMA)
    assert result["nodes"][1]["steps"][0]["method"] == "newest_first"


@pytest.mark.parametrize("method", [None, "newest_release", True, {}, ""])
def test_never_substitute_random_shuffle_for_unknown_order(method):
    with pytest.raises(InvalidRoutineDraft):
        draft_routine(args(WEEKLY, {"action": "shuffle", "method": method}))
