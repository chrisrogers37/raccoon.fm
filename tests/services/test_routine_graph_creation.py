"""Creating new routines as graph nodes, alone or mixed with saved ones."""

from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from raccoon.models import ActivityLog, RoutineGraph, RoutineGraphMember, Schedule, db
from raccoon.services.routine_draft import InvalidRoutineDraft
from raccoon.services.routine_graph import draft_routine_graph, ready_nodes
from raccoon.services.routine_graph_activation import (
    GraphError,
    NewRoutine,
    accept_reviewed_graph,
    capture_member,
    review_graph,
    validate_members,
)
from raccoon.services.routine_graph_creation import TransientGraphError, _failed_read
from raccoon.spotify.exceptions import SpotifyForbiddenError, SpotifyGrantRevoked, SpotifyReadTransientError
from tests.playlist_setup_fixtures import SetupSpotify, add_link, add_pair, add_source
from tests.workspaces import new_workspace

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
TRIGGER = {"kind": "interval", "interval": "daily", "timezone": "UTC"}
SHUFFLE = [{"action": "shuffle"}]


@pytest.fixture
def ws(db_app, no_scraping):
    workspace = new_workspace()
    db.session.add(workspace)
    db.session.commit()
    return workspace


@pytest.fixture
def api():
    return SetupSpotify()


def graph_args(*nodes):
    return {"trigger": TRIGGER, "nodes": [{"id": i, "depends_on": d, "steps": s or SHUFFLE} for i, d, s in nodes]}


def saved(ws, target, **kwargs):
    row = Schedule(
        workspace_id=ws.id, job_type="shuffle", target_playlist_id=target, target_playlist_name="Morning Mix",
        algorithm_name="BasicShuffle", algorithm_params={}, source_playlist_ids=[], schedule_type="interval",
        schedule_value="daily", timezone="UTC", is_enabled=True, **kwargs,
    )
    db.session.add(row)
    db.session.commit()
    return row


def refused(code, action):
    with pytest.raises(GraphError) as caught:
        action()
    assert caught.value.code == code


def accept(ws, api, args, bindings, key="k1", digest=None):
    digest = digest or review_graph(db.session, ws.id, args, bindings, api=api)["digest"]
    return accept_reviewed_graph(
        db.session, ws.id, args, bindings, request_key=key, approved_digest=digest, now=NOW, api=api)


def test_single_new_routine_is_reviewed_read_only_and_created(ws, api):
    args = graph_args((1, [], None))
    bindings = {1: NewRoutine("target")}
    before = Schedule.query.count()
    review = review_graph(db.session, ws.id, args, bindings, api=api)
    assert Schedule.query.count() == before and RoutineGraph.query.count() == 0
    assert review["anchor_id"] is None and review["replaced_timers"] == [] and len(review["new_nodes"]) == 1
    assert "target_playlist_id" not in str(review) and "Morning Mix" not in str(review)
    assert review["digest"] == review_graph(db.session, ws.id, args, bindings, api=api)["digest"]  # stable
    graph = accept(ws, api, args, bindings, digest=review["digest"])
    db.session.commit()
    row = Schedule.query.one()
    assert graph.anchor_id == row.id and row.is_enabled and row.target_playlist_id == "target"
    assert (row.schedule_type, row.schedule_value, row.timezone) == ("interval", "daily", "UTC")
    assert "schedule_id" not in str(graph.plan) and "target_playlist_id" not in str(graph.plan)
    assert set(validate_members(db.session, graph)) == {1}
    assert ActivityLog.query.filter_by(workspace_id=ws.id).count() == 1
    assert api.writes == []


def test_default_draft_still_needs_two_nodes_and_ready_nodes_flag():
    with pytest.raises(InvalidRoutineDraft):
        draft_routine_graph(graph_args((1, [], None)))
    plan = draft_routine_graph(graph_args((1, [], None)), allow_single=True)
    run = {"workspace_id": 1, "revision": 1, "run_id": 1}
    assert ready_nodes(plan, run, [], [1], allow_single=True) == []
    with pytest.raises(InvalidRoutineDraft):
        ready_nodes(plan, run, [], [1])


def test_all_new_chain_creates_members_with_runtime_validation(ws, api):
    args = graph_args((1, [], None), (2, [1], None))
    bindings = {1: NewRoutine("target"), 2: NewRoutine("mine1")}
    graph = accept(ws, api, args, bindings)
    db.session.commit()
    assert Schedule.query.count() == 2 and RoutineGraphMember.query.filter_by(graph_id=graph.id).count() == 2
    assert set(validate_members(db.session, graph)) == {1, 2}


def test_mixed_saved_and_new_keeps_saved_rows_and_anchor_match(ws, api):
    a = saved(ws, "mine1")
    args = graph_args((1, [], None), (2, [1], None))
    bindings = {1: a.id, 2: NewRoutine("target")}
    review = review_graph(db.session, ws.id, args, bindings, api=api)
    assert review["anchor_id"] == a.id and review["replaced_timers"] == []  # the new node has no timer
    graph = accept(ws, api, args, bindings, digest=review["digest"])
    db.session.commit()
    assert Schedule.query.count() == 2 and set(validate_members(db.session, graph)) == {1, 2}
    a2 = saved(ws, "col1")
    a2.schedule_value = "weekly"
    db.session.commit()
    refused("anchor_timing_mismatch", lambda: review_graph(
        db.session, ws.id, args, {1: a2.id, 2: NewRoutine("arc1")}, api=api))


@pytest.mark.parametrize(("steps", "algorithm", "params"), [
    (SHUFFLE, "BasicShuffle", {}),
    ([{"action": "shuffle", "method": "newest_first"}], "NewestFirstShuffle", {"jitter": 1}),
])
def test_worker_eligibility_of_created_rows(ws, api, steps, algorithm, params):
    graph = accept(ws, api, graph_args((1, [], steps)), {1: NewRoutine("target")})
    db.session.commit()
    row = Schedule.query.one()
    assert row.is_enabled and row.starter_policy_version is None and row.source_playlist_ids == []
    assert row.workspace_id == ws.id
    assert (row.algorithm_name, row.algorithm_params) == (algorithm, params)
    command = capture_member(db.session, graph, row.id)
    assert (command.definition.algorithm_name, command.definition.algorithm_params) == (algorithm, params)


def test_missing_api_and_malformed_bindings_refused(ws, api):
    args = graph_args((1, [], None))
    refused("api_required", lambda: review_graph(db.session, ws.id, args, {1: NewRoutine("target")}))
    for bad in ({1: NewRoutine("")}, {1: NewRoutine("target", 1)}, {1: NewRoutine(5)}, {1: "target"}, {1: 7},
                {1: NewRoutine("target"), 2: NewRoutine("mine1")}, {}):
        with pytest.raises(GraphError):
            review_graph(db.session, ws.id, args, bad, api=api)
    refused("api_required", lambda: accept(ws, None, args, {1: NewRoutine("target")}, digest="0" * 64))
    refused("target_unavailable", lambda: review_graph(
        db.session, ws.id, args, {1: NewRoutine("nope")}, api=api))
    refused("invalid_graph", lambda: review_graph(db.session, ws.id, args, {1: saved(ws, "x").id}, api=api))


def test_existing_candidate_and_duplicates_need_explicit_create_another(ws, api):
    existing = saved(ws, "target")
    args = graph_args((1, [], None))
    refused("existing_candidates", lambda: review_graph(
        db.session, ws.id, args, {1: NewRoutine("target")}, api=api))
    first = review_graph(db.session, ws.id, args, {1: NewRoutine("target", True)}, api=api)
    assert first["new_nodes"][0]["candidate_schedule_ids"] == [existing.id]
    chain = graph_args((1, [], None), (2, [1], None))
    refused("existing_candidates", lambda: review_graph(
        db.session, ws.id, chain, {1: NewRoutine("mine1"), 2: NewRoutine("mine1", True)}, api=api))
    assert review_graph(db.session, ws.id, chain, {1: NewRoutine("mine1", True), 2: NewRoutine("mine1", True)}, api=api)
    assert Schedule.query.count() == 1


def test_overlapping_parallel_new_nodes_refused(ws, api):
    args = graph_args((1, [], None), (2, [1], None), (3, [1], None))
    refused("overlapping_targets", lambda: review_graph(
        db.session, ws.id, args,
        {1: NewRoutine("mine1"), 2: NewRoutine("target", True), 3: NewRoutine("target", True)}, api=api))


def test_changed_dependencies_or_selection_change_review(ws, api):
    args = graph_args((1, [], [{"action": "collect"}]))
    refused("new_routine_invalid", lambda: review_graph(db.session, ws.id, args, {1: NewRoutine("target")}, api=api))
    add_source(ws, "ext1", target="target")
    add_source(ws, "ext1", target="mine1")
    bindings = {1: NewRoutine("target")}
    digest = review_graph(db.session, ws.id, args, bindings, api=api)["digest"]
    assert review_graph(db.session, ws.id, args, {1: NewRoutine("mine1")}, api=api)["digest"] != digest
    add_source(ws, "ext2", target="target")  # dependency revision moved
    refused("review_changed", lambda: accept(ws, api, args, bindings, digest=digest))
    assert Schedule.query.count() == 0 and RoutineGraph.query.count() == 0


def test_drip_needs_enabled_collection_through_real_review(ws, api):
    args = graph_args((1, [], [{"action": "add", "count": 3}]))
    bindings = {1: NewRoutine("target")}
    refused("new_routine_invalid", lambda: review_graph(db.session, ws.id, args, bindings, api=api))
    add_link(ws, "col1", enabled=True)
    assert review_graph(db.session, ws.id, args, bindings, api=api)["new_nodes"][0]["job_type"] == "drip"


@pytest.mark.parametrize(("limit", "size", "code", "sentence"), [
    ("MAX_PER_WORKSPACE", 4, "routine_user_limit", "You can save up to 4 routines. Delete a routine to free a slot."),
    ("MAX_PER_TARGET", 3, "routine_target_limit", "This playlist can have up to 3 routines across all users."),
])
def test_a_review_counts_all_new_routines_together_and_names_the_limit(ws, api, limit, size, code, sentence):
    for target in ("target", "target", "other"):
        saved(ws, target)
    args = graph_args((1, [], None), (2, [1], [{"action": "collect"}]))
    add_source(ws, "src1", target="target")
    bindings = {node: NewRoutine("target", create_another=True) for node in (1, 2)}
    with patch(f"raccoon.services.routine_policy.{limit}", size):
        with pytest.raises(GraphError) as caught:
            review_graph(db.session, ws.id, args, bindings, api=api)
    assert (caught.value.code, caught.value.sentence) == (code, sentence)
    with patch(f"raccoon.services.routine_policy.{limit}", size + 1):  # room for both, and for no third one
        assert len(review_graph(db.session, ws.id, args, bindings, api=api)["new_nodes"]) == 2


def test_policy_failure_rolls_back_without_graph_or_rows(ws, api):
    args = graph_args((1, [], None), (2, [1], None))
    bindings = {1: NewRoutine("target"), 2: NewRoutine("mine1")}
    digest = review_graph(db.session, ws.id, args, bindings, api=api)["digest"]
    with patch("raccoon.services.routine_graph_creation.MAX_PER_WORKSPACE", 1, create=True), \
            patch("raccoon.services.routine_policy.MAX_PER_WORKSPACE", 1):
        refused("routine_user_limit", lambda: accept(ws, api, args, bindings, digest=digest))
    db.session.rollback()
    assert Schedule.query.count() == 0 and RoutineGraph.query.count() == 0 and RoutineGraphMember.query.count() == 0


def test_replay_needs_no_provider_even_after_member_deleted(ws, api):
    args = graph_args((1, [], None), (2, [1], None))
    bindings = {1: NewRoutine("target"), 2: NewRoutine("mine1")}
    digest = review_graph(db.session, ws.id, args, bindings, api=api)["digest"]
    first = accept(ws, api, args, bindings, digest=digest)
    db.session.commit()
    assert "bindings_fingerprint" in first.plan
    member = RoutineGraphMember.query.filter_by(graph_id=first.id, node_id=2).one()
    row = db.session.get(Schedule, member.schedule_id)
    db.session.delete(member)
    db.session.delete(row)
    db.session.commit()
    api.calls.clear()
    again = accept_reviewed_graph(
        db.session, ws.id, args, bindings, request_key="k1", approved_digest=digest, now=NOW)  # no api
    assert again.id == first.id and api.calls == [] and Schedule.query.count() == 1
    assert RoutineGraphMember.query.filter_by(graph_id=first.id).count() == 1
    refused("request_conflict", lambda: accept_reviewed_graph(
        db.session, ws.id, args, {1: NewRoutine("target"), 2: NewRoutine("arc1")},
        request_key="k1", approved_digest=digest, now=NOW))
    refused("request_conflict", lambda: accept_reviewed_graph(
        db.session, ws.id, args, {1: NewRoutine("target"), 2: NewRoutine("mine1", True)},
        request_key="k1", approved_digest=digest, now=NOW))
    assert RoutineGraph.query.count() == 1


def test_new_selection_refuses_an_independent_session_before_any_lock_or_read(ws, api):
    args = graph_args((1, [], None))
    bindings = {1: NewRoutine("target")}
    digest = review_graph(db.session, ws.id, args, bindings, api=api)["digest"]
    api.calls.clear()
    with Session(db.engine) as other:
        refused("session_unsupported", lambda: review_graph(other, ws.id, args, bindings, api=api))
        refused("session_unsupported", lambda: accept_reviewed_graph(
            other, ws.id, args, bindings, request_key="k1", approved_digest=digest, now=NOW, api=api))
        one, two = saved(ws, "mine1"), saved(ws, "col1")  # saved-only graphs keep working on any session
        assert review_graph(other, ws.id, graph_args((1, [], None), (2, [1], None)), {1: one.id, 2: two.id})
    assert api.calls == [] and Schedule.query.count() == 2
    concrete = db.session()  # the actual concrete session is the same transaction
    assert review_graph(concrete, ws.id, args, bindings, api=api)["digest"] == digest


def collect_graph(ws, archive=True):
    add_source(ws, "ext1", target="target")
    if archive:
        add_pair(ws, "arc1", target="target")
    return graph_args((1, [], [{"action": "collect"}])), {1: NewRoutine("target")}


def test_new_collect_requires_a_readable_archive_without_writes(ws, api):
    args, bindings = collect_graph(ws)
    review = review_graph(db.session, ws.id, args, bindings, api=api)  # eligible archive
    assert ("get_playlist_summary", "arc1") in api.calls
    assert accept(ws, api, args, bindings, digest=review["digest"])
    db.session.commit()
    assert api.writes == [] and Schedule.query.count() == 1
    api.calls.clear()  # replay stays offline
    accept_reviewed_graph(
        db.session, ws.id, args, bindings, request_key="k1", approved_digest=review["digest"], now=NOW)
    assert api.calls == []


@pytest.mark.parametrize("failure", [None, SpotifyForbiddenError("no")])
def test_new_collect_refuses_missing_or_unreadable_archive(ws, api, failure):
    args, bindings = collect_graph(ws)
    if failure:
        api.read_failures["arc1"] = failure
    else:
        del api.playlists["arc1"]
    refused("archive_unavailable", lambda: review_graph(db.session, ws.id, args, bindings, api=api))
    refused("archive_unavailable", lambda: accept(ws, api, args, bindings, digest="0" * 64))
    assert Schedule.query.count() == 0 and RoutineGraph.query.count() == 0


def test_new_collect_archive_needs_owner_or_collaborative(ws, api):
    args, bindings = collect_graph(ws)
    # Listed collaborator can read items, but the executor requires owner or collaborative.
    api.playlists["arc1"].update(owner="someone-else", collaborative=False, collaborators=(api.owner,))
    assert api.get_playlist_items_raw("arc1", fields="total", limit=1)
    with pytest.raises(GraphError) as caught:  # a permanent refusal, never a retryable one
        review_graph(db.session, ws.id, args, bindings, api=api)
    assert caught.value.code == "archive_unavailable"
    assert not isinstance(caught.value, TransientGraphError)
    assert Schedule.query.count() == 0 and RoutineGraph.query.count() == 0
    api.playlists["arc1"]["collaborative"] = True
    assert review_graph(db.session, ws.id, args, bindings, api=api)


def test_archive_unchecked_without_archive_or_collect(ws, api):
    args, bindings = collect_graph(ws, archive=False)
    assert review_graph(db.session, ws.id, args, bindings, api=api)
    assert not [c for c in api.calls if c[1:2] == ("arc1",)]
    add_pair(ws, "arc2", target="target")
    del api.playlists["arc2"]  # unrelated step: a dangling archive is not this graph's concern
    assert review_graph(db.session, ws.id, graph_args((1, [], None)), bindings, api=api)


@pytest.mark.parametrize("failure, transient", [
    (SpotifyReadTransientError("secret detail"), True),
    (SpotifyGrantRevoked("secret detail"), False),
])
def test_archive_review_tells_transient_from_revoked(ws, api, raccoon_logs, failure, transient):
    args, bindings = collect_graph(ws)
    api.read_failures["arc1"] = failure
    with pytest.raises(GraphError) as caught:
        review_graph(db.session, ws.id, args, bindings, api=api)
    assert caught.value.code == "archive_unavailable"
    assert isinstance(caught.value, TransientGraphError) is transient
    assert "secret" not in str(caught.value) and caught.value.__cause__ is None
    line = "Linked routine review failed (SpotifyReadTransientError)"
    assert raccoon_logs.messages.count(line) == int(transient) and "secret" not in raccoon_logs.text


def test_a_review_that_changed_since_is_not_reported_as_a_failure(raccoon_logs):
    assert isinstance(_failed_read(GraphError("review_changed"), "archive_unavailable"), TransientGraphError)
    assert "Linked routine review failed" not in raccoon_logs.text


def test_archive_timeout_is_transient(ws, api):
    args, bindings = collect_graph(ws)
    real = api.get_playlist_items_raw

    def read(playlist_id, **kwargs):
        if playlist_id == "arc1":
            raise TimeoutError()
        return real(playlist_id, **kwargs)

    api.get_playlist_items_raw = read
    with pytest.raises(TransientGraphError) as caught:
        review_graph(db.session, ws.id, args, bindings, api=api)
    assert caught.value.code == "archive_unavailable"


def test_replay_of_an_accepted_plan_before_draft_hints_keeps_exact_scope(ws, api):
    add_link(ws, "col1", enabled=True)
    args = graph_args((1, [], [{"action": "add", "count": 3}]))
    bindings = {1: NewRoutine("target")}
    first = accept(ws, api, args, bindings)
    old = deepcopy(first.plan)
    old["execution"] = {
        "support": "requires_additional_execution_support", "reasons": ["graph_needs_execution_support"],
    }
    old["trigger"].pop("if_clock_repeats")
    old["nodes"][0]["steps"][0]["effect"].pop("limited_to_new_finds")
    first.plan = old
    db.session.commit()
    api.calls.clear()
    digest = first.digest
    assert accept(ws, None, args, bindings, digest=digest).id == first.id
    changed = graph_args((1, [], [{"action": "add", "count": 4}]))
    refused("request_conflict", lambda: accept(ws, None, changed, bindings, digest=digest))
    refused("request_conflict", lambda: accept(ws, None, args, {1: NewRoutine("mine1")}, digest=digest))
    refused("request_conflict", lambda: accept(ws, None, args, bindings, digest="0" * 64))
    assert first.plan == old and api.calls == [] and Schedule.query.count() == 1
