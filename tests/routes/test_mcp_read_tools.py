"""The read-only MCP endpoint, local reads, provider lookups and draft tools."""

import gzip
import json
import struct
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import event

from raccoon.models.activity_feed import linked_run_id, summarizes_run
from raccoon.models.agent_grant import AgentHistory
from raccoon.models.db import ActivityLog, JobExecution, Schedule, db
from raccoon.services import agent_read
from raccoon.services.account_closure import maintain_page
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.operations.restoration import RestoreUnavailable
from raccoon.services.workspace_control import set_workspace_paused, withdraw_workspace
from tests.routes.test_agent_connections import BASE, create, sign_in
from tests.services.operations.test_crash_recovery import World, uri
from tests.services.operations.test_direct_worker_integration import accept, worker_for

T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
ORIGIN = "https://raccoon.example.test"
BEARER_CHALLENGE = (
    f'Bearer resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource/mcp", '
    'scope="workspace:read"'
)
SENTINELS = ("Sentinel Playlist Name", "spotify:playlist:SENTINELID", "private-user-label", "37i9dQZF1SENTINEL")
LOCAL_TOOLS = ["get_setup_status", "list_recent_activity", "get_operation_status",
               "get_activation_receipt", "manage_email_recipient", "start_spotify_setup",
               "start_spotify_connect", "start_spotify_disconnect", "start_account_change",
               "manage_connections", "manage_connection_access", "manage_connection_create",
               "manage_connection_rotate", "manage_connection_write", "manage_connection_revoke",
               "manage_connection_history", "manage_connection_consent", "get_draft",
               "discard_draft", "list_saved_drafts",
               "list_snapshot_tracks", "get_run", "list_routine_latest", "list_routine_history", "list_routines",
               "get_routine", "get_graph", "list_graph_history",
               "get_account_status", "get_settings", "get_activity_email",
               "list_activity", "get_activity", "get_activity_summary",
               "list_inbox", "get_inbox", "list_snapshots", "get_snapshot", "list_cleanup"]
LOOKUP_TOOLS = ["resolve_playlist", "get_playlist_setup"]
READ_TOOLS = [*LOCAL_TOOLS, *LOOKUP_TOOLS,
               "get_asset_result", "stage_draft", "shuffle_draft",
               "stage_pending", "stage_archived", "get_saved_draft",
              "get_workshop", "search_tracks", "find_external_playlist", "list_archived_tracks",
              "get_playlist_hold", "get_setup", "get_starter", "get_playlist_history",
              "list_pins", "get_pin", "list_library", "get_playlist", "list_playlists",
              "inspect_cleanup", "inspect_playlist"]
DRAFT_TOOLS = ["draft_routine", "draft_routine_graph"]
ALL_TOOLS = [*READ_TOOLS, *DRAFT_TOOLS, "draft_playlist_setup"]


@pytest.fixture
def mcp_app(db_app):
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    return db_app


def rpc(app, token, method, params=None, id_=1, headers=None, **kwargs):
    body = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        body["params"] = params
    head = {"Authorization": f"Bearer {token}", **(headers or {})}
    return app.test_client().post("/mcp", json=body, headers=head, **kwargs)


def call(app, token, tool, arguments=None, **kwargs):
    response = rpc(app, token, "tools/call", {"name": tool, "arguments": {} if arguments is None else arguments},
                   **kwargs)
    assert response.status_code == 200, response.get_data(as_text=True)
    result = response.json["result"]
    assert result["structuredContent"] == json.loads(result["content"][0]["text"])
    assert result["isError"] is (not result["structuredContent"]["ok"])
    # Exercise the published lifecycle against real route projections, including replayed receipts.
    from raccoon.services import agent_writes

    if not result["isError"] and tool in agent_writes.RESULTS:
        data = result["structuredContent"]["data"]
        variants = {status: model for model in agent_writes.RESULTS[tool]
                    for status in agent_writes.outcomes.statuses(model)}
        variants[data["status"]].model_validate(data)
    return result["structuredContent"]


def add_run(workspace_id, *, minutes=0, kind="shuffle", state="succeeded", journal=None, origin=None, **fields):
    when = T0 + timedelta(minutes=minutes)
    command = {"playlist_id": "SENTINELID", "name": SENTINELS[0], **({"triggered_by": origin} if origin else {})}
    row = JobExecution(
        workspace_id=workspace_id, kind=kind, state=state, status=state, started_at=when, admitted_at=when,
        targets=["SENTINELID"], payload={"version": 1, "command": command},
        journal=journal if journal is not None else {}, **fields,
    )
    db.session.add(row)
    db.session.commit()
    return row.id


def owner_token(app, spotify_id="owner-a", **fields):
    client, workspace_id, _ = sign_in(app, spotify_id, **fields)
    _, token = create(client)
    return client, workspace_id, token


# --- transport ------------------------------------------------------------------


def test_initialize_negotiates_a_version_and_lists_exactly_the_registered_closed_tools(mcp_app):
    _, _, token = owner_token(mcp_app)
    initialized = rpc(mcp_app, token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                      "clientInfo": {"name": "x", "version": "1"}})
    assert initialized.json["result"]["protocolVersion"] == "2025-06-18"
    assert initialized.json["result"]["capabilities"] == {"tools": {"listChanged": False}}
    old = rpc(mcp_app, token, "initialize", {"protocolVersion": "1999-01-01"})
    assert old.json["result"]["protocolVersion"] in ("2025-11-25", "2025-06-18", "2025-03-26")
    tools = rpc(mcp_app, token, "tools/list").json["result"]["tools"]
    assert [tool["name"] for tool in tools] == ALL_TOOLS
    for tool in tools:
        assert tool["inputSchema"]["additionalProperties"] is False
        temporary = {"stage_draft", "shuffle_draft", "stage_pending", "stage_archived", "discard_draft"}
        assert tool["annotations"]["readOnlyHint"] is (tool["name"] not in temporary)
        assert tool["annotations"]["destructiveHint"] is (tool["name"] == "discard_draft")
        # Catalog, playlist and draft tools may read provider data. Saved snapshots are local.
        assert tool["annotations"]["openWorldHint"] is (tool["name"] not in LOCAL_TOOLS)
    unknown = rpc(mcp_app, token, "tools/call", {"name": "reorder_playlist", "arguments": {}})
    assert unknown.json["error"]["code"] == -32602
    assert rpc(mcp_app, token, "resources/list").json["error"]["code"] == -32601
    assert rpc(mcp_app, token, "ping").json["result"] == {}


def test_notifications_get_202_and_the_http_surface_is_strict(mcp_app):
    _, _, token = owner_token(mcp_app)
    client = mcp_app.test_client()
    auth = {"Authorization": f"Bearer {token}"}
    note = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=auth)
    assert (note.status_code, note.data) == (202, b"")
    assert client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=auth).status_code == 200
    for method in ("get", "delete", "put"):
        response = getattr(client, method)("/mcp", headers=auth)
        assert response.status_code == 405 and response.headers["Allow"] == "POST"
    assert client.post("/mcp", data="x", content_type="text/plain", headers=auth).status_code == 415
    assert client.post("/mcp", json={}, headers={**auth, "MCP-Protocol-Version": "1999-01-01"}).status_code == 400
    assert client.post("/mcp", data="{", content_type="application/json", headers=auth).json["error"]["code"] == -32700
    assert client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}], headers=auth).status_code == 400
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": True, "method": "ping"}, headers=auth).status_code == 400
    # The transport allows escaped JSON and framing. The smaller decoded tool input cap is separate.
    big = client.post("/mcp", data=b"{" + b" " * (agent_read.MAX_WIRE_BYTES - 1) + b"}",
                      content_type="application/json", headers=auth)
    assert big.status_code == 413
    assert client.post("/mcp", json={}, headers={**auth, "Accept": "text/html"}).status_code == 406


def test_compression_is_negotiated_only_for_tool_catalogs(mcp_app):
    _, _, token = owner_token(mcp_app)
    plain = rpc(mcp_app, token, "tools/list", id_="catalog<1>")
    assert "Content-Encoding" not in plain.headers
    headers = {"Accept-Encoding": "zstd, gzip"}
    packed = rpc(mcp_app, token, "tools/list", id_="catalog<1>", headers=headers)
    assert packed.headers["Content-Encoding"] == "gzip"
    assert gzip.decompress(packed.data) == plain.data
    assert len(packed.data) < len(plain.data) // 2
    assert packed.content_length == len(packed.data)
    for response in (plain, packed):
        assert {"Authorization", "Origin", "Accept-Encoding"} <= set(response.vary)
        assert response.headers["Cache-Control"] == "private, no-store"
    for encoding in ("", "br", "gzip;q=0, *;q=1", "identity, gzip;q=0.2", "*;q=0, identity"):
        response = rpc(mcp_app, token, "tools/list", headers={"Accept-Encoding": encoding})
        assert "Content-Encoding" not in response.headers
        assert response.json["result"] == plain.json["result"]
    for encoding in ("br, gzip;q=0, identity;q=0", "*;q=0", "br, identity;q=0"):
        response = rpc(mcp_app, token, "tools/list", headers={"Accept-Encoding": encoding})
        assert response.status_code == 406 and not response.data
        assert {"Authorization", "Origin", "Accept-Encoding"} <= set(response.vary)
    response = rpc(mcp_app, token, "tools/list", headers={"Accept-Encoding": "*;q=0, gzip"})
    assert response.headers["Content-Encoding"] == "gzip"
    for method, params in (("tools/list", {"cursor": "bad"}), ("initialize", {}),
                           ("tools/call", {"name": "get_setup_status"})):
        response = rpc(mcp_app, token, method, params, headers=headers)
        assert "Content-Encoding" not in response.headers
        assert response.is_json


def test_responses_are_private_cookieless_and_cross_origin_browsers_are_refused(mcp_app):
    _, _, token = owner_token(mcp_app)
    client = mcp_app.test_client()
    ok = rpc(mcp_app, token, "ping")
    for response in (ok, client.post("/mcp", json={}), client.get("/mcp")):
        assert response.headers["Cache-Control"] == "private, no-store"
        assert "Set-Cookie" not in response.headers
    auth = {"Authorization": f"Bearer {token}"}
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                       headers={**auth, "Origin": "https://evil.example"}).status_code == 403
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                       headers={**auth, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                       headers={**auth, "Origin": ORIGIN}).status_code == 200


def test_csrf_stays_on_for_every_other_route_while_mcp_needs_no_token(mcp_app):
    _, _, token = owner_token(mcp_app)
    mcp_app.config["WTF_CSRF_ENABLED"] = True
    assert rpc(mcp_app, token, "ping").status_code == 200
    assert mcp_app.test_client().post(f"{BASE}/enable", json={}).status_code == 400


def test_a_session_cookie_is_not_a_credential_and_bad_bearers_are_401(mcp_app):
    client, _, token = owner_token(mcp_app)
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
    refused = mcp_app.test_client().post("/mcp", json={}, headers={"Authorization": "Bearer sfa1_" + "A" * 43})
    assert refused.status_code == 401 and refused.headers["WWW-Authenticate"] == BEARER_CHALLENGE


def test_revocation_ends_access_at_once(mcp_app):
    client, _, token = owner_token(mcp_app)
    grant = client.get(BASE).json["grants"][0]
    assert call(mcp_app, token, "get_setup_status")["ok"] is True
    client.post(f"{BASE}/grants/{grant['ref']}/revoke", json={})
    assert rpc(mcp_app, token, "tools/list").status_code == 401


# --- get_setup_status -----------------------------------------------------------


def test_setup_status_follows_the_workspace_and_touches_no_provider(mcp_app):
    client, workspace_id, token = owner_token(mcp_app)
    with patch("raccoon.spotify.SpotifyAPI", autospec=True, side_effect=AssertionError("no Spotify")):
        data = call(mcp_app, token, "get_setup_status")["data"]
    assert data["step"] == "ready" and data["paused_routines"] == 0
    assert data["web_url"].endswith("/library")
    with mcp_app.app_context():
        withdraw_workspace(db.session, workspace_id)
        db.session.add(Schedule(workspace_id=workspace_id, target_playlist_id="p", target_playlist_name="n",
                                job_type="shuffle", schedule_type="interval", schedule_value="daily",
                                is_enabled=True))
        db.session.commit()
    data = call(mcp_app, token, "get_setup_status")["data"]
    assert client.get("/api/account/status").json["reconnect_ready"] is False
    assert data["step"] == "withdrawal_cleanup"
    assert "finish removing data" in data["next_action"]
    assert data["paused_routines"] == 1
    assert data["web_url"].endswith("/settings")
    with mcp_app.app_context():
        maintain_page(db.session)
        db.session.commit()
    assert client.get("/api/account/status").json["reconnect_ready"] is True
    ready_to_reconnect = call(mcp_app, token, "get_setup_status")["data"]
    assert ready_to_reconnect["step"] == "reconnect_spotify"
    assert "set up a Spotify app" in ready_to_reconnect["next_action"]
    assert call(mcp_app, token, "get_setup_status", {"x": 1})["error"]["code"] == "invalid_input"


def test_setup_for_a_workspace_with_no_spotify_app_asks_for_app_setup(mcp_app):
    client, _, token = owner_token(mcp_app, spotify_id=None, encrypted_refresh_token=None)
    before = call(mcp_app, token, "get_setup_status")["data"]
    staged = client.put("/api/workspace/spotify-app", json={
        "dashboard_url": "https://developer.spotify.com/dashboard/" + "a" * 32,
    })
    assert staged.status_code == 200
    assert client.get("/api/session").json["setup"]["spotify_app_pending"] is True
    assert call(mcp_app, token, "get_setup_status")["data"] == before
    assert before["step"] == "app_setup" and "finish in the same browser" in before["next_action"]


# --- list_recent_activity -------------------------------------------------------


def test_two_owned_workspaces_see_only_their_own_runs_and_no_provider_data(mcp_app):
    _, a, token_a = owner_token(mcp_app, "owner-a")
    _, b, token_b = owner_token(mcp_app, "owner-b")
    with mcp_app.app_context():
        mine = add_run(a, minutes=1)
        add_run(b, minutes=2, kind="raid_now")
    seen_a = call(mcp_app, token_a, "list_recent_activity")["data"]["items"]
    seen_b = call(mcp_app, token_b, "list_recent_activity")["data"]["items"]
    assert len(seen_a) == 1 and len(seen_b) == 1
    assert seen_a[0]["action"] == "reorder" and seen_b[0]["action"] == "collect"
    assert seen_a[0]["origin"] == "unknown" and seen_a[0]["state"] == "succeeded"
    assert seen_a[0]["web_url"].endswith(f"/activity/runs/{seen_a[0]['run_ref']}")
    text = json.dumps([seen_a, seen_b])
    assert not any(sentinel in text for sentinel in SENTINELS)
    # A run reference from another workspace is the same answer as a missing one.
    foreign = seen_b[0]["run_ref"]
    missing = agent_read.make_ref("run", a, mine + 100)
    one = call(mcp_app, token_a, "get_operation_status", {"run_ref": foreign})
    two = call(mcp_app, token_a, "get_operation_status", {"run_ref": missing})
    three = call(mcp_app, token_a, "get_operation_status", {"run_ref": "A" * 32})
    assert one == two == three == {"ok": False, "error": {"code": "not_found", "retryable": False}}


def test_limit_bounds_and_one_over_are_refused(mcp_app):
    _, a, token = owner_token(mcp_app)
    for limit in (1, 50):
        assert call(mcp_app, token, "list_recent_activity", {"limit": limit})["ok"] is True
    for bad in (0, 51, -1, "5", True, 2.5):
        assert call(mcp_app, token, "list_recent_activity", {"limit": bad})["error"]["code"] == "invalid_input"
    assert call(mcp_app, token, "list_recent_activity", {"extra": 1})["error"]["code"] == "invalid_input"
    assert call(mcp_app, token, "list_recent_activity", {"cursor": "x" * 512})["error"]["code"] == "invalid_cursor"
    assert call(mcp_app, token, "list_recent_activity", {"cursor": "x" * 513})["error"]["code"] == "invalid_cursor"
    assert call(mcp_app, token, "list_recent_activity", {"cursor": 5})["error"]["code"] == "invalid_input"
    over = call(mcp_app, token, "list_recent_activity", {"cursor": "a" * 4097})
    assert over["error"]["code"] == "invalid_input"
    assert call(mcp_app, token, "get_operation_status", {})["error"]["code"] == "invalid_input"
    assert call(mcp_app, token, "list_recent_activity")["data"] == {"items": [], "next_cursor": None}


def test_paging_with_tied_times_and_an_insert_between_pages(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        ids = [add_run(a, minutes=1) for _ in range(3)] + [add_run(a, minutes=2), add_run(a, minutes=0)]
    first = call(mcp_app, token, "list_recent_activity", {"limit": 2})["data"]
    assert first["next_cursor"]
    with mcp_app.app_context():
        add_run(a, minutes=99)  # inserted after the first page: never joins this walk
        add_run(a, minutes=1)  # ties the cursor's time with a higher id
    second = call(mcp_app, token, "list_recent_activity", {"limit": 2, "cursor": first["next_cursor"]})["data"]
    third = call(mcp_app, token, "list_recent_activity", {"limit": 2, "cursor": second["next_cursor"]})["data"]
    walked = first["items"] + second["items"] + third["items"]
    with mcp_app.app_context():
        expected = [agent_read.make_ref("event", a, i) for i in (ids[3], ids[2], ids[1], ids[0], ids[4])]
    assert [item["event_ref"] for item in walked] == expected
    assert third["next_cursor"] is None
    assert len({item["event_ref"] for item in walked}) == 5


def test_a_cursor_is_signed_and_bound_to_its_workspace(mcp_app):
    _, a, token_a = owner_token(mcp_app, "owner-a")
    _, b, token_b = owner_token(mcp_app, "owner-b")
    with mcp_app.app_context():
        for _ in range(3):
            add_run(a)
            add_run(b)
    cursor = call(mcp_app, token_a, "list_recent_activity", {"limit": 1})["data"]["next_cursor"]
    assert call(mcp_app, token_b, "list_recent_activity", {"cursor": cursor})["error"]["code"] == "invalid_cursor"
    flipped = ("B" if cursor[0] == "A" else "A") + cursor[1:]
    # The last character carries two unused bits: a spelling that decodes to the same bytes is still refused.
    spare = "AQgw"[("AQgw".find(cursor[-1]) + 1) % 4] if cursor[-1] in "AQgw" else None
    forged_list = [flipped, cursor + "=", cursor + "A", cursor[:-1], "." + cursor, cursor.replace("-", "+"), "A" * 83]
    if spare:
        forged_list.append(cursor[:-1] + spare)
    for forged in (value for value in forged_list if value != cursor):
        assert call(mcp_app, token_a, "list_recent_activity", {"cursor": forged})["error"]["code"] == "invalid_cursor"


def test_status_changes_between_pages_are_read_live_but_order_is_fixed(mcp_app, monkeypatch):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        old = add_run(a, minutes=1, state="queued")
        db.session.get(JobExecution, old).admitted_at = None
        db.session.commit()
        add_run(a, minutes=2)
    first = call(mcp_app, token, "list_recent_activity", {"limit": 1})["data"]
    with mcp_app.app_context():
        repository = OperationRepository()
        monkeypatch.setattr(repository, "_now", lambda storage: T0 + timedelta(hours=1))
        lease = repository.claim(operation_id=old)
        assert lease is not None
        claimed = repository.get(old)
        assert claimed.admitted_at == T0 + timedelta(minutes=1) < claimed.started_at
        repository.finish(lease, "succeeded")
    second = call(mcp_app, token, "list_recent_activity", {"limit": 1, "cursor": first["next_cursor"]})["data"]
    assert second["items"][0]["state"] == "succeeded"
    assert second["items"][0]["occurred_at"].startswith("2026-12-01T12:01:00")
    assert status_of(mcp_app, token, a, old)["accepted_at"] == second["items"][0]["occurred_at"]


def test_legacy_rows_are_included_with_unknown_origin_and_no_run(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        db.session.add(JobExecution(workspace_id=a, started_at=T0, status="success", result_json={}))
        db.session.add(JobExecution(workspace_id=a, started_at=T0 - timedelta(minutes=1), status="skipped",
                                    result_json={"metadata": {"triggered_by": "scheduler"}}))
        db.session.commit()
    items = call(mcp_app, token, "list_recent_activity")["data"]["items"]
    assert [(i["state"], i["origin"], i["run_ref"], i["action"]) for i in items] == [
        ("succeeded", "unknown", None, "other"), ("skipped", "routine", None, "other"),
    ]
    assert items[0]["web_url"].endswith("/activity")


def test_disconnect_keeps_local_receipts_and_hides_legacy_spotify_history(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, minutes=1, state="needs_attention")
        db.session.add(JobExecution(workspace_id=a, started_at=T0, status="success", result_json={}))
        db.session.commit()
        withdraw_workspace(db.session, a)
        db.session.commit()
    items = call(mcp_app, token, "list_recent_activity")["data"]["items"]
    assert [item["state"] for item in items] == ["needs_attention"]


def test_shuffle_routine_labels_survive_admission_and_manual_triggers(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        for minutes, scheduled_for in ((1, None), (2, T0)):
            run = add_run(a, minutes=minutes, kind="schedule_run", scheduled_for=scheduled_for)
            db.session.get(JobExecution, run).payload = {
                "command": {"triggered_by": "manual", "definition": {"job_type": "shuffle"}},
            }
            db.session.commit()
        add_log(a, activity_type="schedule_run", metadata={
            "triggered_by": "scheduler", "result_detail": {"operation": "shuffle"},
        })
        db.session.add(JobExecution(workspace_id=a, started_at=T0 - timedelta(minutes=1), status="success",
                                    result_json={"operation": "shuffle", "metadata": {"triggered_by": "manual"}}))
        db.session.commit()
    items = feed(mcp_app, token)["items"]
    assert [(item["action"], item["origin"]) for item in items] == [
        ("reorder", "routine"), ("reorder", "manual"), ("reorder", "routine"), ("reorder", "manual"),
    ]


# --- get_operation_status -------------------------------------------------------


def run_ref_for(app, token):
    return call(app, token, "list_recent_activity")["data"]["items"][0]["run_ref"]


def test_status_is_conservative_about_effect_and_keeps_local_restore_candidacy(mcp_app):
    _, a, token = owner_token(mcp_app)
    journal = {"version": 1, "result": {"target_status": "unknown"}, "runtime": {}}
    with mcp_app.app_context():
        add_run(a, minutes=1, state="succeeded")  # legacy-shaped success: no verified target
    legacy = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert (legacy["state"], legacy["effect"], legacy["next_action"]) == ("succeeded", "unknown", "review_activity")
    with mcp_app.app_context():
        add_run(a, minutes=2, state="needs_attention", journal=journal)
    ref = run_ref_for(mcp_app, token)
    with patch("raccoon.services.operations.restoration.capture_restore", return_value=object()):
        attention = call(mcp_app, token, "get_operation_status", {"run_ref": ref})["data"]
    assert attention["restore_candidate"] is True and attention["next_action"] == "review_restore"
    assert attention["attention_resolution"] == "open" and attention["effect"] == "unknown"
    with patch("raccoon.services.operations.restoration.capture_restore",
               side_effect=RestoreUnavailable("operation_not_restorable", "x")):
        blocked = call(mcp_app, token, "get_operation_status", {"run_ref": ref})["data"]
    assert blocked["restore_candidate"] is False and blocked["next_action"] == "inspect_attention"
    assert set(attention) == {"run_ref", "state", "effect", "overdue", "accepted_at", "updated_at", "completed_at",
                              "restore_candidate", "attention_resolution", "next_action", "web_url"}


def test_accepted_current_order_keeps_the_original_unknown_effect(mcp_app):
    _, a, token = owner_token(mcp_app)
    journal = {"version": 1, "result": {"target_status": "unknown"},
               "runtime": {"acknowledgements": {"SENTINELID": {"workspace_id": a, "snapshot_id": "s"}}}}
    with mcp_app.app_context():
        add_run(a, state="needs_attention", journal=journal)
    data = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert (data["state"], data["effect"], data["attention_resolution"]) == (
        "needs_attention", "unknown", "accepted_current_order")
    assert data["next_action"] == "none"


@pytest.mark.parametrize("state,result,effect", [
    ("succeeded", {"target_status": "saved"}, "target_verified"),
    ("succeeded", {"target_status": "already_applied"}, "target_verified"),
    ("rolled_back", {"success": False, "error_code": "operation_rolled_back"}, "baseline_verified"),
    ("rolled_back", {}, "unknown"),
    ("failed", {"target_status": "not_written"}, "none_verified"),
    ("failed", {}, "unknown"),
    ("needs_attention", {"target_status": "partial"}, "partial_known"),
])
def test_effect_comes_only_from_journal_state_and_result(mcp_app, state, result, effect):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, state=state, journal={"version": 1, "result": result, "runtime": {}})
    data = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert data["effect"] == effect


def test_an_old_queued_run_is_overdue(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, state="queued")
    data = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert data["overdue"] is True and data["completed_at"] is None and data["next_action"] == "none"


def test_disconnected_status_is_the_reduced_projection_without_proof_of_a_write(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, state="needs_attention", journal={"version": 1, "result": {"target_status": "partial"}})
        withdraw_workspace(db.session, a)
        db.session.commit()
    data = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert data["restore_candidate"] is False and data["effect"] == "unknown"


# --- owner link target ---------------------------------------------------------


def test_the_agent_link_routes_to_owner_only_detail(mcp_app):
    client, a, token = owner_token(mcp_app, "owner-a")
    other, b, _ = sign_in(mcp_app, "owner-b")
    with mcp_app.app_context():
        add_run(a)
    item = call(mcp_app, token, "list_recent_activity")["data"]["items"][0]
    path = item["web_url"].split("://", 1)[1].split("/", 1)[1]
    detail = client.get("/api/" + path.split("activity/", 1)[0] + "activity/" + path.split("activity/", 1)[1])
    assert detail.status_code == 200 and detail.json["operation"]["state"] == "succeeded"
    assert other.get(f"/api/activity/runs/{item['run_ref']}").status_code == 404
    assert client.get("/api/activity/runs/not-a-ref").status_code == 404
    assert mcp_app.test_client().get(f"/api/activity/runs/{item['run_ref']}").status_code == 401


# --- audit ----------------------------------------------------------------------


def test_calls_are_recorded_sanitized_and_owner_visible_after_revocation(mcp_app):
    client, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a)
    ref = run_ref_for(mcp_app, token)
    call(mcp_app, token, "get_operation_status", {"run_ref": ref})
    call(mcp_app, token, "get_operation_status", {"run_ref": "A" * 32})
    call(mcp_app, token, "list_recent_activity", {"limit": 0, "cursor": SENTINELS[0]})
    with mcp_app.app_context():
        rows = db.session.query(AgentHistory).filter_by(kind="call").order_by(AgentHistory.id).all()
        assert [(r.tool, r.result_class, r.run_ref) for r in rows] == [
            ("list_recent_activity", "ok", None), ("get_operation_status", "ok", ref),
            ("get_operation_status", "not_found", None), ("list_recent_activity", "invalid_input", None),
        ]
        stored = " ".join(str(v) for r in rows for v in (r.tool, r.result_class, r.grant_ref, r.run_ref))
    assert SENTINELS[0] not in stored
    grant = client.get(BASE).json["grants"][0]
    client.post(f"{BASE}/grants/{grant['ref']}/revoke", json={})
    history = client.get(f"{BASE}/history").json["items"]
    assert [i["tool"] for i in history if i["kind"] == "call"][0] == "list_recent_activity"


def _verified(client):
    return client.get(BASE).json["grants"][0]["verified_read_at"]


def test_the_first_read_verifies_the_grant_once_even_before_spotify_setup(mcp_app):
    client, _, token = owner_token(mcp_app, spotify_id=None, encrypted_refresh_token=None)
    assert _verified(client) is None
    assert call(mcp_app, token, "get_setup_status")["data"]["step"] == "app_setup"
    first = _verified(client)
    assert first is not None
    call(mcp_app, token, "list_recent_activity")
    assert _verified(client) == first
    assert client.get(BASE).json["grants"][0]["last_used_at"] is not None


def test_protocol_activity_and_failed_reads_do_not_verify(mcp_app):
    client, *_, token = owner_token(mcp_app)
    for method in ("initialize", "ping", "tools/list"):
        assert rpc(mcp_app, token, method).status_code == 200
    assert client.get(BASE).json["grants"][0]["last_used_at"] is not None
    assert _verified(client) is None
    assert call(mcp_app, token, "list_recent_activity", {"limit": 0})["error"]["code"] == "invalid_input"
    assert call(mcp_app, token, "get_operation_status", {"run_ref": "A" * 32})["error"]["code"] == "not_found"
    with patch("raccoon.services.agent_read.MAX_RESPONSE_BYTES", 10):
        assert call(mcp_app, token, "get_setup_status")["error"]["code"] == "unavailable"
    assert _verified(client) is None
    with mcp_app.app_context():
        assert db.session.query(AgentHistory).filter_by(kind="call").count() == 3
    assert call(mcp_app, token, "get_setup_status")["ok"] is True
    assert _verified(client) is not None


def test_rotation_clears_the_verification_and_revocation_hides_it(mcp_app):
    client, *_, token = owner_token(mcp_app)
    call(mcp_app, token, "get_setup_status")
    ref = client.get(BASE).json["grants"][0]["ref"]
    assert _verified(client) is not None
    new = client.post(f"{BASE}/grants/{ref}/rotate", json={}).json["token"]
    assert _verified(client) is None
    call(mcp_app, new, "get_setup_status")
    assert _verified(client) is not None
    client.post(f"{BASE}/grants/{ref}/revoke", json={})
    assert _verified(client) is None


def test_a_read_that_loses_its_grant_midway_is_unauthorized_and_records_nothing(mcp_app):
    client, *_, token = owner_token(mcp_app)
    ref = client.get(BASE).json["grants"][0]["ref"]
    real = agent_read.run_tool

    def rotate_then_read(*args):
        data = real(*args)
        assert client.post(f"{BASE}/grants/{ref}/rotate", json={}).status_code == 200
        return data

    with patch("raccoon.services.agent_read.run_tool", side_effect=rotate_then_read):
        response = rpc(mcp_app, token, "tools/call", {"name": "get_setup_status", "arguments": {}})
    assert response.status_code == 401 and response.headers["WWW-Authenticate"] == BEARER_CHALLENGE
    assert response.json["error_code"] == "unauthorized" and "get_setup_status" not in response.get_data(as_text=True)
    assert _verified(client) is None
    with mcp_app.app_context():
        assert db.session.query(AgentHistory).filter_by(kind="call").count() == 0


def test_a_database_failure_is_a_safe_retryable_error_without_detail(mcp_app):
    _, a, token = owner_token(mcp_app)
    from sqlalchemy.exc import OperationalError

    with patch("raccoon.services.agent_read.recent_activity",
               side_effect=OperationalError("SELECT secret-sql", {}, Exception("dsn=postgres://u:p@h"))):
        result = call(mcp_app, token, "list_recent_activity")
    assert result == {"ok": False, "error": {"code": "unavailable", "retryable": True}}


def test_an_oversized_result_becomes_unavailable_not_a_truncated_page(mcp_app):
    _, a, token = owner_token(mcp_app)
    with patch("raccoon.services.agent_read.MAX_RESPONSE_BYTES", 10):
        result = call(mcp_app, token, "get_setup_status")
    assert result["error"]["code"] == "unavailable"


# --- merged feed, projection, references and links (raccoon.fm #121 r4 phase02) -----------


def add_log(workspace_id, *, minutes=0, activity_type="shuffle", metadata=None):
    when = T0 + timedelta(minutes=minutes)
    row = ActivityLog(workspace_id=workspace_id, activity_type=activity_type, description="Shuffled " + SENTINELS[0],
                      playlist_id="SENTINELID", playlist_name=SENTINELS[0], metadata_json=metadata, created_at=when)
    db.session.add(row)
    db.session.commit()
    return row.id


def feed(app, token, **arguments):
    return call(app, token, "list_recent_activity", arguments)["data"]


def walk(app, token, limit):
    pages, cursor = [], None
    while True:
        data = feed(app, token, limit=limit, **({"cursor": cursor} if cursor else {}))
        pages.append(data)
        cursor = data["next_cursor"]
        if cursor is None:
            return pages


def test_a_standalone_activity_log_shuffle_joins_the_connected_feed_without_an_invented_state(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_log(a, minutes=5, metadata={"triggered_by": "manual"})
        add_log(a, minutes=4, activity_type="settings_change")
        add_run(a, minutes=3)
    items = feed(mcp_app, token)["items"]
    assert [(i["action"], i["origin"], i["state"], i["run_ref"] is None) for i in items] == [
        ("reorder", "manual", "unknown", True), ("other", "unknown", "unknown", True),
        ("reorder", "unknown", "succeeded", False),
    ]
    assert items[0]["web_url"] == ORIGIN + "/activity"
    assert not any(sentinel in json.dumps(items) for sentinel in SENTINELS)


def test_linking_a_playlist_is_not_listed_as_adding_songs(mcp_app):
    _, a, token = owner_token(mcp_app)
    kinds = {"pair_create": "other", "raid_link_create": "other", "drip_now": "add", "workshop_archive_append": "add"}
    with mcp_app.app_context():
        for minutes, kind in enumerate(reversed(kinds)):
            add_run(a, minutes=minutes, kind=kind)
    assert [item["action"] for item in feed(mcp_app, token)["items"]] == list(kinds.values())


def test_newer_session_logs_do_not_displace_recent_operations(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        run = add_run(a)
        add_log(a, minutes=1, activity_type="login")
        add_log(a, minutes=2, activity_type="logout")
    data = feed(mcp_app, token, limit=1)
    assert [item["run_ref"] for item in data["items"]] == [op_ref(mcp_app, a, run)]
    assert data["next_cursor"] is None


def test_only_an_explicitly_linked_log_row_collapses_into_its_run(mcp_app):
    _, a, token = owner_token(mcp_app, "owner-a")
    _, b, _ = owner_token(mcp_app, "owner-b")
    with mcp_app.app_context():
        run = add_run(a, minutes=1)
        foreign = add_run(b, minutes=1)
        add_log(a, minutes=1, metadata={"operation_id": run})  # names this workspace's run: the same event
        add_log(a, minutes=1)  # same instant and action, no link: not assumed to be the same event
        add_log(a, minutes=1, metadata={"operation_id": foreign})  # another workspace's run is no link
        add_log(a, minutes=1, metadata={"operation_id": "not-a-number"})
        add_log(a, minutes=1, metadata={"operation_id": 10**9})
    items = feed(mcp_app, token)["items"]
    assert sorted(i["run_ref"] is None for i in items) == [False, True, True, True, True]


def test_the_merged_walk_is_stable_across_sources_ties_and_late_inserts(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        runs = [add_run(a, minutes=1) for _ in range(2)]
        logs = [add_log(a, minutes=1) for _ in range(2)]
        runs += [add_run(a, minutes=2)]
        logs += [add_log(a, minutes=0)]
        expected = [agent_read.make_ref("event", a, runs[2]), agent_read.make_ref("event", a, runs[1]),
                    agent_read.make_ref("event", a, runs[0]), agent_read.make_ref("log", a, logs[1]),
                    agent_read.make_ref("log", a, logs[0]), agent_read.make_ref("log", a, logs[2])]
    first = feed(mcp_app, token, limit=2)
    with mcp_app.app_context():
        # Each source gets a late row that ties the cursor's instant: neither joins this walk.
        add_run(a, minutes=1)
        add_log(a, minutes=1)
        add_run(a, minutes=99)
        add_log(a, minutes=99)
    rest, cursor = [], first["next_cursor"]
    while cursor:
        page = feed(mcp_app, token, limit=2, cursor=cursor)
        rest, cursor = rest + page["items"], page["next_cursor"]
    assert [i["event_ref"] for i in first["items"] + rest] == expected
    # Every page size walks the same events in the same order.
    walks = [[i["event_ref"] for page in walk(mcp_app, token, size) for i in page["items"]] for size in (1, 3, 50)]
    assert walks[0] == walks[1] == walks[2] and len(walks[0]) == 10


def test_disconnected_feed_shows_only_proven_agent_receipts_and_owned_attention(mcp_app):
    client, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, minutes=1)  # a person's completed run
        add_run(a, minutes=2, origin="scheduler")
        add_run(a, minutes=3, scheduled_for=T0)
        add_run(a, minutes=4, origin="agent")
        add_run(a, minutes=5, state="needs_attention")
        add_log(a, minutes=6)
        db.session.add(JobExecution(workspace_id=a, started_at=T0, status="success", result_json={}))
        db.session.commit()
        before = len(feed(mcp_app, token)["items"])
        withdraw_workspace(db.session, a)
        db.session.commit()
    assert before == 7
    items = feed(mcp_app, token)["items"]
    assert [(i["origin"], i["state"]) for i in items] == [("unknown", "needs_attention"), ("agent", "succeeded")]


def test_disconnected_direct_lookup_and_the_owner_route_hide_what_the_feed_hides(mcp_app):
    client, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, minutes=1)
        add_run(a, minutes=2, origin="agent")
        add_run(a, minutes=3, state="needs_attention")
    refs = {i["state"] + i["origin"]: i["run_ref"] for i in feed(mcp_app, token)["items"]}
    ordinary = [i["run_ref"] for i in feed(mcp_app, token)["items"] if i["origin"] == "unknown"
                and i["state"] == "succeeded"][0]
    assert call(mcp_app, token, "get_operation_status", {"run_ref": ordinary})["ok"] is True
    assert client.get(f"/api/activity/runs/{ordinary}").status_code == 200
    with mcp_app.app_context():
        withdraw_workspace(db.session, a)
        db.session.commit()
    hidden = call(mcp_app, token, "get_operation_status", {"run_ref": ordinary})
    assert hidden == {"ok": False, "error": {"code": "not_found", "retryable": False}}
    assert client.get(f"/api/activity/runs/{ordinary}").status_code == 404
    for key in ("succeededagent", "needs_attentionunknown"):
        assert call(mcp_app, token, "get_operation_status", {"run_ref": refs[key]})["ok"] is True
        assert client.get(f"/api/activity/runs/{refs[key]}").status_code == 200


def test_references_hide_their_id_are_stable_and_are_bound_to_kind_and_workspace(mcp_app):
    _, a, token = owner_token(mcp_app, "owner-a")
    _, b, _ = owner_token(mcp_app, "owner-b")
    with mcp_app.app_context():
        ref = agent_read.make_ref("run", a, 7)
        assert ref == agent_read.make_ref("run", a, 7) and len(ref) == 32
        assert agent_read.parse_ref("run", a, ref) == 7
        assert agent_read.make_ref("event", a, 7) != ref and agent_read.make_ref("run", b, 7) != ref
        assert agent_read.parse_ref("event", a, ref) is None and agent_read.parse_ref("run", b, ref) is None
        raw = agent_read._unb64(ref)
        assert len(raw) == 24 and struct.pack(">Q", 7) not in raw and struct.pack(">I", 7) not in raw
        # 24 bytes fill 32 characters exactly, so there are no spare bits: every alternate spelling is a
        # different value and fails authentication. Neighbouring rows share no visible structure.
        assert agent_read.make_ref("run", a, 8)[:6] != ref[:6]
        assert agent_read.parse_ref("run", a, ref[:-1] + ("B" if ref[-1] != "B" else "C")) is None
        assert agent_read.parse_ref("run", a, ref + "=") is None
        invalid = ("", "A" * 32, "-" * 32, ref[:31], ref + "A", "A" * 22, "+" + ref[1:])
        assert all(agent_read.parse_ref("run", a, bad) is None for bad in invalid)
        flips = [ref[:i] + ("A" if ref[i] != "A" else "B") + ref[i + 1:] for i in range(32)]
        assert all(agent_read.parse_ref("run", a, flip) is None for flip in flips)


def test_links_use_only_the_configured_https_origin_and_never_the_host(mcp_app):
    _, a, token = owner_token(mcp_app)
    host = {"Host": "evil.example", "X-Forwarded-Host": "evil.example"}
    data = call(mcp_app, token, "get_setup_status", headers=host)["data"]
    assert data["web_url"] == ORIGIN + "/library"
    for unsafe in ("", "http://raccoon.example.test", "https://u:p@raccoon.example.test", "https://x.test/path",
                   "https://x.test?q=1", "https://x.test#f", "ftp://x.test", "javascript:alert(1)", "https://",
                   " https://x.test", "https://x.test:"):
        mcp_app.config["PUBLIC_ORIGIN"] = unsafe
        assert call(mcp_app, token, "get_setup_status", headers=host) == {
            "ok": False, "error": {"code": "unavailable", "retryable": False}}, unsafe
    mcp_app.config["PUBLIC_ORIGIN"] = "https://raccoon.example.test:8443/"
    assert call(mcp_app, token, "get_setup_status")["data"]["web_url"] == "https://raccoon.example.test:8443/library"


def test_the_server_names_itself_raccoon(mcp_app):
    _, _, token = owner_token(mcp_app)
    result = rpc(mcp_app, token, "initialize", {"protocolVersion": "2025-06-18"}).json["result"]
    assert result["serverInfo"]["name"] == "raccoon" and "raccoon.fm" in result["instructions"]
    text = json.dumps(rpc(mcp_app, token, "tools/list").json["result"]) + json.dumps(
        call(mcp_app, token, "get_setup_status"))
    assert "Shuffify" not in text


def test_a_cursor_hides_its_position_and_is_bound_to_its_tool_and_workspace(mcp_app):
    _, a, token = owner_token(mcp_app, "owner-a")
    with mcp_app.app_context():
        for _ in range(3):
            add_run(a)
    cursor = feed(mcp_app, token, limit=1)["next_cursor"]
    raw = agent_read._unb64(cursor)
    assert "." not in cursor and len(cursor) < 100
    assert struct.pack(">Q", a) not in raw and b"workspace" not in raw
    assert cursor != feed(mcp_app, token, limit=1)["next_cursor"]  # sealed under a fresh nonce each time
    with mcp_app.app_context():
        assert agent_read._open_cursor(cursor, a)[1][0] == 3
        with pytest.raises(agent_read.ToolError):
            agent_read._open_cursor(cursor, a + 1)


@pytest.mark.parametrize("state,result,effect", [
    ("rolled_back", {"target_status": "unknown"}, "unknown"),
    ("rolled_back", {"target_status": "partial"}, "partial_known"),
    ("rolled_back", {"creation_unknown": True}, "unknown"),
    ("succeeded", {"target_status": "saved", "creation_unknown": True}, "unknown"),
    ("succeeded", {"target_status": "unknown"}, "unknown"),
    ("failed", {"target_status": "partial"}, "partial_known"),
])
def test_uncertain_evidence_is_never_upgraded_to_a_verified_effect(mcp_app, state, result, effect):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, state=state, journal={"version": 1, "result": result, "runtime": {}})
    assert call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"][
        "effect"] == effect


def test_a_withdrawn_agent_rollback_with_a_redacted_result_stays_unknown(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, state="rolled_back", origin="agent", journal={"version": 1, "result": {
            "success": False, "error_code": "operation_rolled_back"}, "runtime": {}})
        withdraw_workspace(db.session, a)
        db.session.commit()
    data = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert data["state"] == "rolled_back" and data["effect"] == "unknown"
    assert data["next_action"] == "review_activity"


def _batches(*states):
    return [{"batches": [{"state": state} for state in states]}]


def _compensated(**fields):
    """The journal the worker persists after verified compensation; its stored result is the ORIGINAL failure."""
    return {"version": 1, "status": "rolled_back", "phase": "compensating", "plans": _batches("acknowledged"),
            "compensation": _batches("acknowledged"), "recovery": {"available": False, "action": None, "reason": None},
            "result": {"success": False, "error_code": "spotify_error", "category": "error", "retryable": False},
            "runtime": {}, **fields}


@pytest.mark.parametrize("journal,effect", [
    (_compensated(), "baseline_verified"),
    (_compensated(boundaries={"revision": 2, "accepted": [{"name": "one", "end": 1}], "current": None},
                  compensation_scope={"step": "two", "start": 1, "end": 2, "retained_steps": ["one"]}),
     "partial_known"),
    (_compensated(status="needs_attention"), "unknown"),
    (_compensated(recovery={"available": True, "action": "restore", "reason": "x"}), "unknown"),
    (_compensated(compensation=_batches("acknowledged", "dispatched")), "unknown"),
    (_compensated(abort={"code": "spotify_error"}), "baseline_verified"),  # the original cause is kept
    ({k: v for k, v in _compensated().items() if k != "compensation"}, "unknown"),
    ({k: v for k, v in _compensated().items() if k != "plans"}, "unknown"),
    (_compensated(compensation=[]), "unknown"),  # effects were dispatched and no undo was recorded
    ({"version": 1, "result": {"success": False, "error_code": "spotify_error"}, "runtime": {}}, "unknown"),
])
def test_a_normal_verified_rollback_is_proven_by_its_journal_not_its_original_failure(mcp_app, journal, effect):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, state="rolled_back", origin="agent", journal=journal)
    data = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert data["state"] == "rolled_back" and data["effect"] == effect


def test_a_recovery_receipt_with_a_retained_boundary_is_not_the_original_baseline(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, state="rolled_back", journal={"version": 1, "result": {
            "success": False, "error_code": "operation_rolled_back"},
            "boundaries": {"accepted": [{"name": "one", "end": 1}]}, "runtime": {}})
    assert call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"][
        "effect"] == "partial_known"


def test_a_withdrawn_normal_rollback_stays_unknown_even_with_its_journal(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        add_run(a, state="rolled_back", origin="agent", journal=_compensated())
        withdraw_workspace(db.session, a)
        db.session.commit()
    data = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert data["state"] == "rolled_back" and data["effect"] == "unknown"


@pytest.mark.parametrize("acknowledgements,resolution", [
    ({"SENTINELID": {"workspace_id": "A", "snapshot_id": "s"}}, "accepted_current_order"),
    ({"SENTINELID": {"workspace_id": 0, "snapshot_id": "s"}}, "open"),  # another workspace's record
    ({"SENTINELID": {"workspace_id": "A", "snapshot_id": ""}}, "open"),
    ({"SENTINELID": True}, "open"),
    ({"OTHER": {"workspace_id": "A", "snapshot_id": "s"}}, "open"),
    ({}, "open"),
])
def test_acceptance_is_the_owners_recorded_review_of_every_target(mcp_app, acknowledgements, resolution):
    _, a, token = owner_token(mcp_app)
    for entry in acknowledgements.values():
        if isinstance(entry, dict) and entry["workspace_id"] == "A":
            entry["workspace_id"] = a
    journal = {"version": 1, "result": {"target_status": "unknown"}, "runtime": {"acknowledgements": acknowledgements}}
    with mcp_app.app_context():
        add_run(a, state="needs_attention", journal=journal)
    data = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert (data["attention_resolution"], data["effect"], data["state"]) == (resolution, "unknown", "needs_attention")


def test_an_incident_alert_acknowledgement_does_not_accept_the_order(mcp_app):
    _, a, token = owner_token(mcp_app)
    journal = {"version": 1, "result": {"target_status": "unknown"}, "runtime": {"alert_acknowledged": True,
                                                                              "acknowledged": True}}
    with mcp_app.app_context():
        add_run(a, state="needs_attention", journal=journal)
    data = call(mcp_app, token, "get_operation_status", {"run_ref": run_ref_for(mcp_app, token)})["data"]
    assert data["attention_resolution"] == "open" and data["next_action"] == "inspect_attention"


def test_a_deferred_or_recently_active_run_is_not_overdue_until_its_deadline_passes(mcp_app):
    _, a, token = owner_token(mcp_app)
    now = datetime.now(timezone.utc)
    with mcp_app.app_context():
        add_run(a, state="queued", lease_expires_at=now + timedelta(hours=1))  # a Retry-After the queue honors
        add_run(a, state="running", heartbeat_at=now - timedelta(seconds=30), lease_owner="w", lease_expires_at=now)
        add_run(a, state="queued", lease_expires_at=now - timedelta(hours=1))
        add_run(a, state="running", lease_owner="w", lease_expires_at=now + timedelta(hours=1))  # no heartbeat
    flags = [call(mcp_app, token, "get_operation_status", {"run_ref": i["run_ref"]})["data"]["overdue"]
             for i in feed(mcp_app, token)["items"]]
    # Newest first: the silent running run and the lapsed deferral are overdue; the live ones are not.
    assert flags == [True, True, False, False]


def op_ref(app, workspace_id, run_id):
    with app.app_context():
        return agent_read.make_ref("run", workspace_id, run_id)


def status_of(app, token, workspace_id, run_id):
    return call(app, token, "get_operation_status", {"run_ref": op_ref(app, workspace_id, run_id)})["data"]


@pytest.mark.parametrize("result,journal_fields,effect", [
    # The original Workshop abort said partial; the worker then settled a verified rollback.
    ({"success": False, "target_status": "partial", "error_code": "spotify_error"}, {}, "baseline_verified"),
    ({"success": False, "target_status": "partial"},
     {"boundaries": {"accepted": [{"name": "one", "end": 1}]},
      "compensation_scope": {"step": "two", "start": 1, "end": 2}}, "partial_known"),
    # Uncertain or missing settlement never upgrades the original partial.
    ({"success": False, "target_status": "partial"}, {"status": "needs_attention"}, "partial_known"),
    ({"success": False, "target_status": "partial"}, {"compensation": _batches("acknowledged", "dispatched")},
     "partial_known"),
    ({"success": False, "target_status": "partial"}, {"recovery": {"available": True, "action": "restore"}},
     "partial_known"),
    ({"success": False, "target_status": "unknown"}, {}, "unknown"),
    ({"success": False, "creation_unknown": True, "target_status": "partial"}, {}, "unknown"),
])
def test_settled_compensation_outranks_the_original_partial_abort(mcp_app, result, journal_fields, effect):
    _, a, token = owner_token(mcp_app)
    journal = _compensated(**journal_fields)
    journal["result"] = result
    with mcp_app.app_context():
        run = add_run(a, state="rolled_back", origin="agent", journal=journal)
    assert status_of(mcp_app, token, a, run)["effect"] == effect


@pytest.mark.parametrize("result,effect", [
    ({"success": False, "error_code": "history_confirmation_failed", "target_status": "saved"}, "target_verified"),
    ({"success": False, "error_code": "history_confirmation_failed", "target_status": "already_applied"},
     "target_verified"),
    ({"success": False, "error_code": "history_confirmation_failed", "target_status": "unknown"}, "unknown"),
    ({"success": False, "error_code": "history_confirmation_failed"}, "unknown"),
    ({"success": False, "error_code": "needs_attention", "target_status": "saved"}, "unknown"),
])
def test_a_saved_target_with_only_a_history_failure_keeps_its_proof_beside_attention(mcp_app, result, effect):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        run = add_run(a, state="needs_attention", journal={"version": 1, "result": result, "runtime": {}})
    data = status_of(mcp_app, token, a, run)
    assert (data["state"], data["effect"], data["attention_resolution"]) == ("needs_attention", effect, "open")
    assert data["next_action"] == "inspect_attention"


def restore_pair(workspace_id, *, child_state="succeeded", result=None, parent_ref=None, child_workspace=None,
                 completed=True, marker=True):
    """A needs_attention parent and the restore child its journal names, as the restore handler persists them."""
    child_result = {"success": True, "parent_resolution": "complete", **(result or {})}
    child = add_run(child_workspace or workspace_id, minutes=2, kind="operation_restore", state=child_state,
                    completed_at=T0 if completed else None, journal={"version": 1, "result": child_result})
    parent = add_run(workspace_id, minutes=1, state="needs_attention", journal={
        "version": 1, "result": {"target_status": "unknown"},
        "runtime": {"restoration": {"operation_id": child, "scope_fingerprint": "f"}} if marker else {},
        "recovery": {"available": False, "action": None, "reason": "operation_already_restored"}})
    row = db.session.get(JobExecution, child)
    row.journal = {**row.journal, "result": {**row.journal["result"], "parent_operation_id": parent_ref or parent}}
    db.session.commit()
    return parent, child


def test_a_parent_resolved_by_a_completed_restore_reports_restored_without_proof_or_next_step(mcp_app):
    client, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        parent, _ = restore_pair(a)
    data = status_of(mcp_app, token, a, parent)
    assert (data["state"], data["attention_resolution"]) == ("needs_attention", "restored")
    assert data["next_action"] == "none" and data["restore_candidate"] is False
    assert data["effect"] == "unknown"  # a restored parent's own effect is still not proven
    detail = client.get(f"/api/activity/runs/{data['run_ref']}")
    assert detail.status_code == 200
    assert (detail.json["effect"], detail.json["next_action"], detail.json["attention_resolution"]) == (
        "unknown", "none", "restored",
    )
    with patch("raccoon.services.operations.restoration.capture_restore", return_value=object()):
        assert status_of(mcp_app, token, a, parent)["attention_resolution"] == "restored"
        assert status_of(mcp_app, token, a, parent)["next_action"] == "none"


@pytest.mark.parametrize("fields", [
    {"child_state": "failed"}, {"child_state": "running"}, {"completed": False},
    {"result": {"success": False}}, {"result": {"parent_resolution": "pending"}}, {"parent_ref": 10**6},
    {"parent_ref": True}, {"marker": False}, {"result": {"status": "partial"}},
])
def test_an_unconfirmed_or_mismatched_restore_receipt_leaves_attention_open(mcp_app, fields):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        parent, _ = restore_pair(a, **fields)
    data = status_of(mcp_app, token, a, parent)
    assert data["attention_resolution"] == "open" and data["next_action"] == "inspect_attention"


def test_a_restore_receipt_in_another_workspace_is_not_a_restoration(mcp_app):
    _, a, token = owner_token(mcp_app, "owner-a")
    _, b, _ = owner_token(mcp_app, "owner-b")
    with mcp_app.app_context():
        parent, _ = restore_pair(a, child_workspace=b)
    assert status_of(mcp_app, token, a, parent)["attention_resolution"] == "open"


def test_a_paused_connected_workspace_is_not_ready(mcp_app):
    _, workspace_id, token = owner_token(mcp_app)
    with mcp_app.app_context():
        db.session.add(Schedule(workspace_id=workspace_id, target_playlist_id="p", target_playlist_name="n",
                                job_type="shuffle", schedule_type="interval", schedule_value="daily",
                                is_enabled=True))
        db.session.commit()
        set_workspace_paused(db.session, workspace_id, True)
        db.session.commit()
    data = call(mcp_app, token, "get_setup_status")["data"]
    assert data["step"] == "paused" and data["paused_routines"] == 1
    assert data["web_url"] == ORIGIN + "/settings"
    assert data["next_action"] == "Ask the workspace owner to resume the workspace in raccoon.fm settings."
    with mcp_app.app_context():
        set_workspace_paused(db.session, workspace_id, False)
        db.session.commit()
    assert call(mcp_app, token, "get_setup_status")["data"]["step"] == "ready"


def test_the_published_schemas_name_the_setup_steps_and_restored_resolution(mcp_app):
    _, _, token = owner_token(mcp_app)
    tools = {t["name"]: t for t in rpc(mcp_app, token, "tools/list").json["result"]["tools"]}
    setup = tools["get_setup_status"]["outputSchema"]["oneOf"][0]["properties"]["data"]
    status = tools["get_operation_status"]["outputSchema"]["oneOf"][0]["properties"]["data"]
    assert {"paused", "withdrawal_cleanup"} <= set(setup["properties"]["step"]["enum"])
    assert "restored" in status["properties"]["attention_resolution"]["enum"]
    run = tools["get_run"]["outputSchema"]["oneOf"][0]["properties"]["data"]
    assert set(status["properties"]["effect"]["enum"]) == set(run["properties"]["effect"]["enum"])


def test_only_the_logs_the_feed_projection_summarizes_are_folded_into_their_runs(mcp_app):
    _, a, token = owner_token(mcp_app, "owner-a")
    _, b, _ = owner_token(mcp_app, "owner-b")
    with mcp_app.app_context():
        shuffle = add_run(a, minutes=1)
        routine = add_run(a, minutes=2, kind="schedule_run")
        raid = add_run(a, minutes=3, kind="raid_now")
        foreign = add_run(b, minutes=1)
        cases = [
            ("shuffle", {"operation_id": shuffle}), ("settings_change", {"operation_id": shuffle}),
            ("schedule_run", {"execution_id": routine}), ("schedule_run", {"operation_id": routine}),
            ("schedule_run_rolled_back", {"execution_id": routine}), ("schedule_run", {"execution_id": raid}),
            ("shuffle", {"execution_id": shuffle}), ("shuffle", {"operation_id": routine}),
            ("workshop_commit", {"operation_id": shuffle}), ("shuffle", {"operation_id": True}),
            ("shuffle", {"operation_id": float(shuffle)}), ("shuffle", {"operation_id": str(shuffle)}),
            ("shuffle", {"operation_id": -shuffle}), ("shuffle", {"operation_id": 2**31 + shuffle}),
            ("schedule_run", {"execution_id": foreign}), ("shuffle", {"operation_id": foreign}),
            ("shuffle", {"operation_id": [shuffle]}), ("shuffle", None),
            ("not_a_known_type", {"operation_id": shuffle}),
        ]
        logs = [add_log(a, minutes=10 + n, activity_type=kind, metadata=meta) for n, (kind, meta) in enumerate(cases)]
        expected = set()
        for log_id in logs:
            log = db.session.get(ActivityLog, log_id)
            linked = linked_run_id(log.activity_type, log.metadata_json)
            run = db.session.get(JobExecution, linked) if linked else None
            if run is None or run.workspace_id != a or not summarizes_run(log.activity_type, run):
                expected.add(agent_read.make_ref("log", a, log_id))
        dropped = {agent_read.make_ref("log", a, log_id) for log_id in logs} - expected
    assert len(dropped) == 4 and len(expected) == len(cases) - 4  # the four typed, matching links
    for size in (3, 50):
        refs = [i["event_ref"] for page in walk(mcp_app, token, size) for i in page["items"]]
        assert expected <= set(refs) and not dropped & set(refs)
        assert len(refs) == len(set(refs)) == len(expected) + 3  # plus the three runs


def test_existing_tokens_get_all_read_tools_with_no_playlist_or_draft_configuration(mcp_app):
    client, _, token = owner_token(mcp_app)
    # Nothing but the connector switch is set: no draft flag, no playlist-lookup flag, no per-grant opt-in.
    assert [tool["name"] for tool in rpc(mcp_app, token, "tools/list").json["result"]["tools"]] == ALL_TOOLS
    instructions = rpc(mcp_app, token, "initialize", {"protocolVersion": "2025-06-18"}).json["result"]["instructions"]
    assert "draft_routine" in instructions and "resolve_playlist" in instructions

    def writes():
        with mcp_app.app_context():
            return Schedule.query.count(), JobExecution.query.count()

    before = writes()
    with patch("raccoon.spotify.SpotifyAPI", autospec=True, side_effect=AssertionError("no Spotify")):
        draft = call(mcp_app, token, "draft_routine", {
            "trigger": {"kind": "daily", "time": "07:30", "timezone": "UTC"}, "steps": [{"action": "shuffle"}],
        })
    assert draft["ok"] is True and draft["data"]["status"] == "draft"
    assert writes() == before
    # A rotated token is a fresh credential for the same grant and sees the same tools.
    ref = client.get(BASE).json["grants"][0]["ref"]
    new = client.post(f"{BASE}/grants/{ref}/rotate", json={}).json["token"]
    assert [tool["name"] for tool in rpc(mcp_app, new, "tools/list").json["result"]["tools"]] == ALL_TOOLS


def test_lookup_and_draft_schemas_describe_playlist_targeting(mcp_app):
    _, _, token = owner_token(mcp_app)
    tools = {t["name"]: t for t in rpc(mcp_app, token, "tools/list").json["result"]["tools"]}
    assert set(tools["resolve_playlist"]["inputSchema"]["properties"]) == {"name", "url"}
    setup = tools["get_playlist_setup"]["inputSchema"]
    assert setup["required"] == ["playlist_ref"] and "pin_position" in setup["properties"]
    for name in DRAFT_TOOLS:
        schema = tools[name]["inputSchema"]
        assert {"playlist_ref", "pin_position"} <= set(schema["properties"])
        assert not {"playlist_ref", "pin_position"} & set(schema["required"])  # targeting stays optional
        assert schema["properties"]["pin_position"]["minimum"] == 1
        assert schema["additionalProperties"] is False
    for definition in tools.values():
        json.dumps(definition)


def test_disabling_connections_closes_every_tool_and_preserves_owner_receipts(mcp_app):
    client, workspace_id, token = owner_token(mcp_app)
    with mcp_app.app_context():
        run = add_run(workspace_id, journal={"version": 1, "result": {"target_status": "saved"}, "runtime": {}})
    tools = [tool["name"] for tool in rpc(mcp_app, token, "tools/list").json["result"]["tools"]]
    assert tools == ALL_TOOLS
    run_ref = op_ref(mcp_app, workspace_id, run)
    arguments = {"get_setup_status": {}, "list_recent_activity": {}, "get_operation_status": {"run_ref": run_ref}}
    arguments["list_routines"] = {}
    results = {tool: call(mcp_app, token, tool, args) for tool, args in arguments.items()}
    assert all(result["ok"] is True for result in results.values())
    assert results["get_setup_status"]["data"]["step"] == "ready"
    assert [i["run_ref"] for i in results["list_recent_activity"]["data"]["items"]] == [run_ref]
    assert results["get_operation_status"]["data"]["effect"] == "target_verified"
    assert client.post(f"{BASE}/disable", json={}).json["enabled"] is False
    assert rpc(mcp_app, token, "tools/list").status_code == 401
    for index, tool in enumerate(tools):
        # Exercise each disabled tool independently of the shared failed-authentication limit.
        refused = rpc(mcp_app, token, "tools/call", {"name": tool, "arguments": arguments.get(tool, {})},
                      environ_overrides={"REMOTE_ADDR": f"192.0.2.{index + 1}"})
        assert refused.status_code == 401
    detail = client.get(f"/api/activity/runs/{run_ref}")
    assert detail.status_code == 200 and detail.json["operation"]["state"] == "succeeded"
    assert detail.json["run_ref"] == run_ref
    assert client.post(f"{BASE}/enable", json={}).json["enabled"] is True
    assert rpc(mcp_app, token, "tools/list").status_code == 401


# --- owner run detail shares the agent tool's effect -----------------------------


@pytest.mark.parametrize("state,journal,effect", [
    ("rolled_back", _compensated(), "baseline_verified"),
    ("rolled_back", _compensated(boundaries={"revision": 2, "accepted": [{"name": "one", "end": 1}], "current": None},
                                 compensation_scope={"step": "two", "start": 1, "end": 2}), "partial_known"),
    ("rolled_back", _compensated(status="needs_attention"), "unknown"),
    ("rolled_back", {"version": 1, "result": {"target_status": "partial"}, "status": "needs_attention"},
     "partial_known"),
    ("succeeded", {"version": 1, "result": {"target_status": "saved"}}, "target_verified"),
    ("succeeded", {"version": 1}, "unknown"),
    ("needs_attention", {"version": 1, "result": {"target_status": "unknown"}}, "unknown"),
])
def test_the_owner_run_detail_reports_the_effect_the_agent_tool_reports(mcp_app, state, journal, effect):
    client, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        run = add_run(a, state=state, journal=journal)
    ref = op_ref(mcp_app, a, run)
    detail = client.get(f"/api/activity/runs/{ref}")
    assert detail.status_code == 200
    status = status_of(mcp_app, token, a, run)
    assert status["effect"] == effect
    assert {field: detail.json[field] for field in ("effect", "next_action", "attention_resolution")} == {
        field: status[field] for field in ("effect", "next_action", "attention_resolution")
    }
    assert "journal" not in detail.json and "journal" not in detail.json["operation"]


@pytest.mark.parametrize(("history_fails", "state", "next_action", "resolution"), [
    (False, "succeeded", "none", "none"),
    (True, "needs_attention", "inspect_attention", "open"),
], ids=["confirmed-history", "unconfirmed-history"])
def test_interactive_shuffle_reports_its_persisted_readback_from_one_owned_run_read(
    mcp_app, monkeypatch, history_fails, state, next_action, resolution,
):
    client, workspace_id, token = owner_token(mcp_app, "owner")
    desired = [uri(2), uri(1), uri(1)]
    monkeypatch.setattr("raccoon.services.live_playlist_service.ShuffleService.execute", lambda *a, **k: desired)
    if history_fails:
        def unavailable(*args, **kwargs):
            raise RuntimeError("history unavailable")

        monkeypatch.setattr("raccoon.services.state_service.StateService.record_verified_change", unavailable)
    with mcp_app.app_context():
        repository = OperationRepository()
        world = World([uri(1), uri(2), uri(1)])
        world.playlists["target"]["metadata"]["description"] = None
        accepted = accept(repository, workspace_id, "shuffle", {"algorithm": "BasicShuffle", "params": {}})
        assert worker_for(mcp_app, repository, world).run_once(accepted.id) is True
        completed = repository.get(accepted.id)
        result = completed.journal["result"]
        assert completed.state == state and "target_status" not in result
        if history_fails:
            assert completed.journal["runtime"]["history_unconfirmed"] is True
            assert result["operation"]["error_code"] == "history_confirmation_failed"
        resource = result["operation"]["resources"][0]
        assert resource["current_track_uris"] == desired and len(world.writes) == 1
        ref = agent_read.make_ref("run", workspace_id, completed.id)

        def count_run_reads(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith("SELECT") and "FROM job_executions" in statement:
                run_reads.append(statement)

        expected_run_reads = 2 if history_fails else 1  # Open attention also checks for a restore attempt.
        run_reads = []
        event.listen(db.engine, "before_cursor_execute", count_run_reads)
        try:
            status = call(mcp_app, token, "get_operation_status", {"run_ref": ref})["data"]
            assert len(run_reads) == expected_run_reads
            assert all("job_executions.workspace_id =" in query for query in run_reads)
            run_reads.clear()
            with monkeypatch.context() as browser:
                browser.setitem(mcp_app.config, "PUBLIC_ORIGIN", "")
                detail = client.get(f"/api/activity/runs/{ref}")
            assert detail.status_code == 200
            assert len(run_reads) == expected_run_reads
            assert all("job_executions.workspace_id =" in query for query in run_reads)
        finally:
            event.remove(db.engine, "before_cursor_execute", count_run_reads)

        assert status["state"] == detail.json["operation"]["state"] == state
        expected = {"effect": "target_verified", "next_action": next_action, "attention_resolution": resolution}
        assert {field: status[field] for field in expected} == {field: detail.json[field] for field in expected} \
            == expected
        assert "current_track_uris" not in status and uri(1) not in json.dumps(status)

        resource["current_track_uris"] = [uri(1), uri(2), uri(1)]
        db.session.get(JobExecution, completed.id).journal = {**completed.journal, "result": result}
        db.session.commit()
        uncertain = status_of(mcp_app, token, workspace_id, completed.id)
        assert (uncertain["state"], uncertain["effect"], uncertain["attention_resolution"]) == (
            state, "unknown", resolution,
        )


def test_the_owner_run_detail_keeps_a_withdrawn_rollback_unknown(mcp_app):
    client, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        run = add_run(a, state="rolled_back", origin="agent", journal=_compensated())
        withdraw_workspace(db.session, a)
        db.session.commit()
    detail = client.get(f"/api/activity/runs/{op_ref(mcp_app, a, run)}")
    assert detail.status_code == 200
    assert (detail.json["effect"], detail.json["next_action"], detail.json["attention_resolution"]) == (
        "unknown", "review_activity", "none",
    )


def test_a_restored_parent_is_not_a_restore_candidate_even_if_its_recovery_looks_available(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        parent, _ = restore_pair(a)
        row = db.session.get(JobExecution, parent)
        row.journal = {**row.journal, "recovery": {"available": True, "action": "restore", "reason": None}}
        db.session.commit()
    data = status_of(mcp_app, token, a, parent)
    assert data["attention_resolution"] == "restored"
    assert data["restore_candidate"] is False and data["next_action"] == "none"


@pytest.mark.parametrize("result,journal_fields,effect", [
    # Settled compensation after a partial abort, then the worker's history update failed.
    ({"success": False, "error_code": "history_confirmation_failed", "target_status": "partial"}, {},
     "baseline_verified"),
    ({"success": False, "error_code": "history_confirmation_failed", "target_status": "saved"}, {},
     "baseline_verified"),
    ({"success": False, "error_code": "history_confirmation_failed", "target_status": "partial"},
     {"boundaries": {"accepted": [{"name": "one", "end": 1}]},
      "compensation_scope": {"step": "two", "start": 1, "end": 2}}, "partial_known"),
    # Absent or unsettled proof is never upgraded, and a rolled-back target is never reported as saved.
    ({"success": False, "error_code": "history_confirmation_failed", "target_status": "partial"},
     {"compensation": _batches("acknowledged", "dispatched")}, "partial_known"),
    ({"success": False, "error_code": "history_confirmation_failed", "target_status": "saved"},
     {"recovery": {"available": True, "action": "restore"}}, "unknown"),
    ({"success": False, "error_code": "history_confirmation_failed", "target_status": "partial"},
     {"compensation": []}, "partial_known"),
    ({"success": False, "error_code": "needs_attention", "target_status": "partial"}, {}, "partial_known"),
])
def test_settled_compensation_then_a_history_failure_reports_the_baseline_and_keeps_attention(
        mcp_app, result, journal_fields, effect):
    _, a, token = owner_token(mcp_app)
    journal = _compensated(**journal_fields)
    journal["result"] = result
    with mcp_app.app_context():
        run = add_run(a, state="needs_attention", origin="agent", journal=journal)
    data = status_of(mcp_app, token, a, run)
    assert (data["state"], data["effect"], data["attention_resolution"]) == ("needs_attention", effect, "open")
    assert data["next_action"] in ("inspect_attention", "review_restore")


def test_a_withdrawn_history_failure_after_rollback_proves_nothing(mcp_app):
    _, a, token = owner_token(mcp_app)
    journal = _compensated()
    journal["result"] = {"success": False, "error_code": "history_confirmation_failed", "target_status": "saved"}
    with mcp_app.app_context():
        run = add_run(a, state="needs_attention", origin="agent", journal=journal)
        withdraw_workspace(db.session, a)
        db.session.commit()
    assert status_of(mcp_app, token, a, run)["effect"] == "unknown"


def test_a_restored_parent_with_a_partial_original_effect_has_no_next_action(mcp_app):
    _, a, token = owner_token(mcp_app)
    with mcp_app.app_context():
        parent, _ = restore_pair(a)
        row = db.session.get(JobExecution, parent)
        row.journal = {**row.journal, "result": {"target_status": "partial"}}
        db.session.commit()
    data = status_of(mcp_app, token, a, parent)
    assert (data["state"], data["attention_resolution"], data["effect"]) == (
        "needs_attention", "restored", "partial_known")
    assert data["next_action"] == "none" and data["restore_candidate"] is False


def test_a_historical_receipt_summary_bound_in_the_feed_is_not_listed_twice(mcp_app):
    from raccoon.models.activity_feed import WorkspaceFeedEvent

    _, a, token = owner_token(mcp_app, "owner-a")
    _, b, _ = owner_token(mcp_app, "owner-b")
    with mcp_app.app_context():
        run = add_run(a, minutes=1)
        foreign = add_run(b, minutes=1)
        bound, stray, cross = (add_log(a, minutes=n) for n in (2, 3, 4))
        add_log(b, minutes=5)
        # The projection already wrote the run's own event; bind the summary the way a historical receipt does.
        event = db.session.scalar(db.select(WorkspaceFeedEvent).where(
            WorkspaceFeedEvent.workspace_id == a, WorkspaceFeedEvent.execution_id == run))
        event.summary_activity_id = bound
        # An event naming another workspace's execution is no proof that its summary belongs to a run of this one.
        db.session.add(WorkspaceFeedEvent(
            workspace_id=a, source_kind="execution", source_id="cross", transition="recorded", type="shuffle",
            occurred_at=T0, execution_id=foreign, summary_activity_id=cross))
        db.session.commit()
        refs = {n: agent_read.make_ref("log", a, n) for n in (bound, stray, cross)}
    for size in (1, 50):
        listed = {i["event_ref"] for page in walk(mcp_app, token, size) for i in page["items"]}
        assert refs[bound] not in listed and refs[stray] in listed and refs[cross] in listed
        assert len(listed) == 3  # the run, the stray log and the cross-workspace log


@pytest.mark.parametrize("id_", ["plain", "</script><b>&'\"x", "a<b>&c", 7, "\u2028é"])
def test_replies_echo_the_request_id_exactly_and_are_never_markup(mcp_app, id_):
    _, _, token = owner_token(mcp_app, "owner-a")
    for method, params in (("ping", None), ("nope", None)):
        response = rpc(mcp_app, token, method, params, id_=id_)
        raw = response.get_data(as_text=True)
        assert response.status_code == 200
        assert response.mimetype == "application/json"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert not any(character in raw for character in "<>&'")
        echoed = json.loads(raw)["id"]
        assert echoed == id_ and type(echoed) is type(id_)
