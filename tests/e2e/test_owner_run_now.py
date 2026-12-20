"""Two decisions on one saved Friday routine per client, verified in the browser and disposable worker."""

from datetime import datetime

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import APP
from tests.e2e.test_activity_incident_journey import writes
from tests.e2e.test_agent_writes import TARGET
from tests.e2e.test_live_operation_outcomes import _registration
from tests.e2e.test_owner_copies import DUP
from tests.e2e.test_owner_schedules import weekly
from tests.e2e.test_pages import Visit
from tests.e2e.test_pages import browser as browser
from tests.e2e.test_queued_routine_operations import _execution, _executions
from tests.routine_flow import create_routine


@pytest.fixture
def friday_page(browser, alice):
    view = Visit(browser, "desktop")
    try:
        view.context.add_cookies([{"name": c.name, "value": c.value, "url": APP} for c in alice.http.cookies])
        view.page.set_default_timeout(15000)
        yield view.page
        assert not view.problems
    finally:
        view.close()


@pytest.mark.parametrize("surface", ["web", "cli", "mcp"])
def test_saved_friday_run_keeps_registration(alice, fake, owner, surface, friday_page, record_property):
    timing = weekly()
    tracks = _dated(alice)
    assert tracks[1][0] == tracks[6][0] and tracks[1][1] != tracks[6][1]
    alice.ok("post", f"/workshop/{DUP}/locks/toggle", json={
        "position": 1, "track_uri": tracks[1][0], "added_at": tracks[1][1],
    })
    sid = create_routine(alice, DUP, algorithm_name="NewestFirstShuffle", algorithm_params={"jitter": 1},
                         timing=timing)["id"]
    try:
        timer = _registration(sid)
        assert timer is not None
        saved = _discover(alice, owner, timing, sid)
        assert saved["enabled"] and saved["timing"] == timing and saved["next_run_at"]
        assert saved["algorithm"] == "NewestFirstShuffle" and saved["jitter"] == 1
        assert not saved["blocked_reason"] and not saved["graph_role"]
        record_property("owner.R01", "verified_result")
        record_property("owner.R02", "verified_result")

        # The second of ten rows stays pinned. Its later twin must move independently.
        indices = [9, 1, 8, 7, 6, 5, 4, 3, 2, 0]
        expected = [tracks[i] for i in indices]
        history = []
        for method, mapping, effect in (
            ("move", [index + 1 for index in indices], "target_verified"),
            ("no_change", [], "unchanged_verified"),
        ):
            before, previous, mutations = _dated(alice), _executions(), writes(fake)
            path = f"/api/schedules/{sid}/run"
            if surface == "web":
                web = _open_review(friday_page, sid, path, mapping)
            else:
                web = alice.ok("get", path + "-context", headers={"X-Run-Review-Version": "2"})["context"]
            args = {"routine_ref": saved["routine_ref"], "expected_revision": saved["revision"]}
            preview = owner.mcp("routine run", **args)
            local = owner.cli("routine run", **args)
            for key in ("position_mapping", "order_method", "track_count", "changes_schedule", "date_warning",
                        "move_count", "pinned_positions", "revision", "enabled", "next_run_at", "timing"):
                assert preview[key] == web["run_once"][key] == local[key]
            assert preview["order_method"] == method and not preview["changes_schedule"]
            assert preview["pinned_positions"] == [2] and preview["position_mapping"] == mapping
            assert preview["revision"] == saved["revision"] and preview["next_run_at"] == saved["next_run_at"]
            assert _executions() == previous and _dated(alice) == before and writes(fake) == mutations

            decision = _confirm(alice, owner, path, friday_page, web, local, preview)
            operation_id, = _executions().keys() - previous.keys()
            finished = alice.wait_operation(f"/api/operations/{operation_id}", operation_id)
            assert finished["state"] == "succeeded"
            row = _execution(operation_id, previous)
            assert (row["kind"], row["schedule_id"], row["triggered_by"]) == ("schedule_run", sid, "manual")
            assert _dated(alice) == expected and fake.uris(DUP) == [uri for uri, _ in expected]
            if method == "no_change":
                assert preview["move_count"] == 0 and writes(fake) == mutations
            else:
                assert preview["move_count"] > 0
                assert writes(fake)[len(mutations):] == ["PUT /playlists/{playlist_id}/items"] * preview["move_count"]
            assert (before == expected) is (method == "no_change")
            settled_writes = writes(fake)
            receipt = decision()
            assert _executions().keys() - previous.keys() == {operation_id} and writes(fake) == settled_writes
            run = _read_back(alice, owner, saved["routine_ref"], history, operation_id, receipt, effect)
            browser_history = alice.ok("get", f"/schedules/{sid}/history")["history"]
            latest = alice.ok("get", "/schedules/latest-results")["results"][str(sid)]
            assert len(browser_history) == len(history)
            assert latest == browser_history[0] and latest["id"] == operation_id
            assert latest["operation_available"] and latest["triggered_by"] == "manual"
            _check_activity(alice, owner.run, owner.call, run, operation_id, len(history))
            changed = sum(left != right for left, right in zip(before, expected, strict=True))
            _rendered_result(friday_page, surface, sid, operation_id, len(history), changed)
            assert _registration(sid) == timer
            assert owner.mcp("routine get", routine_ref=saved["routine_ref"]) == saved
        for key in ("R07", "R04", "R05", "A01", "A02", "A03", "A04", "A05"):
            record_property("owner." + key, "verified_result")
        record_property("owner.R03", "verified_effect")
    finally:
        alice.delete_routine(sid)


def _dated(alice):
    current = alice.ok("get", f"/workshop/{DUP}/current-state")
    rows = current["current_tracks"]
    assert len(rows) == 10 and all(r["added_at"] for r in rows)
    return list(zip(current["current_track_uris"], (row["added_at"] for row in rows), strict=True))


def _discover(alice, owner, timing, sid):
    other = create_routine(alice, TARGET, timing=timing)["id"]
    try:
        query = {"weekday": "fri", "job_type": "shuffle"}
        candidates = owner.cli("routine list", **query)
        assert candidates == owner.mcp("routine list", **query) == _browser(alice, "routines/list", **query)
        assert {row["schedule_id"] for row in candidates["items"]} == {sid, other}
        assert all(row["timing"] == timing and row["job_type"] == "shuffle" for row in candidates["items"])
        for read in (owner.cli, owner.mcp):
            ref = read("playlist resolve", url=f"https://open.spotify.com/playlist/{DUP}")["playlist_ref"]
            selected, = read("routine list", **query, playlist_ref=ref)["items"]
            assert selected["schedule_id"] == sid
        saved = owner.mcp("routine get", routine_ref=selected["routine_ref"])
        assert saved == selected == owner.cli("routine get", schedule_id=sid)
        assert saved == _browser(alice, "routines/get", routine_ref=selected["routine_ref"])
        return saved
    finally:
        alice.delete_routine(other)


def _open_review(page, sid, path, mapping):
    page.goto(APP + "/routines")
    with page.expect_response(APP + path + "-context") as review:
        page.locator(f"#routine-{sid}").get_by_role("button", name="Run now", exact=True).click()
    panel = page.get_by_role("region", name="One-time run", exact=True)
    expect(panel).to_contain_text("Schedule stays enabled")
    expect(panel).to_contain_text("Keep pinned position 2.")
    expect(panel).to_contain_text("Review expires")
    if mapping:
        panel.get_by_text("Proposed order by original position", exact=True).click()
        expect(panel.get_by_text(", ".join(map(str, mapping)), exact=True)).to_be_visible()
    else:
        expect(panel).to_contain_text("Already in order.")
    return review.value.json()["context"]


def _rendered_result(page, surface, sid, operation_id, count, changed):
    effect = f"{changed} positions changed" if changed else "Order unchanged"
    if surface == "web":
        heading = page.get_by_role("heading", name=f"Operation #{operation_id} · succeeded", exact=True)
        expect(heading.first).to_be_visible(timeout=15000)
    page.goto(APP + "/routines")
    card = page.locator(f"#routine-{sid}")
    expect(card).to_contain_text("Last run: success")
    card.get_by_role("button", name="History", exact=True).click()
    rows = card.locator(".sh-routine-history-row")
    expect(rows).to_have_count(count)
    expect(rows.first).to_contain_text(f"Run #{operation_id} · success")
    expect(rows.first).to_contain_text("Manual action")
    expect(rows.first.get_by_text(effect, exact=True)).to_be_visible()
    action = f"View operation #{operation_id}"
    expect(rows.first.get_by_role("button", name=action, exact=True)).to_be_visible()
    page.get_by_role("navigation", name="Main navigation").get_by_role("link", name="Activity", exact=True).click()
    page.get_by_role("link", name=f"Link to run #{operation_id}", exact=True).click()
    expect(page.locator(f"#run-{operation_id}").get_by_text(effect, exact=True)).to_be_visible()
    page.goto(f"{APP}/activity?execution_id={operation_id}")
    result = page.locator(f"#selected-run-{operation_id}")
    expect(result).to_contain_text("Manual action")
    expect(result.get_by_role("button", name=action, exact=True)).to_be_visible()


def _confirm(alice, owner, path, page, web, local, remote):
    if owner.surface == "web":
        with page.expect_response(APP + path) as captured:
            page.get_by_role("button", name="Run reviewed routine", exact=True).click()
        admission = captured.value
        assert admission.status == 202 and admission.request.method == "POST"
        first = admission.json()["operation_id"]
        body = admission.request.post_data_json
        key = admission.request.headers["idempotency-key"]
        assert key and body["reviewed_scope"] == web["review_binding"]["scope"]

        def submit():
            response = alice.post(path, headers={"Idempotency-Key": key}, json=body)
            assert response.status_code == 202
            return response.json()["operation_id"]
    else:
        preview = local if owner.surface == "cli" else remote
        first = owner.apply(preview, queued=True)

        def submit():
            if owner.surface == "cli":
                return owner.cli("preview apply", preview_ref=preview["preview_ref"], exit_code=6)
            return owner.mcp("preview apply", preview_ref=preview["preview_ref"], confirmed=True)

    def replay():
        assert submit() == first
        return first

    if owner.surface == "web":
        replay()
    return replay


def _read_back(alice, owner, ref, prior, operation_id, receipt, effect):
    history = owner.cli("routine history", routine_ref=ref)
    assert history == owner.mcp("routine history", routine_ref=ref)
    assert history == _browser(alice, "routines/history", routine_ref=ref)
    entry, *rest = history["items"]
    assert rest == prior and entry["trigger"] == "manual"
    prior.insert(0, entry)
    run = entry["run_ref"]
    if owner.surface == "web":
        assert receipt == operation_id
    else:
        assert receipt["run_ref"] == run and receipt["channel"] == owner.surface
    status = owner.cli("operation get", run_ref=run)
    assert status == owner.mcp("operation get", run_ref=run) == _browser(alice, "operations/get", run_ref=run)
    assert status["state"] == "succeeded" and status["effect"] == effect
    assert not status["restore_candidate"] and status["attention_resolution"] == "none"
    assert status["routine_detail"]["execution_record"] == "complete"
    assert status["routine_detail"]["steps"] and status["routine_ref"] == ref
    latest = owner.mcp("routine latest")
    assert latest == owner.cli("routine latest") == _browser(alice, "routines/latest")
    assert latest["items"] == [{"routine_ref": ref, "latest": entry}]
    return run


def _browser(alice, path, **fields):
    return alice.ok("post", "/owner/web/v1/" + path, json=fields)["data"]


def _check_activity(alice, cli, call, run, operation_id, count):
    feed = alice.ok("get", "/activity/feed")
    web = alice.ok("get", f"/activity/feed/run/{operation_id}")["entry"]
    filtered = alice.ok("get", "/activity/feed?origin=manual&type=schedule_run")
    assert not filtered["next_cursor"] and len(filtered["entries"]) == count
    assert web in filtered["entries"] and alice.ok("get", f"/activity/feed/{web['id']}")["entry"] == web
    recent = call("list_recent_activity")
    assert recent == cli("activity", "recent")
    item, = [item for item in recent["items"] if item["run_ref"] == run]
    assert item["state"] == "succeeded" and web["run"]["id"] == operation_id

    page = call("list_activity", origin="manual", type="schedule_run")
    assert page == cli("activity", "list", "--origin", "manual", "--type", "schedule_run")
    assert len(page["items"]) == count
    event, = [item for item in page["items"] if item["run_ref"] == run]
    assert event["run_ref"] == run and event["type"] == web["type"] == "schedule_run"
    assert event["run_state"] == "succeeded"
    assert event["origin"] == "manual" and not page["next_cursor"]
    assert any(row["id"] == web["id"] for row in feed["entries"])
    assert call("get_activity", run_ref=run) == cli("activity", "get", "--entry-ref", event["entry_ref"]) == event
    assert call("get_activity", entry_ref=event["entry_ref"]) == cli("activity", "get", "--run-ref", run) == event
    assert alice.ok("get", f"/activity/runs/{run}")["operation"]["id"] == operation_id
    summary = call("get_activity_summary")
    assert summary == cli("activity", "summary") == {"history_visible": True, **feed["stats"]}
    assert summary["total_scheduled_runs"] == count and summary["active_schedule_count"] == 1


@pytest.mark.parametrize("surface", ["web", "cli", "mcp"])
def test_reopen_and_cancel_run(alice, fake, owner, surface, request, record_property):
    sid = create_routine(alice, TARGET, algorithm_name="NewestFirstShuffle", algorithm_params={"jitter": 1})["id"]
    before, previous, timer = fake.uris(TARGET), _executions(), _registration(sid)
    mutations = writes(fake)
    if surface == "web":
        view = Visit(request.getfixturevalue("browser"), "desktop")
        try:
            view.context.add_cookies([{"name": c.name, "value": c.value, "url": APP} for c in alice.http.cookies])
            page = view.page
            page.goto(APP + "/routines")
            reviews = []
            for _ in range(2):
                with page.expect_response(f"{APP}/api/schedules/{sid}/run-context") as response:
                    page.locator(f"#routine-{sid}").get_by_role("button", name="Run now", exact=True).click()
                reviews.append(response.value.json()["context"]["run_once"])
                button = page.get_by_role("button", name="Run reviewed routine", exact=True)
                button.wait_for()
                page.keyboard.press("Escape")
                button.wait_for(state="hidden")
            for review in reviews:
                started = datetime.fromisoformat(review.pop("request_started_at"))
                assert started < datetime.fromisoformat(review.pop("expires_at"))
            assert reviews[0] == reviews[1] and reviews[0]["track_count"] == len(before)
            assert not view.problems
        finally:
            view.close()
    else:
        row = owner("routine get", schedule_id=sid)
        preview = owner("routine run", routine_ref=row["routine_ref"], expected_revision=row["revision"])
        args = {"preview_ref": preview["preview_ref"]}
        assert owner("preview get", **args) == preview
        assert owner("preview cancel", **args) == {"status": "cancelled"}
        assert owner("preview get", **args) == {"status": "cancelled"}
    assert _executions() == previous and fake.uris(TARGET) == before and _registration(sid) == timer
    assert writes(fake) == mutations
    record_property("owner.R06", "verified_result")
    record_property("owner.R08", "verified_result")
