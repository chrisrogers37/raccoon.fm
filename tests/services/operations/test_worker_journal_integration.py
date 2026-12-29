"""Crash recovery crosses the real queue, worker, API batching, and journal seams."""

import json as json_module
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests
from sqlalchemy import update

from raccoon.models.db import JobExecution, db
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.operations.runtime import OperationRuntime
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.auth import TokenInfo
from raccoon.spotify.exceptions import SpotifyWriteRejectedError
from raccoon.worker import OperationWorker
from tests.workspaces import new_workspace

PLAYLIST = "A" * 22


class ProcessStopped(BaseException):
    pass


class SpotifyWorld:
    def __init__(self, uris):
        self.uris = list(uris)
        self.snapshot = 1
        self.calls = 0
        self.attempts = 0
        self.cut = None
        self.retry_after = None
        self.stop_before_apply = False
        self.settled = True
        self.reject_once = False
        self.reject_on_attempt = None
        self.crash_read = False
        self.metadata = {"name": "Alice mix", "public": False, "description": "Example playlist"}

    def observe(self, playlist_id):
        assert playlist_id == PLAYLIST
        if self.crash_read:
            self.crash_read = False
            raise ProcessStopped()
        return {"track_uris": list(self.uris), "snapshot_id": str(self.snapshot),
                "metadata": dict(self.metadata), "settled": self.settled}

    def send(self, method, url, *, params=None, json=None, timeout=None):
        path = urlsplit(url).path.removeprefix("/v1")
        assert timeout > 0
        self.attempts += 1
        if self.reject_once or self.attempts == self.reject_on_attempt:
            self.reject_once = False
            response = requests.Response()
            response.status_code = 400
            response._content = b'{"error":{"status":400,"message":"Example rejection"}}'
            return response
        if self.retry_after is not None:
            response = requests.Response()
            response.status_code = 429
            response.headers["Retry-After"] = str(self.retry_after)
            response._content = b'{"error":{"status":429,"message":"Example rate limit"}}'
            return response
        if self.stop_before_apply:
            self.stop_before_apply = False
            raise ProcessStopped()
        if path.endswith("/items"):
            if method == "PUT":
                self.uris = list(json["uris"])
            elif method == "POST":
                position = json.get("position", len(self.uris))
                self.uris[position:position] = json["uris"]
            else:
                raise AssertionError(f"Unexpected method {method}")
        else:
            assert method == "PUT" and path == f"/playlists/{PLAYLIST}"
            self.metadata.update(json)
        self.snapshot += 1
        self.calls += 1
        if self.calls == self.cut:
            raise ProcessStopped()
        response = requests.Response()
        response.status_code = 200
        response._content = json_module.dumps({"snapshot_id": str(self.snapshot)}).encode()
        return response


@pytest.fixture
def setup_worker(db_app, monkeypatch, sample_token):
    workspace = new_workspace(spotify_id="alice", display_name="Alice")
    db.session.add(workspace)
    db.session.commit()
    repository = OperationRepository()

    def build(world, handler, *, use_http_transport=False, auth_manager=None):
        def api_factory(_user):
            api = SpotifyAPI(TokenInfo.from_dict(sample_token), auth_manager=auth_manager)
            if use_http_transport:
                api._http._session.trust_env = False
            else:
                monkeypatch.setattr(api._http._session, "request", world.send)
            return api

        monkeypatch.setattr(OperationRuntime, "read_resource", lambda self, key: world.observe(key))
        monkeypatch.setattr(OperationRuntime, "read_snapshot", lambda self, key: world.observe(key)["snapshot_id"])
        return OperationWorker(db_app, repository=repository, handlers={"example": handler},
                               api_factory=api_factory, heartbeat_interval=0)

    def accept():
        return repository.enqueue(kind="example", workspace_id=workspace.id, targets=[PLAYLIST], payload={"version": 1})

    def expire(operation_id):
        with repository.engine.begin() as connection:
            connection.execute(update(JobExecution).where(JobExecution.id == operation_id).values(
                lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
            ))

    return repository, build, accept, expire


@pytest.mark.parametrize("cut", [1, 2, 3])
def test_worker_recovery_reuses_frozen_replacement_after_response_loss(setup_worker, cut):
    repository, build, accept, expire = setup_worker
    baseline = [f"spotify:track:{index:022d}" for index in range(250)]
    desired = list(reversed(baseline))
    world = SpotifyWorld(baseline)
    world.cut = cut

    def handler(runtime):
        frozen = runtime.prepare("desired", lambda: desired)
        return runtime.step("replace", lambda: {"success": runtime.api.update_playlist_tracks(PLAYLIST, frozen)})

    accepted = accept()
    with pytest.raises(ProcessStopped):
        build(world, handler).run_once()
    expire(accepted.id)
    world.cut = None
    assert build(world, handler).run_once() is True
    assert repository.get(accepted.id).state == "succeeded"
    assert world.uris == desired
    assert world.calls == 3


def test_cached_step_advances_its_plans_before_resuming_the_next_step(setup_worker):
    repository, build, accept, expire = setup_worker
    world = SpotifyWorld(["spotify:track:baseline"])
    world.cut = 2

    def handler(runtime):
        runtime.step("first", lambda: {"success": runtime.api.playlist_add_items(PLAYLIST, ["spotify:track:first"])})
        return runtime.step("second", lambda: {
            "success": runtime.api.playlist_add_items(PLAYLIST, ["spotify:track:second"]),
        })

    accepted = accept()
    with pytest.raises(ProcessStopped):
        build(world, handler).run_once()
    expire(accepted.id)
    world.cut = None
    assert build(world, handler).run_once() is True
    assert repository.get(accepted.id).state == "succeeded"
    assert world.uris == ["spotify:track:baseline", "spotify:track:first", "spotify:track:second"]
    assert world.calls == 2


def test_worker_recovery_preserves_an_external_edit(setup_worker):
    repository, build, accept, expire = setup_worker
    world = SpotifyWorld(["spotify:track:baseline"])
    world.cut = 1

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])}

    accepted = accept()
    with pytest.raises(ProcessStopped):
        build(world, handler).run_once()
    expire(accepted.id)
    world.cut = None
    world.uris = ["spotify:track:external-edit"]
    world.snapshot += 1
    assert build(world, handler).run_once() is True
    assert repository.get(accepted.id).state == "needs_attention"
    assert world.uris == ["spotify:track:external-edit"]
    assert world.calls == 1


def test_worker_crash_during_compensation_resumes_only_the_rollback(setup_worker):
    repository, build, accept, expire = setup_worker
    baseline = ["spotify:track:baseline"]
    world = SpotifyWorld(baseline)
    world.cut = 2
    handler_calls = []

    def handler(runtime):
        handler_calls.append(True)
        runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])
        raise ValueError("Example failure after the confirmed write")

    accepted = accept()
    with pytest.raises(ProcessStopped):
        build(world, handler).run_once()
    assert repository.get(accepted.id).state == "compensating"
    expire(accepted.id)
    world.cut = None
    assert build(world, handler).run_once() is True
    assert repository.get(accepted.id).state == "rolled_back"
    assert world.uris == baseline
    assert handler_calls == [True]


def test_worker_defers_a_rate_limited_plan_until_its_durable_deadline(setup_worker):
    repository, build, accept, expire = setup_worker
    world = SpotifyWorld(["spotify:track:baseline"])
    world.retry_after = 120

    def handler(runtime):
        return runtime.step("replace", lambda: {
            "success": runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"]),
        })

    accepted = accept()
    assert build(world, handler).run_once() is False
    row = repository.get(accepted.id)
    assert row.state == "running"
    assert row.completed_at is None and row.lease_owner is None
    assert row.lease_expires_at > datetime.now(timezone.utc) + timedelta(seconds=100)
    assert world.attempts == 1 and world.calls == 0
    assert build(world, handler).run_once() is False
    assert world.attempts == 1

    # Another wake and an expired claim cannot override the persisted provider hint.
    expire(accepted.id)
    assert build(world, handler).run_once() is False
    assert world.attempts == 1
    world.retry_after = None
    row = repository.get(accepted.id)
    journal = row.journal
    for plan in journal["plans"]:
        for batch in plan["batches"]:
            batch["next_attempt_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with repository.engine.begin() as connection:
        connection.execute(update(JobExecution).where(JobExecution.id == accepted.id).values(journal=journal))
    expire(accepted.id)
    assert build(world, handler).run_once() is True
    assert repository.get(accepted.id).state == "succeeded"
    assert world.uris == ["spotify:track:desired"]
    assert world.attempts == 2


@pytest.mark.parametrize("retry_after", [None, 120])
@pytest.mark.parametrize("crash_after_rejection", [False, True])
def test_terminal_quota_rejection_never_retries_forward_and_restores_only_after_hint(
    setup_worker, monkeypatch, retry_after, crash_after_rejection,
):
    repository, build, accept, expire = setup_worker
    baseline = [f"spotify:track:{index:022d}" for index in range(250)]
    desired = list(reversed(baseline))
    world = SpotifyWorld(baseline)
    transport = world.send
    handler_calls, rejected = [], []

    def send(method, url, **kwargs):
        if world.attempts == 1:
            world.attempts += 1
            rejected.append((method, kwargs["json"]))
            response = requests.Response()
            response.status_code = 429
            if retry_after is not None:
                response.headers["Retry-After"] = str(retry_after)
            response._content = b'{"error":{"status":429,"reason":"QUOTA_EXCEEDED"}}'
            return response
        return transport(method, url, **kwargs)

    world.send = send

    def handler(runtime):
        handler_calls.append(True)
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, desired)}

    checkpoint = repository.checkpoint
    stopped = []

    def cut(lease, document, **kwargs):
        value = checkpoint(lease, document, **kwargs)
        if crash_after_rejection and not stopped and any(
            item.get("last_http_status") == 429 for plan in document.get("plans", []) for item in plan["batches"]
        ):
            stopped.append(True)
            raise ProcessStopped()
        return value

    monkeypatch.setattr(repository, "checkpoint", cut)
    accepted = accept()
    if crash_after_rejection:
        with pytest.raises(ProcessStopped):
            build(world, handler).run_once(accepted.id)
        expire(accepted.id)
    else:
        completed = build(world, handler).run_once(accepted.id)
        assert completed is (retry_after is None)

    if retry_after is not None:
        reads = []
        observe = world.observe
        world.observe = lambda playlist: (reads.append(playlist), observe(playlist))[1]
        expire(accepted.id)
        assert build(world, handler).run_once(accepted.id) is False
        assert world.attempts == 2 and reads == []
        journal = repository.get(accepted.id).journal
        for plan in journal["plans"]:
            for item in plan["batches"]:
                if item.get("next_attempt_at"):
                    item["next_attempt_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        with repository.engine.begin() as connection:
            connection.execute(update(JobExecution).where(JobExecution.id == accepted.id).values(journal=journal))
        expire(accepted.id)

    if crash_after_rejection or retry_after is not None:
        assert build(world, handler).run_once(accepted.id) is True
    row = repository.get(accepted.id)
    assert row.state == "rolled_back"
    assert world.uris == baseline
    assert handler_calls == [True]
    assert len(rejected) == 1
    assert row.journal["plans"][0]["batches"][1]["terminal_rejection"] == "quota_exceeded"


def test_worker_defers_rate_limited_compensation_without_finishing_it(setup_worker):
    repository, build, accept, expire = setup_worker
    baseline = ["spotify:track:baseline"]
    world = SpotifyWorld(baseline)

    def handler(runtime):
        runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])
        world.retry_after = 120
        raise ValueError("Example failure requiring compensation")

    accepted = accept()
    assert build(world, handler).run_once() is False
    row = repository.get(accepted.id)
    assert row.state == "compensating"
    assert row.completed_at is None and row.lease_owner is None
    assert row.lease_expires_at > datetime.now(timezone.utc) + timedelta(seconds=100)
    assert world.calls == 1 and world.attempts == 2


@pytest.mark.parametrize("retry_after", [None, 120])
@pytest.mark.parametrize("crash_after_rejection", [False, True])
def test_terminal_quota_during_compensation_requires_review_without_retrying(
    setup_worker, monkeypatch, retry_after, crash_after_rejection,
):
    repository, build, accept, expire = setup_worker
    baseline, desired = ["spotify:track:baseline"], ["spotify:track:desired"]
    world = SpotifyWorld(baseline)
    transport = world.send

    def send(method, url, **kwargs):
        if world.attempts == 1:
            world.attempts += 1
            response = requests.Response()
            response.status_code = 429
            if retry_after is not None:
                response.headers["Retry-After"] = str(retry_after)
            response._content = b'{"error":{"status":429,"reason":"QUOTA_EXCEEDED"}}'
            return response
        return transport(method, url, **kwargs)

    world.send = send

    def handler(runtime):
        runtime.api.update_playlist_tracks(PLAYLIST, desired)
        raise ValueError("Example failure requiring restoration")

    checkpoint = repository.checkpoint
    stopped = []

    def cut(lease, document, **kwargs):
        value = checkpoint(lease, document, **kwargs)
        if crash_after_rejection and not stopped and any(
            item.get("last_http_status") == 429
            for plan in document.get("compensation", []) for item in plan["batches"]
        ):
            stopped.append(True)
            raise ProcessStopped()
        return value

    monkeypatch.setattr(repository, "checkpoint", cut)
    accepted = accept()
    if crash_after_rejection:
        with pytest.raises(ProcessStopped):
            build(world, handler).run_once(accepted.id)
    else:
        assert build(world, handler).run_once(accepted.id) is (retry_after is None)
    if retry_after is not None:
        reads = []
        observe = world.observe
        world.observe = lambda playlist: (reads.append(playlist), observe(playlist))[1]
        expire(accepted.id)
        assert build(world, handler).run_once(accepted.id) is False
        assert world.attempts == 2 and reads == []
        journal = repository.get(accepted.id).journal
        for plan in journal["compensation"]:
            for item in plan["batches"]:
                if item.get("next_attempt_at"):
                    item["next_attempt_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        with repository.engine.begin() as connection:
            connection.execute(update(JobExecution).where(JobExecution.id == accepted.id).values(journal=journal))
    if crash_after_rejection or retry_after is not None:
        expire(accepted.id)
        assert build(world, handler).run_once(accepted.id) is True
    assert repository.get(accepted.id).state == "needs_attention"
    assert world.uris == desired
    assert world.attempts == 2 and world.calls == 1


def test_ambiguous_baseline_without_provider_settlement_stays_untouched(setup_worker):
    repository, build, accept, expire = setup_worker
    baseline = ["spotify:track:baseline"]
    world = SpotifyWorld(baseline)
    world.stop_before_apply = True
    world.settled = False

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])}

    accepted = accept()
    with pytest.raises(ProcessStopped):
        build(world, handler).run_once()
    expire(accepted.id)
    assert build(world, handler).run_once() is True
    assert repository.get(accepted.id).state == "needs_attention"
    assert world.uris == baseline
    assert world.calls == 0 and world.attempts == 1


def test_caught_service_failure_never_resumes_the_rejected_forward_write(setup_worker):
    repository, build, accept, expire = setup_worker
    baseline = ["spotify:track:baseline"]
    world = SpotifyWorld(baseline)
    world.reject_once = True

    def handler(runtime):
        try:
            runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])
        except SpotifyWriteRejectedError:
            return {"success": False, "message": "The save was rejected.", "target_status": "not_written"}
        raise AssertionError("The first write must be rejected")

    accepted = accept()
    assert build(world, handler).run_once() is True
    row = repository.get(accepted.id)
    assert row.state == "failed"
    assert row.journal["result"]["target_status"] == "not_written"
    assert world.uris == baseline
    assert world.calls == 0 and world.attempts == 1


def test_crash_before_compensation_planning_retains_the_abort_direction(setup_worker):
    repository, build, accept, expire = setup_worker
    baseline = [f"spotify:track:{index:022d}" for index in range(250)]
    desired = list(reversed(baseline))
    world = SpotifyWorld(baseline)
    world.reject_on_attempt = 2
    handler_calls = []

    def handler(runtime):
        handler_calls.append(True)
        try:
            runtime.api.update_playlist_tracks(PLAYLIST, desired)
        except SpotifyWriteRejectedError:
            world.crash_read = True
            return {"success": False, "message": "The save did not complete."}
        raise AssertionError("The second batch must be rejected")

    accepted = accept()
    with pytest.raises(ProcessStopped):
        build(world, handler).run_once()
    assert repository.get(accepted.id).journal["phase"] == "forward"
    assert world.calls == 1
    expire(accepted.id)
    assert build(world, handler).run_once() is True
    assert repository.get(accepted.id).state == "rolled_back"
    assert world.uris == baseline
    assert handler_calls == [True]


@pytest.mark.parametrize("boundary", ["pre-wire", "pre-wire interrupted", "post-wire"])
def test_worker_withdrawal_at_the_wire_boundary(setup_worker, monkeypatch, boundary):
    from contextlib import contextmanager

    from sqlalchemy.orm import Session
    from urllib3.connection import HTTPSConnection
    from urllib3.connectionpool import HTTPSConnectionPool

    from raccoon.models.db import SpotifyGrantErasure
    from raccoon.services.account_closure import maintain_page
    from raccoon.services.blocking_incidents import BlockingIncident
    from raccoon.services.withdrawal_status import read_withdrawal_status
    from raccoon.services.workspace_control import reserve_operation_dispatch, withdraw_workspace
    from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked

    repository, build, accept, expire = setup_worker
    baseline = ["spotify:track:baseline"]
    desired = ["spotify:track:desired"]
    world = SpotifyWorld(baseline)
    accepted = accept()
    incidents = []
    wire_writes = []
    withdrawal = None

    def withdraw():
        nonlocal withdrawal
        with Session(repository.engine) as storage, storage.begin():
            withdrawal = withdraw_workspace(storage, accepted.workspace_id)

    @contextmanager
    def reserve(engine, workspace_id):
        batch = repository.get(accepted.id).journal["plans"][0]["batches"][0]
        assert batch["state"] == "dispatched" and batch["attempts"] == 1
        if boundary != "post-wire":
            withdraw()
        with reserve_operation_dispatch(engine, workspace_id):
            yield
        if boundary == "post-wire":
            withdraw()
            raise SpotifyDispatchBlocked()

    def fake_write(_connection, method, url, *, body, **kwargs):
        wire_writes.append((method, url, json_module.loads(body)))
        world.uris = desired

    monkeypatch.setattr("raccoon.worker.reserve_operation_dispatch", reserve)
    monkeypatch.setattr("raccoon.worker.report_blocking_incident", incidents.append)
    monkeypatch.setattr(HTTPSConnectionPool, "_validate_conn", lambda *_: None)
    monkeypatch.setattr(HTTPSConnection, "request", fake_write)
    monkeypatch.setattr(HTTPSConnection, "getresponse", lambda *_: pytest.fail("No response is available"))

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, desired)}

    worker = build(world, handler, use_http_transport=True)
    if boundary == "pre-wire interrupted":
        checkpoint = repository.checkpoint

        def interrupt_after_checkpoint(*args, **kwargs):
            saved = checkpoint(*args, **kwargs)
            if withdrawal is not None:
                raise ProcessStopped()
            return saved

        monkeypatch.setattr(repository, "checkpoint", interrupt_after_checkpoint)
        with pytest.raises(ProcessStopped):
            worker.run_once(accepted.id)
        expire(accepted.id)
    assert worker.run_once(accepted.id)
    row = repository.get(accepted.id)
    batch = row.journal["plans"][0]["batches"][0]
    result = row.journal["result"]
    assert result["error_code"] == "spotify_access_ended"
    if boundary != "post-wire":
        assert wire_writes == [] and world.uris == baseline
        assert row.state == "failed" and result["target_status"] == "not_written"
        assert incidents == []
        assert batch["state"] == "prepared" and batch["attempts"] == 0
        assert batch["snapshot_before"] is None
        assert "dispatched_at" not in batch and "transport_error" not in batch
    else:
        assert wire_writes == [("PUT", f"/v1/playlists/{PLAYLIST}/items", {"uris": desired})]
        assert world.uris == desired
        assert row.state == "needs_attention" and result["target_status"] == "unknown"
        assert result["confirmed_batches"] == 0
        assert incidents == [BlockingIncident.OPERATION_OUTCOME_UNKNOWN]
        assert batch["state"] == "dispatched" and batch["attempts"] == 1

    outcome_unknown = boundary == "post-wire"
    expected_status = "outcome_unknown" if outcome_unknown else "none"
    cache = Mock()
    cache.purge_account_page.return_value = (0, True)
    monkeypatch.setattr("raccoon.get_spotify_cache", lambda: cache)
    with Session(repository.engine) as storage:
        assert read_withdrawal_status(storage, accepted.workspace_id) == expected_status
        maintain_page(storage)
        assert storage.get(JobExecution, accepted.id) is None
        receipt = storage.get(SpotifyGrantErasure, (accepted.workspace_id, withdrawal.generation))
        assert receipt.outcome_unknown is outcome_unknown
        assert read_withdrawal_status(storage, accepted.workspace_id) == expected_status


@pytest.mark.parametrize("attempts_before_denial", [0, 1], ids=["runtime-api", "at-the-lock"])
def test_worker_restores_dispatch_when_preflight_is_denied(setup_worker, monkeypatch, attempts_before_denial):
    from contextlib import contextmanager

    from sqlalchemy.orm import Session

    from raccoon.services.workspace_control import reserve_operation_dispatch, withdraw_workspace
    from raccoon.spotify.dispatch_guard import authorize_spotify_wire

    repository, build, accept, _expire = setup_worker
    world = SpotifyWorld(["spotify:track:baseline"])
    accepted = accept()
    check_dispatch, send = repository.check_dispatch, world.send

    def withdraw_after_dispatch():
        document = repository.get(accepted.id).journal or {}
        if any(batch["state"] == "dispatched" and batch["attempts"] == attempts_before_denial
               for step in document.get("plans", []) for batch in step["batches"]):
            with Session(repository.engine) as session, session.begin():
                withdraw_workspace(session, accepted.workspace_id)

    def withdraw_at_preflight(lease, operation, *, storage=None):
        if storage is None:
            withdraw_after_dispatch()
        return check_dispatch(lease, operation, storage=storage)

    def send_through_the_wire(method, url, **kwargs):
        with authorize_spotify_wire():
            return send(method, url, **kwargs)

    @contextmanager
    def reserve(engine, workspace_id):
        withdraw_after_dispatch()
        with reserve_operation_dispatch(engine, workspace_id):
            yield

    monkeypatch.setattr(repository, "check_dispatch", withdraw_at_preflight)
    monkeypatch.setattr(world, "send", send_through_the_wire)
    monkeypatch.setattr("raccoon.worker.reserve_operation_dispatch", reserve)

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])}

    assert build(world, handler).run_once(accepted.id)
    assert world.attempts == 0
    row = repository.get(accepted.id)
    assert row.state == "failed" and row.journal["result"]["target_status"] == "not_written"
    batch = row.journal["plans"][0]["batches"][0]
    assert batch["state"] == "prepared" and batch["attempts"] == 0
    assert "dispatched_at" not in batch and "transport_error" not in batch


def test_worker_pre_wire_denial_restores_only_the_blocked_http_retry(setup_worker, monkeypatch):
    from contextlib import contextmanager

    from sqlalchemy.orm import Session

    from raccoon.services.workspace_control import reserve_operation_dispatch, withdraw_workspace
    from raccoon.spotify.dispatch_guard import authorize_spotify_wire

    repository, build, accept, _expire = setup_worker
    world = SpotifyWorld(["spotify:track:baseline"])
    accepted = accept()
    sent, rejected = [], []

    def send(method, url, **kwargs):
        with authorize_spotify_wire():
            sent.append((method, url))
        response = requests.Response()
        response.status_code = 401
        return response

    def refresh_token(token):
        rejected.append(repository.get(accepted.id).journal["plans"][0]["batches"][0])
        return token

    @contextmanager
    def reserve(engine, workspace_id):
        if rejected:
            batch = repository.get(accepted.id).journal["plans"][0]["batches"][0]
            assert batch["state"] == "dispatched" and batch["attempts"] == 2
            with Session(engine) as storage, storage.begin():
                withdraw_workspace(storage, workspace_id)
        with reserve_operation_dispatch(engine, workspace_id):
            yield

    monkeypatch.setattr(world, "send", send)
    monkeypatch.setattr("raccoon.worker.reserve_operation_dispatch", reserve)
    auth_manager = Mock()
    auth_manager.refresh_token.side_effect = refresh_token

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])}

    assert build(world, handler, auth_manager=auth_manager).run_once(accepted.id)
    assert len(sent) == len(rejected) == 1
    assert rejected[0]["state"] == "rejected" and rejected[0]["last_http_status"] == 401
    assert rejected[0]["attempts"] == 1
    row = repository.get(accepted.id)
    assert row.journal["plans"][0]["batches"][0] == rejected[0]
    assert row.state == "failed" and row.journal["result"]["target_status"] == "not_written"


def test_worker_defers_a_write_whose_workspace_stays_locked_before_the_wire(setup_worker, monkeypatch):
    from contextlib import contextmanager

    from raccoon.services.workspace_control import reserve_operation_dispatch
    from raccoon.spotify.dispatch_guard import SpotifyDispatchBusy, authorize_spotify_wire

    repository, build, accept, expire = setup_worker
    world = SpotifyWorld(["spotify:track:baseline"])
    accepted = accept()
    busy = [SpotifyDispatchBusy(retry_after=30)]
    send = world.send

    def send_through_the_wire(method, url, **kwargs):
        with authorize_spotify_wire():
            return send(method, url, **kwargs)

    @contextmanager
    def reserve(engine, workspace_id):
        if busy:
            raise busy.pop()
        with reserve_operation_dispatch(engine, workspace_id):
            yield

    monkeypatch.setattr(world, "send", send_through_the_wire)
    monkeypatch.setattr("raccoon.worker.reserve_operation_dispatch", reserve)

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])}

    assert build(world, handler).run_once(accepted.id) is False
    row = repository.get(accepted.id)
    assert row.state == "running" and row.lease_owner is None and row.completed_at is None
    assert row.lease_expires_at > datetime.now(timezone.utc) + timedelta(seconds=20)
    batch = row.journal["plans"][0]["batches"][0]
    assert batch["state"] == "prepared" and batch["attempts"] == 0
    assert "dispatched_at" not in batch and "transport_error" not in batch
    assert world.attempts == 0

    expire(accepted.id)
    assert build(world, handler).run_once(accepted.id) is True
    assert repository.get(accepted.id).state == "succeeded"
    assert world.uris == ["spotify:track:desired"] and world.attempts == 1


def test_worker_defers_a_write_whose_reservation_meets_a_database_error(setup_worker, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    from raccoon.services.workspace_control import reserve_operation_dispatch
    from raccoon.spotify.dispatch_guard import authorize_spotify_wire
    from tests.services.operations.test_read_deferral_budget import make_due

    repository, build, accept, _expire = setup_worker
    world = SpotifyWorld(["spotify:track:baseline"])
    accepted = accept()
    failures = [OperationalError("SELECT ... FOR NO KEY UPDATE", {}, Exception("server closed the connection"))]
    send = world.send

    def send_through_the_wire(method, url, **kwargs):
        with authorize_spotify_wire():
            return send(method, url, **kwargs)

    @contextmanager
    def reserve(engine, workspace_id):
        if failures:
            raise failures.pop()
        with reserve_operation_dispatch(engine, workspace_id):
            yield

    monkeypatch.setattr(world, "send", send_through_the_wire)
    monkeypatch.setattr("raccoon.worker.reserve_operation_dispatch", reserve)

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])}

    assert build(world, handler).run_once(accepted.id) is False
    row = repository.get(accepted.id)
    assert row.state == "running" and row.lease_owner is None and row.completed_at is None
    assert row.lease_expires_at > datetime.now(timezone.utc)
    batch = row.journal["plans"][0]["batches"][0]
    assert batch["state"] == "prepared" and batch["attempts"] == 0
    assert "dispatched_at" not in batch and "transport_error" not in batch
    assert row.journal["read_retry"]["attempts"] == 1  # the wait comes out of the read budget
    assert world.attempts == 0

    make_due(SimpleNamespace(repository=repository), accepted.id)
    assert build(world, handler).run_once(accepted.id) is True
    assert repository.get(accepted.id).state == "succeeded"
    assert world.uris == ["spotify:track:desired"] and world.attempts == 1


def test_worker_waits_out_a_busy_workspace_at_a_read_without_spending_its_read_budget(setup_worker, monkeypatch):
    from raccoon.services.operations.journal import READ_DEFERRAL_LIMIT
    from raccoon.spotify.dispatch_guard import SpotifyDispatchBusy

    repository, build, accept, expire = setup_worker
    world = SpotifyWorld(["spotify:track:baseline"])
    accepted = accept()
    busy_reads = [SpotifyDispatchBusy(retry_after=30) for _ in range(READ_DEFERRAL_LIMIT + 1)]
    observe = world.observe

    def observe_once_free(playlist_id):
        if busy_reads:
            raise busy_reads.pop()
        return observe(playlist_id)

    monkeypatch.setattr(world, "observe", observe_once_free)

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])}

    for _ in range(READ_DEFERRAL_LIMIT + 1):
        assert build(world, handler).run_once(accepted.id) is False
        row = repository.get(accepted.id)
        assert row.lease_owner is None and row.completed_at is None
        assert row.lease_expires_at > datetime.now(timezone.utc) + timedelta(seconds=20)
        assert "read_retry" not in (row.journal or {})
        expire(accepted.id)
    assert build(world, handler).run_once(accepted.id) is True
    assert repository.get(accepted.id).state == "succeeded"
    assert world.uris == ["spotify:track:desired"] and world.attempts == 1


@pytest.mark.parametrize("track_count", [5, 150])
def test_withdrawal_during_sent_write_preserves_response_and_stops_next_batch(setup_worker, track_count):
    from sqlalchemy.orm import Session

    from raccoon.services.workspace_control import withdraw_workspace, withdrawal_is_settled
    from raccoon.spotify.dispatch_guard import check_spotify_dispatch

    repository, build, accept, _expire = setup_worker
    baseline = [f"spotify:track:{index:022d}" for index in range(track_count)]
    accepted = accept()

    class DisconnectingSpotify(SpotifyWorld):
        def observe(self, playlist_id):
            check_spotify_dispatch()
            return super().observe(playlist_id)

        def send(self, method, url, **kwargs):
            response = super().send(method, url, **kwargs)
            with Session(repository.engine) as storage, storage.begin():
                status = withdraw_workspace(storage, accepted.workspace_id)
                assert status.state == "withdrawn"
                assert not withdrawal_is_settled(storage, accepted.workspace_id)
            return response

    world = DisconnectingSpotify(baseline)

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, list(reversed(baseline)))}

    assert build(world, handler).run_once()
    assert world.attempts == 1
    row = repository.get(accepted.id)
    assert row.state == "needs_attention"
    assert row.journal["plans"][0]["batches"][0]["last_http_status"] == 200
    assert row.journal["result"]["target_status"] == "unknown"
    assert row.journal["result"]["confirmed_batches"] == 1
    with Session(repository.engine) as storage:
        assert withdrawal_is_settled(storage, accepted.workspace_id)


def test_restart_after_withdrawal_settles_unknown_without_provider_io(setup_worker, monkeypatch):
    from sqlalchemy.orm import Session

    from raccoon.services.workspace_control import withdraw_workspace, withdrawal_is_settled

    repository, build, accept, expire = setup_worker
    world = SpotifyWorld(["spotify:track:baseline"])
    world.cut = 1
    accepted = accept()
    incidents = []
    monkeypatch.setattr("raccoon.worker.report_blocking_incident", incidents.append)

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(PLAYLIST, ["spotify:track:desired"])}

    with pytest.raises(ProcessStopped):
        build(world, handler).run_once()
    sent_batch = repository.get(accepted.id).journal["plans"][0]["batches"][0]
    with Session(repository.engine) as storage, storage.begin():
        withdraw_workspace(storage, accepted.workspace_id)
    assert not build(world, handler).run_once()
    expire(accepted.id)

    assert build(world, lambda _: pytest.fail("A revoked command cannot restart")).run_once()
    assert world.attempts == 1
    row = repository.get(accepted.id)
    assert row.state == "needs_attention"
    assert sent_batch["state"] == "dispatched"
    assert row.journal["plans"][0]["batches"][0] == sent_batch
    assert row.journal["result"]["target_status"] == "unknown"
    assert row.journal["result"]["confirmed_batches"] == 0
    assert row.journal["result"]["message"].startswith("Outcome unknown")
    from raccoon.services.blocking_incidents import BlockingIncident

    assert incidents == [BlockingIncident.OPERATION_OUTCOME_UNKNOWN]
    with Session(repository.engine) as storage:
        assert withdrawal_is_settled(storage, accepted.workspace_id)
