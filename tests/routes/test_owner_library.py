"""Content-free Library for CLI and MCP, with the same preference order as the web Library."""

import json
from unittest.mock import patch

import jsonschema
import pytest

from shuffify.models.db import PlaylistPreference, db
from shuffify.services import agent_read
from shuffify.services.workspace_control import set_workspace_paused
from shuffify.spotify.exceptions import SpotifyRateLimitError
from tests.playlist_setup_fixtures import add_link, add_routine, add_source
from tests.routes.live_review_helpers import serving
from tests.routes.test_agent_connections import BASE, create
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_cli_oauth import issue
from tests.routes.test_mcp_playlist_targets import api as api
from tests.routes.test_mcp_playlist_targets import connected, provider, revoke
from tests.routes.test_mcp_read_tools import call, rpc
from tests.services.test_routine_graph_activation import saved
from tests.workspaces import workspace_of


@pytest.fixture
def app(db_app):
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    return db_app


def test_library_order_preferences_filters_and_inspection(app, api):
    owner, wid, token, _ = connected(app)
    issued = issue(app, owner)
    with app.app_context():
        db.session.add_all([
            PlaylistPreference(workspace_id=wid, spotify_playlist_id="mine1", is_pinned=True, sort_order=2),
            PlaylistPreference(workspace_id=wid, spotify_playlist_id="target", is_pinned=True, sort_order=1),
            PlaylistPreference(workspace_id=wid, spotify_playlist_id="col2", is_hidden=True, is_pinned=True),
        ])
        db.session.commit()
        workspace = workspace_of("owner-a")
        add_source(workspace, "ext1")
        add_link(workspace, enabled=True)
        add_routine(workspace, "shuffle")
    with provider(api):
        visible = call(app, token, "list_library")["data"]
        assert visible["connection_state"] == "ready" and visible["next_cursor"] is None
        assert all(not item["preferences"]["hidden"] for item in visible["items"])
        prefs = [item["preferences"] for item in visible["items"]]
        assert prefs[:2] == [{"section": "favorites", "pinned": True, "hidden": False}] * 2
        assert all(pref["section"] == "playlists" for pref in prefs[2:])
        hidden = call(app, token, "list_library", {"section": "hidden"})["data"]["items"]
        assert len(hidden) == 1 and hidden[0]["preferences"] == {"section": "hidden", "pinned": True, "hidden": True}
        args = {"section": "favorites", "name": " morning MIX ", "owned": True}
        selected = call(app, token, "list_library", args)["data"]["items"]
        assert len(selected) == 1
        assert len(call(app, token, "list_library", {"name": "twin mix"})["data"]["items"]) == 2
        assert not call(app, token, "list_library", {"name": "Not Mine"})["data"]["items"]
        ref = visible["items"][0]["playlist_ref"]
        detail = call(app, token, "get_playlist", {"playlist_ref": ref, "pin_position": 2})["data"]
        assert detail["setup"] == {
            "automatic_add": True, "linked_collection": "owned", "existing_routine_count": 1,
            "active_pin_count": 0, "pin_check": "not_pinned", "saved_source_count": 1,
        }
        assert detail["track_count"] == 3 and detail["preferences"] == prefs[0]
        assert detail["public"] is None and detail["has_description"] is None
        headers = {"Authorization": f"Bearer {issued['access_token']}"}
        cli = app.test_client()
        row = cli.post("/api/owner/v1/library/list", json=args, headers=headers).json["data"]["items"][0]
        assert row.pop("playlist_ref") != ref
        assert row == {key: value for key, value in selected[0].items() if key != "playlist_ref"}
        assert cli.post("/api/owner/v1/playlists/get", json={"playlist_ref": ref}, headers=headers).status_code == 404
    assert not api.writes
    for tool, result in (("list_library", visible), ("get_playlist", detail)):
        jsonschema.validate(result, agent_read._DATA[tool])
        text = json.dumps(result)
        for private in ("target", "Morning Mix", "Twin Mix", "img.invalid", "ext1", "owner-a", "collab\u0022",
                        "spotify:", "can_undo", "display_name"):
            assert private not in text


def test_collaborations_require_ownership_for_setup_and_current_membership_for_inspection(app, api):
    _, _, token, _ = connected(app)
    with provider(api):
        page = call(app, token, "list_library", {"owned": False})["data"]
        rows = page["items"]
        assert len(rows) == 1 and rows[0]["collaborative"] and rows[0]["blocked_reason"] == "owner_required"
        args = {"playlist_ref": rows[0]["playlist_ref"]}
        assert call(app, token, "get_playlist", args)["data"] == {
            **rows[0], "setup": None, "revision": page["revision"],
        }
        assert call(app, token, "get_playlist_setup", args)["error"]["code"] == "not_found"
        assert call(app, token, "get_playlist", {**args, "pin_position": 1})["error"]["code"] == "scope_denied"
        del api.playlists["collab"]
        assert call(app, token, "get_playlist", args)["error"]["code"] == "not_found"


def test_routine_filters_accept_each_clients_own_collaborative_library_reference(app, api):
    owner, _, token, _ = connected(app)
    issued = issue(app, owner)
    headers = {"Authorization": f"Bearer {issued['access_token']}"}
    cli = app.test_client()
    with app.app_context():
        workspace = workspace_of("owner-a")
        saved(workspace, "target")
        selected = saved(workspace, "collab").id
    with provider(api), serving(api):
        web = owner.get("/api/routines").json
        assert "collab" in {row["id"] for row in web["playlists"]}
        assert [r["schedule_id"] for r in web["routines"]
                if r["schedule"]["target_playlist_id"] == "collab"] == [selected]
        criteria = {"owned": False}
        remote = call(app, token, "list_library", criteria)["data"]["items"][0]["playlist_ref"]
        local = cli.post("/api/owner/v1/library/list", json=criteria, headers=headers).json["data"]
        own = local["items"][0]["playlist_ref"]
        for path, tool in (("list", "list_routines"), ("latest", "list_routine_latest")):
            url = "/api/owner/v1/routines/" + path
            result = call(app, token, tool, {"playlist_ref": remote})["data"]
            assert cli.post(url, json={"playlist_ref": own}, headers=headers).json["data"] == result
            if path == "list":
                assert [row["schedule_id"] for row in result["items"]] == [selected]
            assert cli.post(url, json={"playlist_ref": remote}, headers=headers).status_code == 404
            assert call(app, token, tool, {"playlist_ref": own})["error"]["code"] == "not_found"
    assert not api.writes


def test_cursor_is_bound_to_order_filters_workspace_and_grant(app, api):
    owner, wid, token, _ = connected(app)
    _, other_grant = create(owner)
    _, _, other_workspace, _ = connected(app, "owner-b")
    with provider(api):
        first = call(app, token, "list_library", {"limit": 1})["data"]
        cursor = first["next_cursor"]
        next_page = call(app, token, "list_library", {"limit": 2, "cursor": cursor})["data"]
        assert len(next_page["items"]) == 2 and next_page["next_cursor"]
        for key, args in ((token, {"section": "all"}), (token, {"owned": True}), (other_grant, {}),
                          (other_workspace, {}), (token, {"cursor": cursor[:-4] + "abcd"})):
            reply = call(app, key, "list_library", {"cursor": cursor, **args})
            assert reply["error"]["code"] == "invalid_cursor"
        with app.app_context():
            db.session.add(PlaylistPreference(workspace_id=wid, spotify_playlist_id="col1", is_pinned=True))
            db.session.commit()
        assert call(app, token, "list_library", {"cursor": cursor})["error"]["code"] == "invalid_cursor"


def test_no_provider_or_history_fallback_when_paused_or_unavailable(app, api):
    _, wid, token, _ = connected(app)
    with provider(api):
        api.list_failure = SpotifyRateLimitError("private-message", retry_after=11)
        assert call(app, token, "list_library") == {
            "ok": False, "error": {"code": "rate_limited", "retryable": True, "retry_after_s": 11},
        }
    with app.app_context():
        set_workspace_paused(db.session, wid, True)
        db.session.commit()
    with provider(api) as factory:
        assert call(app, token, "list_library")["data"] == {
            "connection_state": "paused", "items": None, "next_cursor": None, "revision": None,
        }
        factory.assert_not_called()


def test_library_malformed_input_fails_before_spotify_and_provider_data_is_redacted(app, api):
    _, _, token, _ = connected(app)
    with provider(api) as factory:
        for args in ({"owned": 1}, {"owned": None}, {"limit": False}, {"limit": 51}, {"playlist_id": "target"},
                     {"section": "all_playlists"}, {"name": "   "}):
            assert call(app, token, "list_library", args)["error"]["code"] == "invalid_input"
        factory.assert_not_called()
        row = {**api._shape("target"), "public": False, "description": "private-description",
               "items": {"total": False}, "tracks": {"items": [{"uri": "spotify:track:PRIVATE"}]}}
        with patch.object(api, "get_current_user_playlists", return_value=[row, row]):
            items = call(app, token, "list_library")["data"]["items"]
            assert len(items) == 1 and items[0]["track_count"] is None and items[0]["public"] is False
            assert items[0]["has_description"] is True
            assert all(text not in json.dumps(items) for text in ("private-description", "spotify:track:PRIVATE"))
        for rows in (None, [None], [row, {**row, "public": True}]):
            with patch.object(api, "get_current_user_playlists", return_value=rows):
                assert call(app, token, "list_library")["error"]["code"] == "unavailable"


def test_revoke_during_provider_read_discards_the_page(app, api):
    owner, _, token, grant = connected(app)

    def revoked():
        revoke(owner, grant)
        return [api._shape("target")]

    with provider(api), patch.object(api, "get_current_user_playlists", side_effect=revoked):
        response = rpc(app, token, "tools/call", {"name": "list_library", "arguments": {}})
    assert response.status_code == 401 and "playlist_ref" not in response.get_data(as_text=True)


def _writer(app):
    owner, wid, token, grant = connected(app)
    assert owner.post(f"{BASE}/grants/{grant}/write-access", json={"write_enabled": True}).status_code == 200
    return owner, wid, token


def _apply(app, token, preview):
    return call(app, token, "apply_preview", {"preview_ref": preview["preview_ref"], "confirmed": True})


def _target(app, token, name="Morning Mix"):
    page = call(app, token, "list_library", {"section": "all", "name": name})["data"]
    return {"expected_revision": page["revision"], "playlist_ref": page["items"][0]["playlist_ref"]}


def test_refresh_bypasses_cache_and_is_read_only(app, api):
    _, _, token, _ = connected(app)
    with provider(api):
        regular = call(app, token, "list_library", {"refresh": False})["data"]
        fresh = call(app, token, "list_library", {"refresh": True})["data"]
    assert regular["revision"] == fresh["revision"]
    assert api.calls == [("get_current_user_playlists",), ("get_user_playlists", True)]
    assert len(regular["items"]) == len(fresh["items"])
    assert all(row["preferences"]["section"] == "playlists" for row in fresh["items"])


def test_exact_local_updates_hidden_favorite_false_reset_and_replay(app, api):
    _, wid, token = _writer(app)
    with provider(api):
        target = _target(app, token)
        assert call(app, token, "preview_library_update", target)["error"]["code"] == "invalid_input"
        none = call(app, token, "preview_library_update", {**target, "hidden": False})["data"]
        assert none["status"] == "no_changes" and "preview_ref" not in none
        changes = {"hidden": True, "pinned": True}
        review = call(app, token, "preview_library_update", {**target, **changes})["data"]
        assert review["changes"] == changes and review["spotify_write_now"] is False
        with app.app_context():
            assert PlaylistPreference.query.filter_by(workspace_id=wid).count() == 0
        receipt = _apply(app, token, review)
        assert _apply(app, token, review) == receipt
        assert receipt["data"]["status"] == "applied" and receipt["data"]["changes"] == changes
        next_target = _target(app, token)
        assert receipt["data"]["revision"] == next_target["expected_revision"] != target["expected_revision"]
        show = call(app, token, "preview_library_update", {**next_target, "hidden": False})["data"]
        assert show["changes"] == {"hidden": False}
        assert _apply(app, token, show)["ok"]
        page = call(app, token, "list_library", {"section": "favorites"})["data"]
        assert len(page["items"]) == 1 and page["items"][0]["preferences"]["pinned"]
        reset = call(app, token, "preview_library_reset", {"expected_revision": page["revision"]})["data"]
        assert reset["before"] == {"saved_preferences": 1}
        first = _apply(app, token, reset)
        assert first["ok"] and _apply(app, token, reset) == first
        assert call(app, token, "list_library", {"section": "favorites"})["data"]["items"] == []
    assert not api.writes


def test_manual_order_preserves_sections_and_refuses_stale_sequence(app, api):
    _, wid, token = _writer(app)
    with app.app_context():
        db.session.add_all([
            PlaylistPreference(workspace_id=wid, spotify_playlist_id="col1", is_pinned=True),
            PlaylistPreference(workspace_id=wid, spotify_playlist_id="col2", is_hidden=True),
        ])
        db.session.commit()
    with provider(api):
        hidden = _target(app, token, "Collection Two")
        assert call(app, token, "preview_library_move", {**hidden, "position": 1})["error"]["code"] == "invalid_input"
        args = {**_target(app, token), "position": 2}
        first = call(app, token, "preview_library_move", args)["data"]
        assert first["before"] == {"section": "playlists", "position": 1}
        assert first["changes"] == {"position": 2}
        api.playlists["newone"] = {"name": "Extra"}
        assert _apply(app, token, first)["error"]["code"] == "review_changed"
        second = call(app, token, "preview_library_move", args)["data"]
        receipt = _apply(app, token, second)
        assert receipt["ok"] and _apply(app, token, second) == receipt
    with app.app_context():
        rows = {r.spotify_playlist_id: r for r in PlaylistPreference.query.filter_by(workspace_id=wid)}
        assert rows["col1"].is_pinned and rows["col2"].is_hidden and rows["col1"].sort_order == 0
        assert rows["mine1"].sort_order == 1 and rows["target"].sort_order == 2
        assert "foreign" not in rows
    assert not api.writes


def test_web_edits_invalidate_reviews_and_failed_receipts_rollback_preferences(app, api):
    from shuffify.services.agent_read import ToolError

    _, wid, token = _writer(app)
    with provider(api):
        args = {**_target(app, token), "hidden": True}
        preview = call(app, token, "preview_library_update", args)["data"]
        with patch("shuffify.services.agent_writes._finish", side_effect=ToolError("review_changed")):
            assert _apply(app, token, preview)["error"]["code"] == "review_changed"
        with app.app_context():
            assert not PlaylistPreference.query.filter_by(workspace_id=wid).all()
            db.session.add(PlaylistPreference(workspace_id=wid, spotify_playlist_id="target", is_pinned=True))
            db.session.commit()
        assert _apply(app, token, preview)["error"]["code"] == "review_changed"
        assert call(app, token, "preview_library_update", args)["error"]["code"] == "review_changed"
    with app.app_context():
        pref = PlaylistPreference.query.filter_by(workspace_id=wid).one()
        assert pref.is_pinned and not pref.is_hidden


def test_local_preferences_do_not_grant_collaborative_playlist_write_access(app, api):
    _, _, token = _writer(app)
    with provider(api):
        target = _target(app, token, "Shared Collab")
        review = call(app, token, "preview_library_update", {**target, "pinned": True})["data"]
        assert _apply(app, token, review)["ok"]
        row = call(app, token, "list_library", {"owned": False})["data"]["items"][0]
        assert row["preferences"]["pinned"] and row["blocked_reason"] == "owner_required"
        for tool in ("get_playlist_setup", "list_pins", "preview_reorder"):
            result = call(app, token, tool, {"playlist_ref": row["playlist_ref"]})
            assert result["error"]["code"] == "not_found"
        changed = _target(app, token, "Shared Collab")
        hidden = call(app, token, "preview_library_update", {**changed, "hidden": True})["data"]
        del api.playlists["collab"]
        assert _apply(app, token, hidden)["error"]["code"] == "review_changed"
        assert not api.writes
