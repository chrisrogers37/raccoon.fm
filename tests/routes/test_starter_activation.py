"""The starter signs a local fire, preserves original receipts and fences rollback."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import patch

import pytest
from sqlalchemy import event

from config import TestConfig
from raccoon import create_app
from raccoon.enums import BrokenReason, ConnectionStatus
from raccoon.models.db import JobExecution, RoutineActivationReceipt, Schedule, db
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.routine_activation_service import RECEIPT_RETENTION
from raccoon.services.scheduled_admission import admit_scheduled, build_cadence
from raccoon.services.track_lock_service import TrackLockService
from tests.paths import api_path
from tests.playlist_setup_fixtures import SetupSpotify
from tests.routes.live_review_helpers import reviewed_run, serving
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import saved_workspace, session_values, workspace_of

BASE = "/playlist/target/routines"
TRACKS = ["spotify:track:" + letter * 22 for letter in ("A", "B", "C")]
BEFORE_SLOT = datetime(2026, 11, 1, 5, 29, tzinfo=timezone.utc)
FIRST_SLOT = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)


class StarterSpotify(SetupSpotify):
    def __init__(self):
        super().__init__()
        self.tracks = list(TRACKS)

    def get_playlist(self, playlist_id, skip_cache=False):
        value = super().get_playlist(playlist_id, skip_cache=skip_cache)
        return {**value, "snapshot_id": "stable", "items": {"total": len(self.tracks)}}

    def get_playlist_items_raw(self, playlist_id, *, fields=None, limit, offset=0):
        if fields == "total":
            return super().get_playlist_items_raw(playlist_id, fields=fields, limit=limit)
        self.calls.append(("read_items", playlist_id))
        return {
            "items": [{"track": {"uri": uri}} for uri in self.tracks[offset:offset + limit]],
            "total": len(self.tracks),
            "next": None,
            "offset": offset,
        }


@pytest.fixture
def starter(db_app):
    db_app.config.update(SCHEDULER_ENABLED=True)
    return StarterSpotify()


def _draft(key="starter-one"):
    return {
        "request_key": key,
        "starter_policy_version": 1,
        "definition": {
            "job_type": "shuffle",
            "algorithm_name": "BasicShuffle",
            "timing": {"kind": "daily", "time": "01:30", "timezone": "America/New_York"},
        },
    }


def _review(client, key="starter-one"):
    request = _draft(key)
    result = client.post(api_path(f"{BASE}/review"), json=request)
    assert result.status_code == 200, result.json
    return {**request, **{key: result.json[key] for key in ("definition", "intent", "dependency_revision")}}


def _lookup(client, target="target", key="starter-one"):
    return client.get(api_path(f"/playlist/{target}/routines/activation-receipt"), query_string={"request_key": key})


def test_signed_fold_slot_and_local_receipt_survive_replay_and_deletion(auth_client, starter, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return BEFORE_SLOT

    monkeypatch.setattr("raccoon.services.routine_activation_service.datetime", Clock)
    with patch("raccoon.routes.require_auth", return_value=starter):
        request = _review(auth_client)
        assert request["intent"]["starter"]["first_due_at"] == FIRST_SLOT.isoformat()
        altered = {**request, "intent": {**request["intent"], "starter": {
            **request["intent"]["starter"], "first_due_at": "2026-11-01T06:30:00+00:00",
        }}}
        assert auth_client.post(api_path(f"{BASE}/activate"), json=altered).json["error_code"] == "invalid_intent"
        accepted = auth_client.post(api_path(f"{BASE}/activate"), json=request)
        assert accepted.status_code == 200, accepted.json
        assert accepted.json["registration"]["starter_timing"] == {"state": "pending", "scheduled_for": None}
        sid = accepted.json["schedule_id"]
        row = db.session.get(Schedule, sid)
        assert row.starter_first_due_at == FIRST_SLOT
        assert row.definition_changed_at == row.created_at == BEFORE_SLOT

    with patch.object(Clock, "now", return_value=FIRST_SLOT):
        with patch("raccoon.routes.require_auth", return_value=starter):
            assert auth_client.post(api_path(f"{BASE}/activate"), json=request).json["replayed"]
    assert Schedule.query.count() == RoutineActivationReceipt.query.count() == 1

    with patch("raccoon.routes.require_auth", side_effect=AssertionError("lookup called Spotify")):
        receipt = _lookup(auth_client)
        assert receipt.json == {
            "success": True, "status": "accepted_current",
            "schedule_id": sid, "accepted_at": BEFORE_SLOT.isoformat(),
        }
        assert receipt.headers["Cache-Control"] == "no-store"
        assert _lookup(auth_client, target="mine1").json["status"] == "unresolved"
        db.session.delete(db.session.get(Schedule, sid))
        db.session.commit()
        assert _lookup(auth_client).json["status"] == "accepted_deleted"


@pytest.mark.parametrize("expired_key", [False, True])
def test_locked_activation_at_exact_due_requires_new_review(auth_client, starter, monkeypatch, expired_key):
    class Clock(datetime):
        current = BEFORE_SLOT

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr("raccoon.services.routine_activation_service.datetime", Clock)
    if expired_key:
        db.session.add(RoutineActivationReceipt(
            workspace_id=workspace_of("user123").id, request_key="starter-one", payload_hash="a" * 64,
            accepted_at=BEFORE_SLOT - RECEIPT_RETENTION - timedelta(seconds=1),
            schedule_id=15, schedule_created_at=BEFORE_SLOT - RECEIPT_RETENTION,
        ))
        db.session.commit()
    with patch("raccoon.routes.require_auth", return_value=starter):
        request = _review(auth_client)
        Clock.current = FIRST_SLOT
        refused = auth_client.post(api_path(f"{BASE}/activate"), json=request)
        assert (refused.status_code, refused.json["error_code"]) == (409, "starter_due_elapsed")
        Clock.current = BEFORE_SLOT
        duplicate = auth_client.post(api_path(f"{BASE}/activate"), json=request)
        assert (duplicate.status_code, duplicate.json["error_code"]) == (409, "starter_due_elapsed")
    assert Schedule.query.count() == 0
    receipt = RoutineActivationReceipt.query.one()
    assert receipt.rejection_code == "starter_due_elapsed" and receipt.schedule_id is None
    assert _lookup(auth_client).json == {"success": True, "status": "rejected", "error_code": "starter_due_elapsed"}
    assert _lookup(auth_client, target="mine1").json["status"] == "unresolved"


@pytest.mark.parametrize("target,tracks", [("collab", TRACKS), ("target", [TRACKS[0]] * 3)])
def test_owned_and_viable_playlist_required(auth_client, starter, target, tracks):
    starter.tracks = tracks
    with patch("raccoon.routes.require_auth", return_value=starter):
        rejected = auth_client.post(api_path(f"/playlist/{target}/routines/review"), json=_draft())
    assert rejected.status_code == 422
    assert rejected.json["field_errors"][0]["path"] == "definition.target_playlist_id"
    assert Schedule.query.count() == 0


@pytest.mark.parametrize("phase", ["review", "activate"])
def test_a_playlist_that_is_not_read_completely_saves_nothing_and_leaves_one_line(
    auth_client, starter, raccoon_logs, phase,
):
    read = starter.get_playlist_items_raw
    with patch("raccoon.routes.require_auth", return_value=starter):
        request = _review(auth_client) if phase == "activate" else _draft()
        starter.get_playlist_items_raw = lambda *args, **options: {**read(*args, **options), "offset": 1}
        response = auth_client.post(api_path(f"{BASE}/{phase}"), json=request)
    assert (response.status_code, response.json["error_code"]) == (503, "starter_playlist_unavailable")
    assert raccoon_logs.messages.count("Routine playlist check failed (IncompletePlaylistRead)") == 1
    assert Schedule.query.count() == 0


def test_direct_review_respects_scheduler_pause(auth_client, db_app, starter):
    db_app.config["SCHEDULER_ENABLED"] = False
    with patch("raccoon.routes.require_auth", return_value=starter):
        response = auth_client.post(api_path(f"{BASE}/review"), json=_draft())
    assert (response.status_code, response.json["error_code"]) == (409, "starter_unavailable")
    assert not starter.calls


def test_receipt_lookup_refuses_changed_grant(auth_client, starter):
    with patch("raccoon.routes.require_auth", return_value=starter):
        request = _review(auth_client)
        response = auth_client.post(api_path(f"{BASE}/activate"), json=request)
    assert response.status_code == 200, response.json
    assert _lookup(auth_client).json["status"] == "accepted_current"
    connection = workspace_of("user123").spotify_connection
    connection.status = ConnectionStatus.BROKEN
    connection.broken_reason = BrokenReason.APP_REJECTED
    db.session.commit()
    with patch("raccoon.routes.require_auth", side_effect=AssertionError("lookup called Spotify")):
        assert _lookup(auth_client).json["status"] == "accepted_current"
    connection.status = ConnectionStatus.OK
    connection.broken_reason = None
    connection.credential_generation += 1
    db.session.commit()
    with patch("raccoon.routes.require_auth", side_effect=AssertionError("lookup called Spotify")):
        assert _lookup(auth_client).json["status"] == "unresolved"
    with patch("raccoon.routes.require_auth", return_value=starter):
        replay = auth_client.post(api_path(f"{BASE}/activate"), json=request)
    assert (replay.status_code, replay.json["error_code"]) == (409, "activation_grant_changed")


@pytest.fixture
def starter_pg_app(postgres_repository, monkeypatch):
    engine = postgres_repository.engine
    monkeypatch.setattr(TestConfig, "REDIS_URL", None)
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_ENGINE_OPTIONS", {"execution_options": engine.get_execution_options()})
    app = create_app("testing")
    app.config.update(SCHEDULER_ENABLED=True)
    yield app
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.mark.integration
def test_duplicate_activation_replays_after_due_during_commit(starter_pg_app, monkeypatch):
    class Clock(datetime):
        current = BEFORE_SLOT

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr("raccoon.services.routine_activation_service.datetime", Clock)
    app = starter_pg_app
    inserting, release, retry_arrived = Event(), Event(), Event()
    provider = StarterSpotify()

    def before_insert(_mapper, _connection, schedule):
        assert schedule.created_at == BEFORE_SLOT
        inserting.set()
        assert release.wait(30)

    def retry(client, body):
        retry_arrived.set()
        return client.post(api_path(f"{BASE}/activate"), json=body)

    with app.app_context(), patch("raccoon.routes.require_auth", return_value=provider):
        workspace = saved_workspace()
        first, second = app.test_client(), app.test_client()
        for client in (first, second):
            with client.session_transaction() as session:
                session.update(session_values(workspace))
        body = _review(first)
        event.listen(Schedule, "before_insert", before_insert)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first_post = pool.submit(first.post, api_path(f"{BASE}/activate"), json=body)
                try:
                    assert inserting.wait(10)
                    assert _lookup(second).json["status"] == "unresolved"
                    Clock.current = FIRST_SLOT
                    repeat_post = pool.submit(retry, second, body)
                    assert retry_arrived.wait(10)
                finally:
                    release.set()
                accepted, duplicate = first_post.result(timeout=10), repeat_post.result(timeout=10)
        finally:
            event.remove(Schedule, "before_insert", before_insert)
        assert accepted.status_code == duplicate.status_code == 200, (accepted.json, duplicate.json)
        assert duplicate.json["replayed"] and not accepted.json["replayed"]
        assert duplicate.json["schedule_id"] == accepted.json["schedule_id"]
        assert _lookup(second).json["status"] == "accepted_current"
        assert Schedule.query.one().starter_first_due_at == FIRST_SLOT
        assert RoutineActivationReceipt.query.one().accepted_at == BEFORE_SLOT
        assert provider.writes == []


def test_existing_starter_cannot_leave_local_calendar_with_timing_only_edit(auth_client, starter):
    with patch("raccoon.routes.require_auth", return_value=starter):
        accepted = auth_client.post(api_path(f"{BASE}/activate"), json=_review(auth_client))
        assert accepted.status_code == 200, accepted.json
        edit = {
            "request_key": "timing-edit", "schedule_id": accepted.json["schedule_id"],
            "expected_revision": accepted.json["schedule_revision"],
            "definition": {"timing": {"kind": "interval", "interval": "daily"}},
        }
        refusal = auth_client.post(api_path(f"{BASE}/review"), json=edit)
        assert refusal.status_code == 422, refusal.json
        assert refusal.json["field_errors"][0]["path"] == "definition.timing"
        edit["definition"]["timing"] = {"kind": "weekly", "time": "04:45", "timezone": "UTC", "weekday": "mon"}
        review = auth_client.post(api_path(f"{BASE}/review"), json=edit)
        assert review.status_code == 200, review.json
        assert review.json["intent"]["starter"]["policy_version"] == 1
        activate = {**edit, **{key: review.json[key] for key in ("definition", "intent", "dependency_revision")}}
        accepted_edit = auth_client.post(api_path(f"{BASE}/activate"), json=activate)
        assert accepted_edit.status_code == 200, accepted_edit.json
    row = Schedule.query.one()
    assert row.starter_policy_version == 1
    assert row.starter_first_due_at.isoformat() == review.json["intent"]["starter"]["first_due_at"]


def test_activation_rechecks_pins_after_review(auth_client, starter):
    starter.tracks = list(TRACKS[:2])
    with patch("raccoon.routes.require_auth", return_value=starter):
        request = _review(auth_client)
        TrackLockService.toggle_lock(workspace_of("user123").id, "target", TRACKS[0], 0)
        refused = auth_client.post(api_path(f"{BASE}/activate"), json=request)
    assert refused.status_code == 422, refused.json
    assert refused.json["field_errors"][0]["path"] == "definition.target_playlist_id"
    assert Schedule.query.count() == RoutineActivationReceipt.query.count() == 0


def test_unchanged_save_after_due_keeps_reviewed_occurrence_eligible(auth_client, starter, monkeypatch):
    class Clock(datetime):
        current = BEFORE_SLOT

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr("raccoon.services.routine_activation_service.datetime", Clock)
    monkeypatch.setattr("raccoon.services.schedule_notifications.now_utc", lambda: Clock.current)
    with patch("raccoon.routes.require_auth", return_value=starter):
        original = auth_client.post(api_path(f"{BASE}/activate"), json=_review(auth_client))
        assert original.status_code == 200, original.json
        Clock.current = FIRST_SLOT
        edit = {
            "request_key": "no-change", "schedule_id": original.json["schedule_id"],
            "expected_revision": original.json["schedule_revision"], "definition": {},
        }
        review = auth_client.post(api_path(f"{BASE}/review"), json=edit)
        assert review.status_code == 200, review.json
        signed = {**edit, **{name: review.json[name] for name in ("definition", "intent", "dependency_revision")}}
        update = auth_client.post(api_path(f"{BASE}/activate"), json=signed)
        assert update.status_code == 200, update.json
    schedule = Schedule.query.one()
    assert schedule.definition_changed_at == BEFORE_SLOT
    assert RoutineActivationReceipt.query.filter_by(request_key="no-change").one().accepted_at == FIRST_SLOT
    result = admit_scheduled(
        OperationRepository(), schedule.id, build_cadence(schedule).fingerprint, FIRST_SLOT, revalidate_due=True,
    )
    assert result.state == "admitted", result
    assert starter.writes == []


@pytest.mark.parametrize("backend", ["db_app", pytest.param("starter_pg_app", marks=pytest.mark.integration)])
def test_manual_starter_replay_checks_grant_under_admission_lock(backend, request):
    app = request.getfixturevalue(backend)
    app.config.update(SCHEDULER_ENABLED=True)
    with app.app_context():
        workspace = saved_workspace()
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(session_values(workspace))
        schedule = Schedule(
            workspace_id=workspace.id, job_type="shuffle", target_playlist_id="target",
            algorithm_name="BasicShuffle", starter_policy_version=1, timezone="UTC",
            starter_first_due_at=FIRST_SLOT,
        )
        db.session.add(schedule)
        db.session.commit()
        url = api_path(f"/schedules/{schedule.id}/run")
        original = client.get("/api/routines/starter/session").json["scope"]
        assert isinstance(original, str)
        body = {"reviewed_scope": "a" * 64, "starter_session_scope": original}
        key = {"Idempotency-Key": "lost-starter-run"}

        # The client has passed its scope read, but the original POST never arrived.
        # Replace the grant before letting the identical retry reach the queue.
        workspace.spotify_connection.credential_generation += 1
        db.session.commit()
        with patch("raccoon.services.AuthService.get_authenticated_api", autospec=True) as authenticate:
            refused = client.post(url, headers=key, json=body)
            assert refused.status_code == 409, refused.json
            assert "starter session changed" in refused.json["message"]
            assert JobExecution.query.count() == 0

            body["starter_session_scope"] = client.get("/api/routines/starter/session").json["scope"]
            assert client.post(url, headers=key, json=body).status_code == 409
            with serving(StarterSpotify()):
                body.update(reviewed_run(client, schedule.id))
            accepted = client.post(url, headers=key, json=body)
            assert accepted.status_code == 202, accepted.json
            operation = JobExecution.query.one()
            assert operation.payload["command"]["triggered_by"] == "manual"
            assert body["starter_session_scope"] not in operation.payload["intent"].values()

            # Accepted copies are replayed before capture by the exact same key and body.
            workspace.spotify_connection.credential_generation += 1
            db.session.commit()
            replay = client.post(url, headers=key, json=body)
            assert replay.status_code == 202
            assert replay.json["operation_id"] == accepted.json["operation_id"]
            assert JobExecution.query.count() == 1
            authenticate.assert_not_called()
