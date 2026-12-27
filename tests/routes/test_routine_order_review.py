"""Run now reviews the actual write method on all three surfaces, including under rolling upgrades."""

import json
import sys
from unittest.mock import MagicMock

import pytest
from requests import Response
from sqlalchemy import select

from raccoon.models.db import JobExecution, db
from raccoon.services.agent_read import make_ref, parse_ref
from tests.routes.live_review_helpers import serving
from tests.routes.test_agent_routine_run import _args, _browser, _dispatch, _friday
from tests.routes.test_agent_routine_run import worker as worker
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import _token
from tests.routes.test_owner_routines import Terminal
from tests.routes.test_owner_routines import browser as browser
from tests.routes.test_owner_routines import cli as cli
from tests.services.test_agent_reorder import STAMPS
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued

REVIEW_HEADERS = {"X-Run-Review-Version": "2"}


def _large(agent, size=101):
    world = agent.queued.world
    world.uris[:] = [f"spotify:track:{i:022d}" for i in range(size)]
    world.stamps[:] = [STAMPS["N" if i in (2, 8) else "O"] for i in range(size)]
    return world


def _simulate_replacement(agent, monkeypatch, *, reject_append=False):
    world = agent.queued.world
    session = agent.queued.api._http._session
    request = session.request

    def send(method, url, **kwargs):
        if method == "GET":
            return request(method, url, **kwargs)
        assert url.endswith("/playlists/playlist/items")
        body = kwargs["json"]
        assert set(body) <= {"uris", "position"} and 0 < len(body["uris"]) <= 100
        index = len(world.requests)
        assert (method, body.get("position")) == (("POST", 0) if index % 2 else ("PUT", None))
        world.requests.append((method, body))
        if reject_append and index == 1:
            response = Response()
            response.status_code = 400
            response._content = b'{}'
            return response
        if method == "PUT":
            world.uris.clear()
            world.stamps.clear()
        world.uris[:0] = body["uris"]
        world.stamps[:0] = ["2026-02-01T00:00:00Z"] * len(body["uris"])
        world.revision += 1
        response = Response()
        response.status_code = 200 if method == "PUT" else 201
        response._content = json.dumps({"snapshot_id": str(world.revision)}).encode()
        return response

    monkeypatch.setattr(session, "request", send)


@pytest.mark.parametrize("size,channel", [(99, "mcp"), (100, "mcp"), (101, "mcp"), (101, "cli"), (101, "web")])
def test_review_and_execute_exact_method_across_surfaces(agent, browser, cli, monkeypatch, size, channel):
    app = agent.queued.app
    monkeypatch.setitem(app.extensions, "interactive_queue_limit", MagicMock())
    row, token, web = _friday(agent), _token(agent), _browser(agent)
    world = _large(agent, size)
    baseline = world.rows()
    desired = sorted(baseline, key=lambda r: r[1], reverse=True)
    before = _args(row)
    cmd = cli("routine", "run", "--routine-ref", before["routine_ref"],
              "--expected-revision", before["expected_revision"])
    preview = call(app, token, "preview_routine_run", before)["data"]
    path = f"/api/schedules/{row.id}/run"
    with serving(agent.queued.api):
        review = web.get(path + "-context", headers=REVIEW_HEADERS).json["context"]
    for key in ("order_method", "track_count", "move_count", "date_warning", "changes_schedule", "position_mapping"):
        assert preview[key] == cmd[key] == review["run_once"][key]
    assert not world.requests and not db.session.scalar(select(JobExecution.id))
    if size > 100:
        assert preview["order_method"] == "replace" and preview["move_count"] is None
        assert "Date Added" in preview["date_warning"]
        from raccoon_cli.render import readable
        assert preview["date_warning"] in readable(cmd)
        _simulate_replacement(agent, monkeypatch)
    else:
        assert preview["order_method"] == "move" and preview["move_count"] == 2
        assert preview["date_warning"] is None

    def confirm():
        if channel == "web":
            body = {"reviewed_scope": review["review_binding"]["scope"]}
            response = web.post(path, json=body, headers={"Idempotency-Key": "reviewed-once"})
            assert response.status_code == 202, response.json
            return make_ref("run", row.workspace_id, response.json["operation_id"])
        if channel == "cli":
            with monkeypatch.context() as streams:
                streams.setattr(sys, "stdin", Terminal("y\n"))
                streams.setattr(sys, "stderr", Terminal())
                receipt = cli("preview", "apply", "--preview-ref", cmd["preview_ref"], expected=6)
        else:
            decision = {"preview_ref": preview["preview_ref"], "confirmed": True}
            receipt = call(app, token, "apply_preview", decision)["data"]
        assert receipt["status"] == "accepted" and receipt["channel"] == channel
        return receipt["run_ref"]

    run_ref = confirm()
    assert not world.requests
    finished = _dispatch(agent, parse_ref("run", row.workspace_id, run_ref))
    assert finished.state == "succeeded", finished.journal["result"]
    assert world.uris == [uri for uri, _ in desired]
    if size > 100:
        assert [(method, len(body["uris"])) for method, body in world.requests] == [("PUT", 100), ("POST", 1)]
        assert set(world.stamps).isdisjoint(dict(baseline).values())
    else:
        assert world.rows() == desired and len(world.requests) == 2
    assert confirm() == run_ref
    assert db.session.scalars(select(JobExecution.id)).all() == [finished.id]
    assert len(world.requests) == 2
    result = cli("operation", "get", "--run-ref", run_ref)
    assert result == call(app, token, "get_run", {"run_ref": run_ref})["data"]
    assert result["effect"] == "target_verified"
    db.session.refresh(row)
    assert _args(row) == before


def test_compensation_reports_order_only_after_second_batch_rejection(agent, cli, monkeypatch):
    app, row, token = agent.queued.app, _friday(agent), _token(agent)
    monkeypatch.setitem(app.extensions, "interactive_queue_limit", MagicMock())
    world = _large(agent)
    original = world.rows()
    _simulate_replacement(agent, monkeypatch, reject_append=True)
    preview = call(app, token, "preview_routine_run", _args(row))["data"]
    decision = {"preview_ref": preview["preview_ref"], "confirmed": True}
    ref = call(app, token, "apply_preview", decision)["data"]["run_ref"]
    finished = _dispatch(agent, parse_ref("run", row.workspace_id, ref))
    assert finished.state == "rolled_back"
    assert world.uris == [uri for uri, _ in original] and world.rows() != original
    status = cli("operation", "get", "--run-ref", ref, expected=7)
    assert status == call(app, token, "get_run", {"run_ref": ref})["data"]
    assert status["effect"] == "baseline_verified" and status["rollback_scope"] == "track_order_only"
    legacy = call(app, token, "get_operation_status", {"run_ref": ref})["data"]
    assert legacy["effect"] == "partial_known" and legacy["next_action"] == "review_activity"
    assert "rollback_scope" not in legacy
    entry = call(app, token, "get_activity", {"run_ref": ref})["data"]
    assert entry["rollback_scope"] == "track_order_only" and entry["run_ref"] == ref
    assert "Date Added" in finished.journal["result"]["message"]


def test_replacement_needs_warning_capable_web_and_compatible_worker(agent, worker):
    app, row, token, client = agent.queued.app, _friday(agent), _token(agent), _browser(agent)
    world = _large(agent)
    path = f"/api/schedules/{row.id}/run"
    with serving(agent.queued.api):
        assert client.get(path + "-context").status_code == 409
        context = client.get(path + "-context", headers=REVIEW_HEADERS).json["context"]
    preview = call(app, token, "preview_routine_run", _args(row))["data"]
    worker.pop("exact_order_methods_version")
    decision = {"preview_ref": preview["preview_ref"], "confirmed": True}
    assert call(app, token, "apply_preview", decision)["error"]["code"] == "unavailable"
    body = {"reviewed_scope": context["review_binding"]["scope"]}
    assert client.post(path, json=body, headers={"Idempotency-Key": "old-worker"}).status_code == 503
    assert not world.requests and not db.session.scalar(select(JobExecution.id))


def test_maximum_order_fits_preview_and_recovery_without_dispatch(agent, cli):
    app, row, token = agent.queued.app, _friday(agent), _token(agent)
    world = _large(agent, 10_000)
    args = _args(row)
    expected = [3, 9] + [i for i in range(1, 10_001) if i not in (3, 9)]
    response = call(app, token, "preview_routine_run", args)
    assert response["ok"], response.get("error")
    preview = response["data"]
    assert preview["position_mapping"] == expected
    assert call(app, token, "get_preview", {"preview_ref": preview["preview_ref"]})["data"] == preview
    review = cli("routine", "run", "--routine-ref", args["routine_ref"],
                 "--expected-revision", args["expected_revision"])
    assert review["position_mapping"] == expected
    assert cli("preview", "get", "--preview-ref", review["preview_ref"]) == review
    with serving(agent.queued.api):
        web = _browser(agent).get(f"/api/schedules/{row.id}/run-context", headers=REVIEW_HEADERS)
    assert web.json["context"]["run_once"]["position_mapping"] == expected
    assert not world.requests and not db.session.scalar(select(JobExecution.id))
