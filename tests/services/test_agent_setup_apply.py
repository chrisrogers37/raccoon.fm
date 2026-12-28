"""Offline tests of one confirmed, transaction-scoped playlist setup change."""

import json
from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace

import jsonschema
import pytest
from sqlalchemy.orm import Session

from raccoon.enums import JobType
from raccoon.models.db import ActivityLog, RaidPlaylistLink, Schedule, TrackLock, UpstreamSource, db
from raccoon.models.routine_graph import RoutineGraph
from raccoon.services import agent_grants, agent_setup_apply
from raccoon.services.agent_playlist_targets import get_playlist_setup, resolve_playlist
from raccoon.services.agent_read import MAX_RESPONSE_BYTES, ToolError, parse_ref
from raccoon.services.agent_setup_draft import INPUT_SCHEMA, draft
from raccoon.services.executors.base_executor import JobExecutorService
from raccoon.services.playlist_lock import lock_configuration_targets, playlist_lock
from raccoon.services.routine_activation_service import RoutineActivationService
from raccoon.services.routine_graph_activation import validate_members
from raccoon.services.routine_policy import MAX_PER_WORKSPACE
from raccoon.services.scheduled_admission import build_cadence
from raccoon.spotify.dispatch_guard import check_spotify_under_lock
from tests.playlist_setup_fixtures import SetupSpotify, add_link, add_routine, add_source
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.workspaces import saved_workspace

TARGET = "target"
POSITION = 2
SNAPSHOT = "observed-snapshot"
TRACK_URIS = tuple(f"spotify:track:{marker * 22}" for marker in "abc")
ADDED = "2026-11-12T17:00:00Z"
TRIGGER = {"kind": "weekly", "weekday": "mon", "time": "09:15", "timezone": "America/New_York"}
NEWEST = {"action": "shuffle", "method": "newest_first"}


class FakeSpotify(SetupSpotify):
    def __init__(self):
        super().__init__()
        self.snapshot = SNAPSHOT

    def get_playlist_summary(self, playlist_id, **kwargs):
        # Simulate the provider authorization boundary. It uses its own session
        # and must be able to acquire the workspace lock before any admission.
        if db.engine.dialect.name == "postgresql":
            from raccoon.services.workspace_control import lock_control

            with Session(db.engine) as provider, provider.begin():
                lock_control(provider, self.workspace_id, nowait=True)
                check_spotify_under_lock(provider)
        return super().get_playlist_summary(playlist_id, **kwargs)

    def get_playlist(self, playlist_id, skip_cache=False):
        result = super().get_playlist(playlist_id, skip_cache)
        return {**result, "snapshot_id": self.snapshot}

    def get_playlist_items_raw(self, playlist_id, *, limit, offset, fields=None):
        self.calls.append(("get_playlist_items_raw", playlist_id, offset))
        tracks = [
            {"added_at": ADDED, "track": {"uri": uri, "name": "Synthetic metadata"}} for uri in TRACK_URIS
        ]
        return {"items": tracks[offset:offset + limit], "total": len(tracks), "offset": offset, "next": None}


@pytest.fixture
def agent(request, monkeypatch, no_scraping):
    backend = getattr(request, "param", "db_app")
    app = request.getfixturevalue(backend)
    with app.app_context():
        ws = saved_workspace()
        api = FakeSpotify()
        api.workspace_id = ws.id
        monkeypatch.setattr(JobExecutorService, "_get_spotify_api", lambda _: api)
        agent_grants.set_enabled(db.session, ws.user_id, ws.id, True)
        grant, token = agent_grants.create_grant(db.session, ws.user_id, ws.id)
        ref = grant.ref

        def write(enabled):
            agent_grants.set_write_enabled(db.session, ws.user_id, ws.id, ref, enabled)
            db.session.commit()

        def context():
            return agent_grants.authenticate(db.session, f"Bearer {token}")

        def resolve(id_):
            found = resolve_playlist(context(), {"url": f"https://open.spotify.com/playlist/{id_}"})
            db.session.rollback()
            return found["playlist_ref"]

        write(True)
        yield SimpleNamespace(ws=ws, api=api, context=context, resolve=resolve, write=write)


def preview(ctx, args):
    private, public = agent_setup_apply.prepare(ctx, args)
    db.session.rollback()
    return json.loads(json.dumps(private)), public


def refused(code, call):
    with pytest.raises(ToolError) as caught:
        call()
    assert caught.value.code == code
    db.session.rollback()


def seed_pin(workspace):
    pin = TrackLock(
        workspace_id=workspace.id, spotify_playlist_id=TARGET, position=POSITION - 1,
        track_uri=TRACK_URIS[POSITION - 1], occurrence_added_at=datetime.fromisoformat(ADDED),
    )
    db.session.add(pin)
    db.session.commit()


def assert_safe(agent, payload):
    encoded = json.dumps(payload)
    for private in ("target_id", agent.api.owner, "Morning Mix", "Indie Finds", "Collection One",
                    "ext1", "col1", SNAPSHOT, ADDED, *TRACK_URIS):
        assert private not in encoded


@pytest.mark.parametrize(
    "agent", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)], indirect=True,
)
def test_weekly_newest_first_keeps_existing_pin_and_stages_through_caller_commit(agent):
    seed_pin(agent.ws)
    args = {"playlist_ref": agent.resolve(TARGET), "pin": {"action": "keep", "position": POSITION},
            "routine": {"trigger": TRIGGER, "steps": [NEWEST]}}
    ctx = agent.context()
    plan, shown = preview(ctx, args)
    assert shown["pin"] == {"action": "keep", "position": POSITION, "verified": True}
    assert shown["routine"]["trigger"]["time"] == "09:15"
    assert shown["routine"]["trigger"]["timezone"] == "America/New_York"
    assert shown["routine"]["steps"][0]["method"] == "newest_first"
    assert Schedule.query.count() == 0

    receipt = agent_setup_apply.apply(ctx, plan, "test-approval")
    assert (receipt["status"], receipt["routines"]) == ("activated", 1)
    row = Schedule.query.one()
    assert (row.schedule_type, row.schedule_value, row.timezone) == ("cron", "15 9 * * mon", "America/New_York")
    assert row.is_enabled and (row.algorithm_name, row.algorithm_params) == ("NewestFirstShuffle", {"jitter": 1})
    assert TrackLock.query.one().position == 1
    assert parse_ref("routine", ctx.workspace_id, receipt["routine_ref"]) == row.id
    assert RoutineGraph.query.count() == 0
    if db.engine.dialect.name == "postgresql":
        with ExitStack() as locks, Session(db.engine) as other, other.begin():
            assert not lock_configuration_targets(locks, [TARGET], session=other)
            assert other.query(Schedule).count() == 0
            assert other.query(ActivityLog).count() == 0
    assert_safe(agent, [shown, receipt])
    assert agent.api.writes == []

    # A caller cancellation rolls back every schedule, graph and activity row.
    db.session.rollback()
    assert Schedule.query.count() == RoutineGraph.query.count() == ActivityLog.query.count() == 0
    agent_setup_apply.apply(ctx, plan, "test-approval")
    db.session.commit()
    assert Schedule.query.count() == ActivityLog.query.count() == 1
    assert RoutineGraph.query.count() == 0


@pytest.mark.parametrize("graph_input", [False, True], ids=["routine", "one-node-graph"])
def test_standalone_agent_routine_accepts_a_web_edit_and_keeps_its_own_cadence(agent, graph_input):
    ctx = agent.context()
    steps = {"nodes": [{"id": 5, "depends_on": [], "steps": [NEWEST]}]} if graph_input else {"steps": [NEWEST]}
    args = {"playlist_ref": agent.resolve(TARGET), "routine": {"trigger": TRIGGER, **steps}}
    jsonschema.validate(args, INPUT_SCHEMA)
    plan, shown = preview(ctx, args)
    if graph_input:
        (node,) = shown["routine"]["nodes"]
        assert node["id"] == 5 and node["depends_on"] == []
    receipt = agent_setup_apply.apply(ctx, plan, "activate-standalone")
    assert "routine_ref" in receipt and "graph_ref" not in receipt
    db.session.commit()
    schedule = Schedule.query.one()
    original_cadence = build_cadence(schedule).fingerprint
    context, status = RoutineActivationService.context(agent.api, agent.ws, TARGET)
    assert status == 200
    (entry,) = context["routines"]
    assert "graph" not in entry
    request = {"schedule_id": schedule.id, "expected_revision": entry["schedule_revision"],
               "request_key": "web-edit", "definition": {"timing": {**TRIGGER, "time": "10:45"}}}
    reviewed, status = RoutineActivationService.review(agent.api, agent.ws, TARGET, request)
    assert status == 200, reviewed
    saved, status = RoutineActivationService.activate(agent.api, agent.ws, TARGET, {
        **request, **{key: reviewed[key] for key in ("definition", "dependency_revision", "intent")},
    })
    assert status == 200, saved
    row = Schedule.query.one()
    assert row.id == schedule.id and row.is_enabled
    assert (row.schedule_value, row.algorithm_name) == ("45 10 * * mon", "NewestFirstShuffle")
    assert build_cadence(row).fingerprint != original_cadence
    assert RoutineGraph.query.count() == 0 and not agent.api.writes


def test_create_another_requires_explicit_intent_and_preserves_both_cadences(agent):
    first = add_routine(agent.ws, JobType.SHUFFLE, kind="cron", value="15 9 * * mon")
    args = {"playlist_ref": agent.resolve(TARGET), "routine": {
        "trigger": {"kind": "daily", "time": "11:45", "timezone": "UTC"}, "steps": [NEWEST],
    }}
    ctx = agent.context()
    refused("existing_routine", lambda: agent_setup_apply.prepare(ctx, args))
    refused("existing_routine", lambda: agent_setup_apply.prepare(ctx, {**args, "create_another": False}))
    refused("invalid_input", lambda: agent_setup_apply.prepare(ctx, {**args, "create_another": "true"}))
    refused("invalid_input", lambda: draft(ctx, {**args, "create_another": True}))
    assert Schedule.query.count() == 1

    plan, shown = preview(ctx, {**args, "create_another": True})
    assert shown["create_another"] is True
    assert shown["routine"]["trigger"]["time"] == "11:45"
    refused("review_changed", lambda: agent_setup_apply.apply(
        ctx, {**plan, "create_another": False}, "different-intent",
    ))
    receipt = agent_setup_apply.apply(ctx, plan, "create-another")
    db.session.commit()

    original, added = Schedule.query.order_by(Schedule.id).all()
    assert (original.id, original.schedule_value) == (first.id, "15 9 * * mon")
    assert added.id == parse_ref("routine", ctx.workspace_id, receipt["routine_ref"])
    assert (added.schedule_value, added.timezone, added.is_enabled) == ("45 11 * * *", "UTC", True)


@pytest.mark.parametrize("fields", [
    {"changes": [{"op": "add_search_source", "query": "example"}], "create_another": True},
    {"routine": {"trigger": TRIGGER, "nodes": [
        {"id": 1, "depends_on": [], "steps": [{"action": "collect"}]},
        {"id": 2, "depends_on": [1], "steps": [NEWEST]},
    ]}, "create_another": True},
    {"routine": {"trigger": TRIGGER, "steps": [NEWEST], "create_another": True}},
])
def test_create_another_is_top_level_and_only_for_one_routine(agent, fields):
    args = {"playlist_ref": agent.resolve(TARGET), **fields}
    refused("invalid_input", lambda: agent_setup_apply.prepare(agent.context(), args))


@pytest.mark.parametrize("agent", [pytest.param("postgres_app", marks=pytest.mark.integration)], indirect=True)
@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_setup_apply_holds_execution_and_configuration_locks_until_outer_transaction_ends(agent, finish):
    ctx = agent.context()
    args = {"playlist_ref": agent.resolve(TARGET), "changes": [{"op": "add_search_source", "query": "example"}]}
    plan, _ = preview(ctx, args)
    calls = len(agent.api.calls)
    with playlist_lock(TARGET) as running:
        assert running
        refused("unavailable", lambda: agent_setup_apply.apply(ctx, plan, "busy"))
    assert len(agent.api.calls) == calls
    assert UpstreamSource.query.count() == ActivityLog.query.count() == 0

    agent_setup_apply.apply(ctx, plan, "settings")
    with playlist_lock(TARGET, timeout_s=0.01) as running:
        assert not running
    with ExitStack() as locks, Session(db.engine) as other, other.begin():
        assert not lock_configuration_targets(locks, [TARGET], session=other)
        assert other.query(UpstreamSource).count() == other.query(ActivityLog).count() == 0
    getattr(db.session, finish)()

    with playlist_lock(TARGET, timeout_s=0.01) as running:
        assert running
    with ExitStack() as locks, Session(db.engine) as other, other.begin():
        assert lock_configuration_targets(locks, [TARGET], session=other)
        assert other.query(UpstreamSource).count() == other.query(ActivityLog).count() == int(finish == "commit")


def test_source_collection_and_automatic_add_stage_together(agent):
    args = {
        "playlist_ref": agent.resolve(TARGET),
        "changes": [
            {"op": "set_automatic_add", "enabled": True, "count": 4},
            {"op": "add_playlist_source", "url": "https://open.spotify.com/playlist/ext1"},
            {"op": "link_collection", "playlist_ref": agent.resolve("col1")},
        ],
    }
    ctx = agent.context()
    plan, shown = preview(ctx, args)
    assert shown["saved_source_count"] == 1
    assert shown["automatic_add"] and shown["automatic_add_count"] == 4
    assert shown["changes"][1]["count"] == 5
    assert RaidPlaylistLink.query.count() == UpstreamSource.query.count() == 0
    receipt = agent_setup_apply.apply(ctx, plan, "setup")
    assert receipt == {"status": "applied", "changes": 3, "affected_routines": 0}
    assert RaidPlaylistLink.query.one().drip_count == 4
    assert UpstreamSource.query.one().source_playlist_id == "ext1"
    assert ("get_playlist", "ext1", True) in agent.api.calls
    assert ActivityLog.query.count() == 1
    assert_safe(agent, [shown, receipt])
    db.session.rollback()
    assert RaidPlaylistLink.query.count() == UpstreamSource.query.count() == ActivityLog.query.count() == 0
    assert agent.api.writes == []


def test_only_the_sentence_speaks_for_linked_routines_that_stop(agent):
    add_link(agent.ws, enabled=True)
    rows = [saved(agent.ws, TARGET, "drip", params={"drip_count": 3}), saved(agent.ws, TARGET)]
    accept(agent.ws, graph_args((1, [], [{"action": "add", "count": 3}]), (2, [1], None)),
           {node: row.id for node, row in enumerate(rows, 1)})
    db.session.commit()
    args = {"playlist_ref": agent.resolve(TARGET), "changes": [{"op": "set_automatic_add", "enabled": False}]}
    said = "2 linked routines use this too. They stop, and go on by themselves when adding is on again."
    _, shown = preview(agent.context(), args)
    assert shown["consequences"] == ["Confirmation saves playlist settings.", said]
    assert [row["effects"] for row in shown["affected_routines"]] == [
        [{"type": "linked_see_consequences", "change_indexes": [1]}]] * 2
    saved(agent.ws, TARGET)
    _, shown = preview(agent.context(), args)
    assert shown["consequences"] == [
        "Confirmation saves playlist settings. Other saved routines may use the new settings on future runs.", said]


def test_setup_preview_shows_typed_effects_on_the_affected_saved_routines(agent):
    add_link(agent.ws, enabled=True)
    weekly = add_routine(agent.ws, JobType.RAID_AND_DRIP, kind="cron", value="15 9 * * mon")
    weekly.timezone = "America/New_York"
    db.session.commit()
    add_routine(agent.ws, JobType.DRIP, params={"force": True, "drip_count": 8})
    paused = add_routine(agent.ws, JobType.DRIP, enabled=False, kind="cron", value="private legacy cron label",
                         params={"drip_count": 2})
    paused.timezone = "private legacy timezone"
    db.session.commit()
    add_routine(agent.ws, JobType.SHUFFLE)
    args = {"playlist_ref": agent.resolve(TARGET), "changes": [
        {"op": "set_automatic_add", "enabled": False, "count": 7},
        {"op": "add_search_source", "query": "private search query"},
        {"op": "replace_collection", "playlist_ref": agent.resolve("col2")},
    ]}
    ctx = agent.context()
    plan, shown = preview(ctx, args)
    assert shown["affected_routine_count"] == 3
    assert shown["affected_routine_ordinals"] == [1, 2, 3]
    assert shown["affected_routines"] == [
        {"ordinal": 1, "job_type": "raid_and_drip", "enabled": True,
         "timing": {"kind": "weekly", "weekday": "mon", "time": "09:15", "timezone": "America/New_York"},
         "effects": [
             {"type": "collect_destination_changed", "change_indexes": [3]},
             {"type": "add_collection_changed", "change_indexes": [3]},
             {"type": "automatic_add_disabled", "change_indexes": [1]},
             {"type": "add_limit_when_enabled", "change_indexes": [1]},
             {"type": "collect_source_added", "change_indexes": [2]},
         ]},
        {"ordinal": 2, "job_type": "drip", "enabled": True, "timing": {"kind": "interval", "interval": "daily"},
         "effects": [{"type": "add_collection_changed", "change_indexes": [3]}]},
        {"ordinal": 3, "job_type": "drip", "enabled": False, "timing": {"kind": "advanced"}, "effects": [
            {"type": "add_collection_changed", "change_indexes": [3]},
            {"type": "automatic_add_disabled", "change_indexes": [1]},
        ]},
    ]
    rendered = json.dumps(shown)
    assert all(private not in rendered for private in (
        "private search query", "private legacy cron label", "private legacy timezone", "Collection Two",
    ))
    assert RaidPlaylistLink.query.one().drip_enabled
    receipt = agent_setup_apply.apply(ctx, plan, "disable-add")
    assert receipt["affected_routines"] == 3
    db.session.commit()
    link = RaidPlaylistLink.query.one()
    assert (link.drip_enabled, link.drip_count, link.raid_playlist_id) == (False, 7, "col2")


def test_setup_preview_refuses_to_omit_impacts_on_legacy_routines_over_the_limit(agent):
    for _ in range(MAX_PER_WORKSPACE):
        add_routine(agent.ws, JobType.RAID)
    args = {"playlist_ref": agent.resolve(TARGET), "changes": [
        {"op": "add_search_source", "query": f"example {index}"} for index in range(10)
    ]}
    ctx = agent.context()
    _, shown = preview(ctx, args)
    assert len(shown["affected_routines"]) == MAX_PER_WORKSPACE
    assert shown["affected_routines"][-1]["effects"] == [
        {"type": "collect_source_added", "change_indexes": list(range(1, 11))},
    ]
    assert len(json.dumps(shown).encode("ascii")) < MAX_RESPONSE_BYTES
    add_routine(agent.ws, JobType.RAID)
    refused("unsupported_change", lambda: agent_setup_apply.prepare(ctx, args))
    assert UpstreamSource.query.count() == 0


def test_source_count_accepts_a_grant_bound_ref_from_the_draft(agent):
    add_source(agent.ws, query="private search query")
    add_routine(agent.ws, JobType.RAID)
    playlist_ref = agent.resolve(TARGET)
    ctx = agent.context()
    current = draft(ctx, {"playlist_ref": playlist_ref})
    db.session.rollback()
    source_ref = current["saved_sources"][0]["source_ref"]
    plan, shown = preview(ctx, {"playlist_ref": playlist_ref, "changes": [
        {"op": "set_source_count", "source_ref": source_ref, "count": 12},
    ]})
    assert shown["changes"] == [{"op": "set_source_count", "index": 1, "source_ref": source_ref, "count": 12}]
    assert shown["affected_routines"][0]["effects"] == [
        {"type": "collect_source_limit_changed", "change_indexes": [1]},
    ]
    assert "private search query" not in json.dumps(shown)
    agent_setup_apply.apply(ctx, plan, "set-count")
    db.session.commit()
    assert UpstreamSource.query.one().raid_count == 12


def test_graph_uses_configured_sources_and_collection_and_reports_dependencies(agent):
    add_source(agent.ws, "ext1")
    add_link(agent.ws, enabled=True)
    ctx = agent.context()
    plan, shown = preview(ctx, {
        "playlist_ref": agent.resolve(TARGET),
        "routine": {"trigger": TRIGGER, "nodes": [
            {"id": 3, "depends_on": [2], "steps": [NEWEST]},
            {"id": 1, "depends_on": [], "steps": [{"action": "collect"}]},
            {"id": 2, "depends_on": [1], "steps": [{"action": "add", "count": 4}]},
        ]},
    })
    shown_nodes = shown["routine"]["nodes"]
    assert [node["id"] for node in shown_nodes] == [1, 2, 3]
    assert [node["depends_on"] for node in shown_nodes] == [[], [1], [2]]
    assert shown_nodes[1]["steps"][0]["effect"]["count_is"] == "maximum"
    assert shown["routine"]["release_rule"] == "all_upstream_nodes_verified_success_in_same_run"
    assert_safe(agent, shown)
    receipt = agent_setup_apply.apply(ctx, plan, "activate-graph")
    assert receipt["routines"] == 3
    assert set(validate_members(db.session, RoutineGraph.query.one())) == {1, 2, 3}
    assert Schedule.query.count() == 3
    assert agent.api.writes == []


@pytest.mark.parametrize("drift", ["settings", "pin", "spotify_order", "spotify_owner"])
def test_review_detects_drift_before_staging(agent, drift):
    seed_pin(agent.ws)
    ctx = agent.context()
    plan, _ = preview(ctx, {
        "playlist_ref": agent.resolve(TARGET), "pin": {"position": POSITION, "action": "keep"},
        "routine": {"trigger": TRIGGER, "steps": [NEWEST]},
    })
    if drift == "settings":
        add_source(agent.ws, "ext1")
    elif drift == "pin":
        db.session.delete(TrackLock.query.one())
        db.session.commit()
    elif drift == "spotify_order":
        agent.api.snapshot = "different-snapshot"
    else:
        agent.api.playlists[TARGET]["owner"] = "someone-else"
    refused("review_changed", lambda: agent_setup_apply.apply(ctx, plan, "activate"))
    assert Schedule.query.count() == RoutineGraph.query.count() == 0
    assert agent.api.writes == []


def test_write_opt_out_invalidates_prepared_review_and_requires_a_new_generation_of_permission(agent):
    args = {"playlist_ref": agent.resolve(TARGET), "changes": [{"op": "add_search_source", "query": "example"}]}
    ctx = agent.context()
    plan, _ = preview(ctx, args)
    agent.write(False)
    refused("scope_denied", lambda: agent_setup_apply.apply(ctx, plan, "save"))
    refused("scope_denied", lambda: agent_setup_apply.prepare(agent.context(), args))
    agent.write(True)
    refused("review_changed", lambda: agent_setup_apply.apply(agent.context(), plan, "save"))
    assert UpstreamSource.query.count() == 0


@pytest.mark.parametrize(("fields", "code"), [
    ({"changes": [{"op": "add_search_source", "query": "example", "count": 6}]}, "unsupported_change"),
    ({"pin": {"position": 2, "action": "pin"}}, "unsupported_change"),
    ({"changes": [{"op": "add_search_source", "query": "example"}],
      "routine": {"trigger": TRIGGER, "steps": [NEWEST]}}, "unsupported_change"),
    ({"routine": {"trigger": TRIGGER, "steps": [{"action": "add", "count": 4}]}}, "setup_prerequisites"),
])
def test_unsupported_or_incomplete_setup_never_creates_a_partial_preview(agent, fields, code):
    args = {"playlist_ref": agent.resolve(TARGET), **fields}
    refused(code, lambda: agent_setup_apply.prepare(agent.context(), args))
    assert UpstreamSource.query.count() == Schedule.query.count() == 0


def test_apply_rechecks_a_setup_selection_owned_at_preview(agent):
    args = {"playlist_ref": agent.resolve(TARGET), "changes": [
        {"op": "link_collection", "playlist_ref": agent.resolve("col1")},
    ]}
    ctx = agent.context()
    plan, _ = preview(ctx, args)
    agent.api.playlists["col1"]["owner"] = "someone-else"
    refused("review_changed", lambda: agent_setup_apply.apply(ctx, plan, "link"))
    assert RaidPlaylistLink.query.count() == 0
    assert get_playlist_setup(ctx, {"playlist_ref": args["playlist_ref"]})["linked_collection"] == "missing"
