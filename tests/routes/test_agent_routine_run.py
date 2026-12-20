"""A saved routine and its manual run are different resources, tested offline through MCP."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select

from shuffify.models.agent_preview import AgentPreview
from shuffify.models.db import JobExecution, Schedule, Workspace, db
from shuffify.services import agent_grants, agent_writes
from shuffify.services.agent_read import make_ref, parse_ref
from shuffify.services.operations.commands.registry import COMMAND_HANDLERS
from shuffify.services.owner import routine_run
from shuffify.services.schedule_utils import schedule_revision
from shuffify.services.workspace_control import set_workspace_paused
from shuffify.worker import OperationWorker
from tests.playlist_setup_fixtures import TARGET, SetupSpotify
from tests.routes.live_review_helpers import serving
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_mcp_playlist_targets import connected, provider
from tests.routes.test_mcp_read_tools import call, rpc
from tests.routes.test_mcp_writes import _token
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_agent_reorder import PLAYLIST, STAMPS, X
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.workspaces import session_values


@pytest.fixture(autouse=True)
def worker(monkeypatch):
    observed = {"leader": True, "scheduler_running": True, "agent_command_version": 1,
                "exact_order_version": 1, "exact_order_methods_version": 1}
    monkeypatch.setattr(agent_writes.WorkerControlClient, "registrations", lambda self, ids: observed)
    return observed


def _friday(agent, *, enabled=True):
    row = saved(agent.queued.workspace, PLAYLIST, kind="cron", value="0 18 * * fri", enabled=enabled)
    row.timezone = "America/New_York"
    row.algorithm_name = "NewestFirstShuffle"
    row.algorithm_params = {"jitter": 1}
    db.session.commit()
    return row


def _args(row):
    return {"routine_ref": make_ref("routine", row.workspace_id, row.id), "expected_revision": schedule_revision(row)}


def _preview(agent, token, row):
    result = call(agent.queued.app, token, "preview_routine_run", _args(row))
    assert result["ok"], result
    return result["data"]


@pytest.mark.parametrize("enabled", [True, False])
def test_one_review_one_manual_execution_preserves_the_saved_timer(agent, enabled, monkeypatch):
    app, token = agent.queued.app, _token(agent)
    budget = MagicMock()
    monkeypatch.setitem(app.extensions, "interactive_queue_limit", budget)
    row = _friday(agent, enabled=enabled)
    agent.pin(1)
    initial = _args(row)
    preview = _preview(agent, token, row)
    ref = {"preview_ref": preview["preview_ref"]}
    assert preview["status"] == "preview" and preview["requires_confirmation"]
    assert preview["enabled"] == enabled and not preview["changes_schedule"]
    assert preview["timing"] == {"kind": "weekly", "weekday": "fri", "time": "18:00", "timezone": "America/New_York"}
    assert preview["pinned_positions"] == [2] and preview["position_mapping"] == [5, 2, 4, 3, 1]
    assert call(app, token, "get_preview", ref)["data"] == preview
    assert call(app, _token(agent), "get_preview", ref)["error"]["code"] == "not_found"
    assert all(word not in json.dumps(preview) for word in (X, STAMPS["O"], "Fictional mix", "Morning Mix", "Artist"))
    for extra in ({}, {"confirmed": 1}, {"confirmed": False}, {"confirmed": True, "schedule_id": row.id}):
        assert call(app, token, "apply_preview", {**ref, **extra})["error"]["code"] == "invalid_input"
    assert not db.session.scalar(select(JobExecution.id))
    assert not agent.queued.world.requests
    reads = list(agent.queued.world.reads)
    decision = {**ref, "confirmed": True}
    receipt = call(app, token, "apply_preview", decision)
    assert receipt["ok"], receipt
    assert receipt["data"]["status"] == "accepted" and receipt["data"]["trigger"] == "manual"
    assert receipt["data"]["channel"] == "mcp" and receipt["data"]["routine_ref"] == initial["routine_ref"]
    assert call(app, token, "get_preview", ref) == call(app, token, "apply_preview", decision) == receipt
    assert call(app, token, "cancel_preview", ref)["error"]["code"] == "review_changed"
    assert agent.queued.world.reads == reads and not agent.queued.world.requests
    budget.__enter__.assert_called_once()
    accepted, = db.session.scalars(select(JobExecution)).all()
    assert parse_ref("run", agent.workspace_id, receipt["data"]["run_ref"]) == accepted.id
    assert (accepted.kind, accepted.schedule_id, accepted.scheduled_for, accepted.state) == (
        "schedule_run", row.id, None, "queued",
    )
    command = accepted.payload["command"]
    assert command["triggered_by"] == "manual" and command["reviewed"]["reviewed_scope"]
    assert command["exact_order_digest"] and command["config"]["locks"][0]["position"] == 1
    db.session.refresh(row)
    assert _args(row) == initial and db.session.scalars(select(Schedule)).all() == [row]
    assert db.session.scalar(select(AgentPreview)).plan is None


@pytest.mark.parametrize("change", ["schedule", "timer", "pin", "permission", "cancel", "expiry", "worker", "grant"])
def test_an_invalidated_preview_cannot_enqueue(agent, worker, change):
    app, token = agent.queued.app, _token(agent)
    row = _friday(agent)
    ref = {"preview_ref": _preview(agent, token, row)["preview_ref"]}
    expected = "review_changed"
    if change == "schedule":
        row.algorithm_params = {"jitter": 2}
    elif change == "timer":
        row.schedule_value = "0 10 * * fri"
    elif change == "pin":
        agent.pin(0)
    elif change == "permission":
        context = agent_grants.authenticate(db.session, f"Bearer {token}")
        for enabled in (False, True):
            agent_grants.set_write_enabled(db.session, agent.owner, agent.workspace_id, context.grant_ref, enabled)
            db.session.commit()
        expected = "not_found"
    elif change == "cancel":
        assert call(app, token, "cancel_preview", ref)["data"]["status"] == "cancelled"
        assert call(app, token, "get_preview", ref)["data"] == {"status": "cancelled"}
    elif change == "expiry":
        db.session.scalar(select(AgentPreview)).expires_at = agent_grants.utcnow() - timedelta(seconds=1)
        expected = "review_expired"
    elif change == "worker":
        del worker["exact_order_version"]
        expected = "unavailable"
    else:
        agent.queued.workspace.spotify_connection.credential_generation += 1
    db.session.commit()
    result = call(app, token, "apply_preview", {**ref, "confirmed": True})
    assert result["error"]["code"] == expected, result
    assert not db.session.scalar(select(JobExecution.id)) and not agent.queued.world.requests


def test_read_only_malformed_stale_foreign_and_paused_fail_before_spotify(agent):
    app, token = agent.queued.app, _token(agent)
    row = _friday(agent)
    args = _args(row)
    _, read_token = agent_grants.create_grant(db.session, agent.owner, agent.workspace_id)
    db.session.commit()
    disabled = rpc(app, read_token, "tools/call", {"name": "preview_routine_run", "arguments": args})
    assert disabled.json["result"]["structuredContent"]["error"]["code"] == "scope_denied"
    for change, expected in [
        ({"force": True}, "invalid_input"), ({"algorithm": "BasicShuffle"}, "invalid_input"),
        ({"expected_revision": "0" * 64}, "review_changed"),
        ({"routine_ref": make_ref("routine", agent.workspace_id + 1, row.id)}, "not_found"),
        ({"routine_ref": make_ref("run", agent.workspace_id, row.id)}, "not_found"),
    ]:
        assert call(app, token, "preview_routine_run", {**args, **change})["error"]["code"] == expected
    set_workspace_paused(db.session, agent.workspace_id, True)
    db.session.commit()
    assert call(app, token, "preview_routine_run", args)["error"]["code"] == "workspace_paused"
    assert not db.session.scalar(select(AgentPreview.digest)) and not agent.queued.world.reads


def test_zero_moves_still_runs_and_a_second_decision_is_busy(agent):
    app, token = agent.queued.app, _token(agent)
    world = agent.queued.world
    world.uris.reverse()
    world.stamps.reverse()
    row = _friday(agent)
    first, second = (_preview(agent, token, row) for _ in range(2))
    assert first["move_count"] == 0 and first["requires_confirmation"]
    result = call(app, token, "apply_preview", {"preview_ref": first["preview_ref"], "confirmed": True})
    assert result["data"]["status"] == "accepted"
    busy = call(app, token, "apply_preview", {"preview_ref": second["preview_ref"], "confirmed": True})
    assert busy["error"] == {"code": "playlist_busy", "retryable": True}
    assert len(db.session.scalars(select(JobExecution.id)).all()) == 1


def test_only_graph_anchor_runs_and_membership_changes_invalidate_preview(agent):
    app, token = agent.queued.app, _token(agent)
    ws = agent.queued.workspace
    anchor, linked, child = (saved(ws, target) for target in (PLAYLIST, "another", "child"))
    before = _preview(agent, token, anchor)
    accept(ws, graph_args((1, [], None), (2, [], None), (3, [1, 2], None)),
           {1: anchor.id, 2: linked.id, 3: child.id})
    db.session.commit()
    decision = {"preview_ref": before["preview_ref"], "confirmed": True}
    assert call(app, token, "apply_preview", decision)["error"]["code"] == "review_changed"
    for row in (linked, child):
        refused = call(app, token, "preview_routine_run", _args(row))
        assert refused["error"]["code"] == "routine_graph_linked"
    preview = _preview(agent, token, anchor)
    assert preview["graph_role"] == "anchor"
    result = call(app, token, "apply_preview", {"preview_ref": preview["preview_ref"], "confirmed": True})
    assert result["data"]["status"] == "accepted"
    assert db.session.scalars(select(JobExecution.schedule_id)).all() == [anchor.id]


@pytest.mark.integration
def test_racing_confirmations_share_one_admission_and_receipt(postgres_app, monkeypatch):
    app = postgres_app
    app.config["PUBLIC_ORIGIN"] = "https://raccoon.example.test"
    client, workspace_id, token, grant_ref = connected(app)
    set_write(client, grant_ref, True)
    with app.app_context(), provider(SetupSpotify(owner="owner-a")):
        row = saved(db.session.get(Workspace, workspace_id), TARGET)
        preview = call(app, token, "preview_routine_run", _args(row))["data"]
    # Both calls have read the unconsumed plan before either locks admission.
    apply = routine_run.apply
    barrier = Barrier(2, timeout=10)

    def synchronize(*args, **kwargs):
        barrier.wait()
        return apply(*args, **kwargs)

    monkeypatch.setattr(routine_run, "apply", synchronize)
    args = {"preview_ref": preview["preview_ref"], "confirmed": True}
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = [pool.submit(call, app, token, "apply_preview", args) for _ in range(2)]
        first, second = [reply.result(timeout=15) for reply in replies]
    assert first == second and first["data"]["status"] == "accepted", (first, second)
    with app.app_context():
        assert db.session.scalars(select(JobExecution.id)).all() == [
            parse_ref("run", workspace_id, first["data"]["run_ref"]),
        ]
        assert db.session.scalar(select(AgentPreview)).receipt == first["data"]


def test_expiry_during_admission_rolls_back_the_queued_command(agent, monkeypatch):
    app, token = agent.queued.app, _token(agent)
    ref = _preview(agent, token, _friday(agent))["preview_ref"]
    finish = agent_writes._finish

    def expire_before_consumption(storage, context, digest, receipt):
        assert storage.scalar(select(JobExecution.id))
        storage.get(AgentPreview, digest).expires_at = agent_grants.utcnow() - timedelta(seconds=1)
        storage.flush()
        finish(storage, context, digest, receipt)

    monkeypatch.setattr(agent_writes, "_finish", expire_before_consumption)
    decision = call(app, token, "apply_preview", {"preview_ref": ref, "confirmed": True})
    assert decision["error"]["code"] == "review_expired"
    assert not db.session.scalar(select(JobExecution.id)) and not agent.queued.world.requests


def _admit(agent, token, row):
    preview = _preview(agent, token, row)
    result = call(agent.queued.app, token, "apply_preview", {"preview_ref": preview["preview_ref"], "confirmed": True})
    assert result["data"]["status"] == "accepted", result
    return preview, parse_ref("run", agent.workspace_id, result["data"]["run_ref"])


def _dispatch(agent, operation_id):
    runner = OperationWorker(
        agent.queued.app, repository=agent.queued.repository, handlers=COMMAND_HANDLERS,
        api_factory=lambda _: agent.queued.api, heartbeat_interval=0,
    )
    assert runner.run_once(operation_id)
    return agent.queued.repository.get(operation_id)


def test_manual_sort_preserves_the_middle_copy_then_verifies_no_change(agent):
    token, row = _token(agent), _friday(agent)
    world = agent.queued.world
    dates = [STAMPS[k] for k in ("K", "O", "N")]
    world.uris, world.stamps = [X] * 3, list(dates)
    pin = agent.pin(1)
    initial = _args(row)
    ids = []
    for changed in (2, 0):
        prior_writes = len(world.requests)
        preview, operation_id = _admit(agent, token, row)
        ids.append(operation_id)
        assert preview["position_mapping"] == ([3, 2, 1] if changed else [])
        completed = _dispatch(agent, operation_id)
        assert completed.state == "succeeded", completed.journal["result"]
        result = completed.journal["result"]
        assert (result["execution_id"], result["triggered_by"]) == (operation_id, "manual")
        fact, = result["operation"]["resources"]
        assert fact["affected_count"] == changed
        ref = make_ref("run", agent.workspace_id, operation_id)
        status = call(agent.queued.app, token, "get_run", {"run_ref": ref})["data"]
        assert status["effect"] == ("target_verified" if changed else "unchanged_verified")
        assert status["changed_positions"] == changed and status["trigger"] == "manual"
        assert len(world.requests) - prior_writes == preview["move_count"]
        assert all(method == "PUT" and "range_start" in body for method, body in world.requests)
        assert world.stamps == list(reversed(dates))
        db.session.refresh(pin)
        assert pin.position == 1 and pin.occurrence_added_at == datetime.fromisoformat(STAMPS["O"])
        db.session.refresh(row)
        assert _args(row) == initial
    assert ids[0] != ids[1]
    assert db.session.scalars(select(JobExecution.id).order_by(JobExecution.id)).all() == ids


@pytest.mark.parametrize("change", ["snapshot", "date", "pin"])
def test_worker_rechecks_dated_baseline_without_writing(agent, change):
    token, row = _token(agent), _friday(agent)
    _, operation_id = _admit(agent, token, row)
    world = agent.queued.world
    if change == "snapshot":
        world.revision += 1
    elif change == "date":
        world.stamps[0] = "2026-01-01T01:00:00Z"
    else:
        agent.pin(1)
    before = world.rows()
    completed = _dispatch(agent, operation_id)
    assert completed.state == "failed", completed.journal["result"]
    assert not world.requests and world.rows() == before


def _browser(agent):
    client = agent.queued.app.test_client()
    with client.session_transaction() as login:
        login.update(session_values(agent.queued.workspace))
    return client


def test_browser_review_clock_starts_before_provider_authentication(agent):
    client, row = _browser(agent), _friday(agent)
    auth_times = []

    def authenticate():
        auth_times.append(agent_grants.utcnow())
        return agent.queued.api

    with serving(agent.queued.api), patch("shuffify.routes.require_auth", side_effect=authenticate):
        review = client.get(f"/api/schedules/{row.id}/run-context").json["context"]["run_once"]
    assert datetime.fromisoformat(review["request_started_at"]) <= auth_times[0] < datetime.fromisoformat(
        review["expires_at"]
    )


def test_browser_review_and_mcp_bind_the_same_manual_order_and_pin(agent):
    client, token = _browser(agent), _token(agent)
    row = _friday(agent)
    agent.pin(1)
    preview = _preview(agent, token, row)
    path = f"/api/schedules/{row.id}/run"
    with serving(agent.queued.api):
        context = client.get(path + "-context").json["context"]
    for key in ("timing", "enabled", "revision", "graph_role", "next_run_at", "changes_schedule", "track_count",
                "move_count", "position_mapping", "pinned_positions"):
        assert context["run_once"][key] == preview[key], key
    body = {"reviewed_scope": context["review_binding"]["scope"]}
    headers = {"Idempotency-Key": "web-run"}
    assert client.post(path, json={**body, "force": True}).status_code == 400
    assert _browser(agent).post(path, json=body).status_code == 409
    assert client.post(path, json={}).status_code == 409
    assert not db.session.scalar(select(JobExecution.id))
    accepted = client.post(path, headers=headers, json=body)
    assert accepted.status_code == 202, accepted.json
    operation_id = accepted.json["operation_id"]
    completed = _dispatch(agent, operation_id)
    assert completed.state == "succeeded"
    assert len(agent.queued.world.requests) == preview["move_count"]
    assert agent.queued.world.rows()[1] == (X, STAMPS["O"])
    assert client.post(path, headers={"Idempotency-Key": "other"}, json=body).status_code == 409
    with client.session_transaction() as login:
        login.pop("manual_routine_reviews")
    assert client.post(path, headers=headers, json=body).json["operation_id"] == operation_id
    assert db.session.scalars(select(JobExecution.id)).all() == [operation_id]


@pytest.mark.parametrize("change", ["expiry", "switch", "reconnect", "worker"])
def test_browser_refuses_stale_session_or_unavailable_exact_worker(agent, worker, change):
    client, row = _browser(agent), _friday(agent)
    path = f"/api/schedules/{row.id}/run"
    with serving(agent.queued.api):
        context = client.get(path + "-context").json["context"]
    ref = context["review_binding"]["scope"]
    expected = "review_changed"
    if change == "expiry":
        with client.session_transaction() as login:
            login["manual_routine_reviews"][ref]["expires_at"] = "2000-01-01T00:00:00.000000Z"
            login.modified = True
        expected = "review_expired"
    elif change == "switch":
        row.is_enabled = False
        db.session.commit()
    elif change == "reconnect":
        agent.queued.workspace.spotify_connection.credential_generation += 1
        db.session.commit()
    else:
        worker.pop("exact_order_version")
        expected = "unavailable"
    result = client.post(path, json={"reviewed_scope": ref})
    assert result.status_code == (503 if change == "worker" else 409), result.json
    assert result.json["operation"]["error_code"] == expected
    assert not db.session.scalar(select(JobExecution.id)) and not agent.queued.world.requests


def test_legacy_accepted_key_recovers_but_fresh_unreviewed_posts_are_refused(agent):
    client, row = _browser(agent), _friday(agent)
    path = f"/api/schedules/{row.id}/run"
    legacy = agent.queued.repository.enqueue(
        kind="schedule_run", workspace_id=agent.workspace_id, schedule_id=row.id, request_key="legacy",
        intent={"schedule_id": row.id, "reviewed": None},
        command_factory=lambda _: ([PLAYLIST], {"version": 1, "command": {}}),
    )
    response = client.post(path, headers={"Idempotency-Key": "legacy"})
    assert response.status_code == 202 and response.json["operation_id"] == legacy.id
    assert client.post(path, headers={"Idempotency-Key": "new"}).status_code == 409
    assert db.session.scalars(select(JobExecution.id)).all() == [legacy.id]


def test_browser_scope_expires_after_capture_and_before_reservation(agent, monkeypatch):
    from shuffify.routes import routine_queue

    client, row = _browser(agent), _friday(agent)
    path = f"/api/schedules/{row.id}/run"
    with serving(agent.queued.api):
        context = client.get(path + "-context").json["context"]
    scope = context["review_binding"]["scope"]
    capture = routine_run.capture_review

    def expire_after_capture(*args):
        command = capture(*args)
        clock = MagicMock()
        clock.now.return_value = datetime.fromisoformat(context["run_once"]["expires_at"])
        monkeypatch.setattr(routine_queue, "datetime", clock)
        return command

    monkeypatch.setattr(routine_run, "capture_review", expire_after_capture)
    result = client.post(path, json={"reviewed_scope": scope})
    assert result.status_code == 409 and result.json["operation"]["error_code"] == "review_expired"
    assert not db.session.scalar(select(JobExecution.id)) and not agent.queued.world.requests
