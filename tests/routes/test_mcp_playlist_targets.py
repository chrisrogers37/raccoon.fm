"""Playlist targets over the real /mcp endpoint: resolve a playlist, read its setup, bind a draft to it.

The tools are standard for every authorized workspace:read connection. Everything goes through real grants and the
owner's real revoke route. Only the provider (a fake Spotify behind
``JobExecutorService._get_spotify_api``) and the one complete-playlist read for pins are replaced. Pin
resolution, rows and references are the production code.
"""

import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

import jsonschema
import pytest

from shuffify.models.db import Schedule, TrackLock, db
from shuffify.services import agent_setup_draft, routine_draft, routine_graph
from shuffify.services.executors import JobExecutorService
from shuffify.services.track_lock_service import TrackLockService
from shuffify.services.workshop_commit_service import ObservedPlaylist, WorkshopCommitService
from shuffify.services.workspace_control import set_workspace_paused
from shuffify.spotify.deadline import remaining_seconds
from shuffify.spotify.dispatch_guard import SpotifyDispatchBusy, check_spotify_under_lock
from shuffify.spotify.exceptions import (
    SpotifyAuthError,
    SpotifyForbiddenError,
    SpotifyQuotaExceededError,
    SpotifyRateLimitError,
    SpotifyRefreshUnavailable,
)
from tests.playlist_setup_fixtures import PLAYLISTS, SetupSpotify, add_link, add_pair, add_routine, add_source
from tests.routes.test_agent_connections import BASE, create, sign_in
from tests.routes.test_agent_oauth import ORIGIN, connect, refresh
from tests.routes.test_mcp_read_tools import ALL_TOOLS, DRAFT_TOOLS, LOOKUP_TOOLS, _verified, call, owner_token, rpc
from tests.routes.test_mcp_routine_draft import DIAMOND, FRIDAY, tool_names, write_counts
from tests.workspaces import workspace_of

SETUP_KEYS = {"playlist_ref", "owned", "saved_source_count", "linked_collection", "automatic_add",
              "active_pin_count", "pin_check", "existing_routine_count"}
SPOTIFY_ID = "owner-a"
URL = "https://open.spotify.com/playlist/target?si=abc"
K, DUP, H, OTHER = "spotify:track:k", "spotify:track:dup", "spotify:track:h", "spotify:track:i"
D1, D2 = datetime(2026, 10, 1, tzinfo=timezone.utc), datetime(2026, 10, 2, tzinfo=timezone.utc)


@pytest.fixture
def lookup_app(db_app):
    db_app.config.update(AGENT_ACCESS_ENABLED=True, PUBLIC_ORIGIN="https://raccoon.example.test")
    return db_app


@pytest.fixture
def api():
    playlists = {**PLAYLISTS, "twin1": {"name": "Twin Mix"}, "twin2": {"name": "twin mix"}}
    return SetupSpotify(owner=SPOTIFY_ID, playlists=playlists)


@contextmanager
def provider(api):
    with patch.object(JobExecutorService, "_get_spotify_api", return_value=api) as factory:
        yield factory


def revoke(client, grant_ref):
    response = client.post(f"{BASE}/grants/{grant_ref}/revoke", json={})
    assert response.status_code == 200 and response.json["grant"]["state"] == "revoked"
    return response


def connected(app, spotify_id=SPOTIFY_ID):
    client, workspace_id, token = owner_token(app, spotify_id)
    ref = client.get(BASE).json["grants"][0]["ref"]
    return client, workspace_id, token, ref


def ref_of(app, token, **arguments):
    data = call(app, token, "resolve_playlist", arguments or {"name": "Morning Mix"})["data"]
    assert data["status"] == "matched"
    return data["playlist_ref"]


def setup_of(app, token, ref, **extra):
    return call(app, token, "get_playlist_setup", {"playlist_ref": ref, **extra})


def error(code):
    return {"ok": False, "error": {"code": code, "retryable": False}}


def observed(*rows):
    tracks = tuple({"uri": uri, "name": "Song", "artists": [{"name": "Artist"}], "album": {}, "added_at": date}
                   for uri, date in rows)
    return ObservedPlaylist("Morning Mix", tuple(r[0] for r in rows), tracks, "2026-10-03T00:00:00Z", "snap", {})


def test_every_authorized_connection_lists_the_lookup_tools_in_order(lookup_app):
    client, workspace_id, token, ref = connected(lookup_app)
    assert tool_names(lookup_app, token) == ALL_TOOLS  # no per-grant or feature switch
    tools = {t["name"]: t for t in rpc(lookup_app, token, "tools/list").json["result"]["tools"]}
    for name in DRAFT_TOOLS:
        properties = tools[name]["inputSchema"]["properties"]
        assert {"playlist_ref", "pin_position"} <= set(properties)
        assert tools[name]["inputSchema"]["additionalProperties"] is False
    for name in LOOKUP_TOOLS:
        assert tools[name]["annotations"]["readOnlyHint"] is True
    lookup_app.config["AGENT_ACCESS_WORKSPACE_IDS"] = frozenset()  # the pilot closes the whole connector
    assert rpc(lookup_app, token, "tools/list").status_code == 401
    lookup_app.config["AGENT_ACCESS_WORKSPACE_IDS"] = frozenset({workspace_id})
    assert tool_names(lookup_app, token) == ALL_TOOLS
    revoke(client, ref)
    assert rpc(lookup_app, token, "tools/list").status_code == 401


def test_a_name_or_a_url_resolves_to_an_opaque_reference_without_leaking_the_playlist(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    with provider(api):
        by_name = call(lookup_app, token, "resolve_playlist", {"name": "  morning MIX "})
        by_url = call(lookup_app, token, "resolve_playlist", {"url": URL})
    for result in (by_name, by_url):
        assert set(result["data"]) == {"status", "playlist_ref"} and result["data"]["status"] == "matched"
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,512}", result["data"]["playlist_ref"])
    text = json.dumps([by_name, by_url])
    assert "target" not in text and "Morning" not in text
    with provider(api):
        one, two = (setup_of(lookup_app, token, r["data"]["playlist_ref"])["data"] for r in (by_name, by_url))
    assert {**one, "playlist_ref": None} == {**two, "playlist_ref": None}
    assert api.writes == [] and all(c[0].startswith("get_") for c in api.calls)


def test_missing_foreign_and_ambiguous_names_and_bad_arguments(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    with provider(api):
        assert call(lookup_app, token, "resolve_playlist", {"name": "Twin Mix"}) == {
            "ok": True, "data": {"status": "ambiguous"}}
        assert call(lookup_app, token, "resolve_playlist", {"name": "No Such List"}) == error("not_found")
        assert call(lookup_app, token, "resolve_playlist", {"name": "Not Mine"}) == error("not_found")
        assert call(lookup_app, token, "resolve_playlist", {"url": "https://open.spotify.com/playlist/foreign"}) == (
            error("not_found"))
        before = len(api.calls)
        for bad in ({}, {"name": ""}, {"name": 5}, {"url": "http://open.spotify.com/playlist/target"},
                    {"name": "a", "url": URL}, {"name": "a", "extra": 1}, {"url": "x" * 3000}):
            assert call(lookup_app, token, "resolve_playlist", bad) == error("invalid_input"), bad
        assert len(api.calls) == before
        for bad in ({}, {"playlist_ref": 5}, {"playlist_ref": ""}, {"playlist_ref": "x" * 513},
                    {"playlist_ref": "A" * 40}, {"playlist_ref": "A", "extra": 1}):
            assert call(lookup_app, token, "get_playlist_setup", bad)["ok"] is False, bad


def test_setup_reports_only_owned_facts_and_the_linked_collection_states(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    with provider(api):
        ref = ref_of(lookup_app, token)
        with lookup_app.app_context():
            workspace = workspace_of(SPOTIFY_ID)
            bare = setup_of(lookup_app, token, ref)["data"]
            add_source(workspace, query="late night jazz")
            add_source(workspace, "ext1")
            add_routine(workspace, "shuffle")
            add_link(workspace, enabled=True)
            owned = setup_of(lookup_app, token, ref)["data"]
            api.read_failures["col1"] = SpotifyForbiddenError("fixture")
            unavailable = setup_of(lookup_app, token, ref)["data"]
    assert set(bare) == SETUP_KEYS and bare["playlist_ref"] == ref and bare["owned"] is True
    assert (bare["saved_source_count"], bare["linked_collection"], bare["automatic_add"]) == (0, "missing", False)
    assert (bare["active_pin_count"], bare["pin_check"], bare["existing_routine_count"]) == (0, "not_requested", 0)
    assert (owned["saved_source_count"], owned["linked_collection"], owned["automatic_add"]) == (2, "owned", True)
    assert owned["existing_routine_count"] == 1
    assert unavailable["linked_collection"] == "unavailable"
    assert not any(word in json.dumps([bare, owned, unavailable]) for word in ("col1", "Collection One", "ext1"))


def test_pin_checks_use_real_pin_resolution_across_duplicate_tracks(lookup_app, api, monkeypatch):
    _, _, token, _ = connected(lookup_app)
    reads = []
    current = [observed((K, None), (DUP, D1.isoformat()), (H, None), (OTHER, None), (DUP, D2.isoformat()))]

    def read_complete(self, playlist_id, owner, **kwargs):
        reads.append(playlist_id)
        return current[0]

    monkeypatch.setattr(WorkshopCommitService, "read_complete", read_complete)
    with provider(api):
        ref = ref_of(lookup_app, token)
        with lookup_app.app_context():
            workspace_id = workspace_of(SPOTIFY_ID).id
            TrackLockService.toggle_lock(workspace_id, "target", DUP, 1, added_at=D1)  # the older of two copies
            assert setup_of(lookup_app, token, ref)["data"]["pin_check"] == "not_requested" and reads == []
            checks = {n: setup_of(lookup_app, token, ref, pin_position=n)["data"] for n in (2, 5, 3)}
            current[0] = observed((K, None), (DUP, D1.isoformat()), (H, None), (OTHER, None), (DUP, D1.isoformat()))
            tied = setup_of(lookup_app, token, ref, pin_position=2)["data"]
            current[0] = observed((K, None), (DUP, D2.isoformat()), (H, None), (OTHER, None), (DUP, D1.isoformat()))
            for n in (2, 5):
                assert setup_of(lookup_app, token, ref, pin_position=n)["data"]["pin_check"] == "needs_review"
        assert {n: c["pin_check"] for n, c in checks.items()} == {2: "verified", 5: "not_pinned", 3: "not_pinned"}
        assert all(c["active_pin_count"] == 1 for c in (*checks.values(), tied))
        assert tied["pin_check"] == "needs_review"
        for bad in (0, 10001, True, 2.5, "2", None):
            assert call(lookup_app, token, "get_playlist_setup", {"playlist_ref": ref, "pin_position": bad}) == (
                error("invalid_input")), bad
    assert reads and set(reads) == {"target"} and api.writes == []


@pytest.mark.parametrize("tool,arguments,draft", [
    ("draft_routine", FRIDAY, routine_draft.draft_routine),
    ("draft_routine_graph", DIAMOND, routine_graph.draft_routine_graph),
])
def test_one_target_binds_a_single_or_graph_draft_and_claims_nothing_more(lookup_app, api, tool, arguments, draft):
    _, _, token, _ = connected(lookup_app)
    with provider(api):
        ref = ref_of(lookup_app, token)
        before = write_counts()
        unbound = call(lookup_app, token, tool, arguments)
        bound = call(lookup_app, token, tool, {**arguments, "playlist_ref": ref, "pin_position": 2})["data"]
        expected = setup_of(lookup_app, token, ref, pin_position=2)["data"]
        assert unbound == {"ok": True, "data": draft(arguments)} and "target" not in unbound["data"]
        assert bound.pop("target") == expected and set(expected) == SETUP_KEYS
        for record in [bound, *bound.get("nodes", [])]:
            assert "select_target_playlist" not in record["prerequisites"]
            assert "check_target_editable" in record["prerequisites"]
            record["prerequisites"].insert(0, "select_target_playlist")
        assert bound == draft(arguments)
        assert bound["safety"]["prerequisites_verified"] is False and bound["safety"]["activation_available"] is False
        assert call(lookup_app, token, tool, {**arguments, "pin_position": 2}) == error("invalid_input")
        assert call(lookup_app, token, tool, {**arguments, "playlist_ref": ref, "pin_position": 0}) == (
            error("invalid_input"))
        assert call(lookup_app, token, tool, {**arguments, "playlist_ref": "A" * 40}) == error("not_found")
    assert write_counts() == before and Schedule.query.count() == 0 and api.writes == []


def test_a_graph_cannot_name_a_different_target_per_node(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    with provider(api) as factory:
        ref = ref_of(lookup_app, token)
        nodes = [{**node, "playlist_ref": ref} for node in DIAMOND["nodes"]]
        assert call(lookup_app, token, "draft_routine_graph", {**DIAMOND, "nodes": nodes}) == error("invalid_input")
        steps = [{**FRIDAY["steps"][0], "playlist_ref": ref}]
        assert call(lookup_app, token, "draft_routine", {**FRIDAY, "steps": steps}) == error("invalid_input")
        assert factory.call_count == 1  # only the resolve


def test_a_reference_works_only_for_the_grant_that_resolved_it(lookup_app, api):
    client, _, token, ref = connected(lookup_app)
    _, _, other_token, _ = connected(lookup_app, "owner-b")
    with provider(api) as factory:
        playlist_ref = ref_of(lookup_app, token)
        second, second_token = create(client)  # another grant of the same workspace
        calls = factory.call_count
        for stranger in (other_token, second_token):
            assert setup_of(lookup_app, stranger, playlist_ref) == error("not_found")
            assert call(lookup_app, stranger, SETUP_DRAFT, {"playlist_ref": playlist_ref}) == error("not_found")
            assert call(lookup_app, stranger, "draft_routine", {**FRIDAY, "playlist_ref": playlist_ref}) == (
                error("not_found"))
        assert factory.call_count == calls  # no provider client for a reference from another grant
        assert setup_of(lookup_app, token, playlist_ref)["ok"] is True
        calls = factory.call_count
        new = client.post(f"{BASE}/grants/{ref}/rotate", json={}).json["token"]
        assert setup_of(lookup_app, new, playlist_ref) == error("not_found")  # rotation kills earlier references
        assert rpc(lookup_app, token, "tools/list").status_code == 401
        assert factory.call_count == calls
        assert tool_names(lookup_app, new) == ALL_TOOLS
        current = ref_of(lookup_app, new)
        assert setup_of(lookup_app, new, current)["ok"] is True
        calls = factory.call_count
        revoke(client, ref)  # revocation closes the base tools and the lookup tools alike
        for name, arguments in (("get_setup_status", {}), ("get_playlist_setup", {"playlist_ref": current}),
                                ("resolve_playlist", {"name": "Morning Mix"})):
            reply = rpc(lookup_app, new, "tools/call", {"name": name, "arguments": arguments})
            assert reply.status_code == 401 and current not in reply.get_data(as_text=True)
        assert factory.call_count == calls


def test_oauth_connections_get_every_tool_and_calls_match_the_published_schemas(lookup_app, api):
    lookup_app.config.update(AGENT_OAUTH_ENABLED=True, PUBLIC_ORIGIN=ORIGIN)
    client, *_ = sign_in(lookup_app, SPOTIFY_ID)
    issued = connect(lookup_app, client)
    (grant,) = client.get(BASE).json["grants"]
    assert tool_names(lookup_app, issued["access_token"]) == ALL_TOOLS  # nothing to opt in to
    access = refresh(lookup_app, issued["refresh_token"]).json["access_token"]
    assert tool_names(lookup_app, access) == ALL_TOOLS
    tools = {t["name"]: t for t in rpc(lookup_app, access, "tools/list").json["result"]["tools"]}

    def check(name, arguments):
        result = call(lookup_app, access, name, arguments)
        assert result["ok"] and tools[name]["annotations"]["openWorldHint"]
        jsonschema.validate(arguments, tools[name]["inputSchema"])
        jsonschema.validate(result, tools[name]["outputSchema"])
        return result["data"]

    with provider(api):
        assert _verified(client) is None
        matched = check("resolve_playlist", {"name": "Morning Mix"})
        assert _verified(client) is not None
        target = {"playlist_ref": matched["playlist_ref"], "pin_position": 2}
        facts = check("get_playlist_setup", target)
        assert check("draft_routine", {**FRIDAY, **target})["target"] == facts
        assert check("draft_routine_graph", {**DIAMOND, **target})["target"] == facts
        draft = check(SETUP_DRAFT, {"playlist_ref": matched["playlist_ref"], "routine": FRIDAY_CHAIN})
        assert draft["status"] == "draft" and draft["safety"]["writes"] is False
        history = client.get(f"{BASE}/history").get_data(as_text=True)
        assert all(word not in history for word in [matched["playlist_ref"], "Morning Mix", "target"])
        revoke(client, grant["ref"])
        assert rpc(lookup_app, access, "tools/list").status_code == 401
        assert rpc(lookup_app, access, "tools/call", {"name": "get_setup_status", "arguments": {}}).status_code == 401


def test_expired_and_paused_targets_stop_before_the_provider(lookup_app, api):
    from shuffify.services import agent_playlist_targets as targets

    _, wid, token, _ = connected(lookup_app)
    with provider(api) as factory:
        with patch.object(targets, "TTL_SECONDS", 0):
            expired = ref_of(lookup_app, token)
        assert setup_of(lookup_app, token, expired) == error("not_found")
        ref = ref_of(lookup_app, token)
        for paused in (True, False):
            with lookup_app.app_context():
                set_workspace_paused(db.session, wid, paused)
                db.session.commit()
            assert setup_of(lookup_app, token, ref) == error("unavailable" if paused else "not_found")
        assert factory.call_count == 2


@pytest.mark.parametrize("tool", ["get_playlist_setup", "draft_playlist_setup"])
def test_revoking_the_grant_during_a_lookup_discards_the_result(lookup_app, api, tool):
    client, _, token, grant = connected(lookup_app)
    with provider(api):
        ref = ref_of(lookup_app, token)
        original = api.get_playlist_summary

        def revoke_before_return(playlist_id):
            result = original(playlist_id)
            revoke(client, grant)
            return result

        api.get_playlist_summary = revoke_before_return
        reply = rpc(lookup_app, token, "tools/call", {
            "name": tool, "arguments": {"playlist_ref": ref},
        })
        assert reply.status_code == 401 and ref not in reply.get_data(as_text=True)
        assert rpc(lookup_app, token, "tools/call", {"name": "get_setup_status", "arguments": {}}).status_code == 401


@pytest.mark.parametrize("name", ["Morning Mix", "No Such List"])
def test_revoking_during_the_read_gives_the_same_outcome_with_or_without_a_match(lookup_app, api, name):
    client, _, token, grant = connected(lookup_app)
    original = api.get_current_user_playlists

    def revoke_then_return(*args, **kwargs):
        result = original(*args, **kwargs)
        revoke(client, grant)
        return result

    api.get_current_user_playlists = revoke_then_return
    with provider(api):
        reply = rpc(lookup_app, token, "tools/call", {"name": "resolve_playlist", "arguments": {"name": name}})
    assert reply.status_code == 401
    assert "not_found" not in reply.get_data(as_text=True) and "playlist_ref" not in reply.get_data(as_text=True)


@pytest.mark.parametrize("name", ["Morning Mix", "No Such List"])
def test_pausing_during_the_read_gives_the_same_outcome_with_or_without_a_match(lookup_app, api, name):
    _, wid, token, _ = connected(lookup_app)
    original = api.get_current_user_playlists

    def pause_then_return(*args, **kwargs):
        result = original(*args, **kwargs)
        with lookup_app.app_context():
            set_workspace_paused(db.session, wid, True)
            db.session.commit()
        return result

    api.get_current_user_playlists = pause_then_return
    with provider(api):
        assert call(lookup_app, token, "resolve_playlist", {"name": name}) == error("unavailable")


@pytest.mark.parametrize("error_type,retryable", [(SpotifyRateLimitError, True), (SpotifyQuotaExceededError, False)])
def test_lookup_honors_provider_budget_and_delay(lookup_app, api, error_type, retryable):
    _, _, token, _ = connected(lookup_app)

    def limited(*args, **kwargs):
        assert 0 < remaining_seconds() <= 20
        raise error_type("private text", retry_after=3600)

    api.get_current_user_playlists = limited
    with provider(api):
        result = call(lookup_app, token, "resolve_playlist", {"name": "Morning Mix"})
    assert result == {"ok": False, "error": {"code": "rate_limited", "retryable": retryable, "retry_after_s": 3600}}


@pytest.mark.parametrize("make,retryable,retry_after", [
    (lambda: SpotifyAuthError("private text"), False, None),
    (lambda: SpotifyDispatchBusy(retry_after=7), True, 7),
    (lambda: SpotifyRefreshUnavailable("private text", retry_after=9), True, 9),
])
def test_lookup_translates_provider_availability_errors(lookup_app, api, make, retryable, retry_after):
    _, _, token, _ = connected(lookup_app)

    def failing(*args, **kwargs):
        raise make()

    api.get_current_user_playlists = failing
    with provider(api):
        result = call(lookup_app, token, "resolve_playlist", {"name": "Morning Mix"})
    expected = {"code": "unavailable", "retryable": retryable}
    if retry_after:
        expected["retry_after_s"] = retry_after
    assert result == {"ok": False, "error": expected}


def test_revoking_stops_next_spotify_page(lookup_app, api):
    client, _, token, grant = connected(lookup_app)
    sent = []

    def two_pages(*args, **kwargs):
        check_spotify_under_lock(db.session)
        sent.append(1)
        revoke(client, grant)
        check_spotify_under_lock(db.session)
        sent.append(2)
        return []

    api.get_current_user_playlists = two_pages
    with provider(api):
        reply = rpc(lookup_app, token, "tools/call", {
            "name": "resolve_playlist", "arguments": {"name": "Morning Mix"},
        })
    assert sent == [1]
    assert remaining_seconds() is None
    assert reply.status_code == 401 and "result" not in reply.json


def test_removing_a_pin_during_spotify_read_invalidates_the_setup(lookup_app, api):
    _, wid, token, _ = connected(lookup_app)
    with lookup_app.app_context():
        TrackLockService.toggle_lock(wid, "target", DUP, 1, added_at=D1)

    def remove_pin(*args, **kwargs):
        TrackLock.query.filter_by(workspace_id=wid, spotify_playlist_id="target").delete()
        db.session.commit()
        return observed((DUP, D2.isoformat()), (DUP, D1.isoformat()))

    with provider(api), patch.object(WorkshopCommitService, "read_complete", side_effect=remove_pin):
        result = setup_of(lookup_app, token, ref_of(lookup_app, token), pin_position=2)
    assert result == {"ok": False, "error": {"code": "unavailable", "retryable": True}}


SETUP_DRAFT = "draft_playlist_setup"
FRIDAY_CHAIN = {
    "trigger": {**FRIDAY["trigger"], "time": "18:00"},
    "nodes": [
        {"id": 1, "depends_on": [], "steps": [{"action": "collect"}]},
        {"id": 2, "depends_on": [1], "steps": [{"action": "add", "count": 4}]},
        {"id": 3, "depends_on": [2], "steps": [{"action": "shuffle", "method": "newest_first"}]},
    ],
}


def test_setup_draft_from_bare_target_explains_gaps_then_resolves_them_without_writing(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    tools = rpc(lookup_app, token, "tools/list").json["result"]["tools"]
    schema = next(t for t in tools if t["name"] == SETUP_DRAFT)
    assert agent_setup_draft.CHANGES_EXAMPLE in schema["description"]
    example = json.loads(agent_setup_draft.CHANGES_EXAMPLE)
    jsonschema.validate({"playlist_ref": "TARGET_REF", "changes": example}, schema["inputSchema"])
    with provider(api), lookup_app.app_context():
        before = write_counts()
        target = ref_of(lookup_app, token)
        source = ref_of(lookup_app, token, name="My Finds")
        collection = ref_of(lookup_app, token, name="Collection One")
        request = {"playlist_ref": target, "routine": FRIDAY_CHAIN}
        bare = call(lookup_app, token, SETUP_DRAFT, request)["data"]
        assert bare["missing"] == ["choose_source", "link_collection", "enable_automatic_add"]
        request["changes"] = [
            {"op": "set_automatic_add", "enabled": True},
            {"op": "add_playlist_source", "playlist_ref": source, "count": 8},
            {"op": "link_collection", "playlist_ref": collection},
        ]
        jsonschema.validate(request, schema["inputSchema"])
        response = call(lookup_app, token, SETUP_DRAFT, request)
        jsonschema.validate(response, schema["outputSchema"])
        draft = response["data"]
        assert draft["missing"] == []
        assert draft["current"]["saved_source_count"] == 0
        assert draft["proposed"]["saved_source_count"] == 1
        assert draft["proposed"]["linked_collection"] == "owned"
        assert draft["proposed"]["automatic_add"] is True
        assert draft["changes"][1]["count"] == 8
        assert draft["changes"][1]["requires_limit_update"] is True
        assert draft["routine"]["trigger"]["schedule_value"] == "0 18 * * fri"
        for part in [draft["routine"], *draft["routine"]["nodes"]]:
            assert "select_target_playlist" not in part["prerequisites"]
        assert [n["depends_on"] for n in draft["routine"]["nodes"]] == [[], [1], [2]]
        assert draft["routine"]["nodes"][1]["steps"][0]["count"] == 4
        assert draft["routine"]["nodes"][2]["steps"][0]["method"] == "newest_first"
        assert draft["safety"] == routine_draft.SAFETY
        assert write_counts() == before
        assert not api.writes
        unchanged = setup_of(lookup_app, token, target)["data"]
        assert unchanged == draft["current"]
        assert unchanged["saved_source_count"] == 0 and unchanged["linked_collection"] == "missing"
        assert not any(word in json.dumps(draft) for word in ("Morning Mix", "My Finds", "Collection One", "col1"))


def test_setup_draft_private_changes_and_impact_use_the_saved_target_only(lookup_app, api):
    client, _, token, grant = connected(lookup_app)
    with provider(api), lookup_app.app_context():
        workspace = workspace_of(SPOTIFY_ID)
        saved = add_source(workspace, query="secret search")
        add_routine(workspace, "drip")
        add_routine(workspace, "shuffle")
        link = add_link(workspace, enabled=True, count=6)
        add_pair(workspace)
        target = ref_of(lookup_app, token)
        collection = ref_of(lookup_app, token, name="Collection Two")
        archive = ref_of(lookup_app, token, name="Archive One")
        other = ref_of(lookup_app, token, name="My Finds")
        before = write_counts()

        def preview(*changes, destination=target, credential=token):
            return call(lookup_app, credential, SETUP_DRAFT, {"playlist_ref": destination, "changes": list(changes)})

        setup = preview()["data"]
        source_ref = setup["saved_sources"][0]["source_ref"]
        routine_ref = setup["saved_routines"][0]["routine_ref"]
        limit = {"op": "set_source_count", "source_ref": source_ref, "count": 7}
        replace = {"op": "replace_collection", "playlist_ref": collection}
        proposal = preview(limit, replace)["data"]
        assert proposal["proposed"]["automatic_add"] is True
        assert proposal["proposed"]["automatic_add_count"] == 6
        only_source, = proposal["saved_sources"]
        assert (only_source["ordinal"], only_source["count"], only_source["proposed_count"]) == (1, 5, 7)
        assert [s["affected"] for s in proposal["saved_routines"]] == [True, False]
        assert proposal["changes"] == [{"op": "set_source_count", "count": 7}, {"op": "replace_collection"}]
        assert preview(replace, replace) == error("invalid_input")
        assert preview({**replace, "playlist_ref": archive}) == error("invalid_input")
        assert preview({**replace, "op": "link_collection"}) == error("invalid_input")
        conflict = preview(replace, {"op": "add_playlist_source", "playlist_ref": collection})
        assert conflict["data"]["missing"] == ["choose_distinct_source"]
        assert preview(limit, destination=other) == error("not_found")
        for ref in (routine_ref, source_ref):
            assert setup_of(lookup_app, token, ref) == error("not_found")
        assert preview({**limit, "source_ref": routine_ref}) == error("not_found")
        db.session.expire_all()
        assert saved.raid_count == 5 and link.raid_playlist_id == "col1" and link.drip_count == 6
        assert write_counts() == before and not api.writes
        history = client.get(f"{BASE}/history").get_data(as_text=True)
        assert SETUP_DRAFT in history
        assert all(word not in history for word in [source_ref, routine_ref, target, "secret search", "Collection Two"])
        new = client.post(f"{BASE}/grants/{grant}/rotate", json={}).json["token"]
        assert preview(limit, destination=ref_of(lookup_app, new), credential=new) == error("not_found")


def test_setup_draft_accepts_link_only_for_external_source_and_omits_search_text(lookup_app, api):
    client, _, token, _ = connected(lookup_app)
    with provider(api):
        target = ref_of(lookup_app, token)
        url = "https://open.spotify.com/playlist/ext1"
        source = {"op": "add_playlist_source", "url": url}
        query = {"op": "add_search_source", "query": "private query", "count": 5}
        request = {"playlist_ref": target, "changes": [source, query],
                   "routine": {**FRIDAY, "steps": [{"action": "collect"}]}}
        result = call(lookup_app, token, SETUP_DRAFT, request)
        assert result["data"]["proposed"]["saved_source_count"] == 2
        assert result["data"]["missing"] == []  # Collect does not require a collection
        history = client.get(f"{BASE}/history").get_data(as_text=True)
        for value in ("open.spotify.com", "Indie Finds", "private query"):
            assert value not in json.dumps(result) and value not in history
        assert call(lookup_app, token, "resolve_playlist", {"url": url}) == error("not_found")
        assert call(lookup_app, token, SETUP_DRAFT, {**request, "changes": [source, source]}) == error("invalid_input")
        owned = ref_of(lookup_app, token, name="My Finds")
        api.playlists["mine1"]["owner"] = "other"
        request["changes"] = [{"op": "add_playlist_source", "playlist_ref": owned}]
        assert call(lookup_app, token, SETUP_DRAFT, request) == error("not_found")
        assert not api.writes


def test_setup_draft_pin_keeps_the_specific_original_occurrence(lookup_app, api, monkeypatch):
    _, wid, token, _ = connected(lookup_app)
    playlist = observed((DUP, D2.isoformat()), (DUP, D1.isoformat()), (K, None))
    monkeypatch.setattr(WorkshopCommitService, "read_complete", lambda *a, **k: playlist)
    with provider(api), lookup_app.app_context():
        TrackLockService.toggle_lock(wid, "target", DUP, 1, added_at=D1)
        ref = ref_of(lookup_app, token)

        def preview(action, position):
            data = call(lookup_app, token, SETUP_DRAFT, {
                "playlist_ref": ref, "pin": {"position": position, "action": action},
                "routine": {**FRIDAY, "steps": [{"action": "shuffle", "method": "newest_first"}]},
            })["data"]
            assert DUP not in json.dumps(data)
            return data

        kept = preview("keep", 2)
        assert kept["current"]["pin_check"] == "verified" and kept["missing"] == []
        assert not kept["pin"]["add_can_shift_slot"]
        combined = call(lookup_app, token, SETUP_DRAFT, {
            "playlist_ref": ref, "pin": {"position": 2, "action": "keep"}, "routine": FRIDAY_CHAIN,
        })
        tool = next(t for t in rpc(lookup_app, token, "tools/list").json["result"]["tools"] if t["name"] == SETUP_DRAFT)
        jsonschema.validate(combined, tool["outputSchema"])
        assert combined["data"]["pin"]["add_can_shift_slot"] is True
        assert kept["proposed"]["active_pin_count"] == 1
        assert preview("keep", 1)["missing"] == ["review_pin"]
        assert preview("pin", 4)["missing"] == ["review_pin"]
        assert preview("pin", 3)["proposed"]["active_pin_count"] == 2
        add_routine(workspace_of(SPOTIFY_ID), "shuffle")
        unpin = preview("unpin", 2)
        assert unpin["proposed"]["active_pin_count"] == 0 and unpin["saved_routines"][0]["affected"]
        playlist = observed((DUP, D1.isoformat()), (DUP, D2.isoformat()))
        assert preview("keep", 2)["missing"] == ["review_pin"]
        assert preview("unpin", 2)["missing"] == ["review_pin"]
        distinct = preview("pin", 2)
        assert distinct["proposed"]["active_pin_count"] == 2 and distinct["saved_routines"][0]["affected"]
        playlist = observed((DUP, D2.isoformat()), (K, None), (DUP, D1.isoformat()))
        assert preview("keep", 2)["missing"] == ["review_pin"]
        assert preview("pin", 2)["proposed"]["active_pin_count"] == 2
        assert TrackLock.query.one().position == 1 and not api.writes


def test_pin_proposal_defers_when_relocating_a_copy_would_collide_with_another_pin(lookup_app, api, monkeypatch):
    _, wid, token, _ = connected(lookup_app)
    moved = observed((DUP, "2026-10-03T00:00:00Z"), (DUP, D1.isoformat()), (DUP, D2.isoformat()))
    monkeypatch.setattr(WorkshopCommitService, "read_complete", lambda *a, **k: moved)
    with provider(api), lookup_app.app_context():
        TrackLockService.toggle_lock(wid, "target", DUP, 0, added_at=D1)
        TrackLockService.toggle_lock(wid, "target", DUP, 1, added_at=D2)
        result = call(lookup_app, token, SETUP_DRAFT, {
            "playlist_ref": ref_of(lookup_app, token), "pin": {"position": 1, "action": "pin"},
        })["data"]
        assert result["missing"] == ["review_pin"]
        assert result["proposed"]["active_pin_count"] == 2
        assert sorted(p.position for p in TrackLock.query.all()) == [0, 1] and not api.writes


def test_setup_draft_rejects_bad_choices_before_reads_and_asks_for_a_missing_collection(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    with provider(api) as factory:
        ref = ref_of(lookup_app, token)
        calls = factory.call_count
        schema = next(t["inputSchema"] for t in rpc(lookup_app, token, "tools/list").json["result"]["tools"]
                      if t["name"] == SETUP_DRAFT)
        for blank in [{"op": "add_search_source", "query": "   "}, {"op": "add_playlist_source", "url": ""}]:
            request = {"playlist_ref": ref, "changes": [blank]}
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(request, schema)
            assert call(lookup_app, token, SETUP_DRAFT, request) == error("invalid_input")
        for extra in [
            {"save": True}, {"pin": {"action": "pin", "position": True}},
            {"changes": [{"op": "add_search_source", "query": "private", "count": 0}]},
            {"changes": [{"op": "add_playlist_source", "url": "https://example.org/playlist/ext1"}]},
            {"changes": [{"op": "set_automatic_add", "enabled": True, "count": False}]},
            {"changes": [{"op": "replace_collection", "playlist_id": "col1"}]},
            {"routine": {**FRIDAY_CHAIN, "nodes": FRIDAY_CHAIN["nodes"][1:]}},
            {"routine": {**FRIDAY, "steps": [{"action": "shuffle", "method": "unknown"}]}},
        ]:
            assert call(lookup_app, token, SETUP_DRAFT, {"playlist_ref": ref, **extra}) == error("invalid_input")
        assert factory.call_count == calls
        pending = call(lookup_app, token, SETUP_DRAFT, {
            "playlist_ref": ref, "changes": [{"op": "set_automatic_add", "enabled": True, "count": 4}],
        })["data"]
        assert pending["missing"] == ["link_collection"]
        assert pending["proposed"]["automatic_add"] is False and not api.writes


def test_setup_draft_can_identify_an_existing_source_without_guessing_by_ordinal(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    with provider(api), lookup_app.app_context():
        workspace = workspace_of(SPOTIFY_ID)
        add_source(workspace, query="other saved query")
        matching = add_source(workspace, "mine1")
        target = ref_of(lookup_app, token)
        source = ref_of(lookup_app, token, name="My Finds")

        def preview(*changes):
            return call(lookup_app, token, SETUP_DRAFT, {"playlist_ref": target, "changes": list(changes)})["data"]

        duplicate = preview({"op": "add_playlist_source", "playlist_ref": source, "count": 8})
        assert duplicate["missing"] == ["update_source_limit"]
        assert duplicate["proposed"]["saved_source_count"] == 2
        n = duplicate["changes"][0]["already_saved_ordinal"]
        assert n == 2
        handle = duplicate["saved_sources"][n - 1]["source_ref"]
        change = preview({"op": "set_source_count", "source_ref": handle, "count": 8})
        assert [s["proposed_count"] for s in change["saved_sources"]] == [5, 8]
        repeat = preview({"op": "add_search_source", "query": " other saved query "})
        assert repeat["changes"][0]["already_saved_ordinal"] == 1 and repeat["missing"] == []
        assert "other saved query" not in json.dumps(repeat)
        db.session.expire_all()
        assert matching.raid_count == 5 and not api.writes


def test_setup_draft_reads_existing_overlap_and_calls_out_incomplete_saved_search(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    with provider(api), lookup_app.app_context():
        workspace = workspace_of(SPOTIFY_ID)
        add_source(workspace, "col1")
        add_link(workspace)
        ref = ref_of(lookup_app, token)
        current = call(lookup_app, token, SETUP_DRAFT, {"playlist_ref": ref})["data"]
        assert current["current"]["saved_source_count"] == 1 and current["current"]["linked_collection"] == "owned"
        only_collect = {"playlist_ref": ref, "routine": {**FRIDAY, "steps": [{"action": "collect"}]}}
        assert call(lookup_app, token, SETUP_DRAFT, only_collect)["data"]["missing"] == ["choose_distinct_source"]
        add_source(workspace, query="    ")
        result = call(lookup_app, token, SETUP_DRAFT, {
            "playlist_ref": ref, "routine": {**FRIDAY, "steps": [{"action": "collect"}]},
        })["data"]
        assert result["missing"] == ["repair_source", "choose_distinct_source"]
        assert not api.writes


def test_setup_draft_never_matches_a_stale_query_on_a_playlist_source(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    with provider(api), lookup_app.app_context():
        workspace = workspace_of(SPOTIFY_ID)
        saved = add_source(workspace, "ext1", query="stale", kind="external")
        target = ref_of(lookup_app, token)
        request = {"playlist_ref": target, "changes": [{"op": "add_search_source", "query": "stale", "count": 8}]}
        # Web setup rejects duplicate text. Do not offer to change the unrelated playlist's limit.
        assert call(lookup_app, token, SETUP_DRAFT, request) == error("invalid_input")
        assert saved.raid_count == 5 and not api.writes


def test_setup_draft_collect_flags_an_invalid_saved_playlist_id(lookup_app, api):
    _, _, token, _ = connected(lookup_app)
    with provider(api), lookup_app.app_context():
        add_source(workspace_of(SPOTIFY_ID), "not a playlist id")
        request = {"playlist_ref": ref_of(lookup_app, token), "routine": {**FRIDAY, "steps": [{"action": "collect"}]}}
        result = call(lookup_app, token, SETUP_DRAFT, request)
        assert result["data"]["missing"] == ["repair_source"]
        assert "not a playlist id" not in json.dumps(result) and not api.writes
