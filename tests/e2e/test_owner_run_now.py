"""One saved Friday run through each HTTP surface against the disposable harness."""

import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
import requests

from tests.e2e.conftest import APP
from tests.e2e.test_agent_writes import TARGET
from tests.e2e.test_agent_writes import connection as connection
from tests.e2e.test_live_operation_outcomes import _registration
from tests.e2e.test_queued_routine_operations import _execution, _executions
from tests.routes.test_agent_oauth import authorize_query, exchange
from tests.routes.test_owner_routines import Terminal
from tests.routine_flow import create_routine


@pytest.fixture
def owner_cli(alice, monkeypatch):
    """Use the CLI parser and protocol with the harness's own sign-in and HTTP origin."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "cli/src"))
    from raccoon_cli import main

    assert urlsplit(APP).hostname in ("localhost", "127.0.0.1")
    profile = {"client_id": "raccoon-cli", "resource": APP + "/api/owner/v1",
               "redirect_uri": "http://127.0.0.1:49281/callback"}
    start = alice.get("/api/agent-oauth/authorize?" + authorize_query(**profile), allow_redirects=False)
    assert start.status_code == 302
    ref, = parse_qs(urlsplit(start.headers["Location"]).query)["request"]
    decision = alice.ok("post", "/agent-oauth/decision", json={"request": ref, "allow": True})
    callback = parse_qs(urlsplit(decision["redirect_url"]).query)
    assert callback["state"] == ["xyz"]
    issued = requests.post(APP + "/api/agent-oauth/token", data=exchange(callback["code"][0], **profile),
                           timeout=15, allow_redirects=False)
    assert issued.status_code == 200
    auth = issued.json()
    alice.ok("post", f"/cli-sessions/grants/{auth['grant_ref']}/write-access", json={"write_enabled": True})

    def post(path, body, *, token, timeout=30):
        assert path.startswith("/api/owner/v1/")
        reply = requests.post(APP + path, data=main.client.encode_arguments(body), timeout=timeout,
                              allow_redirects=False,
                              headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        return reply.status_code, reply.json()

    def select(*args, **kwargs):
        return "harness", {"grant_ref": auth["grant_ref"]}, auth["access_token"]

    monkeypatch.setattr(main.profiles, "select", select)
    monkeypatch.setattr(main.client, "post", post)

    def run(*argv, expected=0):
        result, code = main.execute(list(argv))
        assert code == expected, result.get("status")
        return result

    return run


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
        candidates = owner_cli("routine", "list", "--weekday", "fri")
        assert candidates == call("list_routines", weekday="fri")
        selected, = [item for item in candidates["items"] if item["schedule_id"] == sid]
        ref, revision = selected["routine_ref"], selected["revision"]
        saved = call("get_routine", routine_ref=ref)
        assert saved["enabled"] and saved["timing"] == timing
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
        finished = alice.wait_operation(f"/api/operations/{operation_id}", operation_id)
        assert finished["state"] == "succeeded"
        row = _execution(operation_id, previous)
        assert (row["kind"], row["schedule_id"], row["triggered_by"]) == ("schedule_run", sid, "manual")
        history = owner_cli("routine", "history", "--routine-ref", ref)
        assert history == call("list_routine_history", routine_ref=ref)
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
        assert call("get_activity", run_ref=run)["run_ref"] == run
        assert _registration(sid) == timer
        assert call("get_routine", routine_ref=ref) == saved
        record_property("owner.R03", "verified_effect")
    finally:
        alice.delete_routine(sid)
