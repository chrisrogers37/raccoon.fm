"""
Tests for track lock routes.

Covers authentication, validation, and happy paths for
GET /workshop/<id>/locks, POST .../toggle, POST .../unlock-all.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import ANY, MagicMock, patch

import pytest

from raccoon.models.db import TrackLock, db
from raccoon.services.operations.commands.registry import COMMAND_HANDLERS
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.playlist_lock import playlist_lock
from raccoon.services.track_lock_service import TrackLockService, occurrence_date_from_spotify
from raccoon.spotify.api import SpotifyAPI
from raccoon.worker import OperationWorker
from tests.mutable_spotify import MutableSpotify, uri
from tests.paths import api_path
from tests.playlist_setup_fixtures import add_link, add_source
from tests.queued_operations import worker_api
from tests.routes.test_prerequisite_create_busy import held_target
from tests.routes.test_spotify_app import backend_app as backend_app
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_crash_recovery import expire_lease
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import make_workspace, session_values

# =============================================================
# Authentication Tests
# =============================================================


class TestAuthRequired:
    """All lock endpoints require authentication."""

    @patch("raccoon.routes.require_auth")
    def test_get_locks_unauth(self, mock_auth, db_app):
        mock_auth.return_value = None
        with db_app.test_client() as c:
            resp = c.get(api_path("/workshop/pl1/locks"))
            assert resp.status_code == 401

    @patch("raccoon.routes.require_auth")
    def test_toggle_lock_unauth(
        self, mock_auth, db_app
    ):
        mock_auth.return_value = None
        with db_app.test_client() as c:
            resp = c.post(
                api_path("/workshop/pl1/locks/toggle"),
                json={
                    "track_uri": "spotify:track:t1",
                    "position": 0,
                },
            )
            assert resp.status_code == 401

    @patch("raccoon.routes.require_auth")
    def test_unlock_all_unauth(
        self, mock_auth, db_app
    ):
        mock_auth.return_value = None
        with db_app.test_client() as c:
            resp = c.post(
                api_path("/workshop/pl1/locks/unlock-all"),
                json={},
            )
            assert resp.status_code == 401


# =============================================================
# Get Locks Tests
# =============================================================


class TestGetLocks:
    """Tests for GET /workshop/<id>/locks."""

    @patch("raccoon.routes.require_auth")
    def test_get_locks_empty(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.get(api_path("/workshop/pl1/locks"))
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["locks"] == []

    @patch("raccoon.routes.require_auth")
    def test_get_locks_with_data(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()

        # Create a lock
        auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "spotify:track:t1",
                "position": 0,
            },
        )

        resp = auth_client.get(api_path("/workshop/pl1/locks"))
        data = resp.get_json()
        assert data["success"] is True
        assert len(data["locks"]) == 1
        assert data["locks"][0]["track_uri"] == (
            "spotify:track:t1"
        )
        assert data["locks"][0]["lock_tier"] == "standard"


# =============================================================
# Toggle Lock Tests
# =============================================================


class TestToggleLock:
    """Tests for POST /workshop/<id>/locks/toggle."""

    @patch("raccoon.routes.require_auth")
    def test_toggle_creates_standard(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "spotify:track:t1",
                "position": 0,
            },
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["lock"]["lock_tier"] == "standard"

    @patch("raccoon.routes.require_auth")
    def test_toggle_with_stale_lock_id_is_a_409(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "spotify:track:t1",
                "position": 0,
                "lock_id": 987654,
            },
        )
        assert resp.status_code == 409
        assert resp.get_json()["success"] is False
        listing = auth_client.get(api_path("/workshop/pl1/locks"))
        assert listing.get_json()["locks"] == []

    @patch("raccoon.routes.require_auth")
    def test_toggle_upgrades_to_super(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()

        # First toggle -> standard
        auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "spotify:track:t1",
                "position": 0,
            },
        )

        # Second toggle -> super
        resp = auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "spotify:track:t1",
                "position": 0,
            },
        )
        data = resp.get_json()
        assert data["lock"]["lock_tier"] == "super"

    @patch("raccoon.routes.require_auth")
    def test_toggle_unlocks(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()

        # Toggle 3 times: standard -> super -> unlocked
        for _ in range(3):
            resp = auth_client.post(
                api_path("/workshop/pl1/locks/toggle"),
                json={
                    "track_uri": "spotify:track:t1",
                    "position": 0,
                },
            )
        data = resp.get_json()
        assert data["success"] is True
        assert data["lock"] is None

    @patch("raccoon.routes.require_auth")
    def test_toggle_invalid_uri(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "invalid_uri",
                "position": 0,
            },
        )
        assert resp.status_code == 400

    @patch("raccoon.routes.require_auth")
    def test_toggle_missing_body(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/workshop/pl1/locks/toggle")
        )
        assert resp.status_code == 400


# =============================================================
# Unlock All Tests
# =============================================================


class TestUnlockAll:
    """Tests for POST /workshop/<id>/locks/unlock-all."""

    @patch("raccoon.routes.require_auth")
    def test_unlock_all_success(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()

        # Create locks and verify they succeed
        r1 = auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "spotify:track:t1",
                "position": 0,
            },
        )
        assert r1.get_json()["success"] is True

        r2 = auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "spotify:track:t2",
                "position": 1,
            },
        )
        assert r2.get_json()["success"] is True

        # Verify locks exist
        resp = auth_client.get(api_path("/workshop/pl1/locks"))
        assert len(resp.get_json()["locks"]) == 2

        resp = auth_client.post(
            api_path("/workshop/pl1/locks/unlock-all"),
            json={"track_uris": None},
        )
        data = resp.get_json()
        assert data["success"] is True, (
            f"unlock-all failed: {data}"
        )
        assert data["count"] == 2

        # Verify all unlocked
        resp = auth_client.get(api_path("/workshop/pl1/locks"))
        data = resp.get_json()
        assert data["locks"] == []

    @patch("raccoon.routes.require_auth")
    def test_unlock_specific_uris(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()

        auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "spotify:track:t1",
                "position": 0,
            },
        )
        auth_client.post(
            api_path("/workshop/pl1/locks/toggle"),
            json={
                "track_uri": "spotify:track:t2",
                "position": 1,
            },
        )

        resp = auth_client.post(
            api_path("/workshop/pl1/locks/unlock-all"),
            json={
                "track_uris": ["spotify:track:t1"],
            },
        )
        data = resp.get_json()
        assert data["count"] == 1

        # t2 should still be locked
        resp = auth_client.get(api_path("/workshop/pl1/locks"))
        data = resp.get_json()
        assert len(data["locks"]) == 1
        assert data["locks"][0]["track_uri"] == (
            "spotify:track:t2"
        )


class TestUnlockAllListBound:
    def test_over_spotify_playlist_limit_rejected(self, auth_client):
        with patch("raccoon.routes.require_auth") as auth, patch(
            "raccoon.routes.track_locks.TrackLockService.bulk_unlock", autospec=True
        ) as unlock:
            response = auth_client.post(
                api_path("/workshop/pl1/locks/unlock-all"),
                json={"track_uris": [uri(i) for i in range(10_001)]},
            )

        assert response.status_code == 400
        assert response.get_json() == {
            "success": False,
            "error_code": "invalid_request",
            "category": "error",
            "message": "Invalid request.",
        }
        auth.assert_not_called()
        unlock.assert_not_called()

    @pytest.mark.parametrize("body, content_type", [
        *((body, "application/json") for body in ("", "[]", "null", "0", '{"track_uris": [')),
        ('{"track_uris": []}', "application/x-www-form-urlencoded"),
    ])
    def test_only_a_json_object_removes_pins(self, auth_client, body, content_type):
        with patch("raccoon.routes.require_auth") as auth, patch(
            "raccoon.routes.track_locks.TrackLockService.bulk_unlock", autospec=True
        ) as unlock:
            response = auth_client.post(
                api_path("/workshop/pl1/locks/unlock-all"), data=body, content_type=content_type,
            )

        assert response.status_code == 400
        auth.assert_not_called()
        unlock.assert_not_called()

    @pytest.mark.parametrize("body, removed, remaining", [
        ({"track_uris": [uri(i) for i in range(10_000)]}, 1, [uri(10_000)]),
        ({"track_uris": []}, 0, [uri(9_999), uri(10_000)]),
        ({}, 2, []),
    ])
    def test_only_requested_locks_are_removed(self, auth_client, body, removed, remaining):
        with patch("raccoon.routes.require_auth", return_value=MagicMock(spec=SpotifyAPI)):
            for position, track_uri in enumerate([uri(9_999), uri(10_000)]):
                response = auth_client.post(
                    api_path("/workshop/pl1/locks/toggle"),
                    json={"track_uri": track_uri, "position": position},
                )
                assert response.status_code == 200
            response = auth_client.post(api_path("/workshop/pl1/locks/unlock-all"), json=body)
            locks = auth_client.get(api_path("/workshop/pl1/locks"))

        assert response.status_code == 200
        assert response.get_json()["count"] == removed
        assert sorted(lock["track_uri"] for lock in locks.get_json()["locks"]) == remaining


class TestToggleRowIdentity:
    """The toggle request names the pin it cycles."""

    def test_lock_id_is_optional_and_positive(self):
        from pydantic import ValidationError

        from raccoon.schemas.track_lock_requests import TrackLockToggleRequest

        base = {"track_uri": "spotify:track:t1", "position": 1}
        assert TrackLockToggleRequest(**base).lock_id is None
        assert TrackLockToggleRequest(**base, lock_id=3).lock_id == 3
        with pytest.raises(ValidationError):
            TrackLockToggleRequest(**base, lock_id=0)


def _seed_pin(client, track_uri, position, added_at):
    with client.session_transaction() as session:
        workspace_id = session["workspace_id"]
    with client.application.app_context():
        return TrackLockService.toggle_lock(
            workspace_id, "pl1", track_uri, position, added_at=occurrence_date_from_spotify(added_at),
        )


@pytest.mark.parametrize("old_row", ["moved", "removed", "unknown_date"])
def test_pin_newer_copy_after_authorized_observation(auth_client, old_row):
    api = MagicMock(spec=SpotifyAPI)
    old = "2026-10-16T00:00:00Z"
    newer = "2026-12-10T00:00:00Z"
    duplicate = uri(1)
    endpoint = api_path("/workshop/pl1/locks")
    body = {"track_uri": duplicate, "position": 0}
    dates = [newer]
    if old_row != "removed":
        dates.append(old if old_row == "moved" else None)
    api.get_playlist.return_value = api.get_playlist_summary.return_value = {
        "owner": {"id": "user123"}, "snapshot_id": "fresh", "items": {"total": len(dates)},
    }
    api.get_playlist_items_raw.return_value = {
        "offset": 0, "total": len(dates), "next": None,
        "items": [{"item": {"uri": duplicate}, "added_at": date} for date in dates],
    }

    with patch("raccoon.routes.require_auth", return_value=api):
        first_pin = _seed_pin(auth_client, duplicate, 0, old)
        second = auth_client.post(f"{endpoint}/toggle", json={**body, "added_at": newer})
        locks = auth_client.get(endpoint).get_json()["locks"]

    # The access check before the lock, then the two reads around the items.
    assert api.get_playlist_summary.call_count == 3
    api.get_playlist_items_raw.assert_called_once_with("pl1", fields=ANY, limit=50, offset=0)
    if old_row == "unknown_date":
        assert second.status_code == 409
        assert locks == [first_pin]
        return

    assert second.status_code == 200
    new_pin = second.get_json()["lock"]
    assert new_pin["added_at"] == "2026-12-10T00:00:00+00:00"
    assert new_pin["position"] == 0
    assert new_pin["id"] != first_pin["id"]
    expected = [new_pin, {**first_pin, "position": 1}] if old_row == "moved" else [new_pin]
    assert sorted(locks, key=lambda lock: lock["position"]) == expected


@pytest.mark.parametrize("authorized", [True, False])
def test_mismatched_or_unauthorized_observation_cannot_replace_a_pin(auth_client, authorized):
    api = MagicMock(spec=SpotifyAPI)
    old = "2026-10-16T00:00:00Z"
    new = "2026-12-10T00:00:00Z"
    duplicate = uri(1)
    endpoint = api_path("/workshop/pl1/locks")
    body = {"track_uri": duplicate, "position": 0}
    api.get_playlist.return_value = api.get_playlist_summary.return_value = {
        "owner": {"id": "user123" if authorized else "someone_else"},
        "snapshot_id": "fresh",
        "items": {"total": 1},
    }
    api.get_playlist_items_raw.return_value = {
        "offset": 0, "total": 1, "next": None,
        "items": [{"item": {"uri": duplicate}, "added_at": old}],
    }

    with patch("raccoon.routes.require_auth", return_value=api):
        first = _seed_pin(auth_client, duplicate, 0, old)
        reply = auth_client.post(f"{endpoint}/toggle", json={**body, "added_at": new})
        locks = auth_client.get(endpoint).get_json()["locks"]

    assert reply.status_code == (409 if authorized else 403)
    assert locks == [first]
    if not authorized:
        api.get_playlist_items_raw.assert_not_called()


def test_pin_newer_copy_when_a_legacy_pin_still_claims_its_slot(auth_client):
    api = MagicMock(spec=SpotifyAPI)
    duplicate = uri(1)
    endpoint = api_path("/workshop/pl1/locks")
    body = {"track_uri": duplicate, "position": 0}
    api.get_playlist.return_value = api.get_playlist_summary.return_value = {
        "owner": {"id": "user123"}, "snapshot_id": "fresh", "items": {"total": 2},
    }
    with patch("raccoon.routes.require_auth", return_value=api):
        first = auth_client.post(f"{endpoint}/toggle", json=body)
        assert first.status_code == 200
        legacy = first.get_json()["lock"]
        created = datetime.fromisoformat(legacy["created_at"]).astimezone(timezone.utc)
        old = (created - timedelta(days=1)).isoformat()
        new = (created + timedelta(days=1)).isoformat()
        api.get_playlist_items_raw.return_value = {
            "offset": 0, "total": 2, "next": None,
            "items": [{"item": {"uri": duplicate}, "added_at": date} for date in [new, old]],
        }
        second = auth_client.post(f"{endpoint}/toggle", json={**body, "added_at": new})
        locks = auth_client.get(endpoint).get_json()["locks"]

    assert second.status_code == 200
    newer = second.get_json()["lock"]
    assert newer["id"] != legacy["id"]
    assert sorted(locks, key=lambda lock: lock["position"]) == [
        newer, {**legacy, "position": 1, "added_at": old},
    ]


def _observed_copies(track_uri, dates):
    api = MagicMock(spec=SpotifyAPI)
    api.get_playlist.return_value = api.get_playlist_summary.return_value = {
        "owner": {"id": "user123"}, "snapshot_id": "fresh", "items": {"total": len(dates)},
    }
    api.get_playlist_items_raw.return_value = {
        "offset": 0, "total": len(dates), "next": None,
        "items": [{"item": {"uri": track_uri}, "added_at": date} for date in dates],
    }

    def page(_playlist_id, *, limit=50, offset=0, fields=None):
        full = api.get_playlist_items_raw.return_value
        return {
            **full, "offset": offset, "items": full["items"][offset:offset + limit],
            "next": f"https://fake.invalid/items?offset={offset + limit}" if offset + limit < full["total"] else None,
        }

    api.get_playlist_items_raw.side_effect = page
    return api


@pytest.mark.parametrize("action", ["collect_preparing", "collect", "save", "drip"])
def test_pin_configuration_during_same_target_operation(backend_app, monkeypatch, action):
    monkeypatch.setattr("raccoon.services.track_lock_service.MUTATION_TIMEOUT_S", 0.01)
    collect = action in {"collect_preparing", "collect"}
    original = [uri(1), uri(2), uri(3)]
    if collect:
        original = [uri(1), uri(1), uri(2), uri(3), uri(3)]
    with backend_app.app_context():
        workspace = make_workspace()
        add_link(workspace, "collection", target="target")
        add_source(workspace, "persisted", target="target", kind="own")
        values = session_values(workspace)
        if action == "collect_preparing":
            foreign_values = session_values(make_workspace(spotify_id="other"))
            db.session.commit()
        provider = MutableSpotify(
            workspace.spotify_connection, target=original, collection=[uri(4)], persisted=[uri(5)],
        )
    client = backend_app.test_client()
    with client.session_transaction() as session:
        session.update(values)
    endpoint = api_path("/workshop/target/locks")
    pin = {"track_uri": uri(1), "position": 0, "added_at": "2026-10-02T00:00:00Z"}
    web_api = MagicMock(spec=SpotifyAPI)
    if collect:
        read_page = provider.get_playlist_items_raw

        def distinct_second_copy(playlist_id, limit=50, offset=0, fields=None):
            page = read_page(playlist_id, limit=limit, offset=offset)
            if playlist_id == "target" and offset <= 1 < offset + len(page["items"]):
                page["items"][1 - offset]["added_at"] = "2026-10-07T00:00:00Z"
            return page

        provider.get_playlist_items_raw = distinct_second_copy
    if action != "collect":
        web_api.get_playlist_summary.side_effect = provider.get_playlist_summary
        web_api.get_playlist_items_raw.side_effect = provider.get_playlist_items_raw

    if action == "save":
        accepted = client.post(api_path("/workshop/target/commit"), json={
            "baseline_track_uris": original,
            "track_uris": original[::-1],
        })
        after = original[::-1]
    else:
        path = "raid-now" if collect else "drip-now"
        accepted = client.post(api_path(f"/playlist/target/{path}"), json={})
        after = original if collect else [uri(4), *original]
    assert accepted.status_code == 202, accepted.json

    paused, resume = Event(), Event()

    def pause():
        paused.set()
        assert resume.wait(timeout=20)

    if action == "collect_preparing":
        get_playlist, access_check = provider.get_playlist, iter(("target",))

        def pause_first_target_read(playlist_id, **kwargs):
            # The run reads the target once before it has the playlist's turn.
            if playlist_id == "target" and not paused.is_set() and next(access_check, None) is None:
                pause()
            return get_playlist(playlist_id, **kwargs)

        provider.get_playlist = pause_first_target_read
    else:
        provider.on_write = pause
    runner = OperationWorker(backend_app, handlers=COMMAND_HANDLERS,
                             api_factory=lambda _: worker_api(provider, values["spotify_token"]), heartbeat_interval=0)
    with (
        patch("raccoon.routes.require_auth", return_value=web_api),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        worker = pool.submit(runner.run_once, accepted.json["operation_id"])
        try:
            assert paused.wait(timeout=15), (
                worker.result() if worker.done() else "Worker has not reached the provider pause"
            )
            assert client.get(accepted.headers["Location"]).json["operation"]["state"] == "running"
            if action == "collect_preparing":
                assert provider.writes == []
                other = backend_app.test_client()
                with other.session_transaction() as session:
                    session.update(foreign_values)
                foreign = other.post(f"{endpoint}/toggle", json=pin)
                assert (foreign.status_code, foreign.json["error_code"]) == (409, "playlist_busy")
                assert web_api.mock_calls == []
            reply = client.post(f"{endpoint}/toggle", json=pin)
            locks = client.get(endpoint).json["locks"]
            if collect:
                assert reply.status_code == 200, reply.json
                assert locks == [reply.json["lock"]]
                observation = client.post(f"{endpoint}/toggle", json={**pin, "added_at": "2026-10-03T00:00:00Z"})
                assert (observation.status_code, observation.json["error_code"]) == (409, "stale_pin_baseline")
                sibling = client.post(f"{endpoint}/toggle", json={
                    **pin, "position": 1, "added_at": "2026-10-07T00:00:00Z",
                })
                assert sibling.status_code == 200, sibling.json
                ambiguous = client.post(f"{endpoint}/toggle", json={
                    "track_uri": uri(3), "position": 3, "added_at": "2026-10-04T00:00:00Z",
                })
                assert (ambiguous.status_code, ambiguous.json["error_code"]) == (409, "stale_pin_baseline")
                snapshot = client.post(f"{endpoint}/toggle", json={
                    "track_uri": uri(2), "position": 2, "added_at": "2026-10-03T00:00:00Z",
                    "expected_snapshot_id": "0",
                })
                assert (snapshot.status_code, snapshot.json["error_code"]) == (409, "playlist_busy")
                assert sorted(client.get(endpoint).json["locks"], key=lambda lock: lock["position"]) == [
                    *locks, sibling.json["lock"],
                ]
                collection = client.post(api_path("/workshop/collection/locks/toggle"), json=pin)
                assert (collection.status_code, collection.json["error_code"]) == (409, "playlist_busy")
            else:
                assert (reply.status_code, reply.json["error_code"]) == (409, "playlist_busy")
                assert locks == []
                if backend_app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite"):
                    # The worker's process-local mutex is invisible to another web process.
                    with patch("raccoon.services.track_lock_service.playlist_lock", return_value=nullcontext(True)):
                        other_process = client.post(f"{endpoint}/toggle", json=pin)
                    assert (other_process.status_code, other_process.json["error_code"]) == (409, "playlist_busy")
            if action == "collect_preparing":
                # For each pin that reads: the access check, then the two reads around the items.
                assert web_api.get_playlist_summary.call_count == 12
                assert web_api.get_playlist_items_raw.call_count == 4
            else:
                assert web_api.mock_calls == []
        finally:
            resume.set()
        assert worker.result(timeout=30)

        result = client.get(accepted.headers["Location"]).json["operation"]
        assert result["state"] == "succeeded", result
        assert provider.playlists["target"] == after
        if not collect:
            retry = client.post(f"{endpoint}/toggle", json={**pin, "position": after.index(uri(1))})
            assert retry.status_code == 200, retry.json


@pytest.mark.parametrize("action", ["save", "collect"])
def test_deferred_started_operation_reserves_pin_configuration(backend_app, action):
    with backend_app.app_context():
        workspace = make_workspace()
        add_source(workspace, "persisted", target="target", kind="own")
        values = session_values(workspace)
    client = backend_app.test_client()
    with client.session_transaction() as session:
        session.update(values)
    if action == "save":
        accepted = client.post(api_path("/workshop/target/commit"), json={
            "baseline_track_uris": [uri(1)], "track_uris": [uri(2)],
        })
    else:
        accepted = client.post(api_path("/playlist/target/raid-now"), json={})
    assert accepted.status_code == 202, accepted.json

    api = MagicMock(spec=SpotifyAPI)
    endpoint = api_path("/workshop/target/locks")
    pin = {"track_uri": uri(1), "position": 0, "added_at": "2026-10-02T00:00:00Z"}
    with backend_app.app_context():
        repository = OperationRepository()
        row = repository.get(accepted.json["operation_id"])
        lease = repository.claim(operation_id=row.id)
        with repository.target_locks(lease.targets) as acquired:
            assert acquired
            assert repository.begin_execution(lease, row) is None
            repository.checkpoint(lease, {"version": 1, "read_retry": {"resource": "target"}})
            deferred = repository.defer(lease, delay_seconds=60)
        assert deferred.state == "running" and deferred.lease_owner is None
        with playlist_lock("target", timeout_s=0) as acquired:
            assert acquired

    with patch("raccoon.routes.require_auth", return_value=api):
        reply = client.post(f"{endpoint}/toggle", json=pin)
        assert (reply.status_code, reply.json["error_code"]) == (409, "playlist_busy")
        assert client.get(endpoint).json["locks"] == []
    assert api.mock_calls == []


@pytest.mark.parametrize("change", ["lease_replaced", "collect_finished"])
def test_pin_live_read_cannot_outlast_the_collect_reservation(backend_app, change):
    with backend_app.app_context():
        workspace = make_workspace()
        add_source(workspace, "persisted", target="target", kind="own")
        values = session_values(workspace)
    client = backend_app.test_client()
    with client.session_transaction() as session:
        session.update(values)
    accepted = client.post(api_path("/playlist/target/raid-now"), json={})
    assert accepted.status_code == 202
    operation_id = accepted.json["operation_id"]
    endpoint = api_path("/workshop/target/locks")
    stamp = "2026-10-02T00:00:00Z"
    api = _observed_copies(uri(1), [stamp])
    read_page = api.get_playlist_items_raw.side_effect

    with backend_app.app_context():
        repository = OperationRepository()
        lease = repository.claim(operation_id=operation_id)
        row = repository.get(operation_id)
        assert repository.begin_execution(lease, row) is None

        def change_during_read(*args, **kwargs):
            # This exclusive write would block if the pin request kept its PostgreSQL row fence during the read.
            if change == "collect_finished":
                repository.finish(lease, "succeeded", result={})
            else:
                repository.defer(lease)
                expire_lease(repository, operation_id)
                reclaimed = repository.claim(operation_id=operation_id)
                assert reclaimed is not None and reclaimed.owner != lease.owner
            return read_page(*args, **kwargs)

        api.get_playlist_items_raw.side_effect = change_during_read
        with patch("raccoon.routes.require_auth", return_value=api):
            reply = client.post(f"{endpoint}/toggle", json={"track_uri": uri(1), "position": 0, "added_at": stamp})
            assert (reply.status_code, reply.json["error_code"]) == (409, "playlist_busy")
            assert client.get(endpoint).json["locks"] == []
    api.get_playlist_items_raw.assert_called_once_with("target", fields=ANY, limit=50, offset=0)


def test_pin_requiring_observation_waits_for_target_writer(auth_client, db_app, monkeypatch):
    monkeypatch.setattr("raccoon.services.track_lock_service.MUTATION_TIMEOUT_S", 0.01)
    track_uri = uri(1)
    old, new = "2026-10-16T00:00:00Z", "2026-10-17T00:00:00Z"
    endpoint = api_path("/workshop/pl1/locks")
    url = f"{endpoint}/toggle"
    body = {"track_uri": track_uri, "position": 0}
    api = _observed_copies(track_uri, [new, old])

    with patch("raccoon.routes.require_auth", return_value=api):
        pin = _seed_pin(auth_client, track_uri, 0, old)
        with held_target(db_app, "pl1", playlist_lock):
            refused = auth_client.post(url, json={**body, "added_at": new})
            assert refused.status_code == 409
            assert refused.json["error_code"] == "playlist_busy"
            assert auth_client.get(endpoint).json["locks"] == [pin]
            assert api.mock_calls == []

        retried = auth_client.post(url, json={**body, "added_at": new})
        assert retried.status_code == 200
        assert sorted(auth_client.get(endpoint).json["locks"], key=lambda lock: lock["position"]) == [
            retried.json["lock"], {**pin, "position": 1},
        ]
    api.get_playlist_items_raw.assert_called_once_with("pl1", fields=ANY, limit=50, offset=0)


def test_sqlite_discards_observation_if_a_writer_finishes_during_the_read(auth_client):
    track_uri = uri(1)
    old, new = "2026-10-16T00:00:00Z", "2026-10-17T00:00:00Z"
    endpoint = api_path("/workshop/pl1/locks")
    body = {"track_uri": track_uri, "position": 0}
    api = _observed_copies(track_uri, [new, old])

    with patch("raccoon.routes.require_auth", return_value=api):
        first = _seed_pin(auth_client, track_uri, 0, old)
        accepted = auth_client.post(api_path("/workshop/pl1/commit"), json={
            "baseline_track_uris": [track_uri], "track_uris": [uri(2)],
        })
        assert accepted.status_code == 202

        def finish_writer(*args, **kwargs):
            repository = OperationRepository()
            row = repository.get(accepted.json["operation_id"])
            lease = repository.claim(operation_id=row.id)
            assert repository.begin_execution(lease, row) is None
            repository.finish(lease, "succeeded")
            return api.get_playlist_items_raw.return_value

        api.get_playlist_items_raw.side_effect = finish_writer
        refused = auth_client.post(f"{endpoint}/toggle", json={**body, "added_at": new})
        assert (refused.status_code, refused.json["error_code"]) == (409, "playlist_busy")
        assert auth_client.get(endpoint).json["locks"] == [first]
    api.get_playlist_items_raw.assert_called_once_with("pl1", fields=ANY, limit=50, offset=0)


@pytest.mark.parametrize("existing_pin", ["dated", "legacy", "same_date_copy"])
def test_pin_at_empty_slot_checks_for_a_pin_on_the_observed_copy(auth_client, existing_pin):
    track_uri = uri(1)
    endpoint = api_path("/workshop/pl1/locks")
    now = datetime.now(timezone.utc)
    original_date = (now - timedelta(days=1)).isoformat()
    current_date = original_date if existing_pin == "same_date_copy" else (now + timedelta(days=1)).isoformat()
    api = _observed_copies(track_uri, [current_date, original_date])

    with patch("raccoon.routes.require_auth", return_value=api):
        first_pin = _seed_pin(auth_client, track_uri, 0, None if existing_pin == "legacy" else original_date)
        if existing_pin == "same_date_copy":
            missing_baseline = auth_client.post(f"{endpoint}/toggle", json={
                "track_uri": track_uri, "position": 1, "added_at": original_date,
            })
            assert (missing_baseline.status_code, missing_baseline.json["error_code"]) == (409, "stale_pin_baseline")
            api.reset_mock()

        second = auth_client.post(f"{endpoint}/toggle", json={
            "track_uri": track_uri, "position": 1, "added_at": original_date,
            **({"expected_snapshot_id": "fresh"} if existing_pin == "same_date_copy" else {}),
        })
        locks = auth_client.get(endpoint).get_json()["locks"]

    api.get_playlist_items_raw.assert_called_once_with("pl1", fields=ANY, limit=50, offset=0)
    assert second.status_code == 409
    assert locks == [first_pin]


def test_dated_request_does_not_cycle_a_legacy_pin_with_an_undated_sibling(auth_client):
    track_uri = uri(1)
    endpoint = api_path("/workshop/pl1/locks")
    added_at = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    api = _observed_copies(track_uri, [added_at, None])
    body = {"track_uri": track_uri, "position": 0}

    with patch("raccoon.routes.require_auth", return_value=api):
        first = auth_client.post(f"{endpoint}/toggle", json=body)
        assert first.status_code == 200
        reply = auth_client.post(f"{endpoint}/toggle", json={**body, "added_at": added_at})
        locks = auth_client.get(endpoint).get_json()["locks"]

    assert reply.status_code == 409
    assert locks == [first.get_json()["lock"]]


def test_expired_stale_slot_does_not_block_a_verified_new_pin(auth_client):
    track_uri = uri(1)
    endpoint = api_path("/workshop/pl1/locks")
    old, sibling, new = [
        f"2026-10-{day}T00:00:00Z" for day in (16, 17, 18)
    ]
    api = _observed_copies(track_uri, [new, old, sibling])
    url = f"{endpoint}/toggle"

    with patch("raccoon.routes.require_auth", return_value=api):
        first = _seed_pin(auth_client, track_uri, 0, old)
        second = _seed_pin(auth_client, track_uri, 1, sibling)
        expired_id = first["id"]
        with auth_client.application.app_context():
            db.session.get(TrackLock, expired_id).expires_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
            db.session.commit()
        stale_request = auth_client.post(url, json={
            "track_uri": track_uri, "position": 0, "added_at": old, "lock_id": expired_id,
        })
        reply = auth_client.post(url, json={"track_uri": track_uri, "position": 0, "added_at": new})
        locks = auth_client.get(endpoint).get_json()["locks"]

    assert stale_request.status_code == 409
    assert reply.status_code == 200
    replacement = reply.get_json()["lock"]
    assert replacement["id"] != expired_id
    assert sorted(locks, key=lambda lock: lock["position"]) == [replacement, second]
    with auth_client.application.app_context():
        assert db.session.get(TrackLock, expired_id) is None


@pytest.mark.parametrize("case", ["dated", "undated", "relocated"])
@pytest.mark.parametrize("permanent", [False, True])
def test_explicit_create_cannot_cycle_an_active_pin(auth_client, case, permanent):
    track_uri = uri(1)
    added_at = None if case == "undated" else "2026-10-16T00:00:00Z"
    endpoint = api_path("/workshop/pl1/locks")
    url = f"{endpoint}/toggle"
    original = {"track_uri": track_uri, "position": 0, "added_at": added_at}
    dates = [added_at, None] if case == "relocated" else [added_at]
    api = _observed_copies(track_uri, dates)

    with patch("raccoon.routes.require_auth", return_value=api):
        pin = auth_client.post(url, json={**original, "expected_snapshot_id": "fresh"}).get_json()["lock"]
        if permanent:
            pin = auth_client.post(url, json={**original, "lock_id": pin["id"]}).get_json()["lock"]
        request = {**original, "expected_snapshot_id": "fresh"}
        if case == "relocated":
            api.get_playlist_items_raw.return_value["items"].reverse()
            api.get_playlist.return_value["snapshot_id"] = "after"
            request = {**original, "added_at": None, "expected_snapshot_id": "after"}
        reply = auth_client.post(url, json=request)
        assert reply.status_code == 409
        assert auth_client.get(endpoint).get_json()["locks"] == [pin]


def test_create_conflicts_when_a_same_date_pin_has_lost_its_slot(auth_client):
    track_uri = uri(1)
    added_at = "2026-10-16T00:00:00Z"
    endpoint = api_path("/workshop/pl1/locks")
    body = {"track_uri": track_uri, "position": 2, "added_at": added_at}
    api = _observed_copies(track_uri, ["2026-10-17T00:00:00Z", added_at, added_at])

    with patch("raccoon.routes.require_auth", return_value=api):
        pin = auth_client.post(f"{endpoint}/toggle", json={**body, "expected_snapshot_id": "fresh"}).get_json()["lock"]
        api.get_playlist_items_raw.return_value["items"].reverse()
        api.get_playlist.return_value["snapshot_id"] = "after"
        reply = auth_client.post(f"{endpoint}/toggle", json={**body, "position": 0, "expected_snapshot_id": "after"})
        assert (reply.status_code, reply.json["error_code"]) == (409, "conflict")
        assert auth_client.get(endpoint).get_json()["locks"] == [pin]


@pytest.mark.parametrize("expired", [False, True])
def test_relocation_only_clears_an_expired_destination_pin(auth_client, expired):
    track_uri = uri(1)
    first_date, second_date = "2026-10-16T00:00:00Z", "2026-10-17T00:00:00Z"
    endpoint = api_path("/workshop/pl1/locks")
    url = f"{endpoint}/toggle"
    first = {"track_uri": track_uri, "position": 0, "added_at": first_date}
    second = {"track_uri": track_uri, "position": 1, "added_at": second_date}
    api = _observed_copies(track_uri, [first_date, second_date])

    with patch("raccoon.routes.require_auth", return_value=api):
        first_pin = auth_client.post(url, json=first).get_json()["lock"]
        second_pin = auth_client.post(url, json=second).get_json()["lock"]
        if expired:
            with auth_client.application.app_context():
                db.session.get(TrackLock, second_pin["id"]).expires_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
                db.session.commit()

        api.get_playlist_items_raw.return_value["items"].reverse()
        reply = auth_client.post(url, json={**second, "position": 0})
        if not expired:
            assert reply.status_code == 409
            locks = auth_client.get(endpoint).get_json()["locks"]
            assert sorted(locks, key=lambda lock: lock["position"]) == [first_pin, second_pin]
            return

        assert reply.status_code == 200
        replacement = reply.get_json()["lock"]
        assert replacement["id"] != second_pin["id"]
        assert replacement["position"] == 0
        assert replacement["added_at"] == second_pin["added_at"]
        stale = auth_client.post(url, json={**second, "position": 0, "lock_id": second_pin["id"]})
        assert stale.status_code == 409
        locks = auth_client.get(endpoint).get_json()["locks"]
        assert sorted(locks, key=lambda lock: lock["position"]) == [replacement, {**first_pin, "position": 1}]

    with auth_client.application.app_context():
        assert db.session.get(TrackLock, second_pin["id"]) is None
