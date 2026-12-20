"""Exercise the trusted browser against the harness API and fake Spotify."""

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import APP, pid
from tests.e2e.test_pages import Visit
from tests.e2e.test_playlist_workspace import _panel, _review, _uris
from tests.e2e.test_workshop_source_recovery import _pair, _remove_and_archive
from tests.e2e.test_workshop_source_recovery import recovery_browser as recovery_browser
from tests.e2e.workshop_actions import close_tool, draft_rows
from tests.paths import api_path

TARGET = pid("alice-morning-mix")
WORKSHOP = f"{APP}/workshop/{TARGET}"
CURRENT = api_path(f"/workshop/{TARGET}/current-state")


COMMIT = APP + api_path(f"/workshop/{TARGET}/commit")


def _move_last_to_front(page):
    draft_rows(page).last.locator("[data-row-actions]").click()
    page.get_by_label("Move to position", exact=True).fill("1")
    page.get_by_role("button", name="Move", exact=True).click()


def _enable_recovery(page):
    page.get_by_role("button", name="Keep drafts here", exact=True).click()
    expect(page.get_by_text("Browser recovery is on for this sign-in.", exact=True)).to_be_visible()


def _review_and_send(page):
    _review(page)
    _panel(page).get_by_role("button", name="Save to Spotify", exact=True).click()


@pytest.mark.parametrize("older_api", [False, True], ids=["fresh-proof", "older-api"])
def test_workshop_browser_order_reopens_without_provider_writes(
    alice, fake, recovery_browser, older_api, record_property,
):
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        _enable_recovery(page)

        cursor = len(fake.calls())
        baseline = _uris(page)
        assert baseline == fake.uris(TARGET)
        _move_last_to_front(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        desired = _uris(page)
        assert desired == baseline[-1:] + baseline[:-1]
        page.close()

        page = visit.context.new_page()
        if older_api:
            def without_proof(route):
                upstream = route.fetch()
                data = upstream.json()
                assert data.pop("recovery_blocked") is False
                route.fulfill(response=upstream, json=data)

            page.route(f"**{CURRENT}", without_proof)
        page.goto(WORKSHOP)
        resume = page.get_by_role("button", name="Resume draft", exact=True)
        expect(resume).to_be_enabled()
        assert _uris(page) == baseline
        resume.click()
        if older_api:
            expect(page.get_by_text("Review any open save results", exact=False)).to_be_visible()
            assert _uris(page) == baseline
            expect(resume).to_be_enabled()
            # Ordinary editing is still usable while the old server leaves recovery unverified.
            draft_rows(page).first.locator("[data-row-actions]").click()
            expect(page.get_by_label("Move to position", exact=True)).to_be_visible()
        else:
            expect(draft_rows(page).first.locator("[data-row-actions]")).to_be_focused()
            assert _uris(page) == desired

        # A legacy client still receives the same current-state contract.
        assert "recovery_blocked" not in alice.ok("get", f"/workshop/{TARGET}/current-state")
        attempts = [call for call in fake.calls()[cursor:] if not call["operation"].startswith("GET ")]
        record_property("fake_spotify_write_attempts_after_close", len(attempts))
        assert not attempts
        assert fake.uris(TARGET) == baseline
    finally:
        visit.close()


def test_workshop_save_still_works_when_browser_storage_is_denied_before_opt_in(
    fake, recovery_browser,
):
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.context.add_init_script(
            "Object.defineProperty(window, 'indexedDB', { get() { throw new Error('Storage disabled'); } });"
        )
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        expect(page.get_by_text("Browser storage is unavailable.", exact=False)).to_be_visible()
        _move_last_to_front(page)
        desired = _uris(page)
        assert desired != fake.uris(TARGET)
        with page.expect_response(lambda response: response.url == COMMIT) as reply:
            _review_and_send(page)
        assert reply.value.status == 202
        expect(page.get_by_text("Playlist saved to Spotify!", exact=True).first).to_be_visible(timeout=45000)
        assert fake.uris(TARGET) == desired
    finally:
        visit.close()


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "uncertain"])
def test_workshop_browser_save_fence_survives_lost_admission_reply(
    alice, fake, recovery_browser, accepted, record_property,
):
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        _enable_recovery(page)
        _move_last_to_front(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        baseline, desired = fake.uris(TARGET), _uris(page)
        cursor = len(fake.calls())
        admissions = []

        def lose_reply(route):
            if accepted:
                actual = route.fetch()
                assert actual.status == 202
                operation_id = actual.json()["operation_id"]
                admitted = alice.wait_operation(actual.headers["location"], operation_id)
                assert admitted["state"] == "succeeded"
                admissions.append(operation_id)
            route.fulfill(status=502, content_type="text/plain", body="Harness dropped the admission reply")

        page.route(COMMIT, lose_reply)
        with page.expect_response(lambda response: response.url == COMMIT, timeout=60000) as reply:
            _review_and_send(page)
        assert reply.value.status == 502
        page.close()

        page = visit.context.new_page()
        page.goto(WORKSHOP)
        check = page.get_by_role("button", name="Check save status", exact=True)
        expect(check).to_be_visible()
        expect(page.get_by_role("button", name="Resume draft", exact=True)).to_have_count(0)
        check.click()

        def writes():
            return [call for call in fake.calls()[cursor:] if not call["operation"].startswith("GET ")]

        if accepted:
            expect(page.get_by_text("Browser recovery is on for this sign-in.", exact=True)).to_be_visible()
            assert len(admissions) == 1
            assert fake.uris(TARGET) == desired
            observed = len(writes())
            assert observed == 1
            _move_last_to_front(page)
            expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
            next_order = _uris(page)
            with page.expect_response(lambda response: response.url == COMMIT) as new_reply:
                _review_and_send(page)
            assert new_reply.value.status == 202
            expect(page.get_by_text("Playlist saved to Spotify!", exact=True).first).to_be_visible(timeout=45000)
            assert fake.uris(TARGET) == next_order and len(writes()) == 2
        else:
            expect(page.get_by_text("The earlier submission remains uncertain.", exact=False)).to_be_visible()
            expect(page.get_by_role("button", name="Delete now", exact=True)).to_have_count(0)
            assert fake.uris(TARGET) == baseline
            assert not writes()
            posts = []
            page.on("request", lambda request: posts.append(request) if request.url == COMMIT else None)
            _move_last_to_front(page)
            _review_and_send(page)
            expect(_panel(page).get_by_text("This save was not sent.", exact=False)).to_be_visible()
            assert not posts
            close_tool(page)
            # A distinct target-only edit can use the ordinary provider preflight.
            draft_rows(page).first.locator("[data-row-actions]").click()
            page.get_by_label("Move to position", exact=True).fill("2")
            page.get_by_role("button", name="Move", exact=True).click()
            unrelated = _uris(page)
            assert unrelated != desired and unrelated != baseline
            with page.expect_response(lambda response: response.url == COMMIT) as new_reply:
                _review_and_send(page)
            assert new_reply.value.status == 202
            expect(page.get_by_text("Playlist saved to Spotify!", exact=True).first).to_be_visible(timeout=45000)
            assert fake.uris(TARGET) == unrelated and len(writes()) == 1 and len(posts) == 1
        record_property("fake_spotify_write_attempts", len(writes()))
    finally:
        visit.close()


def test_workshop_confirmed_refusal_preserves_the_current_browser_draft(fake, recovery_browser):
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        _enable_recovery(page)
        _move_last_to_front(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        desired = _uris(page)
        unchanged = fake.uris(TARGET)
        page.route(COMMIT, lambda route: route.fulfill(status=400, json={
            "success": False,
            "category": "error",
            "error_code": "fixture_refused",
            "message": "The harness refused this request before any write.",
        }), times=1)
        with page.expect_response(lambda response: response.url == COMMIT) as declined:
            _review_and_send(page)
        assert declined.value.status == 400
        close_tool(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        assert _uris(page) == desired and fake.uris(TARGET) == unchanged

        with page.expect_response(lambda response: response.url == COMMIT) as reply:
            _review_and_send(page)
        assert reply.value.status == 202
        expect(page.get_by_text("Playlist saved to Spotify!", exact=True).first).to_be_visible(timeout=45000)
        assert fake.uris(TARGET) == desired
    finally:
        visit.close()


def test_workshop_browser_draft_keeps_the_earlier_order_after_archive_staging(
    alice, fake, recovery_browser,
):
    _pair(alice)
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        _enable_recovery(page)
        baseline, cursor = fake.uris(TARGET), len(fake.calls())
        _move_last_to_front(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        earlier = _uris(page)
        _remove_and_archive(page)
        expect(page.get_by_text("Only the earlier order can be kept.", exact=False)).to_be_visible()
        page.close()

        page = visit.context.new_page()
        page.goto(WORKSHOP)
        expect(page.get_by_text("Earlier draft on this browser", exact=True)).to_be_visible()
        page.get_by_role("button", name="Resume earlier draft", exact=True).click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
        dialog.get_by_role("button", name="Resume earlier draft", exact=True).click()
        expect(draft_rows(page)).to_have_count(len(earlier))
        expect(draft_rows(page).first.locator("[data-row-actions]")).to_be_focused()
        assert _uris(page) == earlier and fake.uris(TARGET) == baseline
        assert not [call for call in fake.calls()[cursor:] if not call["operation"].startswith("GET ")]
    finally:
        visit.close()
