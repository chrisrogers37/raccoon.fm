"""Existing source, collection and archive settings share the web change simulator."""

import json
from datetime import datetime, timezone

import pytest

from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import JobExecution, PlaylistPair, RaidPlaylistLink, Schedule, UpstreamSource, Workspace, db
from raccoon.models.routine_graph import RoutineGraphRun
from raccoon.services import agent_writes
from raccoon.services.agent_read import ToolError, make_ref
from raccoon.services.playlist_setup_service import configuration_revision, read_state
from raccoon.services.routine_graph_activation import validate_members
from raccoon.services.routine_graph_closing import unchanged
from tests.playlist_setup_fixtures import TARGET, SetupSpotify, add_link, add_pair, add_source
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_mcp_playlist_targets import connected, provider
from tests.routes.test_mcp_read_tools import call
from tests.services.test_routine_graph_activation import accept, graph_args, saved


@pytest.fixture
def owner(db_app):
    client, wid, token, grant = connected(db_app)
    set_write(client, grant, True)
    api = SetupSpotify(owner="owner-a")

    def send(tool, args):
        return call(db_app, token, tool, args)

    with provider(api):
        yield db.session.get(Workspace, wid), api, send


def _ref(send, name):
    return send("resolve_playlist", {"name": name})["data"]["playlist_ref"]


def _get(send, name="Morning Mix"):
    result = send("get_setup", {"playlist_ref": _ref(send, name)})
    assert result["ok"], result
    return result["data"]


def _save(send, view, *changes):
    return send("preview_setup", {
        "playlist_ref": view["playlist_ref"], "expected_revision": view["revision"],
        "changes": list(changes), "section_digests": view["section_digests"],
    })


def _review(send, view, *changes):
    result = _save(send, view, *changes)
    assert result["ok"], result
    return result["data"]


def _apply(send, review):
    return send("apply_preview", {"preview_ref": review["preview_ref"], "confirmed": True})


def test_source_removal_uses_exact_reference_and_discloses_stranded_routine(owner):
    workspace, api, send = owner
    add_source(workspace, "ext1", name="Private Weekend", count=9)
    row = saved(workspace, TARGET, "raid_and_shuffle", ids=["ext1"])
    paused = saved(workspace, TARGET, "raid", enabled=False)
    view = _get(send)
    assert view["revision"] == configuration_revision(read_state(workspace.id, TARGET))
    assert view["saved_source_count"] == 1 and view["routine_only_source_count"] == 0
    source, = view["sources"]
    assert source["kind"] == "external" and source["count"] == 9 and len(source["routine_refs"]) == 2
    review = _review(send, view, {"op": "remove_source", "source_ref": source["source_ref"]})
    assert review["stranded_routines"] == [
        {"routine_ref": make_ref("routine", workspace.id, row.id), "enabled": True, "other_steps": ["shuffle"]},
        {"routine_ref": make_ref("routine", workspace.id, paused.id), "enabled": False, "other_steps": []},
    ]
    assert review["after"]["saved_source_count"] == 0 and not review["changes_timers"]
    assert review["changes"][0]["before_count"] == 9 and review["changes"][0]["ordinal"] == 1
    assert "Private Weekend" not in json.dumps([view, review])
    assert "Morning Mix" not in json.dumps([view, review])
    assert UpstreamSource.query.count() == 1 and row.source_playlist_ids == ["ext1"]
    applied = _apply(send, review)
    assert applied["ok"], applied
    assert applied["data"]["revision"] == _get(send)["revision"]
    assert _apply(send, review) == applied
    db.session.expire_all()
    assert row.is_enabled and not paused.is_enabled and row.source_playlist_ids == []
    assert Schedule.query.count() == 2 and not JobExecution.query.count()
    assert not UpstreamSource.query.count() and not api.writes


def test_routine_only_and_saved_sources_are_not_interchangeable(owner):
    workspace, api, send = owner
    add_source(workspace, query="Private query")
    row = saved(workspace, TARGET, "raid", ids=["ext1"])
    view = _get(send)
    assert view["routine_only_source_count"] == 1 and "Private query" not in json.dumps(view)
    source, extra = view["sources"]
    assert extra["kind"] == "routine_only" and not extra["count"]
    bad = _save(send, view, {"op": "remove_source", "source_ref": extra["source_ref"]})
    assert bad["error"]["code"] == "not_found"
    other_target = _get(send, "Archive Two")
    bad = _save(send, other_target, {"op": "remove_source", "source_ref": source["source_ref"]})
    assert bad["error"]["code"] == "not_found"
    review = _review(send, view, {"op": "remove_routine_source", "source_ref": extra["source_ref"]},
                     {"op": "set_source_count", "source_ref": source["source_ref"], "count": 8})
    assert not review["stranded_routines"] and review["after"]["routine_only_source_count"] == 0
    assert _apply(send, review)["ok"]
    db.session.expire_all()
    assert UpstreamSource.query.one().raid_count == 8 and not row.source_playlist_ids and not api.writes


def test_archive_and_collection_settings_review_and_preserve_omitted_values(owner):
    workspace, api, send = owner
    add_source(workspace, "ext1")
    saved(workspace, TARGET, "raid_and_drip")
    saved(workspace, TARGET, "rotate", params={"target_size": 20})
    view = _get(send)
    preview = _review(send, view,
                      {"op": "set_auto_archive", "auto_archive_on_remove": False},
                      {"op": "pair_archive", "asset_ref": _ref(send, "Archive One")},
                      {"op": "link_collection", "asset_ref": _ref(send, "Collection One")},
                      {"op": "set_drip", "drip_enabled": True, "drip_count": 5})
    assert preview["after"]["drip_enabled"] and preview["after"]["auto_archive_on_remove"] is False
    assert len(preview["affected_routines"]) == 2
    assert not PlaylistPair.query.count() and not RaidPlaylistLink.query.count()
    assert _apply(send, preview)["ok"]
    view = _get(send)
    assert view["archive"]["asset_ref"] and view["collection"]["drip_count"] == 5
    preview = _review(send, view,
                      {"op": "replace_archive", "asset_ref": _ref(send, "Archive Two")},
                      {"op": "replace_collection", "asset_ref": _ref(send, "Collection Two")},
                      {"op": "set_drip", "drip_count": 7})
    assert preview["after"]["drip_enabled"] and preview["after"]["auto_archive_on_remove"] is False
    assert _apply(send, preview)["ok"]
    db.session.expire_all()
    assert PlaylistPair.query.one().archive_playlist_id == "arc2"
    assert RaidPlaylistLink.query.one().raid_playlist_id == "col2" and RaidPlaylistLink.query.one().drip_count == 7
    view = _get(send)
    preview = _review(send, view, {"op": "unpair_archive"}, {"op": "unlink_collection"})
    effects = {entry["type"] for row in preview["affected_routines"] for entry in row["effects"]}
    assert effects == {"collect_destination_unlinked", "archived_discoveries_no_longer_excluded",
                       "rotation_missing_archive", "add_skipped_until_linked"}
    assert not preview["deletes_playlists"] and not preview["spotify_write_now"]
    assert _apply(send, preview)["ok"]
    assert not PlaylistPair.query.count() and not RaidPlaylistLink.query.count() and not api.writes
    assert Schedule.query.count() == 2 and not JobExecution.query.count()


def test_additions_are_fixed_count_and_never_create_a_timer(owner):
    _, api, send = owner
    view = _get(send)
    review = _review(send, view,
                     {"op": "add_playlist_source", "url": "https://open.spotify.com/playlist/ext1"},
                     {"op": "add_playlist_source", "asset_ref": _ref(send, "My Finds")},
                     {"op": "add_search_source", "query": "Private query"})
    assert len(review["changes"]) == 3 and all(item["count"] == 5 for item in review["changes"])
    assert "Private query" not in json.dumps(review) and "https://" not in json.dumps(review)
    assert _apply(send, review)["ok"]
    assert {source.source_type for source in UpstreamSource.query.all()} == {"own", "external", "search_query"}
    assert not Schedule.query.count() and not JobExecution.query.count() and not api.writes


@pytest.mark.parametrize("change", [
    {"op": "set_auto_archive", "auto_archive_on_remove": 0}, {"op": "set_drip", "drip_enabled": None},
    {"op": "set_drip"}, {"op": "set_drip", "drip_count": 51},
    {"op": "pair_archive", "create_new": True}, {"op": "link_collection", "playlist_id": "col1"},
    {"op": "add_search_source", "query": "test", "count": 20},
    {"op": "add_playlist_source", "url": "https://open.spotify.com/playlist/ext1", "auto_schedule": True},
])
def test_settings_reject_untyped_changes_and_creation_flags(owner, change):
    _, api, send = owner
    view = _get(send)
    api.calls.clear()
    assert _save(send, view, change)["error"]["code"] == "invalid_input"
    assert not api.calls and not Schedule.query.count() and not AgentPreview.query.count()


def test_noop_stale_duplicate_and_rollback(owner, monkeypatch):
    workspace, api, send = owner
    link = add_link(workspace, enabled=True, count=6)
    view = _get(send)
    keep = {"op": "set_drip", "drip_count": 6}
    assert _review(send, view, keep)["status"] == "no_changes" and not AgentPreview.query.count()
    assert _save(send, view, keep, keep)["error"]["code"] == "invalid_input"
    change = {"op": "set_drip", "drip_enabled": False}
    review = _review(send, view, change)
    link.drip_count = 7
    db.session.commit()
    assert _save(send, view, change)["error"]["code"] == "review_changed"
    assert _apply(send, review)["error"]["code"] == "review_changed"
    review = _review(send, _get(send), change)
    assert review["after"]["drip_enabled"] is False and review["after"]["drip_count"] == 7
    with monkeypatch.context() as patch:
        def fail(*args):
            raise ToolError("review_expired")

        patch.setattr(agent_writes, "_finish", fail)
        assert _apply(send, review)["error"]["code"] == "review_expired"
    db.session.expire_all()
    assert link.drip_enabled and _apply(send, review)["ok"]
    db.session.expire_all()
    assert not link.drip_enabled and link.drip_count == 7 and not api.writes


STOPPED = ("2 linked routines use this too. They have stopped already. After this change they may still need "
           "“Let them go on” in Routines.")


def _add_and_shuffle(workspace):
    return saved(workspace, TARGET, "drip", params={"drip_count": 3}), saved(workspace, TARGET)


def _linked(workspace, routines=None):
    """An add routine and a shuffle after it, on the playlist and linked."""
    first, second = routines or _add_and_shuffle(workspace)
    graph = accept(workspace, graph_args((1, [], [{"action": "add", "count": 3}]), (2, [1], None)),
                   {1: first.id, 2: second.id})
    db.session.commit()
    return graph


def test_linked_routines_go_on_with_an_agents_change_and_its_preview_says_so(owner):
    workspace, _, send = owner
    add_pair(workspace)
    add_link(workspace, enabled=True)
    graph = _linked(workspace)
    review = _review(send, _get(send), {"op": "set_auto_archive", "auto_archive_on_remove": False})
    assert not review["affected_routines"] and "linked" not in json.dumps(review["consequences"])
    assert _apply(send, review)["ok"]
    review = _review(send, _get(send), {"op": "unpair_archive"})
    assert "2 linked routines use this too. They go on with the change." in review["consequences"]
    assert _apply(send, review)["ok"] and PlaylistPair.query.count() == 0
    assert set(validate_members(db.session, graph)) == {1, 2}


def test_an_agents_change_does_not_approve_a_linked_routine_somebody_edited(owner):
    workspace, _, send = owner
    add_pair(workspace)
    add_link(workspace, enabled=True)
    graph = _linked(workspace)
    Schedule.query.filter_by(algorithm_name="BasicShuffle").one().target_playlist_name = "Renamed"
    db.session.commit()
    review = _review(send, _get(send), {"op": "unpair_archive"})
    assert STOPPED in review["consequences"]
    assert _apply(send, review)["ok"] and PlaylistPair.query.count() == 0
    assert unchanged(db.session, graph) == {1}


def test_an_agents_preview_from_before_the_routines_were_linked_is_refused(owner):
    workspace, _, send = owner
    add_pair(workspace)
    add_link(workspace, enabled=True)
    routines = _add_and_shuffle(workspace)
    review = _review(send, _get(send), {"op": "unpair_archive"})
    assert "linked" not in json.dumps(review["consequences"])
    _linked(workspace, routines)
    assert _apply(send, review)["error"]["code"] == "review_changed" and PlaylistPair.query.count() == 1


def test_an_agent_does_not_stop_linked_routines_during_their_run(owner):
    workspace, _, send = owner
    link = add_link(workspace, enabled=True)
    graph = _linked(workspace)
    run = RoutineGraphRun(graph_id=graph.id, scheduled_for=datetime.now(timezone.utc), state="running")
    db.session.add(run)
    db.session.commit()
    review = _review(send, _get(send), {"op": "set_drip", "drip_enabled": False})
    assert ("2 linked routines use this too. They stop, and go on by themselves when adding is on again."
            in review["consequences"])
    refused = _apply(send, review)["error"]
    assert (refused["code"], refused["retryable"]) == ("playlist_busy", True)
    db.session.expire_all()
    assert link.drip_enabled and set(validate_members(db.session, graph)) == {1, 2}


def test_changed_ownership_and_unusable_link_never_mint_reusable_asset_reference(owner):
    workspace, api, send = owner
    add_pair(workspace)
    view = _get(send)
    replacement = _ref(send, "Archive Two")
    preview = _review(send, view, {"op": "replace_archive", "asset_ref": replacement})
    api.playlists["arc2"]["owner"] = "someone-else"
    assert _apply(send, preview)["error"]["code"] == "review_changed"
    api.playlists["arc1"]["owner"] = "someone-else"
    current = _get(send)
    assert not current["archive"]["asset_ref"]
    assert PlaylistPair.query.one().archive_playlist_id == "arc1"
    remove = _review(send, current, {"op": "unpair_archive"})
    assert _apply(send, remove)["ok"] and not PlaylistPair.query.count() and not api.writes


def test_section_digest_mismatch_and_source_cap_cannot_change_setup(owner):
    workspace, api, send = owner
    for ordinal in range(10):
        add_source(workspace, query=f"source {ordinal}")
    view = _get(send)
    stale = {**view, "section_digests": {**view["section_digests"], "archive": "f" * 64}}
    change = {"op": "add_search_source", "query": "one more"}
    assert _save(send, stale, change)["error"]["code"] == "review_changed"
    assert _save(send, view, change)["error"]["code"] == "setup_prerequisites"
    review = _review(send, view, change, {"op": "remove_source", "source_ref": view["sources"][0]["source_ref"]})
    assert _apply(send, review)["ok"]
    assert UpstreamSource.query.count() == 10 and UpstreamSource.query.filter_by(search_query="one more").count() == 1
    assert not api.writes and not Schedule.query.count()


_WATCH_ID = "0123456789abcdefghijkl"


def _watch(owner, url=_WATCH_ID, **options):
    _, api, send = owner
    api.playlists[_WATCH_ID] = {"name": "Private input", "owner": "external"}
    view = _get(send)
    return send("preview_source_watch", {
        "playlist_ref": view["playlist_ref"], "url": url, "expected_revision": view["revision"], **options,
    })


@pytest.mark.parametrize("url,options", [(_WATCH_ID, {}), ("spotify:playlist:" + _WATCH_ID, {"auto_schedule": False}),
                                          ("https://open.spotify.com/playlist/" + _WATCH_ID + "?si=private", {})])
def test_watch_accepts_explicit_selectors_without_implicit_schedule(owner, url, options):
    workspace, api, send = owner
    row = saved(workspace, TARGET, "raid", ids=["ext1"], enabled=False)
    review = _watch(owner, url, **options)["data"]
    assert review["action"] == "source.watch" and review["auto_schedule"] is False
    assert review["changes_timers"] is False and not review["runs_now"]
    assert _WATCH_ID not in json.dumps(review) and "Private input" not in json.dumps(review)
    assert len(review["affected_routines"]) == 1
    assert not UpstreamSource.query.count()
    receipt = _apply(send, review)["data"]
    assert receipt["action"] == "source.watch" and receipt["status"] == "applied"
    assert _apply(send, review)["data"] == receipt
    assert UpstreamSource.query.one().source_playlist_id == _WATCH_ID
    assert row.source_playlist_ids == ["ext1"] and not row.is_enabled and Schedule.query.count() == 1
    assert _watch(owner)["data"]["status"] == "no_changes"
    assert not JobExecution.query.count() and not api.writes


@pytest.mark.parametrize("timing", [None, {"kind": "weekly", "weekday": "fri", "time": "14:30",
                                            "timezone": "America/New_York"}])
def test_watch_schedules_only_after_atomic_confirmation(owner, timing, monkeypatch):
    _, api, send = owner
    worker = {"leader": True, "scheduler_running": True, "agent_command_version": 1}
    monkeypatch.setattr(agent_writes.WorkerControlClient, "registrations", lambda self, ids: worker)
    review = _watch(owner, auto_schedule=True, **({"timing": timing} if timing else {}))["data"]
    assert review["timing"] == (timing or {"kind": "interval", "interval": "daily", "timezone": "UTC"})
    assert review["changes_timers"] and review["desired_enabled"] and not review["runs_now"]
    assert not Schedule.query.count() and not UpstreamSource.query.count()
    receipt = _apply(send, review)["data"]
    assert receipt["action"] == "source.watch" and receipt["status"] == "activated" and receipt["routines"] == 1
    assert _apply(send, review)["data"] == receipt
    assert UpstreamSource.query.one().source_playlist_id == _WATCH_ID
    row = Schedule.query.one()
    assert row.job_type == "raid" and row.is_enabled and row.timezone == review["timing"]["timezone"]
    assert receipt["routine_ref"] == make_ref("routine", row.workspace_id, row.id)
    result = send("get_activation_receipt", {"preview_ref": review["preview_ref"]})
    assert result["data"]["status"] == "accepted_current"
    assert not JobExecution.query.count() and not api.writes


@pytest.mark.parametrize("options", [None, {}, {"auto_schedule": True}], ids=["setup", "watch", "watch-and-collect"])
def test_linked_routines_go_on_with_a_playlist_an_agent_adds_as_a_source(owner, options):
    workspace, _, send = owner
    add_source(workspace, "ext2")
    collect, shuffle = saved(workspace, TARGET, "raid"), saved(workspace, TARGET)
    graph = accept(workspace, graph_args((1, [], [{"action": "collect"}]), (2, [1], None)),
                   {1: collect.id, 2: shuffle.id})
    db.session.commit()
    if options is None:
        review = _review(send, _get(send),
                         {"op": "add_playlist_source", "url": "https://open.spotify.com/playlist/ext1"})
    else:
        review = _watch(owner, **options)["data"]
    assert "2 linked routines use this too. They go on with the change." in review["consequences"]
    assert _apply(send, review)["ok"] and UpstreamSource.query.count() == 2
    assert set(validate_members(db.session, graph)) == {1, 2} and Schedule.query.count() == 2


def test_a_watched_source_says_nothing_about_the_timing_of_linked_routines_that_have_stopped(owner):
    workspace, _, _ = owner
    add_source(workspace, "ext2")
    collect, shuffle = saved(workspace, TARGET, "raid"), saved(workspace, TARGET)
    accept(workspace, graph_args((1, [], [{"action": "collect"}]), (2, [1], None)), {1: collect.id, 2: shuffle.id})
    db.session.commit()
    timing = "xisting Collect routines keep their timing and enabled state."
    assert f"E{timing}" in _watch(owner, auto_schedule=True)["data"]["consequences"]
    shuffle.target_playlist_name = "Renamed"
    db.session.commit()
    assert _watch(owner, auto_schedule=True)["data"]["consequences"] == [STOPPED]
    saved(workspace, TARGET, "raid")
    assert f"Other e{timing}" in _watch(owner, auto_schedule=True)["data"]["consequences"]


def test_watch_never_overwrites_existing_timer_or_loosens_input(owner):
    workspace, api, send = owner
    timing = {"kind": "interval", "interval": "daily"}
    for data in ({"timing": timing}, {"auto_schedule": 1}, {"url": "https://example.org/playlist/" + _WATCH_ID},
                 {"auto_schedule": True, "timing": {"kind": "daily", "time": "12:15", "timezone": "invalid"}}):
        assert _watch(owner, **data)["error"]["code"] == "invalid_input"
    row = saved(workspace, TARGET, "raid", ids=["ext1"], enabled=False)
    initial = row.schedule_value
    assert _watch(owner, auto_schedule=True, timing=timing)["error"]["code"] == "existing_routine"
    review = _watch(owner, auto_schedule=True)["data"]
    assert not review["changes_timers"] and not review["affected_routines"][0]["enabled"]
    assert _apply(send, review)["ok"]
    assert Schedule.query.count() == 1 and not row.is_enabled and row.schedule_value == initial
    assert row.source_playlist_ids == ["ext1", _WATCH_ID]
    assert not api.writes


def test_watch_timer_and_source_commit_together_or_neither(owner, monkeypatch):
    from raccoon.services import agent_setup_apply

    _, api, send = owner
    worker = {"leader": True, "scheduler_running": True, "agent_command_version": 1}
    monkeypatch.setattr(agent_writes.WorkerControlClient, "registrations", lambda self, ids: worker)
    review = _watch(owner, auto_schedule=True)["data"]

    def refuse(*args, **kwargs):
        assert UpstreamSource.query.count() == 1
        raise ToolError("review_changed")

    with monkeypatch.context() as patch:
        patch.setattr(agent_setup_apply, "_stage_standalone", refuse)
        assert _apply(send, review)["error"]["code"] == "review_changed"
    assert not UpstreamSource.query.count() and not Schedule.query.count()
    assert _apply(send, review)["ok"]
    assert UpstreamSource.query.count() == Schedule.query.count() == 1
    assert not api.writes


def test_a_review_from_before_the_links_still_links_an_archive(owner, monkeypatch):
    workspace, api, send = owner
    worker = {"leader": True, "scheduler_running": True, "agent_command_version": 1, "asset_review_version": 1}
    monkeypatch.setattr(agent_writes.WorkerControlClient, "registrations", lambda self, ids: worker)
    add_link(workspace, enabled=True)
    first = saved(workspace, TARGET, "drip", params={"drip_count": 3})
    second = saved(workspace, TARGET)
    view = _get(send)
    args = {"playlist_ref": view["playlist_ref"], "expected_revision": view["revision"], "create_new": True}
    preview = send("preview_archive_link", args)["data"]
    assert preview["linked_note"] is None
    accept(workspace, graph_args((1, [], [{"action": "add", "count": 3}]), (2, [1], None)),
           {1: first.id, 2: second.id})
    db.session.commit()
    again = send("preview_archive_link", args)["data"]
    assert again["linked_note"] == "2 linked routines use this too. They go on with the change."
    separate = send("preview_asset_create", {
        "playlist_ref": view["playlist_ref"], "purpose": "archive", "name": "Separate asset",
    })["data"]
    assert not separate["links_playlist"] and separate["linked_note"] is None
    assert _apply(send, preview)["ok"] and JobExecution.query.count() == 1
    assert not PlaylistPair.query.count() and not api.writes
