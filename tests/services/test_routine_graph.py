"""Routine DAG drafting and the pure release rule used by the scheduler."""

import copy
import json

import jsonschema
import pytest

from shuffify.services.routine_draft import EFFECTS, InvalidRoutineDraft, draft_routine
from shuffify.services.routine_graph import (
    INPUT_SCHEMA,
    OUTPUT_SCHEMA,
    draft_routine_graph,
    ready_nodes,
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
RUN = {"workspace_id": 7, "revision": 3, "run_id": "r1"}


# Durable per-run event order: (admitted_seq, verified_seq). Roots are admitted first; a child
# is admitted only after every parent verified. 4 joins 2 and 3 (siblings finish in any order).
SEQ = {1: (1, 2), 2: (3, 5), 3: (4, 6), 4: (7, 8)}


def outcome(label, result="verified_success", seq=None, **override):
    start, end = seq or SEQ.get(label, (1, 2))
    return {**RUN, "node_id": label, "result": result, "admitted_seq": start, "verified_seq": end, **override}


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
    assert draft["execution"] == {"support": "supported", "reasons": []}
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
        assert draft["execution"]["support"] == single["execution"]["support"]
        assert draft["execution"]["reasons"] == single["execution"]["reasons"]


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


PLAN = draft_routine_graph(DIAMOND)


def ready(outcomes=(), admitted=(1,), run=RUN):
    return ready_nodes(PLAN, run, outcomes, admitted)


def test_nothing_is_ready_before_a_root_succeeds():
    assert ready() == []
    assert ready([outcome(1, "failed")]) == []


def test_fan_out_releases_all_children_once_root_verified():
    assert ready([outcome(1)]) == [2, 3]
    assert ready([outcome(1)], admitted=(1, 2)) == [3]  # already admitted: not released twice


def test_fan_in_waits_for_every_upstream():
    done = [outcome(1), outcome(2)]
    assert ready(done, admitted=(1, 2, 3)) == []
    assert ready(done + [outcome(3)], admitted=(1, 2, 3)) == [4]
    assert ready(done + [outcome(3), outcome(4)], admitted=(1, 2, 3, 4)) == []  # completed: no duplicate


@pytest.mark.parametrize("result", ["failed", "partial", "uncertain", "verified", None, ""])
def test_only_verified_success_advances(result):
    assert ready([outcome(1), outcome(2, result), outcome(3)], admitted=(1, 2, 3)) == []


def test_out_of_order_and_transitive_release_are_blocked():
    # 4 reported success though 2 never finished: nothing may be released from that.
    assert ready([outcome(1), outcome(3), outcome(4)], admitted=(1, 2, 3, 4)) == []
    # root failed but a child claims success: the child's outcome is not trusted.
    assert ready([outcome(1, "failed"), outcome(2), outcome(3)], admitted=(1, 2, 3)) == []
    # success recorded for a node that was never admitted does not count.
    assert ready([outcome(1), outcome(2), outcome(3)], admitted=(1, 3)) == []


def test_duplicate_and_conflicting_outcomes():
    assert ready([outcome(1), outcome(1)]) == [2, 3]  # identical duplicate is idempotent
    assert ready([outcome(1), outcome(1, "failed")]) == []  # conflicts never advance, in any order
    assert ready([outcome(1, "failed"), outcome(1)]) == []


def test_other_runs_revisions_and_workspaces_are_ignored():
    for change in ({"run_id": "r0"}, {"revision": 2}, {"workspace_id": 8}, {"revision": True}):
        assert ready([outcome(1, **change)]) == []
    mixed = [outcome(1, run_id="old"), outcome(1)]
    assert ready(mixed) == [2, 3]
    # a stale success for 2 from an older run neither completes 2 nor lets 4 move
    stale = [outcome(1), outcome(2, run_id="old"), outcome(3)]
    assert ready(stale, admitted=(1, 2, 3)) == []


def test_result_is_deterministic_and_inputs_are_unchanged():
    outcomes = [outcome(1)]
    before = copy.deepcopy((PLAN, outcomes))
    first = ready(outcomes)
    assert first == ready(list(reversed(outcomes))) == ready(iter(outcomes)) == [2, 3]
    assert (PLAN, outcomes) == before


def test_malformed_trusted_inputs_are_refused():
    with pytest.raises(InvalidRoutineDraft):
        ready([outcome(99)])
    with pytest.raises(InvalidRoutineDraft):
        ready(admitted=(1, 99))
    with pytest.raises(InvalidRoutineDraft):
        ready(admitted=(True,))
    with pytest.raises(InvalidRoutineDraft):
        ready(run={"workspace_id": 7})


@pytest.mark.parametrize(
    "depends_on", [[[1]], [{"a": 1}], [None], ["1"], [1.0], [True], {"1": 1}, {1}, "1", None, [[1], [1]]],
)
def test_malformed_depends_on_is_an_invalid_draft_not_a_type_error(depends_on):
    arguments = graph(node(1, []), {**node(2, [1]), "depends_on": depends_on})
    with pytest.raises(InvalidRoutineDraft):
        draft_routine_graph(arguments)


def test_a_root_must_be_admitted_before_its_success_counts():
    assert ready([outcome(1)], admitted=()) == []
    assert ready([outcome(1)], admitted=(1,)) == [2, 3]


@pytest.mark.parametrize("admitted", [(True,), [1, True], (1.0,), (None,), ([1],), 1, None])
def test_admitted_is_validated_before_set_conversion(admitted):
    with pytest.raises(InvalidRoutineDraft):
        ready([outcome(1)], admitted=admitted)


def test_sequences_must_order_admission_before_verification():
    for seq in ((2, 2), (3, 2)):  # tied or reversed within one node
        assert ready([outcome(1, seq=seq)]) == []
    assert ready([outcome(1, seq=(1, 2))]) == [2, 3]


def test_child_finishing_before_its_root_never_releases_the_join():
    # 2 verified (seq 1-2) before root 1 verified at 5: invalid for 2, so 4 stays held.
    early = [outcome(1, seq=(1, 5)), outcome(2, seq=(1, 2)), outcome(3, seq=(6, 7))]
    assert ready(early, admitted=(1, 2, 3)) == []
    # early admission then late finish: 2 admitted at 2 (before root verified at 3) is not released by 1.
    late = [outcome(1, seq=(1, 3)), outcome(2, seq=(2, 8)), outcome(3, seq=(4, 6))]
    assert ready(late, admitted=(1, 2, 3)) == []


def test_boundaries_are_strict():
    tied = [outcome(1, seq=(1, 2)), outcome(2, seq=(2, 4)), outcome(3, seq=(3, 5))]  # 2 admitted at root's verify
    assert ready(tied, admitted=(1, 2, 3)) == []
    fine = [outcome(1, seq=(1, 2)), outcome(2, seq=(3, 4)), outcome(3, seq=(3, 5))]
    assert ready(fine, admitted=(1, 2, 3)) == [4]


def test_notification_order_does_not_matter_siblings_either_order():
    done = [outcome(1), outcome(2), outcome(3)]
    assert ready(done, admitted=(1, 2, 3)) == ready(done[::-1], admitted=(3, 2, 1)) == [4]
    swapped = [outcome(1), outcome(2, seq=(4, 6)), outcome(3, seq=(3, 5))]
    assert ready(swapped, admitted=(1, 2, 3)) == ready(swapped[::-1], admitted=(1, 2, 3)) == [4]


def test_join_requires_every_parent_before_its_admission_and_duplicates_count_once():
    done = [outcome(1), outcome(2), outcome(3), outcome(2)]
    assert ready(done, admitted=(1, 2, 3)) == [4]
    assert ready(done + [outcome(2, seq=(3, 9))], admitted=(1, 2, 3)) == []  # conflicting sequence evidence
    assert ready(done + [outcome(2, "failed")], admitted=(1, 2, 3)) == []


@pytest.mark.parametrize("bad", [None, True, 0, -1, 1.0, "1"])
@pytest.mark.parametrize("field", ["admitted_seq", "verified_seq"])
def test_invalid_sequence_fields_cannot_advance(field, bad):
    assert ready([outcome(1, **{field: bad})]) == []
    record = outcome(1)
    del record[field]
    assert ready([record]) == []


def test_multiple_roots_and_joins():
    plan = draft_routine_graph(graph(node(1, []), node(2, []), node(3, [1, 2]), node(4, [3])))

    def run(outcomes, admitted):
        return ready_nodes(plan, RUN, outcomes, admitted)

    one, two = outcome(1, seq=(1, 3)), outcome(2, seq=(2, 4))
    assert run([one], (1, 2)) == []
    assert run([one, two], (1, 2)) == [3]
    mid = outcome(3, seq=(5, 6))
    assert run([one, two, mid], (1, 2, 3)) == [4]
    assert run([one, two, outcome(3, seq=(4, 6))], (1, 2, 3)) == []  # admitted before root 2 verified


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


@pytest.mark.parametrize("bad", [[], {}, [1], {"a": 1}, 3.5, b"verified_success", None, True])
def test_non_string_result_is_nonadvancing_not_an_error(bad):
    assert ready([outcome(1, result=bad)]) == []
    assert ready([outcome(1, result=bad), outcome(1, result=bad)]) == []
    assert ready([outcome(1), outcome(1, result=bad)]) == []  # conflicting evidence still holds
