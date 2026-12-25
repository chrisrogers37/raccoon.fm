"""Real React Workshop drafts, keyboard actions and tools against the isolated Spotify provider."""

import json
import re
from collections import Counter
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import APP, pid
from tests.e2e.test_compatibility_and_dialogs import SIZES
from tests.e2e.test_compatibility_and_dialogs import open_session as open_session
from tests.e2e.test_direct_live_actions import direct_browser as direct_browser
from tests.e2e.workshop_actions import active_panel as _panel
from tests.e2e.workshop_actions import close_tool as _close_tool
from tests.e2e.workshop_actions import draft_rows as _rows
from tests.e2e.workshop_actions import open_tool as _open_tool
from tests.e2e.workshop_actions import remove_draft_row as _remove_row
from tests.paths import api_path

MORNING_MIX = pid("alice-morning-mix")
ON_REPEAT = pid("alice-on-repeat")
LONG_HAUL = pid("alice-long-haul")
WORKSHOP = f"{APP}/workshop/{MORNING_MIX}"
QUERY = "signal"
DRAFT_NAME = "Weekday order"


def _commit(playlist_id):
    return api_path(f"/workshop/{playlist_id}/commit")


def _shown(page):
    """Read actual occurrence identities and Spotify links from the rendered draft."""
    return _rows(page).evaluate_all("""rows => rows.map(row => [row.dataset.occurrence,
        'spotify:track:' + new URL(row.querySelector('a[href*="open.spotify.com/track/"]').href)
            .pathname.split('/').at(-1)])""")


def _uris(page):
    return [uri for _, uri in _shown(page)]


def _no_sideways_scroll(page):
    return page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def _open_inbox(page):
    _open_tool(page, "Inbox")


def _preview(page):
    _open_tool(page, "Shuffle options")
    with page.expect_response(lambda response: urlsplit(response.url).path.endswith("/preview-shuffle")):
        _panel(page).get_by_role("button", name="Preview shuffle", exact=True).click()
    expect(page.get_by_text("Draft changes are local until you review and save.", exact=True).first).to_be_attached()
    _close_tool(page)


def _review(page):
    page.get_by_role("button", name="Review changes", exact=True).click()
    expect(_panel(page).get_by_role("heading", name="Review changes", exact=True)).to_be_visible()
    expect(_panel(page).get_by_role("button", name="Save to Spotify", exact=True)).to_be_visible()
    return _panel(page).inner_text()


def _save_to_spotify(page, playlist_id=MORNING_MIX):
    with page.expect_response(
        lambda response: urlsplit(response.url).path == _commit(playlist_id) and response.request.method == "POST"
    ) as pending:
        _panel(page).get_by_role("button", name="Save to Spotify", exact=True).dblclick()
    response = pending.value
    assert response.status == 202, response.text()
    accepted = response.json()
    assert accepted["operation"]["id"] == accepted["operation_id"]
    expect(
        page.get_by_role("region", name="Retained operation").get_by_text("Playlist saved to Spotify!", exact=True)
    ).to_be_visible(timeout=45000)
    return accepted


def _scroll_settled(page):
    page.evaluate("""() => new Promise(resolve => {
        let last = -1, still = 0;
        const tick = () => { still = window.scrollY === last ? still + 1 : 0; last = window.scrollY;
            if (still >= 10) resolve(); else requestAnimationFrame(tick); };
        requestAnimationFrame(tick);
    })""")


def _scroll_to(page, where):
    page.evaluate(
        """where => window.scrollTo({
        top: where === 'top' ? 0 : document.documentElement.scrollHeight,
        behavior: 'instant'})""",
        where,
    )
    _scroll_settled(page)


def _clear_of_footer(page, control):
    box = control.bounding_box()
    footer = page.locator(".sh-workshop-draft-footer").bounding_box()
    assert 0 <= footer["y"] < page.viewport_size["height"]
    assert 0 <= box["y"] and box["y"] + box["height"] <= footer["y"] + 1, (box, footer)


@pytest.mark.parametrize("width,height", SIZES)
def test_morning_mix_previews_keeps_options_adds_a_track_and_saves_once_after_review(fake, open_session, width, height):
    unchanged = fake.playlist(MORNING_MIX)
    before = unchanged["uris"]
    s = open_session(width, height)
    page = s.page
    page.goto(WORKSHOP, wait_until="networkidle")
    assert _uris(page) == before
    _preview(page)
    previewed = _uris(page)
    assert previewed != before and Counter(previewed) == Counter(before)
    assert len(s.writes("POST", api_path(f"/workshop/{MORNING_MIX}/preview-shuffle"))) == 1
    _open_tool(page, "Shuffle options")
    expect(page.get_by_label("Shuffle algorithm", exact=True)).to_have_value("BasicShuffle")
    page.get_by_label("Number of tracks to keep at start", exact=True).fill("3")
    _close_tool(page)
    _open_tool(page, "Shuffle options")
    expect(page.get_by_label("Number of tracks to keep at start", exact=True)).to_have_value("3")
    _close_tool(page)

    _open_tool(page, "Add tracks")
    page.get_by_role("searchbox", name="Track, artist or album", exact=True).fill(QUERY)
    page.get_by_role("button", name="Search tracks", exact=True).click()
    results = _panel(page).locator(".sh-tools-track")
    expect(results).to_have_count(10)
    expect(results.get_by_role("button", name="Already in draft", exact=True)).to_have_count(10)
    page.get_by_role("button", name="Load more tracks", exact=True).click()
    expect(results).to_have_count(20)
    assert [json.loads(body)["offset"] for body in s.writes("POST", api_path("/workshop/search"))] == [0, 10]
    result = results.nth(10)
    added = (
        "spotify:track:"
        + urlsplit(result.locator('a[href*="open.spotify.com/track/"]').first.get_attribute("href")).path.split("/")[-1]
    )
    button = result.get_by_role("button", name="Add to draft", exact=True)
    button.focus()
    page.keyboard.press("Enter")
    expect(result.get_by_role("button", name="Already in draft", exact=True)).to_have_attribute("aria-disabled", "true")
    assert _uris(page) == previewed + [added]
    _close_tool(page)
    _open_inbox(page)
    expect(_panel(page).get_by_text("No pending tracks.", exact=False)).to_be_visible()
    _close_tool(page)
    draft = _uris(page)
    assert fake.playlist(MORNING_MIX) == unchanged and s.writes("POST", _commit(MORNING_MIX)) == []
    summary = _review(page)
    assert "added" in summary and "View full orders" in summary
    _close_tool(page)
    assert _uris(page) == draft and fake.playlist(MORNING_MIX) == unchanged
    _review(page)
    _save_to_spotify(page)
    assert fake.uris(MORNING_MIX) == draft
    commits = s.writes("POST", _commit(MORNING_MIX))
    assert len(commits) == 1 and json.loads(commits[0])["track_uris"] == draft
    assert _no_sideways_scroll(page)
    s.assert_clean()


def _settle(page):
    page.evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


@pytest.mark.parametrize("playlist", [ON_REPEAT, LONG_HAUL])
def test_group_move_and_undo_keep_exact_copies_local(fake, open_session, playlist):
    unchanged = fake.playlist(playlist)
    s = open_session(375, 812)
    page = s.page
    page.goto(f"{APP}/workshop/{playlist}", wait_until="networkidle")
    before = _shown(page)
    page.get_by_role("button", name="Select tracks", exact=True).click()
    for index in (2, 0):
        _rows(page).nth(index).get_by_role("checkbox").check()
    page.get_by_role("button", name="Move", exact=True).click()
    page.get_by_label("First final position").fill("4")
    page.get_by_role("button", name="Apply move").click()
    expected = [row for i, row in enumerate(before) if i not in (0, 2)]
    expected[3:3] = [before[0], before[2]]
    assert _shown(page) == expected
    page.get_by_role("button", name="Undo move", exact=True).click()
    assert _shown(page) == before
    for index in (0, 2):
        expect(_rows(page).nth(index).get_by_role("checkbox")).to_be_checked()
    assert not s.writes("POST", _commit(playlist))
    assert fake.playlist(playlist) == unchanged
    s.assert_clean()


@pytest.mark.parametrize("width,height", SIZES)
def test_a_sequence_of_edits_steps_back_and_forward_then_saves_the_order_on_screen(fake, open_session, width, height):
    unchanged = fake.playlist(ON_REPEAT)
    s = open_session(width, height)
    page = s.page
    page.goto(f"{APP}/workshop/{ON_REPEAT}", wait_until="networkidle")
    states = [_shown(page)]
    _rows(page).nth(1).get_by_role("button", name=re.compile("^Actions for ")).click()
    page.locator("#workshop-selection").get_by_role("button", name="Move down", exact=True).click()
    page.keyboard.press("Escape")
    states.append(_shown(page))
    for index in (4, 0):
        _remove_row(page, index)
        states.append(_shown(page))
    _preview(page)
    states.append(_shown(page))
    assert len({json.dumps(state) for state in states}) == 5

    for name, state in (("shuffle", 3), ("removal", 2), ("removal", 1)):
        page.get_by_role("button", name=f"Undo {name}", exact=True).click()
        assert _shown(page) == states[state]
    page.get_by_role("button", name="Edit history", exact=True).click()
    steps = _panel(page).get_by_role("listitem")
    expect(steps).to_have_count(5)
    expect(steps.nth(1)).to_contain_text("from #2 to #3")
    expect(steps.nth(1)).to_contain_text("Draft is here")
    expect(steps.nth(4)).to_contain_text("Undone")
    _close_tool(page)
    expect(page.get_by_role("button", name="Edit history", exact=True)).to_be_focused()

    # The keys leave the focus on a row that stays. When a step removes the row, the footer takes it.
    leaving, staying = (
        page.locator(f'[data-occurrence="{states[1][i][0]}"]').get_by_role("button", name=re.compile("^Actions for "))
        for i in (4, 0)
    )
    leaving.focus()
    page.keyboard.press("Control+Shift+Z")
    assert _shown(page) == states[2]
    expect(page.get_by_role("button", name="Redo removal", exact=True)).to_be_focused()
    staying.focus()
    for keys, state in (("Control+z", 1), ("Control+Shift+Z", 2)):
        page.keyboard.press(keys)
        assert _shown(page) == states[state]
        _settle(page)
        expect(staying).to_be_focused()
    assert not s.writes("POST", _commit(ON_REPEAT))
    assert fake.playlist(ON_REPEAT) == unchanged

    _review(page)
    _save_to_spotify(page, ON_REPEAT)
    assert fake.uris(ON_REPEAT) == [uri for _, uri in states[2]]
    assert len(s.writes("POST", _commit(ON_REPEAT))) == 1
    _close_tool(page)
    for name in (re.compile("^Undo "), re.compile("^Redo "), "Edit history"):
        expect(page.get_by_role("button", name=name)).to_have_count(0)
    s.assert_clean()


@pytest.mark.parametrize("width,height", SIZES)
def test_on_repeat_moves_and_removes_one_occurrence_by_keyboard(fake, open_session, width, height):
    unchanged = fake.playlist(ON_REPEAT)
    before = unchanged["uris"]
    assert len(before) == 10 and set(Counter(before).values()) == {2}
    s = open_session(width, height)
    page = s.page
    page.goto(f"{APP}/workshop/{ON_REPEAT}", wait_until="networkidle")
    start = _shown(page)
    key, uri = start[1]
    row = _rows(page).nth(1)
    row.get_by_role("button", name=re.compile("^Actions for ")).focus()
    page.keyboard.press("Enter")
    expect(page.locator("#workshop-selection").get_by_role("button", name="Move up", exact=True)).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.locator("#workshop-selection").get_by_role("button", name="Move down", exact=True)).to_be_focused()
    page.keyboard.press("Enter")
    row = page.locator(f'[data-occurrence="{key}"]')
    expect(_rows(page).nth(2)).to_have_attribute("data-occurrence", key)
    # A move settles in two steps after the rows change. The next frame hands focus back to the control that was used
    # (Move down), and a separate React task then resets the position field to the new position. Using the position
    # form before both have landed lets one take over mid-action: the reset rewrites the field between Playwright
    # selecting its text and typing, so the 1 follows the 3 and the row goes last. Two frames pass before each focus
    # check so it proves the handoff rather than the focus the keypress already left on the control.
    _settle(page)
    expect(page.locator("#workshop-selection").get_by_role("button", name="Move down", exact=True)).to_be_focused()
    expect(page.locator("#workshop-selection").get_by_label("Move to position", exact=True)).to_have_value("3")
    assert _shown(page)[2] == [key, uri]
    page.keyboard.press("Enter")
    expect(_rows(page).nth(3)).to_have_attribute("data-occurrence", key)
    _settle(page)
    expect(page.locator("#workshop-selection").get_by_role("button", name="Move down", exact=True)).to_be_focused()
    expect(page.locator("#workshop-selection").get_by_label("Move to position", exact=True)).to_have_value("4")
    page.locator("#workshop-selection").get_by_label("Move to position", exact=True).fill("1")
    page.locator("#workshop-selection").get_by_role("button", name="Move", exact=True).press("Enter")
    expect(_rows(page).nth(0)).to_have_attribute("data-occurrence", key)
    _settle(page)
    expect(page.locator("#workshop-selection").get_by_role("button", name="Move", exact=True)).to_be_focused()
    assert _shown(page)[0] == [key, uri]
    page.locator("#workshop-selection").get_by_role("button", name="Remove from draft", exact=True).click()
    expect(_rows(page)).to_have_count(9)
    assert key not in [value[0] for value in _shown(page)]
    assert Counter(_uris(page)) == Counter(before) - Counter([uri])
    draft = _uris(page)
    assert fake.playlist(ON_REPEAT) == unchanged
    _review(page)
    _save_to_spotify(page, ON_REPEAT)
    assert fake.uris(ON_REPEAT) == draft
    assert len(s.writes("POST", _commit(ON_REPEAT))) == 1
    s.assert_clean()


def test_long_haul_scrolls_with_the_page_and_its_last_row_clears_the_footer(fake, open_session):
    s = open_session(375, 812)
    page = s.page
    page.goto(f"{APP}/workshop/{LONG_HAUL}", wait_until="networkidle")
    expect(_rows(page)).to_have_count(250)
    button = _rows(page).last.get_by_role("button", name=re.compile("^Actions for "))
    button.scroll_into_view_if_needed()
    _scroll_settled(page)
    _clear_of_footer(page, button)
    assert _no_sideways_scroll(page)
    unchanged = fake.playlist(LONG_HAUL)
    _remove_row(page, 249)
    draft = unchanged["uris"][:-1]
    assert _uris(page) == draft
    assert fake.playlist(LONG_HAUL) == unchanged
    _review(page)
    _close_tool(page)
    expect(page.get_by_role("button", name="Review changes", exact=True)).to_be_focused()
    expect(_rows(page)).to_have_count(249)
    _review(page)
    _save_to_spotify(page, LONG_HAUL)
    assert fake.uris(LONG_HAUL) == draft
    s.assert_clean()


@pytest.mark.parametrize("width,height", SIZES)
def test_a_removal_that_moves_a_locked_track_is_refused_before_any_write(fake, open_session, width, height):
    before = fake.uris(MORNING_MIX)
    assert len(set(before)) == len(before)
    s = open_session(width, height)
    page = s.page
    page.goto(WORKSHOP, wait_until="networkidle")
    cursor = len(fake.calls())
    selection = page.locator("#workshop-selection")
    _rows(page).nth(2).get_by_role("button", name=re.compile("^Actions for ")).click()
    selection.get_by_role("button", name="Lock for 30 days", exact=True).click()
    expect(selection.get_by_role("button", name="Lock permanently", exact=True)).to_be_visible()
    _remove_row(page, 0)
    assert _uris(page) == before[1:]

    _review(page)
    reason = _panel(page).get_by_role("alert").filter(has_text="locked track")
    expect(reason).to_have_text(
        "This save cannot keep every locked track in place. "
        "Undo the change, or use Unlock all tracks now in Track locks."
    )
    expect(_panel(page).get_by_role("button", name="Save to Spotify", exact=True)).to_be_disabled()
    assert s.writes("POST", _commit(MORNING_MIX)) == []
    assert [call for call in fake.calls()[cursor:] if not call["operation"].startswith("GET ")] == []
    assert fake.uris(MORNING_MIX) == before
    _close_tool(page)
    assert _uris(page) == before[1:]

    # Removing a track below the lock leaves it in place, so the same lock allows the save.
    page.get_by_role("button", name="Undo removal", exact=True).click()
    expect(_rows(page)).to_have_count(len(before))
    _remove_row(page, 5)
    _review(page)
    expect(reason).to_have_count(0)
    _save_to_spotify(page)
    assert fake.uris(MORNING_MIX) == before[:5] + before[6:]
    assert len(s.writes("POST", _commit(MORNING_MIX))) == 1
    s.assert_clean()


@pytest.mark.parametrize("width,height", SIZES)
@pytest.mark.parametrize("kind,title", [("raids", "Source setup"), ("archive", "Archive setup")])
def test_setup_deep_links_open_their_task_and_return_focus_to_its_tool(fake, open_session, width, height, kind, title):
    unchanged = fake.playlist(MORNING_MIX)
    s = open_session(width, height)
    page = s.page
    page.goto(f"{WORKSHOP}?setup={kind}", wait_until="networkidle")
    expect(_panel(page).get_by_role("heading", name=title, exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.get_by_role("button", name="Playlist tools", exact=True)).to_be_focused()
    assert s.sent == [] and fake.playlist(MORNING_MIX) == unchanged
    s.assert_clean()


@pytest.mark.parametrize("width,height", SIZES)
def test_a_setup_step_closed_from_its_end_returns_to_its_tool_with_the_opener_in_view(
    fake, open_session, width, height
):
    s = open_session(width, height)
    page = s.page
    page.goto(WORKSHOP, wait_until="networkidle")
    _open_tool(page, "Archive")
    _panel(page).get_by_role("button", name="Archive setup", exact=True).click()
    expect(_panel(page).get_by_role("heading", name="Archive setup", exact=True)).to_be_visible()
    _panel(page).get_by_role("button", name="Refresh owned playlists", exact=True).scroll_into_view_if_needed()
    page.keyboard.press("Escape")
    expect(_panel(page).get_by_role("heading", name="Archive", exact=True)).to_be_visible()
    expect(_panel(page).get_by_role("button", name="Archive setup", exact=True)).to_be_focused()
    assert s.sent == []
    s.assert_clean()


@pytest.mark.parametrize("width,height", SIZES)
def test_saved_order_with_duplicates_reloads_the_selected_copies(fake, open_session, width, height):
    unchanged = fake.playlist(ON_REPEAT)
    s = open_session(width, height)
    page = s.page
    page.goto(f"{APP}/workshop/{ON_REPEAT}", wait_until="networkidle")
    before = _shown(page)
    _remove_row(page)
    assert _shown(page) == before[1:]
    saved = unchanged["uris"][1:]
    _open_tool(page, "Saved drafts")
    page.get_by_label("Draft name", exact=True).fill(DRAFT_NAME)
    page.get_by_role("button", name="Save named draft", exact=True).click()
    expect(_panel(page).get_by_role("heading", name=DRAFT_NAME, exact=True)).to_be_visible()
    # Saving a named copy leaves the Spotify draft dirty. Explicitly reset
    # the editor so a load must recover the saved occurrence identities.
    _close_tool(page)
    page.get_by_role("button", name="Discard draft changes", exact=True).click()
    page.get_by_role("dialog").get_by_role("button", name="Discard draft", exact=True).click()
    expect(_rows(page)).to_have_count(len(unchanged["uris"]))
    assert _uris(page) == unchanged["uris"]
    page.reload(wait_until="networkidle")
    _open_tool(page, "Saved drafts")
    with page.expect_response(lambda r: "/workshop/sessions/" in r.url and r.request.method == "GET") as response:
        page.get_by_role("button", name=f"Load {DRAFT_NAME}", exact=True).click()
    assert response.value.json()["session"]["occurrence_map"]["sources"] == list(range(1, 10))
    expect(_rows(page)).to_have_count(len(saved))
    assert _uris(page) == saved
    assert s.writes("POST", _commit(ON_REPEAT)) == [] and fake.playlist(ON_REPEAT) == unchanged
    s.assert_clean()


@pytest.mark.parametrize("width,height", SIZES)
def test_saved_draft_saves_loads_over_a_draft_after_asking_and_deletes_without_writing_spotify(
    fake, open_session, width, height
):
    unchanged = fake.playlist(MORNING_MIX)
    s = open_session(width, height)
    page = s.page
    page.goto(WORKSHOP, wait_until="networkidle")
    _remove_row(page)
    saved = unchanged["uris"][1:]
    assert _uris(page) == saved
    _open_tool(page, "Saved drafts")
    page.get_by_label("Draft name", exact=True).fill(DRAFT_NAME)
    page.get_by_role("button", name="Save named draft", exact=True).click()
    expect(_panel(page).get_by_role("heading", name=DRAFT_NAME, exact=True)).to_be_visible()
    _close_tool(page)
    _remove_row(page)
    _open_tool(page, "Saved drafts")
    page.get_by_role("button", name=f"Load {DRAFT_NAME}", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("Load saved draft?")
    dialog.get_by_role("button", name="Load saved draft", exact=True).click()
    expect(_rows(page)).to_have_count(len(saved))
    assert _uris(page) == saved
    page.get_by_role("button", name=f"Delete {DRAFT_NAME}", exact=True).click()
    page.get_by_role("dialog").get_by_role("button", name="Delete draft", exact=True).click()
    expect(_panel(page).get_by_role("heading", name=DRAFT_NAME, exact=True)).to_have_count(0)
    assert s.writes("POST", _commit(MORNING_MIX)) == [] and fake.playlist(MORNING_MIX) == unchanged
    s.assert_clean()


@pytest.mark.parametrize("width,height", SIZES)
def test_snapshot_view_lists_its_tracks_and_closes_without_writing(fake, open_session, width, height):
    unchanged = fake.playlist(MORNING_MIX)
    s = open_session(width, height)
    page = s.page
    page.goto(WORKSHOP, wait_until="networkidle")
    _open_tool(page, "Snapshots")
    page.get_by_role("button", name="Take snapshot", exact=True).click()
    page.get_by_label("Snapshot description", exact=True).fill("Original Morning Mix")
    page.get_by_role("button", name="Save snapshot", exact=True).click()
    card = _panel(page).locator("[data-snapshot-id]").first
    card.get_by_role("button", name="View tracks", exact=True).click()
    expect(card.locator(".sh-tools-snapshot-tracks li")).to_have_count(len(unchanged["uris"]))
    actual = card.locator(".sh-tools-snapshot-tracks li").all_text_contents()
    assert len(actual) == 40 and all(text.strip() for text in actual)
    card.get_by_role("button", name="Hide tracks", exact=True).click()
    expect(card.locator(".sh-tools-snapshot-tracks")).to_be_hidden()
    expect(card.get_by_role("button", name="View tracks", exact=True)).to_have_attribute("aria-expanded", "false")
    assert fake.playlist(MORNING_MIX) == unchanged and s.writes("POST", _commit(MORNING_MIX)) == []
    s.assert_clean()


@pytest.mark.parametrize("width,height", SIZES)
def test_leaving_a_previewed_draft_offers_review_discard_or_stay(fake, open_session, width, height):
    unchanged = fake.playlist(MORNING_MIX)
    s = open_session(width, height)
    page = s.page
    page.goto(WORKSHOP, wait_until="networkidle")
    _preview(page)
    draft = _uris(page)
    for _ in range(2):
        if page.locator(".sh-app-menu").is_visible() and page.locator(".sh-app-menu").get_attribute("open") is None:
            page.locator(".sh-app-menu summary").click()
        page.get_by_role("link", name="Settings", exact=True).click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("button", name="Review & save", exact=True)).to_be_visible()
        if _ == 0:
            dialog.get_by_role("button", name="Stay", exact=True).click()
            assert _uris(page) == draft
        else:
            dialog.get_by_role("button", name="Discard", exact=True).click()
    expect(page).to_have_url(re.compile(r"/settings$"))
    assert fake.playlist(MORNING_MIX) == unchanged and s.writes("POST", _commit(MORNING_MIX)) == []
    s.assert_clean()


def test_the_workshop_remembers_a_playlists_shuffle_method_and_returns_to_the_default(fake, open_session):
    unchanged = fake.playlist(MORNING_MIX)
    s = open_session(375, 812)
    page = s.page
    page.goto(WORKSHOP, wait_until="networkidle")
    before = _uris(page)
    method = page.get_by_label("Shuffle algorithm", exact=True)
    spacing = page.get_by_label("Minimum tracks between same artist", exact=True)
    _open_tool(page, "Shuffle options")
    expect(method).to_have_value("BasicShuffle")
    method.select_option("ArtistSpacingShuffle")
    spacing.fill("4")
    _panel(page).get_by_role("button", name="Remember for this playlist", exact=True).click()
    expect(_panel(page).get_by_role("button", name="Saved for this playlist", exact=True)).to_be_visible()
    _close_tool(page)

    page.reload(wait_until="networkidle")
    _open_tool(page, "Shuffle options")
    expect(method).to_have_value("ArtistSpacingShuffle")
    expect(spacing).to_have_value("4")
    _panel(page).get_by_role("button", name="Use my default", exact=True).click()
    expect(method).to_have_value("BasicShuffle")
    expect(method).to_be_focused()
    _close_tool(page)
    assert _uris(page) == before
    assert fake.playlist(MORNING_MIX) == unchanged and s.writes("POST", _commit(MORNING_MIX)) == []
    s.assert_clean()
