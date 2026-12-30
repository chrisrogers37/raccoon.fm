"""Release checks with a large collection: many playlists, similar names, and 555 songs with repeats.

Each journey runs in a desktop and a phone-sized window against the fake
Spotify, with the made-up collection in large_collection.py. The journey report
(tests/journey_report.py) lists what ran. Whatever happens on screen, each
journey ends by comparing every playlist on Spotify with what the listener
reviewed, down to the copy of each repeated song.

Outside normal discovery, so that it has its own CI job. Run it by path:

    scripts/harness.sh e2e tests/e2e/large_collection_gate.py --fail-on-skip
"""

import re
from collections import Counter
from typing import NamedTuple

import pytest
from playwright.sync_api import expect

from tests.e2e import large_collection
from tests.e2e.conftest import APP, wait_for_queued_operations
from tests.e2e.large_collection import LONG, NAME, OTHER, SHORT, SONGS
from tests.e2e.test_compatibility_and_dialogs import _choose_shuffle, _library_row
from tests.e2e.test_compatibility_and_dialogs import open_session as open_session
from tests.e2e.test_direct_live_actions import direct_browser as direct_browser
from tests.e2e.test_playlist_workspace import _no_sideways_scroll, _scroll_settled, _shown
from tests.e2e.workshop_actions import active_panel, close_tool, draft_rows, open_tool, remove_draft_row
from tests.journey_report import KnownFailure, NotRefused, NotSaved, WrongTracks

ISSUES = "https://github.com/chrisrogers37/raccoon.fm/issues"
SEARCH = NAME.lower()
# A save of all 555 songs takes about 10 seconds here.
SAVE_TIMEOUT = 90_000
# How far a row may shift on screen and still be where the listener left it: about one phone row.
SAME_PLACE = 90


class Screen(NamedTuple):
    name: str
    width: int
    height: int

    def __str__(self):
        return f"{self.name}, {self.width} × {self.height}"


@pytest.fixture(params=[Screen("Desktop", 1440, 900), Screen("Phone-sized", 360, 800)], ids=lambda s: s.name)
def screen(request):
    return request.param


def journey(title, *, known=None):
    """A journey for the report. ``known`` is the issue for a check that fails today, and must until it is fixed."""
    marks = [pytest.mark.journey(title)]
    if known:
        marks.append(pytest.mark.xfail(raises=KnownFailure, strict=True, reason=f"{ISSUES}/{known}"))

    def mark(test):
        for each in marks:
            test = each(test)
        return test

    return mark


def rows_of(playlist):
    """A playlist's rows as (song, date added): two copies of a song differ only in the date."""
    return list(zip(playlist["uris"], playlist["added_at"], strict=True))


class Journey:
    """A listener with the large collection, and what Spotify may hold when they finish."""

    def __init__(self, fake, session, record_property):
        self.fake, self.session, self.page = fake, session, session.page
        self.record = record_property
        self.before = self.on_spotify()
        self.reviewed = None  # (playlist ID, rows) once the listener has confirmed a change
        long = self.before[LONG]["uris"]
        self.editable = [
            playlist for playlist in self.before.values()
            if large_collection.OWNER in (playlist["owner"], *playlist["collaborators"])
        ]
        assert len(long) == SONGS and len(set(long)) < SONGS
        self.record("size", f"{len(self.editable)} playlists; {len(long)} songs, {len(long) - len(set(long))} repeats")

    # What Spotify holds

    def on_spotify(self):
        return {playlist["id"]: playlist for playlist in self.fake.playlists(dates=True)}

    def writes(self):
        """Requests that could change a playlist."""
        return [call for call in self.fake.calls() if "attempt_id" in call]

    def spotify_has(self, playlist_id, rows):
        """The playlist holds exactly these rows. A date of None is one Spotify gave when it was saved."""
        now, was = rows_of(self.on_spotify()[playlist_id]), {date for _, date in rows_of(self.before[playlist_id])}
        return len(now) == len(rows) and all(
            uri == wanted and (added not in was if date is None else added == date)
            for (uri, added), (wanted, date) in zip(now, rows)
        )

    def check_spotify(self):
        """Nothing changed on Spotify except the reviewed playlist, if the save got that far."""
        now = self.on_spotify()
        if now.keys() != self.before.keys():
            raise WrongTracks("a playlist was added or removed")
        for playlist_id, playlist in self.before.items():
            if now[playlist_id] == playlist:
                continue
            if self.reviewed and self.reviewed[0] == playlist_id and self.spotify_has(*self.reviewed):
                continue
            raise WrongTracks(f"{playlist['name']!r} ({playlist_id}) is not what the listener reviewed")

    def confirm(self, button, playlist_id, rows, *, confirmation=r"^Saved to Spotify$"):
        """Confirm a reviewed change once, and require Spotify to hold exactly these rows after it."""
        self.reviewed = (playlist_id, rows)
        button.click()
        panel = active_panel(self.page)
        try:
            expect(panel.get_by_text(re.compile(confirmation))).to_be_visible(timeout=SAVE_TIMEOUT)
        except AssertionError as error:
            if self.spotify_has(playlist_id, rows):
                raise  # saved, and the listener was not told
            raise NotSaved(panel.inner_text()) from error
        if not self.spotify_has(playlist_id, rows):
            raise WrongTracks("the app reports a save, but Spotify does not hold the reviewed order")

    def refused_safely(self):
        """The app declined a change it cannot make safely, before it sent Spotify any write."""
        if self.writes():
            raise WrongTracks("a refused change still wrote to Spotify")
        self.record("outcome", "Refused safely")

    # What the listener sees

    def place(self, target):
        """Where the target is on screen. It must be in view, clear of the header and the draft's footer."""
        _scroll_settled(self.page)
        box = target.bounding_box()
        header = self.page.get_by_role("navigation", name="Main navigation").bounding_box()
        footer = self.page.locator(".sh-workshop-draft-footer")
        bottom = footer.bounding_box()["y"] if footer.count() else self.page.viewport_size["height"]
        assert header["y"] + header["height"] <= box["y"] + 1 and box["y"] + box["height"] <= bottom + 1, (
            f"out of view: {box}, between {header} and {bottom}"
        )
        assert _no_sideways_scroll(self.page), "the page scrolls sideways"
        return box["y"]

    def same_place(self, target, earlier):
        now = self.place(target)
        assert abs(now - earlier) <= SAME_PLACE, f"moved on screen from {earlier} to {now}"

    def open_library(self):
        self.page.goto(f"{APP}/library", wait_until="networkidle")
        return _library_row(self.page, LONG)

    def open_long(self):
        self.page.goto(f"{APP}/workshop/{LONG}", wait_until="networkidle")
        expect(draft_rows(self.page)).to_have_count(SONGS)
        return _shown(self.page)

    def search_playlists(self):
        """Search Workshop's playlists for the shared name; the results."""
        self.page.get_by_label("Find a playlist").fill(SEARCH)
        found = self.page.locator(".sh-picker-choice")
        expect(found).to_have_count(sum(SEARCH in playlist["name"].lower() for playlist in self.editable))
        assert _no_sideways_scroll(self.page)
        return found

    def jump(self, position):
        """Go to a position with the find box, as a listener would rather than scroll; the row's Actions button."""
        find = self.page.get_by_role("searchbox", name="Find song, artist or # position")
        find.fill(f"#{position}")
        find.press("Enter")
        actions = draft_rows(self.page).nth(position - 1).locator("[data-row-actions]")
        expect(actions).to_be_focused()
        self.place(actions)
        return actions

    def move_group(self, positions, destination):
        """Select rows from where they are and move them together; the draft that should result."""
        page, shown = self.page, _shown(self.page)
        self.jump(positions[0]).press("Enter")
        page.locator("#workshop-selection").get_by_role("button", name="Select more", exact=True).click()
        for position in positions[1:]:
            draft_rows(page).nth(position - 1).get_by_role("checkbox").check()
        expect(page.get_by_role("button", name=f"Show {len(positions)} selected tracks")).to_be_visible()
        page.get_by_role("button", name="Move", exact=True).click()
        page.get_by_label("First final position").fill(str(destination))
        page.get_by_role("button", name="Apply move").click()
        moved = [shown[position - 1] for position in positions]
        draft = [row for row in shown if row not in moved]
        draft[destination - 1:destination - 1] = moved
        expect(draft_rows(page).nth(destination - 1)).to_have_attribute("data-occurrence", moved[0][0])
        assert _shown(page) == draft
        self.place(draft_rows(page).nth(destination - 1))
        return draft

    def review(self):
        """Open the draft's review; its panel."""
        self.page.get_by_role("button", name="Review changes", exact=True).click()
        panel = active_panel(self.page)
        expect(panel.get_by_role("heading", name="Review changes", exact=True)).to_be_visible()
        expect(self.save_button()).to_be_visible()
        return panel

    def save_button(self):
        return active_panel(self.page).get_by_role("button", name="Save to Spotify", exact=True)

    def ready_to_save(self, panel):
        """A review whose change the app should save."""
        if self.save_button().is_disabled():
            raise NotSaved(panel.inner_text())
        return self.save_button()


@pytest.fixture
def listener(fake, open_session, screen, record_property):
    fake.add_playlists(large_collection.playlists())
    session = open_session(screen.width, screen.height)
    walk = Journey(fake, session, record_property)
    yield walk
    wait_for_queued_operations()
    fake.wait_for_playlist_mutations()
    record_property("writes", len(walk.writes()))
    walk.check_spotify()


# Finding the right playlist


@journey("Find the 555-song playlist in Library among similar names, open it and come back to the same place")
def test_library_finds_the_playlist_and_keeps_the_place(listener):
    page = listener.page
    row = listener.open_library()
    listed = Counter(page.locator(".sh-library-row").evaluate_all("rows => rows.map(row => row.dataset.playlistId)"))
    assert {listed[playlist["id"]] for playlist in listener.editable} == {1}, "Library must list every playlist once"
    # Three playlists share the exact name, so the number of songs has to tell them apart.
    for playlist_id in (LONG, SHORT, OTHER):
        songs = len(listener.before[playlist_id]["uris"])
        expect(_library_row(page, playlist_id).get_by_text(f"{songs} tracks")).to_be_visible()
    link = row.get_by_role("link", name=re.compile(r"^Open playlist"))
    link.scroll_into_view_if_needed()
    left_at = listener.place(link)
    link.click()
    expect(draft_rows(page)).to_have_count(SONGS)
    page.go_back()
    expect(link).to_be_visible()
    listener.same_place(link, left_at)
    listener.session.assert_clean()


@journey("Find it by name in Workshop, tell the three identical names apart and switch between them")
def test_workshop_search_tells_identical_names_apart(listener):
    page = listener.page
    page.goto(f"{APP}/workshop", wait_until="networkidle")

    def choose(playlist_id):
        found = listener.search_playlists()
        same_name = [text for text in found.all_inner_texts() if text.splitlines()[0] == NAME]
        cues = [re.search(r"ID ending (\w+)", text)[1] for text in same_name]
        assert len(cues) == len(set(cues)) == 3, same_name
        songs = len(listener.before[playlist_id]["uris"])
        found.filter(has_text=f"{songs} tracks").filter(has_text="ID ending").get_by_role("link").first.click()
        page.wait_for_url(f"{APP}/workshop/{playlist_id}")
        expect(draft_rows(page)).to_have_count(songs)

    choose(LONG)
    page.get_by_role("button", name="Switch playlist").click()
    choose(SHORT)
    listener.session.assert_clean()


@journey("Open the wrong playlist from a Workshop search and go back to the same results")
def test_back_returns_to_the_workshop_search(listener):
    page = listener.page
    search = page.get_by_label("Find a playlist")

    def open_from_the_menu():
        menu = page.get_by_role("navigation", name="Main navigation")
        if menu.locator("summary").is_visible():
            menu.locator("summary").click()
        menu.get_by_role("link", name="Workshop", exact=True).click()
        expect(search).to_have_value("")

    listener.open_library()
    open_from_the_menu()
    found = listener.search_playlists()
    results = found.count()
    link = found.filter(has_text="ID ending").get_by_role("link").first
    link.scroll_into_view_if_needed()
    left_at = listener.place(link)
    link.click()
    for _ in range(2):
        expect(draft_rows(page).first).to_be_visible()
        page.go_back()
        expect(search).to_have_value(SEARCH)
        expect(found).to_have_count(results)
        listener.same_place(link, left_at)
        page.go_forward()
    expect(draft_rows(page).first).to_be_visible()
    open_from_the_menu()
    expect(found).to_have_count(len(listener.editable))
    # Past the playlist, straight from one search to the other.
    page.evaluate("history.go(-2)")
    expect(search).to_have_value(SEARCH)
    expect(found).to_have_count(results)
    listener.session.assert_clean()


@journey("Choose which of three identically named playlists a new routine is for")
def test_routine_setup_tells_identical_names_apart(listener):
    page = listener.page
    page.goto(f"{APP}/routines", wait_until="networkidle")
    choice = page.get_by_role("region", name="Create a routine").get_by_label("Playlist")
    choice.select_option(LONG)
    assert _no_sideways_scroll(page)
    labels = [choice.locator(f'option[value="{playlist_id}"]').inner_text() for playlist_id in (LONG, SHORT, OTHER)]
    listener.session.assert_clean()
    assert len(set(labels)) == 3 and all(NAME in label for label in labels), labels


# Working near the beginning, middle and end


@journey("Move a repeated song near the {place} of 555, review it and come back to the same place")
@pytest.mark.parametrize("place,start,end", [("beginning", 3, 8), ("middle", 279, 270), ("end", 555, 548)],
                         ids=["beginning", "middle", "end"])
def test_a_move_and_its_review_keep_the_place(listener, place, start, end):
    page = listener.page
    shown = listener.open_long()
    key, uri = shown[start - 1]
    assert [song for _, song in shown].count(uri) > 1
    listener.jump(start).press("Enter")
    position = page.locator("#workshop-selection").get_by_label("Move to position", exact=True)
    position.fill(str(end))
    position.press("Enter")
    expect(draft_rows(page).nth(end - 1)).to_have_attribute("data-occurrence", key)
    draft = [row for row in shown if row[0] != key]
    draft.insert(end - 1, [key, uri])
    assert _shown(page) == draft
    row = draft_rows(page).nth(end - 1)
    left_at = listener.place(row)
    panel = listener.review()
    expect(panel.get_by_text("1 song moved", exact=True)).to_be_visible()
    expect(panel.get_by_text(f"#{start} → #{end}")).to_be_visible()
    listener.ready_to_save(panel)
    close_tool(page)
    listener.same_place(row, left_at)
    expect(row.locator("[data-row-actions]")).to_be_focused()
    assert _shown(page) == draft
    assert listener.writes() == []
    listener.session.assert_clean()


@journey("Preview removing the second copy of the opening song, undo, redo and review without saving")
def test_overview_removes_only_the_inspected_copy_from_the_draft(listener):
    page = listener.page
    shown = listener.open_long()
    copies = [i for i, (_, uri) in enumerate(shown) if uri == shown[0][1]]
    second = copies[1]
    draft = shown[:second] + shown[second + 1:]
    open_tool(page, "Playlist overview")
    panel = active_panel(page)
    panel.get_by_role("button", name=re.compile(r"^Repeated songs · ")).click()
    panel.get_by_role("button", name=re.compile(r" · First at #1$")).click()
    panel.get_by_role("button", name="Next track", exact=True).click()
    expect(panel.get_by_role("button", name=f"Show track #{second + 1} in draft")).to_be_visible()
    panel.get_by_role("button", name="Preview removal", exact=True).click()
    dialog = page.get_by_role("dialog", name="Remove 1 track?", exact=True)
    expect(dialog.get_by_role("listitem")).to_contain_text(f"#{second + 1} ·")
    expect(dialog).to_contain_text(f"reset added dates for all {SONGS - 1} remaining tracks")
    assert _shown(page) == shown
    dialog.get_by_role("button", name="Remove from draft", exact=True).click()
    expect(draft_rows(page)).to_have_count(SONGS - 1)
    first = draft_rows(page).first.locator("[data-row-actions]")
    expect(first).to_be_focused()
    listener.place(first)
    assert _shown(page) == draft
    page.get_by_role("button", name="Undo removal", exact=True).click()
    assert _shown(page) == shown
    page.get_by_role("button", name="Redo removal", exact=True).click()
    assert _shown(page) == draft
    review = listener.review()
    expect(review.get_by_text("1 removed", exact=True)).to_be_visible()
    expect(review.get_by_text(f"Removed from #{second + 1}")).to_be_visible()
    expect(review.get_by_text(f"new added dates to all {SONGS - 1} entries")).to_be_visible()
    listener.ready_to_save(review)
    assert listener.writes() == []
    listener.session.assert_clean()


# Saving a large edit


GROUP, GROUP_TO = (540, 543, 555), 10


@journey("Move three songs together from the end of 555 to the front and save")
def test_a_group_move_saves_exactly_the_reviewed_copies(listener):
    page = listener.page
    shown = listener.open_long()
    was = dict(zip((key for key, _ in shown), rows_of(listener.before[LONG]), strict=True))
    draft = listener.move_group(GROUP, GROUP_TO)
    panel = listener.review()
    # A move keeps each copy's own date, which is what proves that the right copies moved.
    listener.confirm(listener.ready_to_save(panel), LONG, [was[key] for key, _ in draft])
    close_tool(page)
    expect(page.get_by_text("No unsaved changes", exact=True)).to_be_visible()
    assert [uri for _, uri in _shown(page)] == [uri for _, uri in draft]
    listener.session.assert_clean()


@journey("See in the review which three songs that move is about")
def test_the_review_of_a_group_move_names_the_moved_songs(listener):
    listener.open_long()
    listener.move_group(GROUP, GROUP_TO)
    panel = listener.review()
    expect(panel.get_by_text(f"{len(GROUP)} songs moved", exact=True)).to_be_visible()
    for place, start in enumerate(GROUP):
        expect(panel.get_by_text(f"#{start} → #{GROUP_TO + place}")).to_be_visible()
    listener.session.assert_clean()


@journey("Remove one copy of a repeated song from the end of 555 and save")
def test_removing_one_copy_keeps_the_others(listener):
    page = listener.page
    shown = listener.open_long()
    uris = [uri for _, uri in shown]
    assert uris.count(uris[-1]) == 3
    listener.jump(SONGS)
    remove_draft_row(page, SONGS - 1)
    listener.place(draft_rows(page).last)
    panel = listener.review()
    expect(panel.get_by_text("1 removed", exact=True)).to_be_visible()
    expect(panel.get_by_text(f"Removed from #{SONGS}")).to_be_visible()
    expect(panel.get_by_text(f"new added dates to all {SONGS - 1} entries")).to_be_visible()
    listener.confirm(listener.ready_to_save(panel), LONG, [(uri, None) for uri in uris[:-1]])
    close_tool(page)
    expect(draft_rows(page)).to_have_count(SONGS - 1)
    listener.session.assert_clean()


@journey("Shuffle one of three identically named playlists from deep in Library")
def test_a_library_shuffle_changes_only_the_reviewed_playlist(listener):
    page = listener.page
    listener.open_library()
    row = _choose_shuffle(page, OTHER)
    shuffle = row.get_by_role("button", name=re.compile(r"^Shuffle now"))
    shuffle.scroll_into_view_if_needed()
    listener.place(shuffle)
    shuffle.click()
    panel = active_panel(page)
    run = panel.get_by_role("button", name="Run shuffle", exact=True)
    expect(run).to_be_visible()
    panel.get_by_text("Exact order by current position", exact=True).click()
    order = [int(position) for position in panel.locator("details[open] > p").inner_text().split(", ")]
    was = rows_of(listener.before[OTHER])
    assert sorted(order) == list(range(1, len(was) + 1)) != order
    listener.confirm(run, OTHER, [was[position - 1] for position in order], confirmation=r"^Playlist saved to Spotify!")
    close_tool(page)
    expect(shuffle).to_be_focused()
    listener.place(shuffle)
    listener.session.assert_clean()


# Changes the app cannot make safely


@journey("Try to save a full shuffle of 555 songs with repeats, then undo it")
def test_workshop_refuses_a_full_shuffle_and_keeps_the_draft(listener):
    page = listener.page
    shown = listener.open_long()
    open_tool(page, "Shuffle options")
    active_panel(page).get_by_role("button", name="Preview shuffle", exact=True).click()
    undo = page.get_by_role("button", name="Undo shuffle", exact=True)
    expect(undo).to_be_visible()
    if active_panel(page).count():  # a phone closes the panel to show the preview
        close_tool(page)
    draft = _shown(page)
    assert draft != shown and sorted(draft) == sorted(shown)
    panel = listener.review()
    try:
        expect(listener.save_button()).to_be_disabled()
    except AssertionError as error:
        raise NotRefused(panel.inner_text()) from error
    expect(panel.get_by_text("This reorder needs too many Spotify requests to save safely.")).to_be_visible()
    close_tool(page)
    assert _shown(page) == draft
    undo.click()
    expect(page.get_by_text("No unsaved changes", exact=True)).to_be_visible()
    assert _shown(page) == shown
    listener.refused_safely()
    listener.session.assert_clean()


@journey("Try to shuffle 555 songs with repeats from Library, then return to the same place")
def test_library_refuses_a_full_shuffle_and_keeps_the_place(listener):
    page = listener.page
    row = listener.open_library()
    _choose_shuffle(page, LONG)
    shuffle = row.get_by_role("button", name=re.compile(r"^Shuffle now"))
    shuffle.scroll_into_view_if_needed()
    left_at = listener.place(shuffle)
    shuffle.click()
    panel = active_panel(page)
    refusal = panel.get_by_text("This shuffle needs too many moves. Try a smaller change.")
    run = panel.get_by_role("button", name="Run shuffle", exact=True)
    expect(refusal.or_(run).first).to_be_visible()
    if run.count():
        raise NotRefused(panel.inner_text())
    close_tool(page)
    expect(shuffle).to_be_focused()
    listener.same_place(shuffle, left_at)
    listener.refused_safely()
    # The refusal itself is a 409, which the browser logs.
    refusals = [problem for problem in listener.session.visit.problems if "409" in problem]
    assert len(refusals) == 2 and refusals == listener.session.visit.problems
