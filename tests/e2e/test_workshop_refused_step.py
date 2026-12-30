"""After a refused archive step the same playlist saves again, and the step stays listed."""

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import APP
from tests.e2e.test_workshop_source_recovery import (
    ARCHIVE,
    TARGET,
    RecoveryVisit,
    _pair,
    _remove_and_archive,
    _save,
    _save_review,
    _start,
    _ui,
)
from tests.e2e.test_workshop_source_recovery import recovery_browser as recovery_browser
from tests.e2e.workshop_actions import choose_remove_from_draft
from tests.paths import api_path


def _expect_listed(page):
    page.get_by_role("button", name="Review save results", exact=True).click()
    step = _ui()._panel(page).get_by_role("listitem").filter(has_text="Review Archive update")
    expect(step).to_contain_text(
        "Review the earlier attempt at adding 1 track to Morning Mix [Archive].", timeout=45000
    )
    _ui()._close_tool(page)


@pytest.mark.parametrize("changed", ["archive", "playlist"])
def test_playlist_saves_again_after_its_archive_step_was_refused(alice, fake, recovery_browser, changed):
    _pair(alice)
    original = fake.uris(TARGET)
    visit = RecoveryVisit(recovery_browser, "desktop")
    try:
        page = _start(visit)
        _remove_and_archive(page)
        _ui()._review(page)
        if changed == "archive":
            _save(alice, ARCHIVE, [], [original[5]])
        else:
            def move_a_song(route):
                now = fake.uris(TARGET)
                _save(alice, TARGET, now, [*now[1:], now[0]])
                route.continue_()

            page.route(APP + api_path(f"/playlist/{TARGET}/pair/archive"), move_a_song, times=1)
        _save_review(page)
        _expect_listed(page)
        assert visit.problems == []
    finally:
        visit.close()

    alice.ok("patch", f"/playlist/{TARGET}/pair", json={"auto_archive_on_remove": False})
    archive = fake.playlist(ARCHIVE)
    for left in (38, 37):
        visit = RecoveryVisit(recovery_browser, "desktop")
        try:
            page = visit.page
            visit.log_in()
            page.goto(f"{APP}/workshop/{TARGET}", wait_until="networkidle")
            expect(_ui()._rows(page)).to_have_count(left + 1)
            choose_remove_from_draft(page)
            page.get_by_role("dialog").get_by_role("button", name="Remove only", exact=True).click()
            expect(_ui()._rows(page)).to_have_count(left)
            draft = _ui()._uris(page)
            _ui()._review(page)
            _save_review(page)
            assert fake.uris(TARGET) == draft
            _expect_listed(page)
            assert visit.problems == []
        finally:
            visit.close()
    assert fake.playlist(ARCHIVE) == archive
