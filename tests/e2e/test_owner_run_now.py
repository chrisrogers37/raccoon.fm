"""One saved Friday run through each HTTP surface against the disposable harness."""

import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tests.e2e.conftest import APP
from tests.e2e.test_agent_writes import TARGET
from tests.e2e.test_live_operation_outcomes import _registration
from tests.e2e.test_pages import Visit
from tests.e2e.test_pages import browser as browser
from tests.e2e.test_queued_routine_operations import _execution, _executions
from tests.routes.test_owner_routines import Terminal
from tests.routine_flow import create_routine


@pytest.mark.parametrize("surface", ["web", "cli", "mcp"])
def test_saved_friday_run_keeps_registration(
    alice, fake, connection, owner_cli, monkeypatch, surface, record_property,
):
    call, _ = connection
    zone = "America/New_York"
    # Keep the real timer away from this test even when CI itself runs on Friday evening.
    hour = (datetime.now(ZoneInfo(zone)).hour + 6) % 24
    timing = {"kind": "weekly", "weekday": "fri", "time": f"{hour:02}:00", "timezone": zone}
    schedule = create_routine(alice, TARGET, algorithm_name="NewestFirstShuffle",
                              algorithm_params={"jitter": 1}, timing=timing)
    sid = schedule["id"]
    try:
        timer = _registration(sid)
        assert timer is not None
        before, previous = fake.uris(TARGET), _executions()
        candidates = owner_cli("routine", "list", "--weekday", "fri", "--job-type", "shuffle")
        assert candidates == call("list_routines", weekday="fri", job_type="shuffle")
        assert candidates == _browser(alice, "routines/list", weekday="fri", job_type="shuffle")
        assert all(row["timing"]["weekday"] == "fri" and row["job_type"] == "shuffle" for row in candidates["items"])
        record_property("owner.R01", "verified_result")
        selected, = [item for item in candidates["items"] if item["schedule_id"] == sid]
        ref, revision = selected["routine_ref"], selected["revision"]
        saved = call("get_routine", routine_ref=ref)
        assert saved["enabled"] and saved["timing"] == timing
        assert saved == owner_cli("routine", "get", "--schedule-id", str(sid))
        assert saved == _browser(alice, "routines/get", routine_ref=ref)
        assert saved["next_run_at"] and not saved["blocked_reason"] and saved["revision"] == revision
        record_property("owner.R02", "verified_result")
        path = f"/api/schedules/{sid}/run"
        web = alice.ok("get", path + "-context", headers={"X-Run-Review-Version": "2"})["context"]
        preview = call("preview_routine_run", routine_ref=ref, expected_revision=revision)
        local = owner_cli("routine", "run", "--routine-ref", ref, "--expected-revision", revision)
        for key in ("position_mapping", "order_method", "track_count", "changes_schedule", "date_warning"):
            assert preview[key] == web["run_once"][key] == local[key]
        assert preview["order_method"] == "move" and not preview["changes_schedule"]
        # The fake seeds successively later dates. Compute the expected order without using the planner.
        assert preview["position_mapping"] == list(range(len(before), 0, -1))
        assert _executions() == previous and fake.uris(TARGET) == before

        if surface == "web":
            body = {"reviewed_scope": web["review_binding"]["scope"]}
            headers = {"Idempotency-Key": "friday-run-once"}
            first = alice.post(path, headers=headers, json=body)
            second = alice.post(path, headers=headers, json=body)
            assert first.status_code == second.status_code == 202
            assert first.json()["operation_id"] == second.json()["operation_id"]
            receipt = None
        elif surface == "cli":
            command = ("preview", "apply", "--preview-ref", local["preview_ref"])
            with monkeypatch.context() as terminal:
                terminal.setattr(sys, "stdin", Terminal("y\n"))
                terminal.setattr(sys, "stderr", Terminal())
                receipt = owner_cli(*command, expected=6)
            assert owner_cli(*command, expected=6) == receipt
        else:
            args = {"preview_ref": preview["preview_ref"], "confirmed": True}
            receipt = call("apply_preview", **args)
            assert call("apply_preview", **args) == receipt

        operation_id, = _executions().keys() - previous.keys()
        if receipt is None:
            assert operation_id == first.json()["operation_id"]
        record_property("owner.R07", "verified_result")
        finished = alice.wait_operation(f"/api/operations/{operation_id}", operation_id)
        assert finished["state"] == "succeeded"
        row = _execution(operation_id, previous)
        assert (row["kind"], row["schedule_id"], row["triggered_by"]) == ("schedule_run", sid, "manual")
        history = owner_cli("routine", "history", "--routine-ref", ref)
        assert history == call("list_routine_history", routine_ref=ref)
        assert history == _browser(alice, "routines/history", routine_ref=ref)
        entry, = history["items"]
        run = entry["run_ref"]
        assert entry["trigger"] == "manual"
        if receipt is not None:
            assert receipt["run_ref"] == run and receipt["channel"] == surface
        status = owner_cli("operation", "get", "--run-ref", run)
        assert status == call("get_run", run_ref=run)
        assert status == alice.ok("post", "/owner/web/v1/operations/get", json={"run_ref": run})["data"]
        assert status["effect"] == "target_verified"
        assert fake.uris(TARGET) == before[::-1] and before != before[::-1]
        assert status["routine_detail"]["execution_record"] == "complete"
        assert status["routine_detail"]["steps"] and status["routine_ref"] == ref
        record_property("owner.R04", "verified_result")
        record_property("owner.A01", "verified_result")
        latest = call("list_routine_latest")
        assert latest == owner_cli("routine", "latest") == _browser(alice, "routines/latest")
        assert latest["items"] == [{"routine_ref": ref, "latest": entry}]
        record_property("owner.R05", "verified_result")
        _check_activity(alice, owner_cli, call, run, operation_id, record_property)
        assert _registration(sid) == timer
        assert call("get_routine", routine_ref=ref) == saved
        record_property("owner.R03", "verified_effect")
    finally:
        alice.delete_routine(sid)


def _browser(alice, path, **fields):
    return alice.ok("post", "/owner/web/v1/" + path, json=fields)["data"]


def _check_activity(alice, cli, call, run, operation_id, record_property):
    feed = alice.ok("get", "/activity/feed")
    web = alice.ok("get", f"/activity/feed/run/{operation_id}")["entry"]
    recent = call("list_recent_activity")
    assert recent == cli("activity", "recent")
    item, = [item for item in recent["items"] if item["run_ref"] == run]
    assert item["state"] == "succeeded" and web["run"]["id"] == operation_id
    record_property("owner.A02", "verified_result")

    page = call("list_activity", origin="manual", type="schedule_run")
    assert page == cli("activity", "list", "--origin", "manual", "--type", "schedule_run")
    event, = page["items"]
    assert event["run_ref"] == run and event["type"] == web["type"] == "schedule_run"
    assert event["origin"] == "manual" and not page["next_cursor"]
    assert any(row["id"] == web["id"] for row in feed["entries"])
    record_property("owner.A03", "verified_result")
    assert call("get_activity", run_ref=run) == cli("activity", "get", "--entry-ref", event["entry_ref"]) == event
    assert alice.ok("get", f"/activity/runs/{run}")["operation"]["id"] == operation_id
    record_property("owner.A04", "verified_result")
    summary = call("get_activity_summary")
    assert summary == cli("activity", "summary") == {"history_visible": True, **feed["stats"]}
    assert summary["total_scheduled_runs"] == summary["active_schedule_count"] == 1
    record_property("owner.A05", "verified_result")


@pytest.mark.parametrize("surface", ["web", "cli", "mcp"])
def test_reopen_and_cancel_run(alice, fake, owner, surface, request, record_property):
    sid = create_routine(alice, TARGET, algorithm_name="NewestFirstShuffle", algorithm_params={"jitter": 1})["id"]
    before, previous, timer = fake.uris(TARGET), _executions(), _registration(sid)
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
            assert reviews[0]["track_count"] == reviews[1]["track_count"] == len(before)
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
    record_property("owner.R06", "verified_result")
    record_property("owner.R08", "verified_result")
