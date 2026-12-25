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
OTHER_PLAYLIST = pid("alice-long-haul")
WORKSHOP = f"{APP}/workshop/{TARGET}"
CURRENT = api_path(f"/workshop/{TARGET}/current-state")


COMMIT = APP + api_path(f"/workshop/{TARGET}/commit")


def _move(page, row, position):
    row.locator("[data-row-actions]").click()
    page.get_by_label("Move to position", exact=True).fill(str(position))
    page.get_by_role("button", name="Move", exact=True).click()


def _move_last_to_front(page):
    _move(page, draft_rows(page).last, 1)


def _open_preferences(page):
    page.get_by_role("button", name="Playlist tools", exact=True).click()
    return _panel(page)


def _enable_recovery(page):
    panel = _open_preferences(page)
    expect(panel.get_by_text("Keep unfinished orders on this trusted browser", exact=False)).to_be_visible()
    panel.get_by_role("button", name="Keep drafts here", exact=True).click()
    expect(panel.get_by_text("Browser recovery is on for this sign-in.", exact=True)).to_be_visible()
    close_tool(page)


def _review_and_send(page):
    _review(page)
    _panel(page).get_by_role("button", name="Save to Spotify", exact=True).click()


def _expect_saved(page):
    operation = page.get_by_role("region", name="Retained operation")
    expect(operation.get_by_text("Saved to Spotify", exact=True)).to_be_visible(timeout=45000)


def _save_and_wait(page):
    with page.expect_response(lambda response: response.url == COMMIT) as reply:
        _review_and_send(page)
    assert reply.value.status == 202
    _expect_saved(page)


def _writes(fake, cursor):
    return [call for call in fake.calls()[cursor:] if not call["operation"].startswith("GET ")]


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
        attempts = _writes(fake, cursor)
        record_property("fake_spotify_write_attempts_after_close", len(attempts))
        assert not attempts
        assert fake.uris(TARGET) == baseline
    finally:
        visit.close()


@pytest.mark.parametrize("server_blocked", [False, True], ids=["clear-proof", "blocked-proof"])
def test_workshop_save_still_works_when_browser_storage_is_denied_before_opt_in(
    fake, recovery_browser, server_blocked,
):
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.context.add_init_script(
            "Object.defineProperty(window, 'indexedDB', { get() { throw new Error('Storage disabled'); } });"
        )
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        panel = _open_preferences(page)
        expect(panel.get_by_text("Browser storage is unavailable.", exact=False)).to_be_visible()
        close_tool(page)
        _move_last_to_front(page)
        desired = _uris(page)
        assert desired != fake.uris(TARGET)
        cursor = len(fake.calls())
        _review(page)
        expect(_panel(page).get_by_text("Workshop can’t check for earlier browser saves.", exact=False)).to_be_visible()
        assert not _writes(fake, cursor)
        save = _panel(page).get_by_role("button", name="Save to Spotify", exact=True)
        if server_blocked:
            def block_current_state(route):
                upstream = route.fetch()
                body = upstream.json()
                assert body["recovery_blocked"] is False
                route.fulfill(response=upstream, json={**body, "recovery_blocked": True})

            posts = []
            page.on("request", lambda request: posts.append(request) if request.url == COMMIT else None)
            page.route(f"**{CURRENT}", block_current_state, times=1)
            save.click()
            expect(_panel(page).get_by_text(
                "This save was not sent. Review any open save results or playlist holds before saving.", exact=False,
            )).to_be_visible()
            assert not posts and not _writes(fake, cursor)
        with page.expect_response(lambda response: response.url == COMMIT) as reply:
            save.click()
        assert reply.value.status == 202
        _expect_saved(page)
        assert fake.uris(TARGET) == desired
        assert len(_writes(fake, cursor)) == 1
    finally:
        visit.close()


@pytest.mark.parametrize("outcome", ["accepted", "accepted-same-tab", "uncertain", "uncertain-sources-offline"])
def test_workshop_browser_save_fence_survives_lost_admission_reply(
    alice, fake, recovery_browser, outcome, record_property,
):
    accepted = outcome.startswith("accepted")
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
        admissions, posts = [], []

        def record_commit(request):
            if request.url == COMMIT and request.method == "POST":
                posts.append(request)

        def lose_reply(route):
            if accepted:
                actual = route.fetch()
                assert actual.status == 202
                operation_id = actual.json()["operation_id"]
                admitted = alice.wait_operation(actual.headers["location"], operation_id)
                assert admitted["state"] == "succeeded"
                admissions.append(operation_id)
            route.fulfill(status=502, content_type="text/plain", body="Harness dropped the admission reply")

        page.on("request", record_commit)
        page.route(COMMIT, lose_reply, times=1)
        with page.expect_response(lambda response: response.url == COMMIT, timeout=60000) as reply:
            _review_and_send(page)
        assert reply.value.status == 502
        if outcome == "accepted-same-tab":
            close_tool(page)
        else:
            page.close()
            page = visit.context.new_page()
            page.on("request", record_commit)
            if outcome == "uncertain-sources-offline":
                page.route("**/raid-status", lambda route: route.fulfill(status=503, json={
                    "success": False,
                    "category": "error",
                    "error_code": "fixture_source_unavailable",
                    "message": "Source evidence is temporarily unavailable.",
                }))
            page.goto(WORKSHOP)
        check = page.get_by_role("button", name="Check save status", exact=True)
        expect(check).to_be_visible()
        expect(page.get_by_role("button", name="Resume draft", exact=True)).to_have_count(0)
        check.click()
        if outcome == "uncertain-sources-offline":
            expect(page.get_by_role("link", name="Open Activity", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="Reload Workshop", exact=True)).to_be_visible()
            expect(page.get_by_text("The earlier submission remains uncertain.", exact=False)).to_be_visible()
            record_property("fake_spotify_write_attempts", len(_writes(fake, cursor)))
            assert len(posts) == 1
            assert not _writes(fake, cursor)
            return
        if accepted:
            panel = _open_preferences(page)
            expect(panel.get_by_text("Browser recovery is on for this sign-in.", exact=True)).to_be_visible()
            close_tool(page)
            assert len(admissions) == len(posts) == 1
            assert fake.uris(TARGET) == desired
            observed = len(_writes(fake, cursor))
            assert observed == 1
            _move_last_to_front(page)
            expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
            next_order = _uris(page)
            _save_and_wait(page)
            assert fake.uris(TARGET) == next_order and len(_writes(fake, cursor)) == len(posts) == 2
        else:
            expect(page.get_by_text("The earlier submission remains uncertain.", exact=False)).to_be_visible()
            expect(page.get_by_role("button", name="Delete now", exact=True)).to_have_count(0)
            assert fake.uris(TARGET) == baseline
            assert not _writes(fake, cursor)
            _move_last_to_front(page)
            _review_and_send(page)
            expect(_panel(page).get_by_text("This save was not sent.", exact=False)).to_be_visible()
            assert len(posts) == 1
            close_tool(page)
            # A distinct target-only edit can use the ordinary provider preflight.
            _move(page, draft_rows(page).first, 2)
            unrelated = _uris(page)
            assert unrelated != desired and unrelated != baseline
            _save_and_wait(page)
            assert fake.uris(TARGET) == unrelated and len(_writes(fake, cursor)) == 1 and len(posts) == 2
        record_property("fake_spotify_write_attempts", len(_writes(fake, cursor)))
    finally:
        visit.close()


@pytest.mark.parametrize("hide_during_reply", [False, True], ids=["visible", "suspended"])
def test_workshop_confirmed_refusal_preserves_the_current_browser_draft(
    fake, recovery_browser, hide_during_reply,
):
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

        def refuse_before_admission(route):
            if hide_during_reply:
                page.evaluate("""() => {
                    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
                    document.dispatchEvent(new Event('visibilitychange'));
                }""")
            route.fulfill(status=400, json={
                "success": False,
                "category": "error",
                "error_code": "fixture_refused",
                "message": "The harness refused this request before any write.",
            })

        page.route(COMMIT, refuse_before_admission, times=1)
        with page.expect_response(lambda response: response.url == COMMIT) as declined:
            _review_and_send(page)
        assert declined.value.status == 400
        expect(_panel(page).get_by_text("The harness refused this request", exact=False).first).to_be_visible()
        if hide_during_reply:
            page.evaluate("""() => {
                delete document.visibilityState;
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
        close_tool(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        assert _uris(page) == desired and fake.uris(TARGET) == unchanged

        _save_and_wait(page)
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
        # Moving the track leaves its actions open. The shared removal gesture opens them from closed.
        actions = draft_rows(page).first.locator("[data-row-actions]")
        expect(actions).to_have_attribute("aria-expanded", "true")
        actions.click()
        _remove_and_archive(page)
        expect(page.get_by_text("Earlier draft kept on this browser.", exact=False)).to_be_visible()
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
        assert not _writes(fake, cursor)
    finally:
        visit.close()


def test_workshop_terminal_no_write_keeps_browser_draft(alice, fake, recovery_browser):
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        _enable_recovery(page)
        baseline = fake.uris(TARGET)
        _move_last_to_front(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        desired = _uris(page)
        newer = baseline[1:] + baseline[:1]
        assert newer != desired

        def change_spotify_after_review(route):
            alice.write(f"/workshop/{TARGET}/commit", json={
                "baseline_track_uris": baseline, "track_uris": newer,
            })
            accepted = route.fetch()
            assert accepted.status == 202
            operation = alice.wait_operation(accepted.headers["location"], accepted.json()["operation_id"])
            assert operation["state"] == "failed"
            assert operation["result"]["target_status"] == "not_written"
            assert operation["result"]["confirmed_batches"] == 0
            route.fulfill(response=accepted)

        page.route(COMMIT, change_spotify_after_review, times=1)
        cursor = len(fake.calls())
        with page.expect_response(lambda response: response.url == COMMIT, timeout=60000):
            _review_and_send(page)
        refusal = _panel(page).get_by_text("Spotify changed since this draft was loaded.", exact=False).first
        expect(refusal).to_be_visible()
        close_tool(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        assert _uris(page) == desired and fake.uris(TARGET) == newer
        assert len(_writes(fake, cursor)) == 1
        _review(page)
    finally:
        visit.close()


def test_workshop_delays_edits_until_recovery_authority_is_verified(fake, recovery_browser):
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        _enable_recovery(page)
        page.close()
        page = visit.context.new_page()
        reads, held = [], []

        def delay_recovery_session(route):
            reads.append(route)
            if len(reads) == 2:
                held.append(route)
            else:
                route.continue_()

        page.route("**/api/session", delay_recovery_session)
        page.goto(WORKSHOP)
        select = page.get_by_role("button", name="Select tracks", exact=True)
        expect(select).to_be_disabled()
        assert len(held) == 1
        baseline, cursor = fake.uris(TARGET), len(fake.calls())
        assert _uris(page) == baseline
        held.pop().continue_()
        expect(select).to_be_enabled()
        _move_last_to_front(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        assert _uris(page) == baseline[-1:] + baseline[:-1]
        assert not _writes(fake, cursor)
    finally:
        visit.close()


def test_workshop_switch_keeps_a_covered_browser_draft(fake, recovery_browser, record_property):
    visit = Visit(recovery_browser, "desktop")
    try:
        visit.log_in()
        page = visit.page
        page.goto(WORKSHOP)
        _enable_recovery(page)
        baseline, cursor = fake.uris(TARGET), len(fake.calls())
        _move_last_to_front(page)
        expect(page.get_by_text("Draft kept on this browser for 7 days.", exact=True)).to_be_visible()
        desired = _uris(page)
        page.get_by_role("button", name="Switch playlist", exact=True).click()
        page.locator(f".sh-picker-choice a[href='/workshop/{OTHER_PLAYLIST}']").click()
        expect(page).to_have_url(f"{APP}/workshop/{OTHER_PLAYLIST}")

        page.go_back()
        expect(page).to_have_url(WORKSHOP)
        resume = page.get_by_role("button", name="Resume draft", exact=True)
        expect(resume).to_be_enabled()
        assert _uris(page) == baseline
        with page.expect_response(lambda response: response.url == APP + CURRENT):
            resume.click()
        expect(draft_rows(page).first.locator("[data-row-actions]")).to_be_focused()
        assert _uris(page) == desired and fake.uris(TARGET) == baseline
        record_property("fake_spotify_write_attempts", len(_writes(fake, cursor)))
        assert not _writes(fake, cursor)
    finally:
        visit.close()
