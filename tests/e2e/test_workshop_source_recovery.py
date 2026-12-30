"""Source finalizers observe actual fake Spotify state without replaying targets.

Run only through the canonical harness. Every playlist/account is fictional.
"""

import json
import time

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.e2e.conftest import APP, pid
from tests.e2e.test_pages import CHROMIUM_ARGS, CHROMIUM_SANDBOX, Visit
from tests.e2e.workshop_actions import choose_remove_from_draft
from tests.paths import api_path
from tests.routine_flow import add_playlist_source

TARGET = pid("alice-morning-mix")
ARCHIVE = pid("alice-morning-archive")
OTHER = pid("alice-old-faithful")
RAID_SOURCE = pid("bob-finds")


def _pair(alice, archive=ARCHIVE):
    alice.write(
        f"/playlist/{TARGET}/pair",
        json={
            "archive_playlist_id": archive,
            "archive_playlist_name": "Browser-supplied name is not authoritative",
            "production_playlist_name": "Morning Mix",
        },
    )


def _save(alice, playlist, baseline, desired):
    return alice.write(
        f"/workshop/{playlist}/commit",
        json={
            "baseline_track_uris": baseline,
            "track_uris": desired,
        },
    )


def _archive_intent(alice, fake):
    _pair(alice)
    current = fake.uris(TARGET)
    # Duplicate occurrences are deliberate: recovery must never deduplicate.
    _save(alice, TARGET, current, [current[0], current[0]] + current[1:])
    context = alice.ok("get", f"/workshop/{TARGET}/source-context?raid=0&archive=1")
    assert context["archive"]["name"] == "Morning Mix [Archive]"
    assert context["archive"]["baseline_track_uris"] == []
    desired = current[1:]
    payload = {
        "source_playlist_id": context["archive"]["id"],
        "target_track_uris": desired,
        "baseline_track_uris": context["archive"]["baseline_track_uris"],
        "track_uris": [current[0], current[0]],
    }
    _save(alice, TARGET, [current[0], current[0]] + current[1:], desired)
    return payload


def test_saved_target_survives_rejected_archive_step_and_source_only_retry(alice, fake):
    payload = _archive_intent(alice, fake)
    confirmed_target = fake.playlist(TARGET)
    fake.arm(operation="POST /playlists/{playlist_id}/items", kind="quota", playlist_id=ARCHIVE)
    rejected = alice.queued(f"/playlist/{TARGET}/pair/archive", json=payload)
    assert rejected["state"] == "failed", rejected
    result = rejected["result"]
    assert (result["status"], result["retryable"]) == ("failed", True)
    assert fake.uris(ARCHIVE) == []
    assert fake.playlist(TARGET) == confirmed_target

    completed = alice.write(f"/playlist/{TARGET}/pair/archive", json=payload)
    assert completed["status"] == "complete"
    assert completed["affected_count"] == 2
    assert fake.uris(ARCHIVE) == payload["track_uris"]
    assert fake.playlist(TARGET) == confirmed_target, "source retry rewrote the target"
    before_inspect = fake.playlist(ARCHIVE)
    inspected = alice.ok("post", f"/playlist/{TARGET}/pair/archive", json={**payload, "inspect_only": True})
    assert inspected["status"] == "not_required"
    assert inspected["affected_count"] == 0
    assert fake.playlist(ARCHIVE) == before_inspect, "inspection replayed duplicate additions"


def test_lost_archive_response_is_inspected_without_replaying_duplicates(alice, fake):
    payload = _archive_intent(alice, fake)
    confirmed_target = fake.playlist(TARGET)
    # The client times out at 30s; the fake still applies this exact write.
    fake.arm(operation="POST /playlists/{playlist_id}/items", kind="slow", playlist_id=ARCHIVE, delay=31)
    response = alice.queued(f"/playlist/{TARGET}/pair/archive", json=payload)
    assert response["state"] == "needs_attention", response
    assert (response["result"]["status"], response["result"]["retryable"]) == ("unknown", False)
    # The API's bounded request deadline can expire before the transport's
    # timeout. Settle the original late call without sending another write.
    fake.release()
    deadline = time.monotonic() + 10
    while fake.uris(ARCHIVE) != payload["track_uris"] and time.monotonic() < deadline:
        time.sleep(0.1)
    assert fake.uris(ARCHIVE) == payload["track_uris"]
    before_inspect = fake.playlist(ARCHIVE)
    checked = alice.ok("post", f"/playlist/{TARGET}/pair/archive", json={**payload, "inspect_only": True})
    assert checked["status"] == "not_required"
    assert checked["affected_count"] == 0
    assert fake.playlist(ARCHIVE) == before_inspect
    assert fake.playlist(TARGET) == confirmed_target
    assert fake.faults()[0]["fired"] == 1


@pytest.mark.parametrize("change", ["duplicates_at_review", "duplicates_after_review", "unchanged"])
def test_restore_only_removes_the_reviewed_copy(alice, fake, change):
    _pair(alice)
    target = fake.uris(TARGET)
    selected = target[0]
    reviewed = [selected, target[1]]
    if change == "duplicates_at_review":
        reviewed.append(selected)
    _save(alice, ARCHIVE, [], reviewed)
    context = alice.ok("get", f"/workshop/{TARGET}/source-context?raid=0&archive=1")["archive"]
    payload = {
        "source_playlist_id": ARCHIVE,
        "target_track_uris": target,
        "track_uris": [selected],
        "source_review": {"snapshot_id": context["snapshot_id"], "track_uris": [selected]},
    }
    if change == "duplicates_after_review":
        _save(alice, ARCHIVE, reviewed, reviewed + [selected])
    saved = fake.playlist(TARGET)
    before = fake.playlist(ARCHIVE)
    result = alice.queued(f"/playlist/{TARGET}/pair/finalize-restore", json=payload)
    assert fake.playlist(TARGET) == saved
    if change == "unchanged":
        assert result["state"] == "succeeded", result
        assert result["result"]["affected_count"] == 1
        assert fake.uris(ARCHIVE) == [target[1]]
    else:
        assert result["state"] == "failed", result
        assert result["result"]["error_code"] in ("ambiguous_source_selection", "source_changed")
        assert fake.playlist(ARCHIVE) == before


def test_captured_archive_never_follows_a_relinked_pair(alice, fake):
    payload = _archive_intent(alice, fake)
    before = {playlist: fake.playlist(playlist) for playlist in (TARGET, ARCHIVE, OTHER)}
    alice.ok("delete", f"/playlist/{TARGET}/pair")
    _pair(alice, OTHER)
    response = alice.post(api_path(f"/playlist/{TARGET}/pair/archive"), json=payload)
    assert response.status_code == 409, response.text
    assert response.json()["error_code"] == "source_changed"
    assert response.json()["retryable"] is False
    for playlist, unchanged in before.items():
        assert fake.playlist(playlist) == unchanged


# Exercise the actual review/result task view at several viewport widths.
@pytest.fixture(scope="module")
def recovery_browser():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=CHROMIUM_ARGS, chromium_sandbox=CHROMIUM_SANDBOX)
        yield browser
        browser.close()


class RecoveryVisit(Visit):
    """Only deliberately rejected source responses are expected errors."""

    expected_source_statuses = (502,)
    source_urls = {
        (APP + api_path(f"/playlist/{TARGET}/pair/archive")),
        (APP + api_path(f"/playlist/{TARGET}/pending-raids/finalize")),
    }

    def _check_response(self, response):
        if response.status in self.expected_source_statuses and response.url in self.source_urls:
            return
        super()._check_response(response)

    def _check_console(self, msg):
        if (
            msg.type == "error"
            and any(
                msg.text.startswith(f"Failed to load resource: the server responded with a status of {status}")
                for status in self.expected_source_statuses
            )
            and msg.location.get("url") in self.source_urls
        ):
            return
        super()._check_console(msg)


def _ui():
    # Imported after collection to keep shared fixture modules independent.
    from tests.e2e import test_playlist_workspace

    return test_playlist_workspace


def _start(visit, width=1440, *, archive=True):
    page = visit.page
    visit.viewport = str(width)
    page.set_viewport_size({"width": width, "height": {1440: 900, 768: 1024, 375: 812}[width]})
    visit.log_in()
    page.goto(f"{APP}/workshop/{TARGET}" + ("?setup=archive" if archive else ""), wait_until="networkidle")
    if archive:
        expect(_ui()._panel(page).get_by_role("heading", name="Archive setup", exact=True)).to_be_visible()
        expect(_ui()._panel(page)).to_contain_text(ARCHIVE)
        _ui()._close_tool(page)
    expect(_ui()._rows(page)).to_have_count(40)
    return page


def _remove_and_archive(page):
    row = choose_remove_from_draft(page)
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("Morning Mix [Archive]")
    expect(_ui()._rows(page)).to_have_count(40)
    expect(row).to_have_count(1)
    dialog.get_by_role("button", name="Remove and archive", exact=True).click()
    expect(row).to_have_count(0)
    expect(_ui()._rows(page)).to_have_count(39)


def _save_review(page, *, already_applied=False):
    with page.expect_response(
        lambda response: (
            response.url == APP + api_path(f"/workshop/{TARGET}/commit") and response.request.method == "POST"
        )
    ) as reply:
        _ui()._panel(page).get_by_role("button", name="Save to Spotify", exact=True).click()
    assert reply.value.status == 202, reply.value.text()
    message = "Spotify already matched the reviewed order." if already_applied else "Saved to Spotify"
    expect(page.get_by_role("region", name="Retained operation").get_by_text(message, exact=True)).to_be_visible(
        timeout=45000
    )
    _ui()._close_tool(page)
    return reply.value.json()


def _source_task(page, label="Finish archiving removed tracks", tool="Archive"):
    _ui()._open_tool(page, tool)
    card = (
        _ui()
        ._panel(page)
        .locator("article.sh-sources-card")
        .filter(has=page.get_by_role("heading", name=label, exact=True))
    )
    expect(card).to_be_visible()
    return card


def _review_retry(card):
    card.get_by_role("button", name="Review failed cleanup again", exact=True).click()
    expect(card.get_by_role("button", name="Run reviewed cleanup", exact=True)).to_be_visible()


@pytest.mark.parametrize("width", [1440, 768, 375])
def test_named_source_recovery_is_reviewed_and_retried_in_browser(alice, fake, recovery_browser, tmp_path, width):
    _pair(alice)
    original = fake.uris(TARGET)
    visit = RecoveryVisit(recovery_browser, "desktop")
    posts = []
    visit.page.on(
        "request",
        lambda req: (
            posts.append(
                (
                    req.url,
                    req.post_data_json,
                    req.headers.get("idempotency-key"),
                )
            )
            if req.method == "POST"
            else None
        ),
    )
    try:
        page = _start(visit, width)
        _remove_and_archive(page)
        review = _ui()._review(page)
        assert "Morning Mix" in review and "Morning Mix [Archive]" in review
        assert fake.uris(TARGET) == original
        page.screenshot(path=tmp_path / f"review-{width}.png", full_page=True)
        fake.arm(operation="POST /playlists/{playlist_id}/items", kind="quota", playlist_id=ARCHIVE)
        _save_review(page)
        card = _source_task(page)
        expect(card.get_by_role("button", name="Review failed cleanup again", exact=True)).to_be_visible(timeout=45000)
        confirmed_target = fake.playlist(TARGET)
        assert confirmed_target["uris"] == original[1:] and fake.uris(ARCHIVE) == []
        page.screenshot(path=tmp_path / f"attention-{width}.png", full_page=True)
        before_posts = list(posts)
        _review_retry(card)
        assert posts == before_posts, "fresh source review dispatched before confirmation"
        card.get_by_role("button", name="Run reviewed cleanup", exact=True).click()
        expect(card).to_contain_text("1 selected · complete", timeout=45000)
        assert fake.uris(ARCHIVE) == [original[0]] and fake.playlist(TARGET) == confirmed_target
        commits = [body for url, body, _ in posts if url == APP + api_path(f"/workshop/{TARGET}/commit")]
        archives = [body for url, body, _ in posts if url == APP + api_path(f"/playlist/{TARGET}/pair/archive")]
        keys = [key for url, _, key in posts if url == APP + api_path(f"/playlist/{TARGET}/pair/archive")]
        assert len(commits) == 1 and len(archives) == 2 and archives[0] == archives[1]
        assert keys[0] and keys[1] and keys[0] != keys[1]
        assert not any("/unpromote" in url for url, _, _ in posts)
        assert _ui()._no_sideways_scroll(page)
        page.screenshot(path=tmp_path / f"verified-{width}.png", full_page=True)
        assert visit.problems == []
    finally:
        visit.close()


@pytest.mark.parametrize("width", [1440, 768, 375])
def test_unknown_archive_browser_result_only_inspects_actual_saved_occurrence(
    alice,
    fake,
    recovery_browser,
    tmp_path,
    width,
):
    _pair(alice)
    original = fake.uris(TARGET)
    visit = RecoveryVisit(recovery_browser, "desktop")
    page = visit.page
    dispatched = []
    archive_url = APP + api_path(f"/playlist/{TARGET}/pair/archive")

    def lose_first_acknowledgement(route):
        payload = route.request.post_data_json
        dispatched.append(payload)
        if payload.get("inspect_only"):
            route.continue_()
            return
        actual = route.fetch(max_redirects=0)
        assert actual.status == 202
        accepted = actual.json()
        settled = alice.wait_operation(actual.headers["location"], accepted["operation_id"])
        assert settled["state"] == "succeeded"
        route.fulfill(status=502, content_type="text/plain", body="Local proxy lost acknowledgement")

    try:
        page.route(archive_url, lose_first_acknowledgement)
        _start(visit, width)
        _remove_and_archive(page)
        _ui()._review(page)
        _save_review(page)
        card = _source_task(page)
        expect(card).to_contain_text("1 selected · unknown", timeout=45000)
        assert fake.uris(TARGET) == original[1:] and fake.uris(ARCHIVE) == [original[0]]
        before = {playlist: fake.playlist(playlist) for playlist in (TARGET, ARCHIVE)}
        card.get_by_role("button", name="Inspect captured source", exact=True).click()
        inspection = card.get_by_role("region", name="Separate source inspection")
        expect(inspection).to_contain_text(
            "This observation does not replace the saved operation receipt", timeout=15000
        )
        expect(card).to_contain_text("1 selected · unknown")
        expect(card.get_by_role("button", name="Check the same request", exact=True)).to_have_count(0)
        expect(card.get_by_role("button", name="Review failed cleanup again", exact=True)).to_have_count(0)
        assert len(dispatched) == 2 and dispatched[1]["inspect_only"] is True
        for playlist, unchanged in before.items():
            assert fake.playlist(playlist) == unchanged
        page.screenshot(path=tmp_path / f"inspected-{width}.png", full_page=True)
        assert visit.problems == []
    finally:
        visit.close()


def test_stale_target_recovery_controls_remain_usable_in_phone_browser(alice, fake, recovery_browser, tmp_path):
    original = fake.uris(TARGET)
    visit = Visit(recovery_browser, "phone")
    try:
        page = _start(visit, 375, archive=False)
        _ui()._remove_row(page)
        _ui()._review(page)
        current = list(reversed(original))
        _save(alice, TARGET, original, current)
        with page.expect_response(
            lambda response: (
                response.url == APP + api_path(f"/workshop/{TARGET}/commit") and response.request.method == "POST"
            )
        ) as reply:
            _ui()._panel(page).get_by_role("button", name="Save to Spotify", exact=True).click()
        assert reply.value.status == 202
        expect(_ui()._panel(page).get_by_role("region", name="Retained operation")).to_contain_text(
            "failed", timeout=45000
        )
        _ui()._panel(page).get_by_role("button", name="Check current Spotify", exact=True).click()
        expect(_ui()._panel(page)).to_contain_text("Current order differs from this draft.")
        assert _ui()._uris(page) == original[1:] and fake.uris(TARGET) == current
        page.screenshot(path=tmp_path / "stale-target-phone.png", full_page=True)
        _ui()._panel(page).get_by_role("button", name="Reload from Spotify", exact=True).click()
        dialog = page.get_by_role("dialog", name="Reload from Spotify?")
        expect(dialog).to_contain_text("Discard unsaved edits and staged source changes")
        dialog.get_by_role("button", name="Discard edits and reload", exact=True).click()
        expect(_ui()._rows(page)).to_have_count(len(current))
        assert _ui()._uris(page) == current and fake.uris(TARGET) == current
        _ui()._close_tool(page)
        assert _ui()._no_sideways_scroll(page) and visit.problems == []
    finally:
        visit.close()


@pytest.mark.parametrize("scenario", ["complete", "retry", "ambiguous"])
def test_shared_collection_archive_browser_orders_all_source_effects(alice, fake, recovery_browser, scenario):
    reject_removal = scenario == "retry"
    _pair(alice)
    alice.write(f"/playlist/{TARGET}/raid-link", json={"create_new": False, "raid_playlist_id": ARCHIVE})
    add_playlist_source(alice, TARGET, RAID_SOURCE)
    alice.write(f"/playlist/{TARGET}/raid-now", json={})
    pending = alice.ok("get", f"/playlist/{TARGET}/pending-raids")["tracks"]
    assert len(pending) == 5
    original, source = fake.uris(TARGET), fake.uris(ARCHIVE)
    if scenario == "ambiguous":
        _save(alice, ARCHIVE, source, source + [source[0]])
    shared_baseline = fake.playlist(ARCHIVE)
    visit = RecoveryVisit(recovery_browser, "desktop")
    posts = []
    visit.page.on("request", lambda req: posts.append(req.url) if req.method == "POST" else None)
    try:
        page = _start(visit)
        _remove_and_archive(page)
        _ui()._open_inbox(page)
        expect(_ui()._panel(page).locator("[data-pending-id]")).to_have_count(5)
        _ui()._panel(page).get_by_role("button", name="Add all to draft", exact=True).click()
        _ui()._close_tool(page)
        if scenario == "ambiguous":
            # A shared source cannot remove a specific copy of a repeated song.
            # Even the target must stay untouched until the user resolves this.
            draft = _ui()._uris(page)
            before_review = posts.copy()
            page.get_by_role("button", name="Review changes", exact=True).click()
            expect(page.get_by_role("alert").filter(has_text="multiple copies of a selected track")).to_be_visible()
            expect(page.get_by_role("button", name="Save to Spotify", exact=True)).to_have_count(0)
            assert posts == before_review and _ui()._uris(page) == draft
            assert fake.uris(TARGET) == original and fake.playlist(ARCHIVE) == shared_baseline
            assert alice.ok("get", f"/playlist/{TARGET}/pending-raids")["tracks"] == pending
            assert visit.problems == []
            return
        _ui()._review(page)
        assert fake.uris(TARGET) == original
        if reject_removal:
            fake.arm(operation="DELETE /playlists/{playlist_id}/items", kind="quota", playlist_id=ARCHIVE)
        _save_review(page)
        target_saved = fake.playlist(TARGET)
        assert target_saved["uris"] == original[1:] + [row["track_uri"] for row in pending]
        raids = _source_task(page, "Finish pending tracks", "Inbox")
        if reject_removal:
            expect(raids).to_contain_text("Review failed cleanup again", timeout=45000)
            expect(raids.get_by_role("button", name="Review failed cleanup again", exact=True)).to_be_visible(
                timeout=45000
            )
            assert fake.playlist(ARCHIVE) == shared_baseline
            assert posts.count(APP + api_path(f"/playlist/{TARGET}/pair/archive")) == 0
            _review_retry(raids)
            raids.get_by_role("button", name="Run reviewed cleanup", exact=True).click()
            expect(raids).to_contain_text("5 selected · complete", timeout=45000)
        else:
            expect(raids).to_contain_text("5 selected · complete", timeout=45000)
        _ui()._close_tool(page)
        archive = _source_task(page)
        # Only an explicit retry chain may need its reserved dependent confirmed again.
        if reject_removal:
            expect(archive.get_by_role("button", name="Run reviewed cleanup", exact=True)).to_be_visible()
            archive.get_by_role("button", name="Run reviewed cleanup", exact=True).click()
        expect(archive).to_contain_text("1 selected · complete", timeout=45000)
        assert fake.uris(ARCHIVE) == [original[0]] and fake.playlist(TARGET) == target_saved
        assert posts.count(APP + api_path(f"/workshop/{TARGET}/commit")) == 1
        assert posts.count(APP + api_path(f"/playlist/{TARGET}/pair/archive")) == 1
        assert alice.ok("get", f"/playlist/{TARGET}/pending-raids")["tracks"] == []
        assert visit.problems == []
    finally:
        visit.close()


@pytest.mark.parametrize("added", [6, 0], ids=["six-additions", "all-already-present"])
def test_selected_inbox_review_in_browser(alice, fake, recovery_browser, added):
    """Seven reviewed identities, including a track already present as two copies."""
    alice.write(f"/playlist/{TARGET}/raid-link", json={"create_new": False, "raid_playlist_id": ARCHIVE})
    source = add_playlist_source(alice, TARGET, pid("alice-long-haul"))
    alice.ok("put", f"/playlist/{TARGET}/raid-source-count", json={"source_id": source["id"], "raid_count": 50})
    alice.write(f"/playlist/{TARGET}/raid-now", json={})
    ledger = f"/playlist/{TARGET}/pending-raids"
    pending = alice.ok("get", ledger)["tracks"]
    assert len(pending) == 50
    picks = pending[:14:2]
    chosen = {row["id"]: row["track_uri"] for row in picks}
    original = fake.uris(TARGET)
    present = [picks[0]["track_uri"], *list(chosen.values())[:7 - added]]
    baseline = present + original[len(present):]
    _save(alice, TARGET, original, baseline)
    collection = fake.uris(ARCHIVE)
    visit = RecoveryVisit(recovery_browser, "desktop")
    posts = []
    try:
        page = _start(visit, archive=False)
        page.on("request", lambda req: posts.append(req) if req.method == "POST" else None)
        cursor = len(fake.calls())
        _ui()._open_inbox(page)
        panel = _ui()._panel(page)
        panel.get_by_role("button", name="Select finds", exact=True).click()
        rows = panel.locator("[data-pending-id]")
        expect(rows).to_have_count(50)
        displayed = rows.evaluate_all("rows => rows.map(row => Number(row.dataset.pendingId))")
        ordered = [row_id for row_id in displayed if row_id in chosen]
        assert len(ordered) == 7
        for row_id in reversed(ordered):
            panel.locator(f'[data-pending-id="{row_id}"]').get_by_role("checkbox").check()
        panel.get_by_role("button", name="Review 7 finds", exact=True).click()
        confirm = "Stage 7 finds" if added else "Stage 7 with no new tracks"
        panel.get_by_role("button", name=confirm, exact=True).click()
        expect(rows).to_have_count(43)
        _ui()._close_tool(page)
        desired = baseline + [chosen[row_id] for row_id in ordered if chosen[row_id] not in baseline]
        assert len(desired) == len(baseline) + added
        assert _ui()._uris(page) == desired
        page.get_by_role("button", name="Undo Inbox group", exact=True).click()
        assert _ui()._uris(page) == baseline
        page.get_by_role("button", name="Redo Inbox group", exact=True).click()
        assert _ui()._uris(page) == desired
        _ui()._review(page)
        assert len(alice.ok("get", ledger)["tracks"]) == 50
        assert not posts
        assert not [call for call in fake.calls()[cursor:] if not call["operation"].startswith("GET ")]

        _save_review(page, already_applied=added == 0)
        card = _source_task(page, "Finish pending tracks", "Inbox")
        expect(card).to_contain_text("7 selected · complete", timeout=45000)
        assert [req.url for req in posts] == [
            APP + api_path(f"/workshop/{TARGET}/commit"), APP + api_path(ledger + "/finalize"),
        ]
        assert posts[1].post_data_json["track_ids"] == ordered
        remaining = alice.ok("get", ledger)["tracks"]
        assert {row["id"] for row in remaining} == {row["id"] for row in pending} - set(chosen)
        assert fake.uris(TARGET) == desired
        assert fake.uris(ARCHIVE) == [uri for uri in collection if uri not in chosen.values()]
        mutations = [call["playlist_id"] for call in fake.calls()[cursor:] if "attempt_id" in call]
        assert mutations == ([TARGET] if added else []) + [ARCHIVE]
        assert visit.problems == []
    finally:
        visit.close()


def test_bulk_captured_inbox_above_two_hundred_finalizes_without_target_replay(alice, fake):
    alice.write(
        f"/playlist/{TARGET}/raid-link",
        json={
            "create_new": False,
            "raid_playlist_id": ARCHIVE,
        },
    )
    source = add_playlist_source(alice, TARGET, pid("alice-long-haul"))
    alice.ok(
        "put",
        f"/playlist/{TARGET}/raid-source-count",
        json={
            "source_id": source["id"],
            "raid_count": 100,
        },
    )
    for _ in range(3):
        alice.write(f"/playlist/{TARGET}/raid-now", json={})
    pending = alice.ok("get", f"/playlist/{TARGET}/pending-raids")["tracks"]
    assert len(pending) == 250
    baseline = fake.uris(TARGET)
    desired = baseline + [track["track_uri"] for track in pending]
    _save(alice, TARGET, baseline, desired)
    saved_target = fake.playlist(TARGET)
    review = alice.ok("get", f"/workshop/{TARGET}/source-context?raid=1&archive=0")["raid"]
    assert set(review["baseline_track_uris"]) == {track["track_uri"] for track in pending}
    result = alice.write(
        f"/playlist/{TARGET}/pending-raids/finalize",
        json={
            "source_playlist_id": ARCHIVE,
            "source_review": {"snapshot_id": review["snapshot_id"], "track_uris": review["baseline_track_uris"]},
            "target_track_uris": desired,
            "track_ids": [track["id"] for track in pending],
        },
    )
    assert result["status"] == "complete"
    assert result["promoted_count"] == 250
    assert fake.playlist(TARGET) == saved_target
    assert fake.uris(ARCHIVE) == []
    assert alice.ok("get", f"/playlist/{TARGET}/pending-raids")["tracks"] == []


@pytest.mark.parametrize("all_present", [False, True], ids=["six-additions", "all-already-present"])
def test_selected_inbox_review(alice, fake, all_present):
    """Resolve only the seven reviewed finds, even when fewer songs need adding."""
    pending_path = f"/playlist/{TARGET}/pending-raids"
    context_path = f"/workshop/{TARGET}/source-context?raid=1&archive=0"

    def pending_rows():
        return [(row["id"], row["track_uri"]) for row in alice.ok("get", pending_path)["tracks"]]

    def attempts_since_review():
        return [
            (call["operation"], call.get("playlist_id"))
            for call in fake.wait_for_playlist_mutations()[cursor:]
            if not call["operation"].startswith("GET ")
        ]

    alice.write(
        f"/playlist/{TARGET}/raid-link", json={"create_new": False, "raid_playlist_id": ARCHIVE},
    )
    source = add_playlist_source(alice, TARGET, pid("alice-long-haul"))
    alice.ok("put", f"/playlist/{TARGET}/raid-source-count", json={"source_id": source["id"], "raid_count": 50})
    alice.write(f"/playlist/{TARGET}/raid-now", json={})
    pending = pending_rows()
    assert len(pending) == len({row_id for row_id, _ in pending}) == 50
    selected = [pending[index] for index in (1, 5, 12, 19, 26, 35, 44)]
    selected_ids = [row_id for row_id, _ in selected]
    selected_uris = [uri for _, uri in selected]
    remaining = [row for row in pending if row[0] not in selected_ids]
    assert len(selected) == len(set(selected_uris)) == 7
    assert len(remaining) == 43

    # After capture, two copies of the same find reach the target independently.
    original = fake.uris(TARGET)
    assert set(selected_uris).isdisjoint(original)
    existing = selected_uris if all_present else selected_uris[:1]
    baseline = [selected_uris[0], *original, *existing]
    _save(alice, TARGET, original, baseline)
    additions = [] if all_present else selected_uris[1:]
    desired = baseline + additions
    target_before, collection_before = fake.playlist(TARGET), fake.playlist(ARCHIVE)
    cursor = len(fake.wait_for_playlist_mutations())

    current = alice.ok("get", f"/workshop/{TARGET}/current-state")
    assert current["current_track_uris"] == baseline
    assert current["snapshot_id"] == target_before["snapshot_id"]
    review = alice.ok("get", context_path)["raid"]
    assert review["id"] == ARCHIVE
    assert review["snapshot_id"] == collection_before["snapshot_id"]
    assert review["baseline_track_uris"] == collection_before["uris"]
    assert len(review["baseline_track_uris"]) == 50
    assert set(review["baseline_track_uris"]) == {uri for _, uri in pending}
    source_uris = [uri for uri in review["baseline_track_uris"] if uri in selected_uris]
    assert len(source_uris) == 7 and set(source_uris) == set(selected_uris)
    assert pending_rows() == pending
    assert attempts_since_review() == []

    # Record every reviewed ID with the save, including finds already on the target.
    selection = {
        "source_playlist_id": ARCHIVE,
        "source_review": {"snapshot_id": review["snapshot_id"], "track_uris": source_uris},
        "track_ids": selected_ids,
    }
    save_key, cleanup_key = "selected-inbox-save", "selected-inbox-cleanup"
    save = alice.write(f"/workshop/{TARGET}/commit", headers={"Idempotency-Key": save_key}, json={
        "baseline_track_uris": baseline,
        "baseline_added_at": [row["added_at"] for row in current["current_tracks"]],
        "baseline_snapshot_id": current["snapshot_id"],
        "track_uris": desired,
        "sources": list(range(len(baseline))) + [None] * len(additions),
        "reviewed_mode": "unchanged" if all_present else "add",
        "source_plan": {"steps": [{
            "key": cleanup_key, "kind": "raid_promotion", "source_name": review["name"], "body": selection,
        }]},
    })
    assert save["target_status"] == ("already_applied" if all_present else "saved")
    assert save["saved_track_uris"] == desired
    target_saved = fake.playlist(TARGET)
    assert target_saved["uris"] == desired
    assert [target_saved["uris"].count(uri) for uri in selected_uris] == [2, 1, 1, 1, 1, 1, 1]
    assert (target_saved["snapshot_id"] == target_before["snapshot_id"]) is all_present
    expected_attempts = [] if all_present else [("POST /playlists/{playlist_id}/items", TARGET)]
    assert attempts_since_review() == expected_attempts
    assert fake.playlist(ARCHIVE) == collection_before
    assert pending_rows() == pending

    receipt = alice.ok("get", f"/workshop/{TARGET}")["pending_source_save"]
    task, = receipt["tasks"]
    assert receipt["key"] == save_key and task["key"] == cleanup_key
    assert task["kind"] == "raid_promotion" and task["selectedCount"] == 7
    body = task["body"]
    assert body == {**selection, "target_track_uris": desired}
    finalize = f"{pending_path}/finalize"
    headers = {"Idempotency-Key": cleanup_key, "X-Workshop-Parent": save_key}
    remove = ("DELETE /playlists/{playlist_id}/items", ARCHIVE)
    if not all_present:
        fake.arm(operation=remove[0], kind="quota", playlist_id=ARCHIVE)
        rejected = alice.queued(finalize, json=body, headers=headers)
        assert rejected["state"] == "failed", rejected
        failure = rejected["result"]
        assert (failure["status"], failure["error_code"], failure["retryable"]) == (
            "failed", "source_write_rejected", True,
        )
        assert failure["promoted_count"] == 0
        assert fake.faults()[0]["fired"] == 1
        expected_attempts.append(remove)
        assert attempts_since_review() == expected_attempts
        assert pending_rows() == pending
        assert fake.playlist(TARGET) == target_saved
        assert fake.playlist(ARCHIVE) == collection_before
        # Recover the failed step from a fresh Workshop read before retrying.
        reopened = alice.ok("get", f"/workshop/{TARGET}")["pending_source_save"]
        assert reopened["key"] == save_key and reopened["tasks"] == [task]
        child, = reopened["children"]
        assert child["key"] == cleanup_key and child["operation"]["id"] == rejected["id"]
        assert child["operation"]["state"] == "failed"
        assert child["operation"]["result"] == failure
        assert failure["source_status"] == failure["database_status"] == "not_started"
        body = reopened["tasks"][0]["body"]
        # Checking the original request must return its rejection, not run cleanup again.
        checked = alice.queued(finalize, json=body, headers=headers)
        assert checked["id"] == rejected["id"] and checked["result"] == failure
        assert pending_rows() == pending
        assert fake.playlist(TARGET) == target_saved
        assert alice.ok("get", context_path)["raid"] == review
        assert attempts_since_review() == expected_attempts
        headers = {**headers, "Idempotency-Key": "selected-inbox-retry"}

    completed = alice.write(finalize, json=body, headers=headers)
    assert completed["status"] == completed["database_status"] == completed["source_status"] == "complete"
    assert completed["promoted_count"] == completed["affected_count"] == 7
    assert pending_rows() == remaining
    assert "pending_source_save" not in alice.ok("get", f"/workshop/{TARGET}")
    collection_after = fake.playlist(ARCHIVE)
    assert collection_after["uris"] == [uri for uri in collection_before["uris"] if uri not in selected_uris]
    assert collection_after["snapshot_id"] != collection_before["snapshot_id"]
    assert fake.playlist(TARGET) == target_saved
    assert attempts_since_review() == expected_attempts + [remove]


class CsrfRecoveryVisit(RecoveryVisit):
    expected_source_statuses = (400, 502)


def test_security_rejection_keeps_archive_retry_known_unchanged(alice, fake, recovery_browser):
    _pair(alice)
    original = fake.uris(TARGET)
    visit = CsrfRecoveryVisit(recovery_browser, "desktop")
    archive_url = APP + api_path(f"/playlist/{TARGET}/pair/archive")
    session_url = APP + api_path("/session")
    requests = []
    visit.page.on("request", lambda req: requests.append(req.url) if req.method == "POST" else None)
    try:
        page = _start(visit)
        _remove_and_archive(page)
        _ui()._review(page)
        fake.arm(operation="POST /playlists/{playlist_id}/items", kind="quota", playlist_id=ARCHIVE)
        _save_review(page)
        card = _source_task(page)
        expect(card.get_by_role("button", name="Review failed cleanup again", exact=True)).to_be_visible(timeout=45000)
        confirmed_target = fake.playlist(TARGET)
        assert confirmed_target["uris"] == original[1:]
        _review_retry(card)

        def omit_security_token(route):
            headers = {
                key: value
                for key, value in route.request.all_headers().items()
                if key.lower() not in ("x-csrftoken", "x-csrf-token")
            }
            route.continue_(headers=headers)

        page.route(archive_url, omit_security_token)
        session_reads = []
        page.on("request", lambda req: session_reads.append(req.url) if req.url == session_url else None)
        card.get_by_role("button", name="Run reviewed cleanup", exact=True).click()
        expect(card).to_contain_text("session_verification_expired")
        expect(card.get_by_role("button", name="Review failed cleanup again", exact=True)).to_be_visible()
        expect(card.get_by_role("button", name="Check the same request", exact=True)).to_have_count(0)
        assert fake.uris(ARCHIVE) == [] and fake.playlist(TARGET) == confirmed_target
        assert requests.count(APP + api_path(f"/workshop/{TARGET}/commit")) == 1
        assert requests.count(archive_url) == 3
        assert len(session_reads) == 1
        assert visit.problems == []
    finally:
        visit.close()


def test_reload_recovers_unsent_archive_step_after_lost_target_reply(
    alice, fake, recovery_browser, record_property,
):
    """The worker finishes, but this browser never receives its target operation ID."""
    _pair(alice)
    visit = RecoveryVisit(recovery_browser, "desktop")
    commit_url = APP + api_path(f"/workshop/{TARGET}/commit")
    archive_url = APP + api_path(f"/playlist/{TARGET}/pair/archive")
    visit.source_urls = {*visit.source_urls, commit_url}
    posts = []
    page = visit.page
    page.on("request", lambda request: posts.append(request) if request.method == "POST" else None)

    evidence = {
        "viewport": "1440x900",
        "app_commit_status": "unobserved",
        "worker_state": "unobserved",
        "browser_commit_status": "unobserved",
        "archive_key_matches": "unobserved",
        "archive_body_matches": "unobserved",
        "checkpoints": {
            name: {"status": "unobserved"}
            for name in ("review", "lost_reply", "first_reload", "archive", "second_reload", "pre_reset")
        },
    }
    cursor = None
    previous_attempt_count = 0
    final_playlists = None
    target_delete = ("DELETE /playlists/{playlist_id}/items", "target")
    archive_post = ("POST /playlists/{playlist_id}/items", "archive")

    def observe(name, calls, expected, playlists, expected_playlists, *, require_match=True, snapshot_advanced=True):
        nonlocal previous_attempt_count
        labels = {TARGET: "target", ARCHIVE: "archive"}
        attempts = [
            (call["operation"], labels.get(call.get("playlist_id"), "other"))
            for call in calls[cursor:]
            if not call["operation"].startswith("GET ")
        ]
        state_matches = None if expected_playlists is None else playlists == expected_playlists and snapshot_advanced
        attempts_match = attempts == expected
        evidence["checkpoints"][name] = {
            "status": ("pass" if attempts_match and state_matches else "fail") if require_match else "partial",
            "attempt_count": len(attempts),
            "additional_attempt_count": len(attempts) - previous_attempt_count,
            "attempts": attempts,
            "playlist_states_match": state_matches,
        }
        previous_attempt_count = len(attempts)
        if require_match:
            assert attempts_match, f"{name}: unexpected fake Spotify mutations: {attempts}"
            assert state_matches, f"{name}: unexpected fake Spotify playlist state"

    def snapshots():
        return fake.playlist(TARGET), fake.playlist(ARCHIVE)

    def before_reset(settled_calls):
        try:
            if settled_calls is None:
                evidence["checkpoints"]["pre_reset"] = {
                    "status": "incomplete",
                    "last_observed_attempt_count": previous_attempt_count,
                }
            elif cursor is not None:
                observe(
                    "pre_reset", settled_calls, [target_delete, archive_post], snapshots(), final_playlists,
                    require_match=final_playlists is not None,
                )
        finally:
            record_property("lost_reply_evidence", json.dumps(evidence))

    fake.before_reset = before_reset

    original_operation_id = None

    def lose_target_reply(route):
        nonlocal original_operation_id
        actual = route.fetch(max_redirects=0)
        evidence["app_commit_status"] = actual.status
        assert actual.status == 202
        original_operation_id = actual.json()["operation_id"]
        settled = alice.wait_operation(actual.headers["location"], original_operation_id)
        evidence["worker_state"] = settled["state"]
        assert settled["state"] == "succeeded"
        route.fulfill(status=502, content_type="text/plain", body="Local proxy lost acknowledgement")

    try:
        page.route(commit_url, lose_target_reply)
        _start(visit, archive=False)
        posts.clear()
        cursor = len(fake.calls())
        target_before, archive_before = snapshots()
        original = target_before["uris"]
        assert len(original) == 40 and archive_before["uris"] == []
        _remove_and_archive(page)
        _ui()._review(page)
        assert not posts
        observe("review", fake.calls(), [], snapshots(), (target_before, archive_before))

        with page.expect_response(
            lambda response: response.url == commit_url and response.request.method == "POST", timeout=60000,
        ) as reply:
            _ui()._panel(page).get_by_role("button", name="Save to Spotify", exact=True).click()
        evidence["browser_commit_status"] = reply.value.status
        assert reply.value.status == 502
        saved, archive = snapshots()
        expected_saved = dict(target_before, uris=original[1:], snapshot_id=saved["snapshot_id"])
        observe(
            "lost_reply", fake.calls(), [target_delete], (saved, archive), (expected_saved, archive_before),
            snapshot_advanced=saved["snapshot_id"] != target_before["snapshot_id"],
        )

        page.on("dialog", lambda dialog: dialog.accept())
        page.reload(wait_until="networkidle")
        expect(_ui()._rows(page)).to_have_count(len(original) - 1)
        page.get_by_role("button", name="Review save results", exact=True).click()
        panel = _ui()._panel(page)
        link = panel.get_by_role("link", name="View this save in Activity", exact=False)
        expect(link).to_have_attribute("href", f"/activity#run-{original_operation_id}")
        expect(link).to_have_attribute("target", "_blank")
        panel.get_by_role("button", name="Review Archive update", exact=True).click()
        card = panel.locator("article.sh-sources-card")
        expect(card).to_have_count(1)
        expect(card).to_contain_text(ARCHIVE)
        resume = card.get_by_role("button", name="Finish updating Archive", exact=True)
        expect(resume).to_be_visible()
        assert [request.url for request in posts] == [commit_url]
        observe("first_reload", fake.calls(), [target_delete], snapshots(), (saved, archive_before))
        step, = posts[0].post_data_json["source_plan"]["steps"]
        assert step["kind"] == "archive_append" and step["body"]["track_uris"] == [original[0]]

        resume.click()
        expect(card).to_contain_text("1 selected · complete", timeout=45000)
        assert [request.url for request in posts] == [commit_url, archive_url]
        evidence["archive_key_matches"] = posts[1].headers["idempotency-key"] == step["key"]
        evidence["archive_body_matches"] = posts[1].post_data_json == dict(step["body"], target_track_uris=original[1:])
        assert evidence["archive_key_matches"] and evidence["archive_body_matches"]
        target, archived = snapshots()
        expected_archive = dict(archive_before, uris=[original[0]], snapshot_id=archived["snapshot_id"])
        observe(
            "archive", fake.calls(), [target_delete, archive_post], (target, archived), (saved, expected_archive),
            snapshot_advanced=archived["snapshot_id"] != archive_before["snapshot_id"],
        )

        page.reload(wait_until="networkidle")
        expect(page.get_by_role("button", name="Review save results", exact=True)).to_have_count(0)
        assert len(posts) == 2 and visit.problems == []
        final_playlists = saved, archived
        observe("second_reload", fake.calls(), [target_delete, archive_post], snapshots(), final_playlists)
    finally:
        visit.close()
