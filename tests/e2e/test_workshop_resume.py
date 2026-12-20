"""Exercise the trusted browser against the harness API and fake Spotify."""

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import APP, pid
from tests.e2e.test_pages import Visit
from tests.e2e.test_workshop_source_recovery import recovery_browser as recovery_browser
from tests.e2e.test_playlist_workspace import _uris
from tests.e2e.workshop_actions import draft_rows
from tests.paths import api_path

TARGET = pid("alice-morning-mix")
WORKSHOP = f"{APP}/workshop/{TARGET}"
CURRENT = api_path(f"/workshop/{TARGET}/current-state")


@pytest.mark.parametrize("older_api", [False, True], ids=["fresh-proof", "older-api"])
def test_workshop_browser_order_reopens_without_provider_writes(
    alice, fake, recovery_browser, older_api, record_property,
):
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        page.get_by_role("button", name="Keep drafts here", exact=True).click()
        expect(page.get_by_text("This browser can keep an unfinished order", exact=False)).to_be_visible()

        cursor = len(fake.calls())
        baseline = _uris(page)
        assert baseline == fake.uris(TARGET)
        draft_rows(page).last.locator("[data-row-actions]").click()
        page.get_by_label("Move to position", exact=True).fill("1")
        page.get_by_role("button", name="Move", exact=True).click()
        expect(page.get_by_text("Order kept on this browser for 7 days.", exact=True)).to_be_visible()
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
        resume = page.get_by_role("button", name="Resume order", exact=True)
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
