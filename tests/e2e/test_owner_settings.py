"""Owner preferences, CLI sessions and private consent with the harness's fake identities."""

import json
from contextlib import nullcontext
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import APP, App
from tests.e2e.owner_clients import SURFACES, authorize
from tests.e2e.test_agent_writes import TARGET
from tests.e2e.test_live_operation_outcomes import _registration
from tests.e2e.test_pages import Visit
from tests.e2e.test_pages import browser as browser
from tests.e2e.test_queued_routine_operations import _executions
from tests.routes.test_agent_oauth import CALLBACK, authorize_query
from tests.routine_flow import create_routine


@pytest.mark.parametrize("surface", ["cli"])
def test_local_profiles(terminal_cli, alice, fake, monkeypatch, record_property, surface):
    from raccoon_cli import profiles

    cli = terminal_cli
    home = cli("auth", "login")
    assert home["status"] == "signed_in" and home["workspace"] == "home"
    saved, = alice.ok("get", "/cli-sessions")["grants"]
    assert saved["ref"] == home["grant_ref"] and not saved["write_enabled"]
    assert cli("auth", "status")["write_enabled"] is False
    record_property("owner.C02", "owner_handoff")

    bob = App("bob", fake.display_name("bob"))
    monkeypatch.setattr(profiles.oauth, "login", lambda: authorize(bob))
    other = cli("auth", "login", "--workspace", "other")
    assert other["workspace_ref"] != home["workspace_ref"]
    rows = cli("workspace", "list")["items"]
    assert {row["workspace"]: row["grant_ref"] for row in rows} == {
        "home": home["grant_ref"], "other": other["grant_ref"],
    }
    assert not any(row["default"] for row in rows)
    record_property("owner.C03", "verified_result")

    cli("workspace", "use", "--workspace", "other")
    assert cli("account", "get")["workspace_ref"] == other["workspace_ref"]
    assert cli("account", "get", "--workspace", "home")["workspace_ref"] == home["workspace_ref"]
    assert cli("auth", "status")["grant_ref"] == other["grant_ref"]
    record_property("owner.C04", "verified_result")

    assert cli("auth", "logout", "--workspace", "home")["revoked"]
    assert alice.ok("get", "/cli-sessions")["grants"] == []
    assert cli("auth", "status")["workspace"] == "other"
    forgotten = cli("auth", "forget")
    assert forgotten["local_access_removed"] and not forgotten["revoked"]
    assert cli("workspace", "list")["items"] == []
    remaining, = bob.ok("get", "/cli-sessions")["grants"]
    assert remaining["ref"] == other["grant_ref"] and remaining["state"] == "active"
    record_property("owner.C06", "owner_handoff")


@SURFACES
def test_settings_and_email(owner, alice, surface, record_property):
    session = alice.ok("get", "/session")
    account = alice.ok("get", "/account/status")
    for read in (owner.cli, owner.mcp):
        assert read("setup status")["step"] == "ready"
        assert read("account get")["connected"] == account["connected"] == session["setup"]["spotify_connected"] is True
    record_property("owner.C01", "verified_result")

    profile = owner.run("auth", "status")
    for read, audience, path in ((owner.cli, "cli", "/cli-sessions"), (owner.mcp, "mcp", "/agent-connections")):
        grant, = alice.ok("get", path)["grants"]
        status = read("account get")
        assert status["workspace_ref"] == profile["workspace_ref"]
        current = status["connection"]
        assert current["grant_ref"] == grant["ref"] and current["audience"] == audience
        assert current["write_enabled"]
        assert datetime.fromisoformat(current["expires_at"]) == datetime.fromisoformat(grant["expires_at"])
        assert "access_token" not in json.dumps(status)
        if audience == "cli":
            assert profile["grant_ref"] == grant["ref"] and profile["session_expires_at"] == current["expires_at"]
    record_property("owner.C05", "verified_result")

    web = alice.ok("get", "/settings")
    before = owner.cli("settings get")
    assert before == owner.mcp("settings get") and before["revision"] == web["revision"]
    assert before["auto_snapshot_enabled"] is web["settings"]["auto_snapshot_enabled"] is True
    assert "NewestFirstShuffle" in before["algorithm_options"] and "extra" not in before
    assert sorted(before["algorithm_options"]) == sorted(item["class_name"] for item in web["algorithms"])
    public = {"default_algorithm", "default_algorithm_params", "theme", "notifications_enabled",
              "auto_snapshot_enabled", "max_snapshots_per_playlist", "dashboard_show_recent_activity"}
    assert all(before[k] == web["settings"][k] for k in public)
    record_property("owner.C07", "verified_result")
    changes = {"auto_snapshot_enabled": False, "max_snapshots_per_playlist": 12, "theme": "light"}
    request = {"expected_revision": before["revision"], **changes}
    if surface == "web":
        alice.ok("post", "/settings", json=request)
        assert alice.post("/api/settings", json=request).status_code == 409
    else:
        review = owner("settings update", **request)
        assert owner("settings get") == before
        assert owner.apply(review)["status"] == "applied"
    after = owner.mcp("settings get")
    saved = alice.ok("get", "/settings")["settings"]
    assert after == owner.cli("settings get") and after["revision"] != before["revision"]
    assert all(saved[k] == after[k] == v for k, v in changes.items())
    assert all(saved[k] == after[k] == before[k] for k in public - changes.keys())
    record_property("owner.C08", "verified_result")

    mail = alice.ok("get", "/activity/email")
    prefs = owner.cli("email get")
    assert prefs == owner.mcp("email get") and mail["types"] == prefs["types"]
    assert mail["recipient"] and mail["recipient"] not in json.dumps(prefs)
    assert prefs["available"] == mail["available"] and not mail["pending"]
    assert not any(item["enabled"] for item in mail["types"])
    assert prefs["delivery"] == ("off" if mail["available"] else "unavailable")
    assert prefs["manual_routine_failures"] == mail["manual_routine_failures"] == "activity_only"
    assert prefs["scheduled_routine_alerts"] == mail["scheduled_routine_alerts"] == "per_type"
    record_property("owner.C09", "verified_result")
    change = {"type": "routine_partial", "enabled": True}
    if surface == "web":
        body = {"action": "preference", "workspace_id": mail["workspace_id"], **change}
        alice.ok("post", "/activity/email", json=body)
    else:
        review = owner("email update", expected_revision=prefs["revision"], **change)
        assert review["future_events_only"] and owner("email get") == prefs
        assert owner.apply(review)["status"] == "applied"
    changed = owner.mcp("email get")
    assert changed == owner.cli("email get")
    assert changed["types"] == alice.ok("get", "/activity/email")["types"]
    assert changed["types"] == [dict(item, enabled=True) if item["value"] == change["type"] else item
                                for item in mail["types"]]
    assert prefs["revision"] != changed["revision"]
    record_property("owner.C10", "verified_result")


@SURFACES
def test_pause_retains_schedule(owner, alice, surface, record_property):
    sid = create_routine(alice, TARGET)["id"]
    timer = _registration(sid)
    before = owner.cli("routine get", schedule_id=sid)
    original, = alice.ok("get", "/routines")["routines"]
    assert before["enabled"] and before["next_run_at"]
    assert datetime.fromisoformat(before["next_run_at"]) == datetime.fromisoformat(timer["next_run_at"])
    for desired in (True, False):
        state = owner.mcp("account get")
        if surface == "web":
            alice.ok("post", "/account/pause", json={"paused": desired})
        else:
            expected = owner("account get")["revision"]
            review = owner("workspace pause", expected_revision=expected, paused=desired)
            assert not review["changes_routine_definitions"]
            assert owner.mcp("account get")["paused"] == state["paused"] != desired
            assert owner.apply(review)["paused"] is desired
        assert alice.ok("get", "/account/status")["paused"] is desired
        assert owner.cli("account get")["paused"] is owner.mcp("account get")["paused"] is desired
        row, = alice.ok("get", "/routines")["routines"]
        assert row["schedule"]["is_enabled"] and row["schedule_id"] == sid
        assert row["definition"] == original["definition"] and row["definition"]["schedule_value"] == "daily"
        if not desired:
            assert _registration(sid) == timer
        current = owner.cli("routine get", schedule_id=sid)
        assert current == owner.mcp("routine get", schedule_id=sid)
        assert current["next_run_at"] == (None if desired else before["next_run_at"])
        assert current["revision"] == before["revision"] and current["timing"] == before["timing"]
    assert owner.cli("routine get", schedule_id=sid)["enabled"]
    assert not _executions()
    record_property("owner.C13", "verified_result")


@pytest.fixture
def review_page(request, alice, surface):
    if surface != "web":
        yield None
        return
    visit = Visit(request.getfixturevalue("browser"), "desktop")
    try:
        visit.context.add_cookies([{"name": c.name, "value": c.value, "url": APP} for c in alice.http.cookies])
        yield visit.page
        assert not visit.problems
    finally:
        visit.close()


def _check_review_controls(page, command, options, profile):
    # A hash-only navigation can inherit networkidle from the previous review.
    # Wait for this decision's data before navigating away and aborting its reads.
    page.get_by_text("Opening this page makes no changes.", exact=False).wait_for()
    if command == "email recipient":
        page.get_by_label("Alternate email address", exact=True).wait_for()
    elif command == "account change":
        page.get_by_role("button", name="Close account", exact=True).wait_for()
    elif command == "spotify setup":
        expect(page.get_by_role("link", name="Open Spotify app setup")).to_have_attribute("href", "/setup/3")
    elif command == "spotify connect":
        expect(page.get_by_role("link", name="Review Spotify app settings")).to_have_attribute("href", "/setup/problem")
    elif command == "spotify disconnect":
        page.get_by_role("button", name="Disconnect Spotify", exact=True).wait_for()
    elif command == "connection set":
        page.get_by_role("button", name="Turn off and revoke all", exact=True).wait_for()
    elif command == "connection create":
        expect(page.locator("#agent-label")).to_have_value(options["label"])
    elif command == "connection rotate":
        page.get_by_role("button", name="Replace token for Harness", exact=True).click()
        expect(page.get_by_role("dialog")).to_contain_text(f"expires in {options['expires_in_days']} days")
        page.keyboard.press("Escape")
        expect(page.get_by_role("dialog")).to_have_count(0)
    elif command == "connection history":
        history = page.get_by_role("region", name="History", exact=True)
        # The overview and the history rows load independently.
        history.get_by_text("Changes and tool calls, kept", exact=False).wait_for()
        history.get_by_role("listitem").first.wait_for()
    elif command == "connection consent":
        page.get_by_role("button", name="Allow read access", exact=True).wait_for()
    if command in ("connection list", "connection revoke"):
        session = page.get_by_role("list", name="Active CLI sessions").get_by_role("listitem")
        expect(session).to_have_count(1)
        expect(session).to_contain_text(profile["grant_ref"])
    if command == "connection list":
        page.get_by_role("heading", name="Harness", exact=False).wait_for()


@SURFACES
def test_private_settings_decisions(owner, alice, fake, connection, surface, record_property, review_page):
    """Only an authenticated owner can open a connection's instructions. Opening must never authorize a change."""
    guest = App("bob", fake.display_name("bob"))
    query = authorize_query(resource=APP + "/mcp")
    pending = alice.get("/api/agent-oauth/authorize?" + query, allow_redirects=False)
    request, = parse_qs(urlsplit(pending.headers["Location"]).query)["request"]
    ref = connection[1].split("/")[-1]
    state = alice.ok("get", "/account/status")
    for read in (owner.cli, owner.mcp):
        status = read("account get")
        assert status["account_state"] == state["state"] == "active"
        assert status["connected"] == state["connected"] and status["setup_step"] == "ready"
        assert status["can_pause"] and not status["can_resume"]
        assert status["queued_count"] == status["running_count"] == 0
        assert "purge_at" not in status
    profile = owner.run("auth", "status")
    email = alice.ok("get", "/activity/email")
    address = email["recipient"]
    resolve = "/api/owner/web/v1/continuations/resolve"
    for journey, command, options in (
        ("C11", "email recipient", {"action": "replace"}),
        ("C12", "account change", {"action": "close"}),
        ("C14", "spotify setup", {}),
        ("C15", "spotify connect", {"intent": "repair"}),
        ("C16", "spotify disconnect", {}),
        ("C18", "connection list", {}),
        ("C19", "connection set", {"enabled": False}),
        ("C20", "connection create", {"label": "Private test name", "expires_in_days": 28}),
        ("C21", "connection rotate", {"grant_ref": ref, "expires_in_days": 7}),
        ("C22", "connection write", {"grant_ref": ref, "enabled": False}),
        ("C23", "connection revoke", {"grant_ref": profile["grant_ref"]}),
        ("C24", "connection history", {"limit": 10}),
        ("C25", "connection consent", {"request_ref": request}),
    ):
        # The web half consumes a handoff created on an existing connection.
        source = "mcp" if surface == "web" else surface
        handoff = (owner.mcp(command, **options) if surface == "web" else owner(command, exit_code=4, **options))
        assert handoff["status"] == "owner_review_required" and handoff["changes_applied"] is False
        assert handoff["workspace_ref"] == profile["workspace_ref"]
        assert not any(value in json.dumps(handoff) for value in (address, "Private test name", request))
        url = urlsplit(handoff["web_url"])
        assert handoff["web_url"].startswith(APP + "/settings#owner-review=") and not url.query
        body = {"instruction": url.fragment.removeprefix("owner-review=")}
        assert guest.post(resolve, json=body).status_code == 404
        if review_page:
            history = (review_page.expect_response(APP + "/api/agent-connections/history?limit=10")
                       if journey == "C24" else nullcontext())
            with history as fetched, review_page.expect_response(APP + resolve) as resolved:
                review_page.goto(handoff["web_url"])
            review = resolved.value.json()["review"]
            _check_review_controls(review_page, command, options, profile)
            if journey == "C24":
                assert fetched.value.ok
            if journey == "C22":
                permission_url = handoff["web_url"]
                switch = review_page.get_by_role("switch", name="Allow confirmed changes for Harness", exact=False)
                expect(switch).to_be_checked()
        else:
            review = alice.ok("post", resolve, json=body)["review"]
        assert review["command"] == command and review["source"] == source and review["options"] == options
        if "grant_ref" in options:
            assert review["audience"] == ("cli" if journey == "C23" else "mcp")
        if journey not in ("C22", "C25"):
            record_property("owner." + journey, "owner_handoff")

    restore = (owner.mcp("account change", action="restore") if surface == "web"
               else owner("account change", exit_code=4, action="restore"))
    assert restore["web_url"] == APP + "/settings" and restore["check_status_with"] == "owner_only"
    assert not restore["changes_applied"] and alice.ok("get", "/account/status") == state
    record_property("owner.C17", "owner_handoff")

    if review_page:
        # The local fake client receives the decline. Never contact a real callback listener.
        review_page.route(CALLBACK + "?**", lambda route: route.fulfill(status=200, body="Declined"))
        with (review_page.expect_response(APP + "/api/agent-oauth/decision") as decision,
              review_page.expect_response(CALLBACK + "?**") as callback):
            review_page.get_by_role("button", name="Decline", exact=True).click()
        assert decision.value.ok and callback.value.ok
        redirect_url = callback.value.url
        review_page.wait_for_url(redirect_url)
    else:
        denied = alice.ok("post", "/agent-oauth/decision", json={"request": request, "allow": False})
        redirect_url = denied["redirect_url"]
    assert parse_qs(urlsplit(redirect_url).query) == {"error": ["access_denied"], "state": ["xyz"]}
    assert alice.post(resolve, json=body).status_code == 404
    inventory = alice.ok("get", "/agent-connections")
    assert inventory["enabled"] and [row["ref"] for row in inventory["grants"]] == [ref]
    assert inventory["grants"][0]["write_enabled"] and owner.run("auth", "status")["write_enabled"]
    after = alice.ok("get", "/activity/email")
    assert after["recipient"] == address and after["pending"] == email["pending"]
    assert not _executions()
    record_property("owner.C25", "owner_handoff")

    if review_page:
        review_page.goto(permission_url)
        expect(switch).to_be_checked()
        # The write response can update the switch before the independent refresh completes.
        with review_page.expect_response(
            lambda response: response.request.method == "GET" and response.url == APP + "/api/agent-connections"
        ) as refresh:
            switch.click()
        assert refresh.value.ok
        refreshed, = refresh.value.json()["grants"]
        assert refreshed["ref"] == ref and not refreshed["write_enabled"]
        review_page.get_by_text("This connection already has the requested permission.").wait_for()
        changed, = alice.ok("get", "/agent-connections")["grants"]
        assert changed["ref"] == ref and not changed["write_enabled"]
        assert owner.run("auth", "status")["write_enabled"] and not _executions()
    record_property("owner.C22", "owner_handoff")
