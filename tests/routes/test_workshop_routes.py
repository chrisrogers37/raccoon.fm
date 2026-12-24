"""
Tests for the Playlist Workshop routes.

Covers the workshop page render, preview-shuffle endpoint,
and commit endpoint.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, create_autospec, patch

import pytest
from werkzeug.exceptions import ServiceUnavailable

from raccoon.enums import ActivityType
from raccoon.models.db import ActivityLog, WorkshopSession, db
from raccoon.models.playlist import Playlist
from raccoon.services import PlaylistAccessError, workshop_session_service
from raccoon.services.base import commit_failure
from raccoon.services.shuffle_service import ShuffleResult
from raccoon.services.workspace_control import withdraw_workspace
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.exceptions import SpotifyTokenExpiredError
from tests.mutable_spotify import uri
from tests.paths import api_path
from tests.workspaces import connected_workspace_stub, workspace_of

# =============================================================================
# Fixtures
# =============================================================================

_MORE_THAN_A_PLAYLIST = ["spotify:track:" + "a" * 22] * 10_001


def _make_mock_playlist():
    """A Playlist model instance for workshop tests."""
    return Playlist(
        id="playlist123",
        name="Workshop Test Playlist",
        owner_id="user123",
        description="A test playlist",
        tracks=[
            {
                "id": f"track{i}",
                "name": f"Track {i}",
                "uri": f"spotify:track:track{i}",
                "duration_ms": 180000 + (i * 1000),
                "is_local": False,
                "artists": [f"Artist {i}"],
                "artist_urls": [f"https://open.spotify.com/artist/artist{i}"],
                "album_name": f"Album {i}",
                "album_image_url": f"https://example.com/album{i}.jpg",
                "track_url": f"https://open.spotify.com/track/track{i}",
            }
            for i in range(1, 6)
        ],
    )


# =============================================================================
# Workshop Page Route Tests
# =============================================================================


# =============================================================================
# Preview Shuffle Route Tests
# =============================================================================


class TestWorkshopPreviewShuffle:
    """Tests for POST /workshop/<playlist_id>/preview-shuffle."""

    @patch("raccoon.is_db_available")
    @patch("raccoon.routes.get_db_workspace")
    @patch("raccoon.routes.require_auth")
    @patch("raccoon.routes.workshop.ShuffleService")
    def test_preview_shuffle_returns_shuffled_uris(
        self,
        mock_shuffle_svc,
        mock_auth,
        mock_get_db_workspace,
        mock_db_available,
        authenticated_client,
    ):
        """Preview shuffle should return reordered URIs without API call."""
        mock_auth.return_value = Mock()
        mock_db_available.return_value = True
        mock_workspace = connected_workspace_stub()
        mock_workspace.id = 1
        mock_workspace.spotify_connection.spotify_id = "user123"
        mock_get_db_workspace.return_value = mock_workspace

        mock_playlist = _make_mock_playlist()
        shuffled = [f"spotify:track:track{i}" for i in [3, 1, 5, 2, 4]]
        mock_shuffle_svc.execute_occurrences.return_value = ShuffleResult(
            shuffled, [2, 0, 4, 1, 3]
        )
        algo_mock = Mock()
        algo_mock.name = "Basic"
        mock_shuffle_svc.get_algorithm.return_value = algo_mock

        # Send tracks from client (no API call)
        response = authenticated_client.post(
            api_path("/workshop/playlist123/preview-shuffle"),
            data=json.dumps(
                {
                    "algorithm": "BasicShuffle",
                    "tracks": mock_playlist.tracks,
                }
            ),
            content_type="application/json",
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["success"] is True
        assert data["shuffled_uris"] == shuffled
        assert data["shuffled_sources"] == [2, 0, 4, 1, 3]

    def test_preview_shuffle_requires_auth(self, client):
        """Unauthenticated preview should return 401."""
        response = client.post(
            api_path("/workshop/playlist123/preview-shuffle"),
            data=json.dumps({"algorithm": "BasicShuffle"}),
            content_type="application/json",
        )
        assert response.status_code == 401

    @pytest.mark.parametrize("body", ["not valid json", "[1]", "\"tracks\"", "5"])
    @patch("raccoon.is_db_available")
    @patch("raccoon.routes.get_db_workspace")
    @patch("raccoon.routes.require_auth")
    def test_preview_shuffle_requires_json_body(
        self,
        mock_auth,
        mock_get_db_workspace,
        mock_db_available,
        authenticated_client,
        body,
    ):
        """Preview without a JSON object as its body should return 400."""
        mock_auth.return_value = Mock()
        mock_db_available.return_value = True
        mock_workspace = connected_workspace_stub()
        mock_workspace.id = 1
        mock_get_db_workspace.return_value = mock_workspace

        response = authenticated_client.post(
            api_path("/workshop/playlist123/preview-shuffle"),
            data=body,
            content_type="application/json",
        )
        assert response.status_code == 400

    @patch("raccoon.is_db_available")
    @patch("raccoon.routes.get_db_workspace")
    @patch("raccoon.routes.require_auth")
    @patch("raccoon.routes.workshop.ShuffleService")
    def test_preview_refuses_a_section_count_outside_the_algorithm_range(
        self,
        mock_shuffle_svc,
        mock_auth,
        mock_get_db_workspace,
        mock_db_available,
        authenticated_client,
    ):
        """A section_count outside the algorithm's declared range is a 400, and nothing is shuffled."""
        mock_auth.return_value = Mock()
        mock_db_available.return_value = True
        mock_workspace = connected_workspace_stub()
        mock_workspace.id = 1
        mock_get_db_workspace.return_value = mock_workspace

        response = authenticated_client.post(
            api_path("/workshop/playlist123/preview-shuffle"),
            data=json.dumps(
                {
                    "algorithm": "BalancedShuffle",
                    "section_count": "11",
                    "tracks": _make_mock_playlist().tracks,
                }
            ),
            content_type="application/json",
        )

        assert response.status_code == 400
        assert "BalancedShuffle takes 2 to 10 sections" in response.get_json()["message"]
        mock_shuffle_svc.execute.assert_not_called()


# =============================================================================
# Commit Route Tests
# =============================================================================


class TestWorkshopCommit:
    """The routes validate input and retain structured target outcomes."""

    @pytest.fixture
    def provider(self):
        from types import SimpleNamespace

        from tests.mutable_spotify import MutableSpotify, uri

        return MutableSpotify(SimpleNamespace(spotify_id="user123"), playlist123=[uri(1), uri(1), uri(2)])

    @pytest.fixture
    def authorized(self):
        with (
            patch("raccoon.is_db_available", return_value=True),
            patch(
                "raccoon.routes.get_db_workspace",
                return_value=connected_workspace_stub(id=1, **{"spotify_connection.spotify_id": "user123"}),
            ),
            patch("raccoon.routes.require_auth", return_value=Mock()) as auth,
            patch("raccoon.routes.workshop.WorkshopCommitService") as service,
        ):
            yield service, auth

    @pytest.mark.parametrize(
        "db_available,status,message",
        [
            (False, 503, "Database is unavailable."),
            (True, 401, "Please log in first."),
        ],
    )
    def test_preflight_gate_is_retryable_without_calling_commit(
        self, authenticated_client, db_available, status, message
    ):
        api = create_autospec(SpotifyAPI, instance=True, spec_set=True)
        with (
            patch("raccoon.routes.require_auth", autospec=True, return_value=api),
            patch("raccoon.is_db_available", autospec=True, return_value=db_available),
            patch("raccoon.routes.get_db_workspace", autospec=True, return_value=None),
            patch(
                "raccoon.routes.workshop.WorkshopCommitService",
                autospec=True,
                spec_set=True,
            ) as service,
        ):
            response = authenticated_client.post(
                api_path("/workshop/playlist123/commit"),
                json={"baseline_track_uris": [], "track_uris": []},
            )
        assert response.status_code == status
        body = response.get_json()
        assert body["message"] == message
        assert body["target_status"] == "not_written"
        assert body["requires_refresh"] is False
        assert body["retryable"] is True
        service.assert_not_called()
        assert api.mock_calls == []

    @pytest.mark.parametrize("status", ["saved", "already_applied"])
    def test_commit_serializes_confirmed_revision(
        self, auth_client, provider, status
    ):
        from tests.mutable_spotify import uri
        from tests.queued_operations import post_and_run, scoped_history

        before, uris = [uri(1), uri(1), uri(2)], [uri(2), uri(1), uri(1)]
        baseline = before
        if status == "already_applied":
            provider.playlists["playlist123"] = list(uris)
            baseline = [uri(3)]  # Already-applied takes precedence over stale baseline.
        with patch("raccoon.routes.require_auth", autospec=True, side_effect=AssertionError("Admission used Spotify")):
            response = post_and_run(
                auth_client, provider, api_path("/workshop/playlist123/commit"),
                json={"baseline_track_uris": baseline, "track_uris": uris},
            )
        assert response.accepted.status_code == 202
        assert response.status_code == 200
        assert response.operation["state"] == "succeeded"
        body = response.get_json()
        assert body["target_status"] == status
        assert body["saved_track_uris"] == body["current_track_uris"] == uris
        assert [track["uri"] for track in body["current_tracks"]] == uris
        assert body["confirmed_batches"] == body["total_batches"] == (1 if status == "saved" else 0)
        assert body["representable"] is True
        assert body["loaded_at"]
        assert scoped_history(auth_client, "playlist123")["states"] == ([before, uris] if status == "saved" else [uris])
        assert provider.writes == ([("update", "playlist123", uris)] if status == "saved" else [])

    def test_reviewed_commit_mode_and_snapshot_are_bound_before_queue_admission(self, auth_client):
        before = [uri(1), uri(2)]
        body = {
            "baseline_track_uris": before,
            "track_uris": before[::-1],
            "sources": [1, 0],
            "baseline_added_at": ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"],
            "baseline_snapshot_id": "reviewed-revision",
            "reviewed_mode": "replace",
        }
        with patch("raccoon.routes.workshop.enqueue_command") as enqueue:
            enqueue.return_value = {"success": True}, 202
            response = auth_client.post(api_path("/workshop/playlist123/commit"), json=body)
            assert response.status_code == 409
            assert response.get_json()["error_code"] == "review_mode_changed"
            enqueue.assert_not_called()

            body["reviewed_mode"] = "move"
            response = auth_client.post(api_path("/workshop/playlist123/commit"), json=body)
            assert response.status_code == 202
            assert enqueue.call_args.args[2]["baseline_snapshot_id"] == "reviewed-revision"
            assert enqueue.call_args.args[2]["reviewed_mode"] == "move"

    def test_missing_baseline_is_explicit_and_never_calls_service(
        self, authenticated_client, authorized
    ):
        service, _ = authorized
        response = authenticated_client.post(
            api_path("/workshop/playlist123/commit"), json={"track_uris": []}
        )
        assert response.status_code == 400
        body = response.get_json()
        assert body["error_code"] == "baseline_required"
        assert body["target_status"] == "not_written"
        assert body["requires_refresh"] is True
        assert body["retryable"] is False
        service.assert_not_called()

    @pytest.mark.parametrize(
        "payload",
        [
            [],
            "invalid",
            None,
            {"baseline_track_uris": [], "track_uris": ["invalid"]},
            {"baseline_track_uris": ["invalid"], "track_uris": []},
            {"baseline_track_uris": None, "track_uris": []},
            # One track more than a Spotify playlist can hold.
            {"baseline_track_uris": [], "track_uris": _MORE_THAN_A_PLAYLIST},
            {"baseline_track_uris": _MORE_THAN_A_PLAYLIST, "track_uris": []},
            {"baseline_track_uris": [uri(1)], "track_uris": [uri(1)], "baseline_added_at": ["yesterday"]},
        ],
    )
    def test_malformed_body_never_calls_service(
        self, authenticated_client, authorized, payload
    ):
        service, _ = authorized
        response = authenticated_client.post(
            api_path("/workshop/playlist123/commit"), json=payload
        )
        assert response.status_code == 400
        body = response.get_json()
        assert body["target_status"] == "not_written"
        assert body["requires_refresh"] is False
        assert body["retryable"] is True
        assert body["message"]
        service.assert_not_called()

    def test_commit_accepts_full_baseline_and_draft(self, auth_client):
        order = [uri(i) for i in range(10_000)]
        payload = {"baseline_track_uris": order, "track_uris": list(reversed(order))}
        with patch("raccoon.routes.workshop.enqueue_command", autospec=True, return_value=({}, 202)) as enqueue:
            response = auth_client.post(api_path("/workshop/playlist123/commit"), json=payload)
        assert response.status_code == 202
        assert enqueue.call_args.args[2] == {"playlist_id": "playlist123", **payload}

    def test_invalid_json_is_retryable_without_calling_commit(
        self, authenticated_client, authorized
    ):
        service, _ = authorized
        response = authenticated_client.post(
            api_path("/workshop/playlist123/commit"),
            data="{invalid",
            content_type="application/json",
        )
        assert response.status_code == 400
        body = response.get_json()
        assert body["message"] == "Request body must be a JSON object."
        assert body["target_status"] == "not_written"
        assert body["requires_refresh"] is False
        assert body["retryable"] is True
        service.assert_not_called()

    def test_stale_draft_outcome_is_not_flattened(self, auth_client, provider):
        from tests.mutable_spotify import uri
        from tests.queued_operations import post_and_run

        response = post_and_run(
            auth_client, provider, api_path("/workshop/playlist123/commit"),
            json={"baseline_track_uris": [uri(3)], "track_uris": [uri(2), uri(1)]},
        )
        assert response.accepted.status_code == 202
        assert response.operation["state"] == "failed"
        body = response.get_json()
        assert body["error_code"] == "stale_draft"
        assert body["target_status"] == "not_written"
        assert body["requires_refresh"] is True
        assert body["current_track_uris"] == [uri(1), uri(1), uri(2)]
        assert "saved_track_uris" not in body
        assert provider.writes == []

    def test_active_target_is_rejected_with_its_existing_operation_id(self, auth_client, provider):
        from tests.mutable_spotify import uri

        body = {"baseline_track_uris": [uri(1), uri(1), uri(2)], "track_uris": []}
        first = auth_client.post(api_path("/workshop/playlist123/commit"), json=body)
        second = auth_client.post(api_path("/workshop/playlist123/commit"), json=body)
        assert first.status_code == 202
        assert second.status_code == 409
        assert second.get_json()["error_code"] == "playlist_busy"
        assert second.get_json()["operation_id"] == first.get_json()["operation"]["id"]
        assert provider.writes == []

    def test_partial_target_result_retains_counts_after_worker_rollback(self, auth_client, provider):
        from raccoon.spotify.exceptions import SpotifyWriteRejectedError
        from tests.mutable_spotify import uri
        from tests.queued_operations import post_and_run, scoped_history

        before, desired = [uri(1), uri(1), uri(2)], [uri(3)] * 101

        def reject(*args):
            raise SpotifyWriteRejectedError("Fictional second-batch rejection")

        provider.faults[("add", "playlist123")] = reject
        response = post_and_run(
            auth_client, provider, api_path("/workshop/playlist123/commit"),
            json={"baseline_track_uris": before, "track_uris": desired},
        )
        assert response.accepted.status_code == 202
        assert response.operation["state"] == "rolled_back"
        body = response.get_json()
        assert body["target_status"] == "partial"
        assert body["error_code"] == "partial_write"
        assert body["confirmed_batches"] == 1
        assert body["total_batches"] == 2
        assert "saved_track_uris" not in body
        assert provider.playlists["playlist123"] == before
        assert provider.writes == [("update", "playlist123", desired[:100]), ("add", "playlist123", desired[100:]),
                                   ("update", "playlist123", before)]
        assert scoped_history(auth_client, "playlist123") is None

    def test_unknown_target_outcome_requires_review_without_replaying_write(self, auth_client, provider):
        from raccoon.spotify.exceptions import SpotifyWriteUnverifiedError
        from tests.mutable_spotify import uri
        from tests.queued_operations import post_and_run, scoped_history

        def unknown(*args):
            raise SpotifyWriteUnverifiedError("Fictional missing acknowledgment")

        provider.faults[("update", "playlist123")] = unknown
        response = post_and_run(
            auth_client, provider, api_path("/workshop/playlist123/commit"),
            json={"baseline_track_uris": [uri(1), uri(1), uri(2)], "track_uris": []},
        )
        assert response.accepted.status_code == 202
        assert response.operation["state"] == "needs_attention"
        body = response.get_json()
        assert body["target_status"] == "unknown"
        assert body["error_code"] == "needs_attention"
        assert body["confirmed_batches"] == 0
        assert body["total_batches"] == 1
        assert "saved_track_uris" not in body
        assert len(provider.writes) == 1
        assert scoped_history(auth_client, "playlist123") is None

    def test_empty_draft_dispatches_a_real_put_in_worker(self, auth_client, provider):
        from tests.mutable_spotify import uri
        from tests.queued_operations import post_and_run

        response = post_and_run(
            auth_client, provider,
            api_path("/workshop/playlist123/commit"),
            json={"baseline_track_uris": [uri(1), uri(1), uri(2)], "track_uris": []},
        )
        assert response.accepted.status_code == 202
        assert response.get_json()["target_status"] == "saved"
        assert response.get_json()["saved_track_uris"] == []
        assert response.get_json()["confirmed_batches"] == 1
        assert provider.writes == [("update", "playlist123", [])]

    @pytest.mark.parametrize(
        "error,status",
        [
            (PlaylistAccessError("Cannot edit this playlist"), 403),
            (SpotifyTokenExpiredError("Expired"), 401),
            (ServiceUnavailable("Response failed after dispatch"), 503),
        ],
    )
    def test_existing_permission_and_auth_handling(
        self, auth_client, provider, error, status
    ):
        from tests.mutable_spotify import uri
        from tests.queued_operations import post_and_run

        if status == 403:
            provider.owner = "another-user"
        else:
            provider.read_failure = error
        response = post_and_run(
            auth_client, provider,
            api_path("/workshop/playlist123/commit"),
            json={"baseline_track_uris": [uri(1), uri(1), uri(2)], "track_uris": []},
        )
        assert response.accepted.status_code == 202
        assert response.operation["state"] == "failed"
        body = response.get_json()
        assert body["success"] is False
        assert "saved_track_uris" not in body
        if status == 503:
            assert body["error_code"] == "upstream_read_failed"
            assert body["target_status"] == "not_written"
        else:
            assert "target_status" not in body
        assert provider.writes == []

    def test_current_state_serializes_read_only_result(
        self, authenticated_client, authorized
    ):
        from raccoon.services.workshop_commit_service import WorkshopTargetResult

        service, _ = authorized
        service.return_value.read_current.return_value = WorkshopTargetResult(
            "not_written",
            "Loaded",
            extra={"current_track_uris": [], "representable": True},
        )
        with authenticated_client.session_transaction() as session:
            session["retained_draft"] = ["draft"]
        response = authenticated_client.get(api_path("/workshop/playlist123/current-state"))
        assert response.status_code == 200
        assert response.get_json()["current_track_uris"] == []
        service.return_value.commit.assert_not_called()
        with authenticated_client.session_transaction() as session:
            assert session["retained_draft"] == ["draft"]

    @pytest.mark.parametrize(
        "method,path",
        [
            ("post", api_path("/workshop/playlist123/commit")),
            ("get", api_path("/workshop/playlist123/current-state")),
        ],
    )
    def test_requires_auth(self, client, method, path):
        with patch(
            "raccoon.routes.workshop.WorkshopCommitService",
            autospec=True,
            spec_set=True,
        ) as service:
            response = getattr(client, method)(path)
        assert response.status_code == 401
        if method == "post":
            body = response.get_json()
            assert body["message"] == "Please log in first."
            assert body["target_status"] == "not_written"
            assert body["requires_refresh"] is False
            assert body["retryable"] is True
        service.assert_not_called()


# =============================================================================
# Preview Shuffle Input Bounds
# =============================================================================


class TestWorkshopPreviewShuffleBounds:
    @staticmethod
    def _preview(client, **payload):
        return client.post(
            api_path("/workshop/playlist123/preview-shuffle"),
            json={"algorithm": "BasicShuffle", **payload},
        )

    @pytest.mark.parametrize("payload, message_field", [
        ({"tracks": [{"uri": uri(i)} for i in range(10_001)]}, "10,000"),
        ({"tracks": [{"uri": uri(0)}],
          "locked_positions": {str(i): uri(i) for i in range(10_001)}}, "locked_positions"),
        ({"locked_positions": {str(i): uri(i) for i in range(10_001)}}, "locked_positions"),
        ({}, "'tracks' array"),
        ({"tracks": []}, "'tracks' array"),
    ])
    def test_invalid_lists_rejected_before_auth_and_shuffle(self, auth_client, payload, message_field):
        with patch("raccoon.routes.require_auth") as auth, patch(
            "raccoon.routes.workshop.ShuffleService.execute", autospec=True
        ) as execute:
            response = self._preview(auth_client, **payload)

        assert response.status_code == 400
        body = response.get_json()
        assert body.keys() == {"success", "error_code", "category", "message"}
        assert (body["success"], body["error_code"], body["category"]) == (
            False, "invalid_request", "error"
        )
        assert message_field in body["message"]
        auth.assert_not_called()
        execute.assert_not_called()

    @pytest.mark.parametrize("lock_all", [False, True])
    def test_playlist_sized_preview_keeps_every_track_and_lock(self, auth_client, lock_all):
        track_uris = [uri(i) for i in range(10_000)]
        payload = {"tracks": [{"uri": track_uri} for track_uri in track_uris]}
        if lock_all:
            payload["locked_positions"] = {str(i): track_uri for i, track_uri in enumerate(track_uris)}

        with patch("raccoon.routes.require_auth", return_value=MagicMock(spec=SpotifyAPI)):
            response = self._preview(auth_client, **payload)

        assert response.status_code == 200
        shuffled_uris = response.get_json()["shuffled_uris"]
        assert sorted(shuffled_uris) == sorted(track_uris)
        if lock_all:
            assert shuffled_uris == track_uris


class TestSavedSessionTrackBounds:
    @pytest.mark.parametrize("method, route, service", [
        ("post", "/workshop/p1/sessions", "save_session"),
        ("put", "/workshop/sessions/1", "update_session"),
    ])
    def test_oversized_lists_rejected_before_auth_and_persistence(self, auth_client, method, route, service):
        with patch("raccoon.routes.require_auth") as auth, patch(
            f"raccoon.routes.workshop.WorkshopSessionService.{service}", autospec=True
        ) as persist:
            response = getattr(auth_client, method)(
                api_path(route),
                json={"session_name": "Big", "track_uris": [uri(i) for i in range(10_001)]},
            )

        assert response.status_code == 400
        assert response.get_json() == {
            "success": False,
            "error_code": "invalid_request",
            "category": "error",
            "message": "A Spotify playlist holds at most 10,000 tracks",
        }
        auth.assert_not_called()
        persist.assert_not_called()

    @pytest.mark.parametrize("fields,expected", [
        ({"track_uris": [uri(i) for i in range(10_000)]}, [uri(i) for i in range(10_000)]),
        ({"track_uris": []}, []),
        ({}, []),
    ])
    def test_save_persists_the_full_order(self, auth_client, fields, expected):
        with patch("raccoon.routes.require_auth", return_value=MagicMock(spec=SpotifyAPI)):
            response = auth_client.post(
                api_path("/workshop/p1/sessions"), json={"session_name": "Saved", **fields}
            )

        assert response.status_code == 200
        saved = response.get_json()["session"]
        assert saved["track_uris"] == expected
        assert WorkshopSession.query.filter_by(id=saved["id"]).one().track_uris == expected

    @pytest.mark.parametrize("fields,expected", [
        ({"track_uris": [uri(i) for i in range(10_000)]}, [uri(i) for i in range(10_000)]),
        ({"track_uris": []}, []),
        ({}, []),
    ])
    def test_update_replaces_the_full_order(self, auth_client, fields, expected):
        with patch("raccoon.routes.require_auth", return_value=MagicMock(spec=SpotifyAPI)):
            saved = auth_client.post(
                api_path("/workshop/p1/sessions"),
                json={"session_name": "Original", "track_uris": [uri(1)]},
            )
            session_id = saved.get_json()["session"]["id"]
            response = auth_client.put(
                api_path(f"/workshop/sessions/{session_id}"),
                json={"session_name": "Edited", "expected_revision": saved.json["session"]["revision"], **fields},
            )

        assert response.status_code == 200
        updated = response.get_json()["session"]
        assert updated["session_name"] == "Edited"
        assert updated["track_uris"] == expected
        assert WorkshopSession.query.filter_by(id=session_id).one().track_uris == expected


class TestDraftOccurrences:
    @staticmethod
    def payload(count=2):
        return {
            "session_name": "Saved",
            "track_uris": [uri(1)] * count,
            "draft_write_id": "00000000-2222-3333-4444-000000000000",
            "occurrence_map": {
                "version": 1,
                "baseline_count": count,
                "snapshot_id": "playlist-version",
                "fingerprint": "a" * 64,
                "sources": list(reversed(range(count))),
            },
        }

    @pytest.mark.parametrize("count", [0, 2, 10_000])
    def test_round_trip_and_legacy_replacement(self, auth_client, count):
        body = self.payload(count)
        create = api_path("/workshop/p1/sessions")
        with patch("raccoon.routes.require_auth", return_value=MagicMock(spec=SpotifyAPI)):
            saved = auth_client.post(create, json=body).get_json()["session"]
            item = api_path(f"/workshop/sessions/{saved['id']}")
            assert saved["occurrence_map"] == body["occurrence_map"]
            assert saved["draft_write_id"] == body["draft_write_id"]
            assert auth_client.get(create).get_json()["sessions"][0]["occurrence_map"] == body["occurrence_map"]
            body["occurrence_map"]["sources"] = [None] * count
            if count:
                body["occurrence_map"]["additions"] = {"0": {"name": "First song", "artists": ["Artist"]}}
            body["expected_revision"] = saved["revision"]
            body["draft_write_id"] = "11111111-2222-3333-4444-000000000000"
            updated = auth_client.put(item, json=body)
            assert updated.status_code == 200
            assert auth_client.get(item).get_json()["session"]["occurrence_map"] == body["occurrence_map"]
            cleared = auth_client.put(item, json={
                "track_uris": [], "expected_revision": updated.json["session"]["revision"],
            })
            assert cleared.status_code == 200
            assert "occurrence_map" not in cleared.json["session"]
            assert "draft_write_id" not in cleared.json["session"]
            revision = cleared.json["session"]["revision"]
            assert auth_client.delete(item, json={"expected_revision": revision}).status_code == 200

    def test_write_receipt_outlives_newer_updates_and_deletion(self, auth_client, monkeypatch):
        monkeypatch.setattr("raccoon.routes.require_auth", lambda: MagicMock(spec=SpotifyAPI))
        listing = api_path("/workshop/p1/sessions")
        body = self.payload()
        create_id = body["draft_write_id"]
        created = auth_client.post(listing, json=body).json["session"]
        item = api_path(f"/workshop/sessions/{created['id']}")

        assert auth_client.put(item, json={"track_uris": []}).status_code == 428
        assert auth_client.delete(item).status_code == 428
        update = {**body, "track_uris": [], "occurrence_map": {**body["occurrence_map"], "sources": []},
                  "expected_revision": created["revision"], "draft_write_id": "11111111-2222-3333-4444-000000000000"}
        updated = auth_client.put(item, json=update).json["session"]
        assert updated["revision"] != created["revision"]
        refused_update = auth_client.put(item, json={**update, "draft_write_id": None})
        refused_delete = auth_client.delete(item, json={"expected_revision": created["revision"]})
        for response in (refused_update, refused_delete):
            assert response.status_code == 409
            assert response.json["error_code"] == "draft_revision_conflict"
        assert auth_client.post(listing, json=body).json["draft_write_id"] == create_id
        assert WorkshopSession.query.count() == 1
        assert auth_client.post(listing, json={**body, "session_name": "Different"}).status_code == 409

        delete = {"expected_revision": updated["revision"], "draft_write_id": "22222222-2222-3333-4444-000000000000"}
        first = auth_client.delete(item, json=delete)
        assert first.status_code == 200
        assert auth_client.delete(item, json=delete).json["draft_write_id"] == delete["draft_write_id"]
        assert auth_client.put(item, json=update).json["draft_write_id"] == update["draft_write_id"]
        assert auth_client.post(listing, json=body).json["draft_write_id"] == create_id
        for write_id in (create_id, update["draft_write_id"], delete["draft_write_id"]):
            query = {"draft_write_id": write_id}
            assert auth_client.get(listing, query_string=query).json["applied_write_id"] == write_id
            elsewhere = auth_client.get(api_path("/workshop/elsewhere/sessions"), query_string=query)
            assert elsewhere.json["applied_write_id"] is None
        assert WorkshopSession.query.count() == 0
        assert ActivityLog.query.filter_by(activity_type=ActivityType.WORKSHOP_SESSION_SAVE).count() == 1
        assert ActivityLog.query.filter_by(activity_type=ActivityType.WORKSHOP_SESSION_DELETE).count() == 1

    @pytest.mark.parametrize("invalid", [
        {"version": True}, {"version": 2}, {"baseline_count": False}, {"baseline_count": 10001},
        {"sources": [True, None]}, {"sources": [0, 0]}, {"sources": [0]}, {"sources": [-1, 0]},
        {"sources": [2, 0]}, {"sources": [{}, 1]}, {"snapshot_id": ""}, {"snapshot_id": "x" * 513},
        {"fingerprint": "X" * 64}, {"extra": 1},
        {"additions": {"0": {"name": "Original row", "artists": []}}},
        {"sources": [None, 0], "additions": {"0": {"name": "", "artists": []}}},
        {"sources": [None, 0], "additions": {"00": {"name": "Song", "artists": []}}},
        {"sources": [None, 0], "additions": {"0": {"name": "Song", "artists": [True]}}},
        None,
    ])
    def test_bad_map_is_rejected_before_auth(self, auth_client, invalid):
        body = self.payload()
        if invalid is None:
            del body["occurrence_map"]["sources"]
        else:
            body["occurrence_map"].update(invalid)
        with patch("raccoon.routes.require_auth") as auth:
            assert auth_client.post(api_path("/workshop/p1/sessions"), json=body).status_code == 400
            assert auth_client.put(api_path("/workshop/sessions/1"), json=body).status_code == 400
            auth.assert_not_called()


class TestSaveWorkshopSession:
    """POST /workshop/<playlist_id>/sessions"""

    @patch("raccoon.routes.require_auth")
    def test_save_logs_the_user_by_internal_id(self, mock_auth, auth_client, raccoon_logs):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/workshop/p1/sessions"),
            json={"session_name": "Evening", "track_uris": ["spotify:track:a"]},
        )
        assert resp.status_code == 200
        workspace_id = workspace_of("user123").id
        assert f"Workspace {workspace_id} saved workshop session 'Evening' for playlist p1" in raccoon_logs.text
        assert f"save workshop session 'Evening' for workspace {workspace_id}, playlist p1" in raccoon_logs.text
        assert "user123" not in raccoon_logs.text


@pytest.mark.parametrize("method", ["post", "put", "delete"])
def test_workshop_session_write_is_fenced_when_withdrawal_wins(auth_client, monkeypatch, method):
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: MagicMock(spec=SpotifyAPI))
    body = {"session_name": "New", "track_uris": [uri(2)]}
    save_path = api_path("/workshop/p1/sessions")
    if method == "post":
        path = save_path
    else:
        saved = auth_client.post(save_path, json={"session_name": "Original", "track_uris": [uri(1)]})
        assert saved.status_code == 200
        path = api_path(f"/workshop/sessions/{saved.json['session']['id']}")
        body["expected_revision"] = saved.json["session"]["revision"]

    lock = workshop_session_service.lock_storage_inventory

    def withdraw_before_write_lock(storage, workspace_id):
        # Interleave the winning withdrawal after the route's original grant
        # check and immediately before the workshop transaction takes its lock.
        withdraw_workspace(db.session, workspace_id)
        db.session.commit()
        lock(storage, workspace_id)

    monkeypatch.setattr(workshop_session_service, "lock_storage_inventory", withdraw_before_write_lock)
    refused = getattr(auth_client, method)(path, json=body)

    assert refused.status_code == 401
    assert refused.json["error_code"] == "spotify_not_connected"
    assert [(item.session_name, item.track_uris) for item in WorkshopSession.query.all()] == (
        [] if method == "post" else [("Original", [uri(1)])]
    )
    assert ActivityLog.query.count() == (0 if method == "post" else 1)


@pytest.mark.parametrize("method, activity_type", [
    ("post", ActivityType.WORKSHOP_SESSION_SAVE), ("delete", ActivityType.WORKSHOP_SESSION_DELETE),
])
def test_workshop_audit_rolls_back_with_the_write(auth_client, monkeypatch, method, activity_type):
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: MagicMock(spec=SpotifyAPI))
    path = api_path("/workshop/p1/sessions")
    body = {"session_name": "Saved", "track_uris": [uri(1)]}
    if method == "delete":
        saved = auth_client.post(path, json=body)
        assert saved.status_code == 200
        path = api_path(f"/workshop/sessions/{saved.json['session']['id']}")
        body["expected_revision"] = saved.json["session"]["revision"]
    body["draft_write_id"] = "11111111-2222-3333-4444-000000000000"
    if method == "post":
        body["occurrence_map"] = {
            "version": 1, "baseline_count": 0, "snapshot_id": None,
            "sources": [None], "fingerprint": "a" * 64,
        }

    def rollback(operation_name, error_type):
        assert ActivityLog.query.filter_by(activity_type=activity_type).count() == 1
        assert WorkshopSession.query.count() == (1 if method == "post" else 0)
        from raccoon.models.db import WorkshopDraftWrite
        assert WorkshopDraftWrite.query.count() == 1
        db.session.rollback()
        raise commit_failure(error_type, operation_name)

    monkeypatch.setattr(workshop_session_service, "safe_commit", rollback)
    assert getattr(auth_client, method)(path, json=body).status_code == 500
    assert ActivityLog.query.filter_by(activity_type=activity_type).count() == 0
    assert WorkshopSession.query.count() == (0 if method == "post" else 1)
    assert auth_client.get(api_path("/workshop/p1/sessions"), query_string={
        "draft_write_id": body["draft_write_id"],
    }).json["applied_write_id"] is None


def test_workshop_save_survives_optional_audit_failure(auth_client, monkeypatch):
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: MagicMock(spec=SpotifyAPI))
    log_activity = workshop_session_service.ActivityLogService.log

    def fail_after_staging(*args, **kwargs):
        log_activity(*args, **kwargs)
        raise RuntimeError("Synthetic audit failure")

    monkeypatch.setattr(workshop_session_service.ActivityLogService, "log", fail_after_staging)
    response = auth_client.post(api_path("/workshop/p1/sessions"), json={"session_name": "Saved"})
    assert response.status_code == 200
    assert WorkshopSession.query.count() == 1
    assert ActivityLog.query.count() == 0


def test_ambiguous_baseline_uses_newly_observed_rows_with_their_version():
    from raccoon.routes.contexts import _workshop_baseline

    cached = [{"uri": uri(1), "added_at": None, "name": "Old"}] * 2
    fresh = [dict(row, name="Fresh") for row in cached]
    with patch("raccoon.routes.contexts.WorkshopCommitService") as service:
        service.return_value.read_complete.return_value = SimpleNamespace(tracks=fresh, snapshot_id="new")
        rows, version = _workshop_baseline(object(), "p1", "user", cached)
        assert version == "new"
        assert rows == [dict(row, artist_urls=[]) for row in fresh]
