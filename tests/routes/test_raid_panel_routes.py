"""
Tests for raid panel routes.

Tests cover authentication, validation, DB unavailability,
and basic success paths.
"""

import time
from unittest.mock import MagicMock, patch

import pytest

from raccoon.spotify.api import SpotifyAPI
from tests.paths import api_path

# =============================================================================
# Authentication Tests
# =============================================================================


class TestRaidAuthRequired:
    """All raid panel endpoints require authentication."""

    @patch("raccoon.routes.require_auth")
    def test_status_unauth(self, mock_auth, db_app):
        mock_auth.return_value = None
        with db_app.test_client() as client:
            resp = client.get(
                api_path("/playlist/p1/raid-status")
            )
            assert resp.status_code == 401

    @patch("raccoon.routes.require_auth")
    def test_raid_now_unauth(self, mock_auth, db_app):
        mock_auth.return_value = None
        with db_app.test_client() as client:
            resp = client.post(
                api_path("/playlist/p1/raid-now"),
                json={},
            )
            assert resp.status_code == 401


# =============================================================================
# Validation Tests
# =============================================================================


class TestRaidValidation:
    """Request validation tests."""

    @patch("raccoon.routes.require_auth")
    def test_unwatch_missing_source_id(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/playlist/p1/raid-unwatch"),
            json={},
        )
        assert resp.status_code == 400

    @patch("raccoon.routes.require_auth")
    def test_raid_now_empty_source_list(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/playlist/p1/raid-now"),
            json={"source_playlist_ids": []},
        )
        assert resp.status_code == 400


# =============================================================================
# DB Unavailable Tests
# =============================================================================


class TestRaidDbUnavailable:
    """DB unavailable returns 503."""

    @patch("raccoon.routes.require_auth")
    @patch("raccoon.is_db_available")
    def test_status_db_unavailable(
        self, mock_db, mock_auth, db_app
    ):
        mock_auth.return_value = MagicMock()
        mock_db.return_value = False
        with db_app.test_client() as client:
            with client.session_transaction() as sess:
                sess["spotify_token"] = {
                    "access_token": "t",
                    "expires_at": time.time() + 3600,
                }
            resp = client.get(
                api_path("/playlist/p1/raid-status")
            )
            assert resp.status_code == 503


# =============================================================================
# Success Path Tests
# =============================================================================


class TestRaidSuccessPaths:
    """Basic success path tests."""

    @patch("raccoon.routes.require_auth")
    def test_status_returns_structure(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.get(
            api_path("/playlist/p1/raid-status")
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert "raid_status" in data
        status = data["raid_status"]
        assert "sources" in status
        assert "has_schedule" in status
        assert "last_source_routine" in status
        assert "source_count" in status
        assert "max_sources" in status


# =============================================================================
# POST /playlist/<id>/raid-add-url
# =============================================================================


class TestRaidAddUrlAuth:
    """Authentication tests for raid-add-url."""

    @patch("raccoon.routes.require_auth")
    def test_add_url_unauth(self, mock_auth, db_app):
        mock_auth.return_value = None
        with db_app.test_client() as client:
            resp = client.post(
                api_path("/playlist/p1/raid-add-url"),
                json={
                    "url": "https://open.spotify.com"
                    "/playlist/abc",
                },
            )
            assert resp.status_code == 401


class TestRaidAddUrlValidation:
    """Validation tests for raid-add-url."""

    @patch("raccoon.routes.require_auth")
    def test_missing_url_returns_400(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/playlist/p1/raid-add-url"),
            json={},
        )
        assert resp.status_code == 400

    @patch("raccoon.routes.require_auth")
    def test_empty_url_returns_400(
        self, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        resp = auth_client.post(
            api_path("/playlist/p1/raid-add-url"),
            json={"url": "  "},
        )
        assert resp.status_code == 400

    @patch("raccoon.routes.require_auth")
    @patch(
        "raccoon.routes.raid_panel"
        ".parse_spotify_playlist_url"
    )
    def test_invalid_url_returns_400(
        self, mock_parse, mock_auth, auth_client
    ):
        mock_auth.return_value = MagicMock()
        mock_parse.return_value = None
        resp = auth_client.post(
            api_path("/playlist/p1/raid-add-url"),
            json={"url": "not-a-spotify-url"},
        )
        assert resp.status_code == 400

    @patch("raccoon.routes.require_auth")
    @patch(
        "raccoon.routes.raid_panel"
        ".parse_spotify_playlist_url"
    )
    def test_self_reference_returns_400(
        self, mock_parse, mock_auth, auth_client
    ):
        # Mock the route's parser to claim this URL points at "p1"
        # so the self-reference guard fires. The schema validator
        # uses the real parser and accepts a well-formed URL.
        mock_auth.return_value = MagicMock()
        mock_parse.return_value = "p1"
        resp = auth_client.post(
            api_path("/playlist/p1/raid-add-url"),
            json={
                "url": (
                    "https://open.spotify.com/playlist/"
                    "37i9dQZF1DXcBWIGoYBM5M"
                ),
            },
        )
        assert resp.status_code == 400
        data = resp.get_json()
        assert "same playlist" in data["message"].lower()

    @patch("raccoon.routes.require_auth")
    @patch(
        "raccoon.routes.raid_panel"
        ".parse_spotify_playlist_url"
    )
    @patch(
        "raccoon.routes.raid_panel.PlaylistService"
    )
    def test_own_playlist_returns_400(
        self,
        mock_svc_cls,
        mock_parse,
        mock_auth,
        auth_client,
    ):
        mock_auth.return_value = MagicMock()
        mock_auth.return_value.get_playlist_summary.return_value = {"id": "p1", "owner": {"id": "user123"}}
        mock_parse.return_value = "ext1"

        mock_svc_cls.return_value.get_playlist_metadata.return_value = {
            "id": "ext1",
            "name": "My List",
            "owner_id": "user123",
            "description": None,
            "total_tracks": 10,
        }

        resp = auth_client.post(
            api_path("/playlist/p1/raid-add-url"),
            json={
                "url": (
                    "https://open.spotify.com/playlist/"
                    "37i9dQZF1DXcBWIGoYBM5M"
                ),
            },
        )
        assert resp.status_code == 400
        data = resp.get_json()
        assert "own playlist" in data["message"].lower()

    @patch("raccoon.routes.require_auth")
    @patch(
        "raccoon.routes.raid_panel"
        ".parse_spotify_playlist_url"
    )
    @patch(
        "raccoon.routes.raid_panel.PlaylistService"
    )
    def test_playlist_not_found_returns_404(
        self,
        mock_svc_cls,
        mock_parse,
        mock_auth,
        auth_client,
    ):
        from raccoon.services.playlist_service import (
            PlaylistNotFoundError,
        )

        mock_auth.return_value = MagicMock()
        mock_auth.return_value.get_playlist_summary.return_value = {"id": "p1", "owner": {"id": "user123"}}
        mock_parse.return_value = "ext1"
        mock_svc_cls.return_value.get_playlist_metadata.side_effect = (
            PlaylistNotFoundError("Not found")
        )

        resp = auth_client.post(
            api_path("/playlist/p1/raid-add-url"),
            json={
                "url": (
                    "https://open.spotify.com/playlist/"
                    "37i9dQZF1DXcBWIGoYBM5M"
                ),
            },
        )
        assert resp.status_code == 404

    @patch("raccoon.routes.require_auth")
    def test_malformed_target_owner_returns_provider_error(self, mock_auth, auth_client):
        from raccoon.models.db import Schedule, UpstreamSource

        mock_auth.return_value.get_playlist_summary.return_value = {
            "id": "p1", "owner": "unavailable", "collaborative": True,
        }
        resp = auth_client.post(api_path("/playlist/p1/raid-add-url"), json={
            "url": "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        })
        assert resp.status_code == 502
        mock_auth.return_value.get_playlist_items_raw.assert_not_called()
        assert UpstreamSource.query.count() == Schedule.query.count() == 0

    @pytest.mark.parametrize("items", [{}, {"total": True}, {"total": -1}, None])
    @patch("raccoon.routes.require_auth")
    def test_unconfirmed_items_response_fails_closed(self, mock_auth, auth_client, items):
        from raccoon.models.db import Schedule, UpstreamSource

        mock_auth.return_value.get_playlist_summary.return_value = {
            "id": "p1", "owner": {"id": "someone_else"}, "collaborative": True,
        }
        mock_auth.return_value.get_playlist_items_raw.return_value = items
        resp = auth_client.post(api_path("/playlist/p1/raid-add-url"), json={
            "url": "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        })
        assert resp.status_code == 502
        assert UpstreamSource.query.count() == Schedule.query.count() == 0


class TestRaidAddUrlTargetName:
    """The name that raid-add-url gives to the routine it creates."""

    @pytest.fixture
    def add_url(self, auth_client):
        """Add a playlist of somebody else as a source of p1."""
        api = MagicMock(spec=SpotifyAPI)
        api.get_playlist_summary.return_value = {"id": "p1", "owner": {"id": "user123"}}
        source = {"id": "ext1", "name": "Source", "owner_id": "someone_else", "total_tracks": 10}
        with patch("raccoon.routes.require_auth", return_value=api), patch(
            "raccoon.routes.raid_panel.PlaylistService"
        ) as service:
            service.return_value.get_playlist_metadata.return_value = source
            yield lambda **body: auth_client.post(api_path("/playlist/p1/raid-add-url"), json={
                "url": "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", **body,
            })

    @pytest.mark.parametrize("body,name", [
        ({"target_playlist_name": "Morning Mix"}, "Morning Mix"),
        ({"target_playlist_name": ""}, "p1"),
        ({}, "p1"),
    ])
    def test_the_routine_gets_the_name_or_else_the_id(self, add_url, body, name):
        from raccoon.models.db import Schedule

        assert add_url(**body).status_code == 200
        assert Schedule.query.one().target_playlist_name == name

    @pytest.mark.parametrize("name", ["x" * 256, 5])
    def test_a_name_that_is_no_text_or_too_long_is_refused(self, add_url, name):
        from raccoon.models.db import Schedule

        resp = add_url(target_playlist_name=name)
        assert resp.status_code == 400
        assert "target_playlist_name" in resp.get_json()["message"]
        assert Schedule.query.count() == 0


# =============================================================================
# PUT /playlist/<id>/raid-schedule
# =============================================================================


# =============================================================================
# GET /playlist/<id>/raid-schedule/history
# =============================================================================
