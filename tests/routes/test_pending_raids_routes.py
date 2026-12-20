"""
Tests for pending raid routes.

Tests cover authentication, validation, and basic success paths
for the pending raid track inbox endpoints.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import event

from raccoon.models.db import JobExecution, PendingRaidTrack, db
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services.workshop_finalize_service import WorkshopFinalizeResult
from tests.paths import api_path
from tests.workspaces import saved_workspace

# =============================================================
# Authentication Tests
# =============================================================


class TestPendingRaidsAuth:
    """All pending raid endpoints require authentication."""

    @patch("raccoon.routes.require_auth")
    def test_list_unauth(self, mock_auth, db_app):
        mock_auth.return_value = None
        with db_app.test_client() as client:
            resp = client.get(
                api_path("/playlist/p1/pending-raids")
            )
            assert resp.status_code == 401

    @patch("raccoon.routes.require_auth")
    def test_dismiss_unauth(self, mock_auth, db_app):
        mock_auth.return_value = None
        with db_app.test_client() as client:
            resp = client.post(
                api_path("/playlist/p1/pending-raids/dismiss"),
                json={"track_ids": [1]},
            )
            assert resp.status_code == 401

    @patch("raccoon.routes.require_auth")
    def test_dismiss_all_unauth(
        self, mock_auth, db_app
    ):
        mock_auth.return_value = None
        with db_app.test_client() as client:
            resp = client.post(
                api_path("/playlist/p1/pending-raids/dismiss-all")
            )
            assert resp.status_code == 401


# =============================================================
# Validation Tests
# =============================================================


class TestPendingRaidsValidation:
    """Request validation tests."""

    @patch("raccoon.routes.require_auth")
    def test_dismiss_missing_track_ids(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/playlist/p1/pending-raids/dismiss"),
            json={},
        )
        assert resp.status_code == 400

    @patch("raccoon.routes.require_auth")
    def test_dismiss_empty_track_ids(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/playlist/p1/pending-raids/dismiss"),
            json={"track_ids": []},
        )
        assert resp.status_code == 400

    @patch("raccoon.routes.require_auth")
    def test_finalize_missing_track_ids(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/playlist/p1/pending-raids/finalize"),
            json={},
        )
        assert resp.status_code == 400

    @patch("raccoon.routes.require_auth")
    def test_finalize_empty_track_ids(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/playlist/p1/pending-raids/finalize"),
            json={"track_ids": []},
        )
        assert resp.status_code == 400


# =============================================================
# Finalize Endpoint Tests
# =============================================================


class TestPendingRaidsFinalize:
    @pytest.mark.parametrize("endpoint", ["finalize"])
    @patch("raccoon.routes.require_auth")
    def test_unauth(self, mock_auth, db_app, endpoint):
        mock_auth.return_value = None
        with db_app.test_client() as client:
            response = client.post(api_path(f"/playlist/p1/pending-raids/{endpoint}"))
        assert response.status_code == 401
        assert response.json["status"] == "failed"
        assert response.json["promoted_count"] == 0

    @pytest.mark.parametrize("endpoint", ["finalize"])
    @pytest.mark.parametrize("status,http_status,retryable", [
        ("complete", 200, False), ("failed", 409, False),
        ("failed", 502, True), ("unknown", 502, False),
    ])
    @patch("raccoon.routes.raid_panel.WorkshopFinalizeService")
    @patch("raccoon.routes.require_auth")
    def test_captured_request_and_exact_result_forwarded(
        self, auth, service, auth_client, endpoint, status, http_status, retryable,
    ):
        api = auth.return_value
        payload = {
            "track_ids": [12, 24], "source_playlist_id": "raid123",
            "target_track_uris": ["spotify:track:" + "a" * 22],
            "inspect_only": True,
        }
        result = WorkshopFinalizeResult(
            "raid123", "Collection", status, "Result", http_status=http_status,
            retryable=retryable, extra={"promoted_count": 2 if status == "complete" else 0},
        )
        service.return_value.finalize_raids.return_value = result
        with patch("raccoon.routes.raid_panel.log_activity") as activity:
            response = auth_client.post(api_path(f"/playlist/p1/pending-raids/{endpoint}"), json=payload)
        assert response.status_code == http_status
        expected = result.to_dict()
        if not expected["success"]:
            expected["category"] = "error"
        assert response.json == expected
        service.assert_called_once_with(api)
        call = service.return_value.finalize_raids.call_args
        assert call.args[0] == "p1"
        assert call.kwargs == payload
        activity.assert_not_called()
        api.playlist_add_items.assert_not_called()
        api.playlist_remove_items.assert_not_called()

    @pytest.mark.parametrize("endpoint", ["finalize"])
    @pytest.mark.parametrize("payload", [None, {}, [], {"track_ids": [1]}, {
        "source_playlist_id": None, "target_track_uris": [],
    }])
    @patch("raccoon.routes.raid_panel.WorkshopFinalizeService")
    @patch("raccoon.routes.require_auth")
    def test_incomplete_captured_task_rejected(self, auth, service, auth_client, endpoint, payload):
        response = auth_client.post(api_path(f"/playlist/p1/pending-raids/{endpoint}"), json=payload)
        assert response.status_code == 400
        assert response.json["status"] == "failed"
        assert response.json["promoted_count"] == 0
        assert response.json["retryable"] is False
        service.assert_not_called()


class TestPendingRaidsListBounds:
    @pytest.mark.parametrize("field", ["track_ids", "target_track_uris"])
    @pytest.mark.parametrize("inspect_only", [False, True])
    @patch("raccoon.routes.finalizer_queue.enqueue_command")
    @patch("raccoon.routes.raid_panel.WorkshopFinalizeService")
    @patch("raccoon.routes.require_auth")
    def test_over_spotify_playlist_limit_rejected(self, auth, service, enqueue, auth_client, inspect_only, field):
        payload = {
            "inspect_only": inspect_only,
            "track_ids": [12, 24], "source_playlist_id": "raid123",
            "target_track_uris": ["spotify:track:" + "a" * 22],
        }
        if field == "track_ids":
            payload[field] = list(range(1, 10_002))
        else:
            payload[field] = [f"spotify:track:{i:022d}" for i in range(10_001)]
        response = auth_client.post(api_path("/playlist/p1/pending-raids/finalize"), json=payload)
        assert response.status_code == 400
        assert response.json["success"] is False
        assert response.json["error_code"] == "preflight_failed"
        assert response.json["status"] == ("unknown" if inspect_only else "failed")
        assert response.json["promoted_count"] == (None if inspect_only else 0)
        assert response.json["retryable"] is False
        service.assert_not_called()
        enqueue.assert_not_called()
        auth.assert_not_called()
        assert JobExecution.query.count() == 0

    @pytest.mark.parametrize("inspect_only", [False, True])
    @patch("raccoon.routes.finalizer_queue.enqueue_command", return_value=({}, 202))
    @patch("raccoon.routes.raid_panel.WorkshopFinalizeService")
    @patch("raccoon.routes.require_auth")
    def test_playlist_limits_forwarded(self, auth, service, enqueue, auth_client, inspect_only):
        values = {
            "track_ids": list(range(1, 10_001)),
            "source_playlist_id": "raid123",
            "target_track_uris": [f"spotify:track:{i:022d}" for i in range(10_000)],
        }
        finalize = service.return_value.finalize_raids
        finalize.return_value = WorkshopFinalizeResult("raid123", "Collection", "complete", "Result")
        payload = {**values, **({"inspect_only": True} if inspect_only else {})}
        response = auth_client.post(api_path("/playlist/p1/pending-raids/finalize"), json=payload)
        if inspect_only:
            assert response.status_code == 200
            service.assert_called_once_with(auth.return_value)
            finalize.assert_called_once()
            assert finalize.call_args.args[0] == "p1"
            assert finalize.call_args.kwargs == payload
            enqueue.assert_not_called()
        else:
            assert response.status_code == 202
            enqueue.assert_called_once()
            _user, kind, intent, _build = enqueue.call_args.args
            assert kind == "workshop_finalize_raids"
            assert intent == {"playlist_id": "p1", **values}
            auth.assert_not_called()


def test_inbox_binds_success_to_session_and_never_writes_or_calls_spotify(raid_target):
    client = raid_target.client
    owner_id = raid_target.workspace.id
    other_id = saved_workspace("another-person").id
    with client.session_transaction() as session:
        session.pop("spotify_token", None)
    now = datetime(2026, 1, 3, tzinfo=timezone.utc)
    owned = PendingRaidTrack(workspace_id=owner_id, target_playlist_id="target", track_uri="same",
                             track_name="Visible", source_name="Recorded", source_playlist_id="recorded-id",
                             created_at=now)
    db.session.add_all([owned, PendingRaidTrack(workspace_id=other_id, target_playlist_id="target",
                                                track_uri="same", track_name="Private")])
    db.session.commit()
    row_id = owned.id

    def assert_read_only(_connection, _cursor, statement, *_):
        assert statement.lstrip().upper().startswith("SELECT"), statement

    event.listen(db.engine, "before_cursor_execute", assert_read_only)
    try:
        with patch("raccoon.services.AuthService.get_authenticated_api", autospec=True) as spotify_auth, patch(
            "requests.sessions.Session.send"
        ) as transport:
            response = client.get("/api/inbox", query_string={"workspace_id": other_id})
            continuation = client.get("/api/inbox?after=target")
            spotify_auth.assert_not_called()
            transport.assert_not_called()
    finally:
        event.remove(db.engine, "before_cursor_execute", assert_read_only)
    assert response.status_code == continuation.status_code == 200
    assert response.headers["Cache-Control"] == continuation.headers["Cache-Control"] == "no-store"
    assert response.json == {
        "success": True, "workspace_id": owner_id, "next_cursor": None, "destinations": [{
            "target_playlist_id": "target", "target_playlist_name": "Saved target", "pending_count": 1,
            "tracks": [{"id": row_id, "track_name": "Visible", "track_artists": None,
                        "source_name": "Recorded", "source_playlist_id": "recorded-id", "created_at": now.isoformat()}],
        }],
    }
    assert continuation.json == {"success": True, "workspace_id": owner_id, "destinations": [], "next_cursor": None}


@pytest.mark.parametrize("access,status", [
    ("signed_out", 401), ("no_connection", 401), ("disconnected", 403), ("withdrawn", 403),
])
def test_inbox_hides_metadata_on_access_loss(raid_target, access, status):
    client, workspace = raid_target.client, raid_target.workspace
    db.session.add(PendingRaidTrack(workspace_id=workspace.id, target_playlist_id="target", track_uri="t",
                                    track_name="Private find"))
    db.session.commit()
    assert client.get("/api/inbox").json["destinations"][0]["pending_count"] == 1

    if access == "signed_out":
        with client.session_transaction() as session:
            session.clear()
    elif access == "no_connection":
        workspace.spotify_connection = None
        db.session.commit()
    else:
        db.session.add(WorkspaceControl(workspace_id=workspace.id, state=access, generation=1,
                                        changed_at=datetime.now(timezone.utc)))
        db.session.commit()

    with patch("raccoon.routes.raid_panel.PendingRaidService.inbox_summary") as summary:
        response = client.get("/api/inbox")
        summary.assert_not_called()
    assert response.status_code == status
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json["success"] is False
    assert "destinations" not in response.json
    assert "Private find" not in response.text and "Saved target" not in response.text


@pytest.mark.parametrize("after", ["x" * 256, "before\x00after"])
def test_inbox_rejects_invalid_cursor(auth_client, after):
    response = auth_client.get("/api/inbox", query_string={"after": after})
    assert response.status_code == 400
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json["success"] is False
