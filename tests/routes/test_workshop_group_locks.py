"""One confirmed selection creates standard locks for exactly the reviewed copies."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from raccoon.models.db import TrackLock, db
from raccoon.services.playlist_lock import playlist_lock
from tests.mutable_spotify import uri
from tests.routes.test_prerequisite_create_busy import held_target
from tests.routes.test_track_locks_routes import _observed_copies

LOCKS = "/api/workshop/pl1/locks"
BATCH = LOCKS + "/batch"
FIRST = "2026-10-15T01:02:03Z"
SECOND = "2026-10-16T01:02:03Z"


def row(position, date=None):
    return {"track_uri": uri(1), "position": position, "added_at": date}


def test_group_lock_preserves_selected_copies_and_replay_never_upgrades(auth_client):
    api = _observed_copies(uri(1), [FIRST, SECOND, FIRST])
    body = {"snapshot_id": "fresh", "tracks": [row(2, FIRST), row(1, SECOND)]}
    with patch("raccoon.routes.require_auth", return_value=api):
        response = auth_client.post(BATCH, json=body)
        assert response.status_code == 200, response.json
        assert api.get_playlist_items_raw.call_count == 1
        locks = response.json["locks"]
        assert [lock["position"] for lock in locks] == [2, 1]
        assert locks[0]["occurrence_snapshot_id"] == "fresh"
        assert "occurrence_snapshot_id" not in locks[1]
        for lock in locks:
            assert lock["lock_tier"] == "standard"
            expires = datetime.fromisoformat(lock["expires_at"])
            assert expires - datetime.fromisoformat(lock["created_at"]) == timedelta(days=30)
        assert auth_client.post(BATCH, json=body).status_code == 409
        # A held second selection cannot leave even the first row locked.
        body["tracks"] = [row(0, FIRST), row(1, SECOND)]
        assert auth_client.post(BATCH, json=body).status_code == 409
        assert sorted(auth_client.get(LOCKS).json["locks"], key=lambda lock: lock["id"]) == locks


def test_group_lock_without_snapshot_requires_unique_dates_and_checks_moved_pins(auth_client):
    api = _observed_copies(uri(1), [FIRST, SECOND])
    with patch("raccoon.routes.require_auth", return_value=api):
        response = auth_client.post(BATCH, json={"tracks": [row(0, FIRST)]})
        assert response.status_code == 200, response.json
        api.get_playlist_items_raw.return_value["items"].reverse()
        moved = auth_client.post(BATCH, json={"tracks": [row(1, FIRST)]})
        assert moved.status_code == 409
        assert auth_client.get(LOCKS).json["locks"] == response.json["locks"]


@pytest.mark.parametrize("body, status", [
    ({"tracks": []}, 400),
    ({"tracks": [row(0), row(0)]}, 400),
    ({"tracks": [row(True)]}, 400),
    ({"tracks": [dict(row(1), lock_id=1)]}, 400),
    ({"tracks": [row(0), row(1)]}, 409),
    ({"tracks": [row(0), row(1)], "snapshot_id": "old"}, 409),
    ({"tracks": [row(0), row(2)], "snapshot_id": "fresh"}, 409),
    ({"tracks": [row(0), row(1, FIRST)], "snapshot_id": "fresh"}, 409),
    ({"tracks": [row(0), dict(row(1), track_uri=uri(2))], "snapshot_id": "fresh"}, 409),
])
def test_invalid_or_stale_selection_leaves_every_row_unlocked(auth_client, body, status):
    api = _observed_copies(uri(1), [None, None])
    with patch("raccoon.routes.require_auth", return_value=api):
        response = auth_client.post(BATCH, json=body)
    assert response.status_code == status, response.json
    if status == 409:
        assert response.json["error_code"] == "stale_pin_baseline"
    else:
        assert not api.mock_calls
    assert TrackLock.query.count() == 0


def test_group_lock_refuses_busy_playlist_and_checks_editor_again(auth_client, db_app):
    api = _observed_copies(uri(1), [FIRST, SECOND])
    body = {"tracks": [row(0, FIRST), row(1, SECOND)]}
    with patch("raccoon.routes.require_auth", return_value=api):
        with held_target(db_app, "pl1", playlist_lock):
            busy = auth_client.post(BATCH, json=body)
            assert busy.status_code == 409, busy.json
            assert not api.mock_calls
        metadata = api.get_playlist_summary.return_value
        api.get_playlist_summary.side_effect = [metadata, dict(metadata, owner={"id": "other"})]
        denied = auth_client.post(BATCH, json=body)
        assert denied.status_code == 403, denied.json
        api.get_playlist_items_raw.assert_not_called()
        assert TrackLock.query.count() == 0


def test_failed_group_commit_rolls_back_every_locked_row(auth_client):
    api = _observed_copies(uri(1), [FIRST, SECOND])
    body = {"tracks": [row(0, FIRST), row(1, SECOND)]}
    with (
        patch("raccoon.routes.require_auth", return_value=api),
        patch.object(db.session, "commit", side_effect=RuntimeError("Storage unavailable")),
    ):
        response = auth_client.post(BATCH, json=body)
    assert response.status_code == 500
    assert TrackLock.query.count() == 0
