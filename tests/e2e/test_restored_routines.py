"""A saved routine survives account closure and is rebound through its exact public routes."""

from datetime import datetime, timezone
from time import monotonic, sleep
from uuid import uuid4

from playwright.sync_api import expect

from tests.e2e.conftest import APP, App, pid
from tests.e2e.test_pages import SCREENSHOTS, Visit
from tests.e2e.test_pages import browser as browser
from tests.routine_flow import create_routine


def restore_workspace(fake, target):
    alice = App("alice", fake.display_name("alice"))
    original = create_routine(alice, target)
    alice.ok("post", "/account/close", json={})
    alice.http.close()

    returning = App("alice", fake.display_name("alice"), connect=False, landing="/settings")
    deadline = monotonic() + 150
    while returning.ok("get", "/account/status")["state"] != "closed":
        assert monotonic() < deadline, "The local worker did not settle account closure"
        sleep(1)
    assert returning.ok("post", "/account/restore", json={})["connected"] is False
    returning._csrf(returning._session())
    assert returning.save_app(returning._session()["setup"]["redirect_url"]).status_code == 200
    assert returning.connect()["setup"]["spotify_connected"] is True
    assert returning.ok("get", "/account/status")["paused"] is True
    return returning, original


def test_restore_rebinds_exact_routine_then_requires_explicit_resume(fake, browser):
    target = pid("alice-morning-mix")
    bob = App("bob", fake.display_name("bob"))
    bob_target = bob.ok("get", "/routines")["playlists"][0]["id"]
    returning, original = restore_workspace(fake, target)
    routine_id = original["id"]

    listing = returning.ok("get", "/routines")
    assert target in {playlist["id"] for playlist in listing["playlists"]}
    restored, = listing["routines"]
    assert restored["schedule_id"] == routine_id
    assert restored["schedule"]["created_at"] == original["created_at"]
    assert restored["schedule"]["target_playlist_id"] == ""
    assert restored["schedule"]["is_enabled"] is False
    refused = returning.request("PUT", f"/api/routines/{routine_id}/state", json={
        "desired_enabled": True, "expected_revision": restored["schedule_revision"],
    })
    assert refused.status_code == 409 and refused.json()["error_code"] == "routine_target_required"
    request = {
        "request_key": str(uuid4()), "definition": {}, "rebind_target": True,
        "schedule_id": routine_id, "expected_revision": restored["schedule_revision"],
    }
    forbidden = bob.request("POST", f"/api/playlist/{bob_target}/routines/review", json=request)
    assert forbidden.status_code == 404
    assert forbidden.json()["error_code"] == "routine_not_found"
    assert returning.request("POST", f"/api/playlist/{target}/routines/review", json={
        **request, "desired_enabled": True,
    }).status_code == 400

    view = Visit(browser, "phone")
    try:
        view.log_in()
        _rebind_in_browser(view, returning, bob, target, restored)
        assert view.problems == []
    finally:
        view.close()


def _rebind_in_browser(view, returning, bob, target, restored):
    page = view.page
    path = f"/playlist/{target}/routines"
    routine_id = restored["schedule_id"]
    page.goto(f"{APP}/routines")
    card = page.locator(f"#routine-{routine_id}")
    expect(card.get_by_role("heading")).to_have_text("No playlist selected")
    card.get_by_role("button", name="Edit this routine").click()
    picker = page.get_by_role("region", name=f"Choose a playlist for routine #{routine_id}")
    picker.get_by_label("Playlist", exact=True).select_option(target)
    with page.expect_response(f"{APP}/api{path}/review") as review_response:
        picker.get_by_role("button", name="Review playlist").click()
    assert review_response.value.status == 200, review_response.value.text()
    reviewed = review_response.value.json()
    assert reviewed["definition"] == {
        **restored["definition"], "target_playlist_id": target,
        "target_playlist_name": reviewed["definition"]["target_playlist_name"],
    }
    # Each listing signs a fresh, time-bound delete confirmation. Review must
    # leave the entire saved routine, its revision and its registration intact.
    after, = returning.ok("get", "/routines")["routines"]
    intent = after["delete_intent"]
    assert intent["version"] == restored["delete_intent"]["version"]
    assert intent["issued_at"] >= restored["delete_intent"]["issued_at"]
    assert len(intent["signature"]) == 64
    assert after == {**restored, "delete_intent": intent}
    request = review_response.value.request.post_data_json
    submit = {
        **request,
        "definition": reviewed["definition"], "intent": reviewed["intent"],
        "dependency_revision": reviewed["dependency_revision"],
    }
    forbidden = bob.request("POST", f"/api{path}/activate", json=submit)
    assert forbidden.status_code == 409 and forbidden.json()["error_code"] == "invalid_intent"
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / "restored-routine-target-review-phone.png", full_page=True)
    with page.expect_response(f"{APP}/api{path}/activate") as save_response:
        picker.get_by_role("button", name="Save playlist").click()
    assert save_response.value.status == 200, save_response.value.text()
    assert save_response.value.request.post_data_json == submit
    accepted = save_response.value.json()
    assert accepted["schedule"]["id"] == routine_id
    assert accepted["schedule"]["created_at"] == restored["schedule"]["created_at"]
    assert accepted["schedule"]["is_enabled"] is False
    assert accepted["state"] == "paused"
    assert accepted["registration"]["next_run_at"] is None
    assert returning.ok("post", f"{path}/activate", json=submit)["replayed"] is True
    assert returning.request("POST", f"/api{path}/review", json=request).status_code == 409
    expect(picker.get_by_text("Playlist saved. The routine is paused.")).to_be_visible()
    picker.get_by_role("button", name="Close").click()

    bound_context = returning.ok("get", f"{path}/context?schedule_id={routine_id}&origin=routines")
    assert bound_context["requested_schedule_id"] == routine_id
    assert [row["schedule_id"] for row in bound_context["routines"]] == [routine_id]
    returning.ok("post", "/account/pause", json={"paused": False})
    still_paused, = returning.ok("get", "/routines")["routines"]
    assert still_paused["schedule"]["is_enabled"] is False
    with page.expect_response(f"{APP}/api/routines/{routine_id}/state") as state_response:
        card.get_by_role("button", name="Resume", exact=True).click()
    assert state_response.value.status == 200, state_response.value.text()
    enabled = state_response.value.json()
    assert enabled["state"] == "active"
    assert enabled["schedule"]["is_enabled"] is True
    assert datetime.fromisoformat(enabled["registration"]["next_run_at"]) > datetime.now(timezone.utc)

    returning.ok("post", "/account/pause", json={"paused": True})
    page.reload()
    expect(card.locator(".sh-badge")).to_have_text("Workspace paused")
    expect(card.get_by_text("Next run:", exact=False)).to_have_count(0)
    page.screenshot(path=SCREENSHOTS / "workspace-paused-routine-phone.png", full_page=True)
    paused, = returning.ok("get", "/routines")["routines"]
    assert paused["schedule"]["is_enabled"] is True
    assert paused["registration"]["next_run_at"] is None
    returning.ok("post", "/account/pause", json={"paused": False})
    deadline = monotonic() + 10
    while True:
        resumed, = returning.ok("get", "/routines")["routines"]
        if resumed["state"] == "active":
            break
        assert monotonic() < deadline, resumed
        sleep(0.05)
    assert resumed["schedule"]["is_enabled"] is True
    assert datetime.fromisoformat(resumed["registration"]["next_run_at"]) > datetime.now(timezone.utc)
    assert bob.ok("get", "/routines")["routines"] == []
