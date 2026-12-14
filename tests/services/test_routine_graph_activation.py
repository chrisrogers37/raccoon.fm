"""Reviewed activation of saved schedules into one routine graph."""

from datetime import datetime, timezone

import pytest

from shuffify.models import RoutineGraph, RoutineGraphMember, Schedule, db
from shuffify.services.routine_graph_activation import (
    GraphError,
    accept_reviewed_graph,
    review_graph,
    validate_members,
)
from tests.playlist_setup_fixtures import add_link, add_routine, add_source
from tests.workspaces import new_workspace

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
TRIGGER = {"kind": "interval", "interval": "daily", "timezone": "UTC"}
SHUFFLE = [{"action": "shuffle"}]


@pytest.fixture
def ws(db_app):
    workspace = new_workspace()
    db.session.add(workspace)
    db.session.commit()
    return workspace


def saved(ws, target, job="shuffle", *, anchor=False, **kwargs):
    row = add_routine(ws, job, target=target, **kwargs)
    row.timezone = "UTC"
    if job in ("shuffle", "raid_and_shuffle"):
        row.algorithm_name = "BasicShuffle"
    db.session.commit()
    return row


def graph_args(*nodes):
    return {"trigger": TRIGGER, "nodes": [
        {"id": i, "depends_on": deps, "steps": steps or SHUFFLE} for i, deps, steps in nodes]}


def diamond(ws):
    rows = {i: saved(ws, f"t{i}") for i in (1, 2, 3, 4)}
    args = graph_args((1, [], None), (2, [1], None), (3, [1], None), (4, [2, 3], None))
    return args, {i: r.id for i, r in rows.items()}, rows


def accept(ws, args, bindings, key="k1", digest=None, now=NOW):
    digest = digest or review_graph(db.session, ws.id, args, bindings)["digest"]
    return accept_reviewed_graph(db.session, ws.id, args, bindings, request_key=key, approved_digest=digest, now=now)


def refused(code, action):
    with pytest.raises(GraphError) as caught:
        action()
    assert caught.value.code == code


def test_diamond_review_names_anchor_and_replaced_timers(ws):
    args, bindings, rows = diamond(ws)
    review = review_graph(db.session, ws.id, args, bindings)
    assert review["anchor_id"] == bindings[1]
    assert [t["schedule_id"] for t in review["replaced_timers"]] == [bindings[2], bindings[3], bindings[4]]
    assert review["workspace_id"] == ws.id and len(review["digest"]) == 64
    assert review["digest"] == review_graph(db.session, ws.id, args, bindings)["digest"]
    assert RoutineGraph.query.count() == 0  # review writes nothing


def test_multiple_roots_anchor_is_lowest_root(ws):
    a, b, c = saved(ws, "a"), saved(ws, "b"), saved(ws, "c")
    args = graph_args((3, [1, 2], None), (2, [], None), (1, [], None))
    review = review_graph(db.session, ws.id, args, {1: a.id, 2: b.id, 3: c.id})
    assert review["anchor_id"] == a.id
    assert {t["node_id"] for t in review["replaced_timers"]} == {2, 3}  # the independent root too
    b.schedule_value = "weekly"  # independent root's old cadence is only replaced, so it may differ
    db.session.commit()
    assert review_graph(db.session, ws.id, args, {1: a.id, 2: b.id, 3: c.id})["anchor_id"] == a.id


def test_anchor_must_match_trigger(ws):
    args, bindings, rows = diamond(ws)
    rows[1].schedule_value = "weekly"
    db.session.commit()
    refused("anchor_timing_mismatch", lambda: review_graph(db.session, ws.id, args, bindings))


def test_accept_stores_graph_and_members_without_disabling(ws):
    args, bindings, rows = diamond(ws)
    graph = accept(ws, args, bindings)
    db.session.commit()
    assert graph.anchor_id == bindings[1] and [n["id"] for n in graph.plan["nodes"]] == [1, 2, 3, 4]
    members = RoutineGraphMember.query.filter_by(graph_id=graph.id).all()
    assert {m.node_id: m.schedule_id for m in members} == bindings
    assert all(Schedule.query.get(i).is_enabled for i in bindings.values())
    assert set(validate_members(db.session, graph)) == {1, 2, 3, 4}


def test_changed_review_conflicts_without_writes(ws):
    args, bindings, rows = diamond(ws)
    digest = review_graph(db.session, ws.id, args, bindings)["digest"]
    rows[3].algorithm_params = {"keep_first": 2}
    db.session.commit()
    refused("schedule_mismatch", lambda: accept(ws, args, bindings, digest=digest))
    rows[3].algorithm_params = {}
    rows[2].schedule_value = "weekly"  # a cadence change is a changed review
    db.session.commit()
    refused("review_changed", lambda: accept(ws, args, bindings, digest=digest))
    assert RoutineGraph.query.count() == 0 and RoutineGraphMember.query.count() == 0


def test_same_key_replay_returns_same_graph_and_mismatches_conflict(ws):
    args, bindings, rows = diamond(ws)
    digest = review_graph(db.session, ws.id, args, bindings)["digest"]
    first = accept(ws, args, bindings, digest=digest)
    db.session.commit()
    assert accept(ws, args, bindings, digest=digest).id == first.id
    assert RoutineGraph.query.count() == 1 and RoutineGraphMember.query.count() == 4
    refused("request_conflict", lambda: accept(ws, args, bindings, digest="0" * 64))
    other = {**args, "nodes": args["nodes"][:3]}
    three = {i: bindings[i] for i in (1, 2, 3)}
    refused("request_conflict", lambda: accept(ws, other, three, digest=digest))
    refused("schedule_linked", lambda: accept(ws, args, bindings, key="k2", digest=digest))
    assert RoutineGraph.query.count() == 1


def test_unsupported_and_invalid_graphs_refused(ws):
    a, b = saved(ws, "a"), saved(ws, "b")
    both = {1: a.id, 2: b.id}
    composite = graph_args((1, [], None), (2, [1], [{"action": "add", "count": 3}, {"action": "shuffle"}]))
    refused("unsupported_node", lambda: review_graph(db.session, ws.id, composite, both))
    cyclic = graph_args((1, [2], None), (2, [1], None))
    refused("invalid_graph", lambda: review_graph(db.session, ws.id, cyclic, both))
    args = graph_args((1, [], None), (2, [1], None))
    for bad in ({1: a.id}, {1: a.id, 2: a.id}, {1: a.id, 2: True}, {1: a.id, 2: 0}, {1: a.id, 3: b.id}):
        refused("invalid_bindings", lambda bad=bad: review_graph(db.session, ws.id, args, bad))


def test_cross_workspace_missing_paused_and_starter_refused(ws):
    args = graph_args((1, [], None), (2, [1], None))
    a, b = saved(ws, "a"), saved(ws, "b")
    other = new_workspace(spotify_id="other")
    db.session.add(other)
    db.session.commit()
    foreign = saved(other, "f")
    refused("schedule_unavailable", lambda: review_graph(db.session, ws.id, args, {1: a.id, 2: foreign.id}))
    refused("schedule_unavailable", lambda: review_graph(db.session, ws.id, args, {1: a.id, 2: 9999}))
    b.is_enabled = False
    db.session.commit()
    refused("schedule_paused", lambda: review_graph(db.session, ws.id, args, {1: a.id, 2: b.id}))
    b.is_enabled, b.starter_policy_version = True, 1
    db.session.commit()
    refused("schedule_is_starter", lambda: review_graph(db.session, ws.id, args, {1: a.id, 2: b.id}))


def test_job_must_match_steps_exactly(ws):
    a, b = saved(ws, "a"), saved(ws, "b", "raid")
    add_source(ws, "src", target="b")
    args = graph_args((1, [], None), (2, [1], [{"action": "collect"}]))
    assert review_graph(db.session, ws.id, args, {1: a.id, 2: b.id})
    refused("schedule_mismatch", lambda: review_graph(db.session, ws.id, graph_args((1, [], None), (2, [1], SHUFFLE)),
                                                       {1: a.id, 2: b.id}))
    b.source_playlist_ids = ["legacy"]
    db.session.commit()
    refused("schedule_mismatch", lambda: review_graph(db.session, ws.id, args, {1: a.id, 2: b.id}))


def test_collect_needs_sources_and_add_needs_enabled_collection(ws):
    a, b = saved(ws, "a"), saved(ws, "b", "raid")
    args = graph_args((1, [], None), (2, [1], [{"action": "collect"}]))
    refused("sources_required", lambda: review_graph(db.session, ws.id, args, {1: a.id, 2: b.id}))
    d = saved(ws, "d", "drip", params={"drip_count": 3})
    drip = graph_args((1, [], None), (2, [1], [{"action": "add", "count": 3}]))
    refused("collection_required", lambda: review_graph(db.session, ws.id, drip, {1: a.id, 2: d.id}))
    link = add_link(ws, "col", target="d", enabled=False)
    refused("collection_required", lambda: review_graph(db.session, ws.id, drip, {1: a.id, 2: d.id}))
    link.drip_enabled = True
    db.session.commit()
    review = review_graph(db.session, ws.id, drip, {1: a.id, 2: d.id})
    assert review["members"][1]["config"]["reserved_targets"] == ["col", "d"]


def test_overlapping_unordered_siblings_refused_but_chain_allowed(ws):
    a, b, c = saved(ws, "a"), saved(ws, "same"), saved(ws, "same")
    siblings = graph_args((1, [], None), (2, [1], None), (3, [1], None))
    refused("overlapping_targets", lambda: review_graph(db.session, ws.id, siblings, {1: a.id, 2: b.id, 3: c.id}))
    chain = graph_args((1, [], None), (2, [1], None), (3, [2], None))
    assert review_graph(db.session, ws.id, chain, {1: a.id, 2: b.id, 3: c.id})


def test_previously_scheduled_downstream_is_suppressed_by_membership_only(ws):
    args, bindings, rows = diamond(ws)
    assert rows[4].is_enabled  # still has its own old timer until membership
    accept(ws, args, bindings)
    db.session.commit()
    assert Schedule.query.get(bindings[4]).is_enabled  # not edited; membership suppresses it
    assert RoutineGraphMember.query.filter_by(schedule_id=bindings[4]).count() == 1


def test_validate_members_blocks_removed_modified_and_ineligible(ws):
    args, bindings, rows = diamond(ws)
    graph = accept(ws, args, bindings)
    db.session.commit()
    rows[2].last_status = "success"  # job bookkeeping is not configuration
    db.session.commit()
    assert set(validate_members(db.session, graph)) == {1, 2, 3, 4}
    source = add_source(ws, "src", target="t2")  # new saved target configuration
    refused("member_modified", lambda: validate_members(db.session, graph))
    db.session.delete(source)
    db.session.commit()
    assert validate_members(db.session, graph)
    rows[3].algorithm_params = {"keep_first": 1}
    db.session.commit()
    refused("schedule_mismatch", lambda: validate_members(db.session, graph))
    rows[3].algorithm_params = {}
    rows[4].is_enabled = False
    db.session.commit()
    refused("member_ineligible", lambda: validate_members(db.session, graph))
    rows[4].is_enabled = True
    rows[2].target_playlist_name = "Renamed"  # the saved definition's own revision covers its name
    db.session.commit()
    refused("member_modified", lambda: validate_members(db.session, graph))
    rows[2].target_playlist_name = "Morning Mix"
    db.session.delete(rows[4])
    db.session.commit()
    refused("member_removed", lambda: validate_members(db.session, graph))


def test_broken_connection_and_paused_workspace_refused(ws):
    args, bindings, _ = diamond(ws)
    digest = review_graph(db.session, ws.id, args, bindings)["digest"]
    ws.spotify_connection.credential_generation += 1  # a changed grant changes the review
    db.session.commit()
    assert review_graph(db.session, ws.id, args, bindings)["digest"] != digest
    refused("review_changed", lambda: accept(ws, args, bindings, digest=digest))
    ws.spotify_connection.status, ws.spotify_connection.broken_reason = "broken", "access_revoked"
    db.session.commit()
    refused("connection_unavailable", lambda: review_graph(db.session, ws.id, args, bindings))


def test_replay_after_downstream_schedule_deleted_returns_graph_and_changed_input_conflicts(ws):
    args, bindings, rows = diamond(ws)
    digest = review_graph(db.session, ws.id, args, bindings)["digest"]
    first = accept(ws, args, bindings, digest=digest)
    db.session.commit()
    assert "bindings_fingerprint" in first.plan and "schedule_id" not in str(first.plan)
    assert all(key in first.plan for key in ("trigger", "nodes"))
    RoutineGraphMember.query.filter_by(schedule_id=bindings[4]).delete()  # what the FK cascade does in PostgreSQL
    db.session.delete(rows[4])
    db.session.commit()
    assert RoutineGraphMember.query.filter_by(graph_id=first.id).count() == 3
    assert accept(ws, args, bindings, digest=digest).id == first.id
    assert RoutineGraphMember.query.filter_by(graph_id=first.id).count() == 3  # nothing rebuilt
    swapped = {**bindings, 4: bindings[3] + 1000}
    refused("request_conflict", lambda: accept(ws, args, swapped, digest=digest))
    refused("request_conflict", lambda: accept(ws, args, bindings, digest="0" * 64))
    assert RoutineGraph.query.count() == 1


def test_locked_reads_see_a_concurrent_cadence_change_past_a_cached_instance(ws):
    args, bindings, rows = diamond(ws)
    digest = review_graph(db.session, ws.id, args, bindings)["digest"]
    assert db.session.get(Schedule, bindings[2]).schedule_value == rows[2].schedule_value  # cached in session
    db.session.execute(  # another session's committed change, invisible to the identity map
        Schedule.__table__.update().where(Schedule.id == bindings[2]).values(schedule_value="weekly"))
    refused("review_changed", lambda: accept(ws, args, bindings, digest=digest))
    assert RoutineGraph.query.count() == 0


def test_invalid_saved_collect_sources_refused(ws):
    a, b = saved(ws, "a"), saved(ws, "b", "raid")
    source = add_source(ws, "src", target="b")
    args = graph_args((1, [], None), (2, [1], [{"action": "collect"}]))
    assert review_graph(db.session, ws.id, args, {1: a.id, 2: b.id})
    source.source_playlist_id = " "
    db.session.commit()
    refused("schedule_unusable", lambda: review_graph(db.session, ws.id, args, {1: a.id, 2: b.id}))
    source.source_playlist_id, source.source_type, source.search_query = "", "search_query", "  "
    db.session.commit()
    refused("schedule_unusable", lambda: review_graph(db.session, ws.id, args, {1: a.id, 2: b.id}))


def test_anchor_accepts_equivalent_simple_cron_and_nothing_broader(ws):
    trigger = {"kind": "daily", "time": "08:00", "timezone": "UTC"}
    args = {**graph_args((1, [], None), (2, [1], None)), "trigger": trigger}
    rows = {i: saved(ws, f"t{i}") for i in (1, 2)}
    bindings = {i: r.id for i, r in rows.items()}
    rows[1].schedule_type, rows[1].schedule_value = "cron", "00 08 * * *"
    db.session.commit()
    assert review_graph(db.session, ws.id, args, bindings)["anchor_id"] == rows[1].id
    rows[1].schedule_value = "00 08 * * 0"
    args["trigger"] = {**trigger, "kind": "weekly", "weekday": "mon"}
    db.session.commit()
    assert review_graph(db.session, ws.id, args, bindings)["anchor_id"] == rows[1].id
    rows[1].schedule_value = "0 8 * * 0"
    db.session.commit()
    assert review_graph(db.session, ws.id, args, bindings)["anchor_id"] == rows[1].id
    rows[1].schedule_value = "00 08 * * 6"  # numeric Sunday is not named Sunday
    args["trigger"] = {**trigger, "kind": "weekly", "weekday": "sun"}
    db.session.commit()
    refused("anchor_timing_mismatch", lambda: review_graph(db.session, ws.id, args, bindings))
    rows[1].schedule_value = "00 08 * * sun"
    db.session.commit()
    assert review_graph(db.session, ws.id, args, bindings)["anchor_id"] == rows[1].id
    args["trigger"], rows[1].schedule_value = trigger, "00 08 * * *"
    db.session.commit()
    for field, value in (("timezone", "Europe/London"), ("schedule_value", "00 08 * * 1"),
                         ("schedule_value", "00 09 * * *"), ("advanced_cron", True)):
        setattr(rows[1], field, value)
        db.session.commit()
        refused("anchor_timing_mismatch", lambda: review_graph(db.session, ws.id, args, bindings))
        rows[1].timezone, rows[1].schedule_value, rows[1].advanced_cron = "UTC", "00 08 * * *", False
        db.session.commit()
