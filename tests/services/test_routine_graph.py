"""Routine DAG drafting."""

import copy
import json

import jsonschema
import pytest

from shuffify.services.routine_draft import EFFECTS, InvalidRoutineDraft, draft_routine
from shuffify.services.routine_graph import (
    INPUT_SCHEMA,
    OUTPUT_SCHEMA,
    draft_routine_graph,
)

WEEKLY = {"kind": "weekly", "time": "08:00", "weekday": "fri", "timezone": "America/New_York"}
COLLECT, ADD, SHUFFLE = {"action": "collect"}, {"action": "add", "count": 5}, {"action": "shuffle"}


def node(label, depends_on, *steps):
    return {"id": label, "depends_on": list(depends_on), "steps": list(steps or [SHUFFLE])}


def graph(*nodes, trigger=WEEKLY):
    return {"trigger": trigger, "nodes": list(nodes)}


DIAMOND = graph(
    node(4, [2, 3], SHUFFLE), node(2, [1], ADD), node(3, [1], SHUFFLE), node(1, [], COLLECT, ADD),
)


def test_diamond_draft_is_deterministic_closed_and_honest():
    arguments = copy.deepcopy(DIAMOND)
    draft = draft_routine_graph(arguments)
    assert arguments == DIAMOND  # untouched
    assert draft == draft_routine_graph(graph(*reversed(DIAMOND["nodes"])))
    json.dumps(draft)
    assert [item["id"] for item in draft["nodes"]] == [1, 2, 3, 4]
    assert draft["nodes"][0]["steps"] == [
        {"action": "collect", "position": 1, "runs_after": "trigger", "effect": EFFECTS["collect"]},
        {"action": "add", "count": 5, "position": 2, "runs_after": "previous_step_success",
         "effect": EFFECTS["add"]},
    ]
    assert draft["nodes"][3]["depends_on"] == [2, 3]
    assert draft["nodes"][3]["steps"][0]["runs_after"] == "all_upstream_nodes_verified_success"
    assert draft["trigger"]["schedule_value"] == "0 8 * * fri"
    assert draft["safety"] == {
        "draft_only": True, "activated": False, "writes": False,
        "prerequisites_verified": False, "activation_available": False,
    }
    assert draft["release_rule"] == "all_upstream_nodes_verified_success_in_same_run"
    assert draft["execution"] == {
        "support": "requires_additional_execution_support",
        "reasons": ["graph_needs_execution_support"],
    }
    assert draft["nodes"][0]["prerequisites"] == [
        "select_target_playlist", "check_target_editable", "check_saved_sources",
        "check_linked_collection", "check_drip_enabled",
    ]
    assert draft["prerequisites"] == draft["nodes"][0]["prerequisites"]
    assert OUTPUT_SCHEMA["additionalProperties"] is False
    assert INPUT_SCHEMA["properties"]["nodes"]["maxItems"] == 12


def test_node_steps_follow_the_single_routine_rules():
    for steps in ([COLLECT], [SHUFFLE], [COLLECT, ADD, SHUFFLE], [ADD, SHUFFLE]):
        draft = draft_routine_graph(graph(node(1, [], *steps), node(2, [1], *steps)))
        single = draft_routine({"trigger": WEEKLY, "steps": steps})
        assert draft["nodes"][0]["steps"] == single["steps"]
        assert draft["nodes"][0]["prerequisites"] == single["prerequisites"]


def test_collect_alone_checks_sources_without_requiring_a_linked_collection():
    single = draft_routine({"trigger": WEEKLY, "steps": [COLLECT]})
    assert "check_saved_sources" in single["prerequisites"]
    assert "check_existing_linked_collection" in single["prerequisites"]
    assert "check_linked_collection" not in single["prerequisites"]
    assert "check_linked_collection" in draft_routine({"trigger": WEEKLY, "steps": [ADD]})["prerequisites"]


def test_graph_nodes_separate_optional_collect_checks_from_required_add_checks():
    draft = draft_routine_graph(graph(node(1, [], COLLECT), node(2, [1], ADD), node(3, [2], COLLECT, ADD)))
    collect, add, both = (item["prerequisites"] for item in draft["nodes"])
    assert "check_existing_linked_collection" in collect and "check_linked_collection" not in collect
    assert "check_linked_collection" in add and "check_existing_linked_collection" not in add
    assert "check_linked_collection" in both and "check_existing_linked_collection" not in both
    assert {"check_existing_linked_collection", "check_linked_collection"} <= set(draft["prerequisites"])


def test_multiple_roots_and_fan_out_fan_in():
    draft = draft_routine_graph(graph(node(9, [3, 5]), node(5, []), node(3, []), node(12, [5])))
    assert [(item["id"], item["depends_on"]) for item in draft["nodes"]] == [
        (3, []), (5, []), (9, [3, 5]), (12, [5]),
    ]


@pytest.mark.parametrize(
    "bad",
    [
        graph(node(1, [])),  # too few
        graph(*[node(n, []) for n in range(1, 14)]),  # too many / label out of range
        graph(node(1, []), node(1, [])),  # duplicate ids
        graph(node(1, [1]), node(2, [])),  # self reference
        graph(node(1, [3]), node(2, [])),  # dangling
        graph(node(1, [2]), node(2, [1])),  # cycle
        graph(node(1, [3]), node(2, [1]), node(3, [2])),  # longer cycle
        graph(node(1, []), node(2, [1, 1])),  # duplicate edge
        graph(node(True, []), node(2, [])),  # bool id
        graph(node(1, []), node(2, [True])),  # bool dependency
        graph(node(0, []), node(2, [])),
        graph(node(1, []), node(13, [])),
        graph(node(1, []), {**node(2, []), "extra": 1}),
        graph(node(1, []), {"id": 2, "steps": [SHUFFLE]}),
        graph(node(1, []), {**node(2, []), "depends_on": "1"}),
        graph(node(1, []), node(2, [], SHUFFLE, COLLECT)),  # step order
        graph(node(1, []), node(2, [], COLLECT, COLLECT)),
        graph(node(1, []), node(2, [], {"action": "add", "count": True})),
        graph(node(1, []), node(2, []), trigger={"kind": "after_success"}),
        graph(node(1, []), node(2, []), trigger={**WEEKLY, "x": 1}),
        {"trigger": WEEKLY},
        {**graph(node(1, []), node(2, [])), "extra": 1},
        {"trigger": WEEKLY, "nodes": "nope"},
    ],
)
def test_invalid_structures_are_refused(bad):
    with pytest.raises(InvalidRoutineDraft):
        draft_routine_graph(bad)


@pytest.mark.parametrize(
    "depends_on", [[[1]], [{"a": 1}], [None], ["1"], [1.0], [True], {"1": 1}, {1}, "1", None, [[1], [1]]],
)
def test_malformed_depends_on_is_an_invalid_draft_not_a_type_error(depends_on):
    arguments = graph(node(1, []), {**node(2, [1]), "depends_on": depends_on})
    with pytest.raises(InvalidRoutineDraft):
        draft_routine_graph(arguments)


def test_graph_steps_carry_the_same_effects_and_independent_roots_share_the_schedule():
    draft = draft_routine_graph(graph(node(1, [], ADD), node(2, [], COLLECT, SHUFFLE)))
    assert [item["depends_on"] for item in draft["nodes"]] == [[], []]
    assert {item["steps"][0]["runs_after"] for item in draft["nodes"]} == {"trigger"}
    add = draft["nodes"][0]["steps"][0]["effect"]
    assert add["count_is"] == "maximum" and add["removes_selected_from_collection"] is True
    assert add["exactly_count_guaranteed"] is False
    assert [step["effect"] for step in draft["nodes"][1]["steps"]] == [EFFECTS["collect"], EFFECTS["shuffle"]]
    validator = jsonschema.Draft202012Validator(OUTPUT_SCHEMA)
    validator.validate(draft)
    draft["nodes"][0]["steps"][0]["effect"]["count_is"] = "exact"
    assert not validator.is_valid(draft)
    assert "independent" in INPUT_SCHEMA["properties"]["nodes"]["description"]
