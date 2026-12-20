"""
Tests for the Workshop source playlist merging feature.

Covers the user-playlists listing and authenticated external playlist loading.
"""

from unittest.mock import Mock, patch

from raccoon.models.playlist import Playlist
from tests.paths import api_path
from tests.workspaces import connected_workspace_stub

# =============================================================================
# Helpers
# =============================================================================


def _sample_playlists():
    """Return a list of sample playlist dicts as returned by PlaylistService."""
    return [
        {
            "id": "playlist_main",
            "name": "Main Playlist",
            "owner": {"id": "user123"},
            "tracks": {"total": 25},
            "images": [{"url": "https://example.com/main.jpg"}],
            "collaborative": False,
        },
        {
            "id": "playlist_source",
            "name": "Source Playlist",
            "owner": {"id": "user123"},
            "tracks": {"total": 10},
            "images": [{"url": "https://example.com/source.jpg"}],
            "collaborative": False,
        },
        {
            "id": "playlist_no_art",
            "name": "No Art Playlist",
            "owner": {"id": "user123"},
            "tracks": {"total": 5},
            "images": [],
            "collaborative": False,
        },
    ]


# =============================================================================
# GET /api/user-playlists Tests
# =============================================================================


class TestApiUserPlaylists:
    """Tests for GET /api/user-playlists."""

    def test_returns_401_when_not_authenticated(self, client):
        """Unauthenticated request should return 401."""
        response = client.get(api_path("/api/user-playlists"))
        assert response.status_code == 401
        data = response.get_json()
        assert data["success"] is False

    @patch("raccoon.is_db_available")
    @patch("raccoon.routes.get_db_workspace")
    @patch("raccoon.routes.require_auth")
    @patch("raccoon.routes.playlists.PlaylistService")
    def test_returns_playlist_list(
        self,
        mock_playlist_svc,
        mock_auth,
        mock_get_db_workspace,
        mock_db_available,
        authenticated_client,
    ):
        """Should return JSON list with id, name, track_count, image_url."""
        mock_auth.return_value = Mock()
        mock_db_available.return_value = True
        mock_workspace = connected_workspace_stub()
        mock_workspace.id = 1
        mock_get_db_workspace.return_value = mock_workspace

        mock_ps_instance = Mock()
        mock_ps_instance.get_user_playlists.return_value = _sample_playlists()
        mock_playlist_svc.return_value = mock_ps_instance

        response = authenticated_client.get(api_path("/api/user-playlists"))
        assert response.status_code == 200

        data = response.get_json()
        assert data["success"] is True
        assert len(data["playlists"]) == 3

        first = data["playlists"][0]
        assert "id" in first
        assert "name" in first
        assert "track_count" in first
        assert "image_url" in first

        # Playlist with no art returns None for image_url
        no_art = next(
            p for p in data["playlists"] if p["id"] == "playlist_no_art"
        )
        assert no_art["image_url"] is None

    @patch("raccoon.is_db_available")
    @patch("raccoon.routes.get_db_workspace")
    @patch("raccoon.routes.require_auth")
    @patch("raccoon.routes.playlists.PlaylistService")
    def test_returns_correct_track_count(
        self,
        mock_playlist_svc,
        mock_auth,
        mock_get_db_workspace,
        mock_db_available,
        authenticated_client,
    ):
        """Track count should be extracted from tracks.total."""
        mock_auth.return_value = Mock()
        mock_db_available.return_value = True
        mock_workspace = connected_workspace_stub()
        mock_workspace.id = 1
        mock_get_db_workspace.return_value = mock_workspace

        mock_ps_instance = Mock()
        mock_ps_instance.get_user_playlists.return_value = _sample_playlists()
        mock_playlist_svc.return_value = mock_ps_instance

        response = authenticated_client.get(api_path("/api/user-playlists"))
        data = response.get_json()

        source = next(
            p for p in data["playlists"] if p["id"] == "playlist_source"
        )
        assert source["track_count"] == 10

    @patch("raccoon.is_db_available")
    @patch("raccoon.routes.get_db_workspace")
    @patch("raccoon.routes.require_auth")
    @patch("raccoon.routes.playlists.PlaylistService")
    def test_handles_empty_playlist_list(
        self,
        mock_playlist_svc,
        mock_auth,
        mock_get_db_workspace,
        mock_db_available,
        authenticated_client,
    ):
        """Should return empty list when user has no playlists."""
        mock_auth.return_value = Mock()
        mock_db_available.return_value = True
        mock_workspace = connected_workspace_stub()
        mock_workspace.id = 1
        mock_get_db_workspace.return_value = mock_workspace

        mock_ps_instance = Mock()
        mock_ps_instance.get_user_playlists.return_value = []
        mock_playlist_svc.return_value = mock_ps_instance

        response = authenticated_client.get(api_path("/api/user-playlists"))
        data = response.get_json()
        assert data["success"] is True
        assert data["playlists"] == []

    @patch("raccoon.is_db_available")
    @patch("raccoon.routes.get_db_workspace")
    @patch("raccoon.routes.require_auth")
    @patch("raccoon.routes.playlists.PlaylistService")
    def test_handles_service_error(
        self,
        mock_playlist_svc,
        mock_auth,
        mock_get_db_workspace,
        mock_db_available,
        authenticated_client,
    ):
        """Should return 500 when PlaylistService raises."""
        from raccoon.services import PlaylistError

        mock_auth.return_value = Mock()
        mock_db_available.return_value = True
        mock_workspace = connected_workspace_stub()
        mock_workspace.id = 1
        mock_get_db_workspace.return_value = mock_workspace

        mock_ps_instance = Mock()
        mock_ps_instance.get_user_playlists.side_effect = PlaylistError(
            "API down"
        )
        mock_playlist_svc.return_value = mock_ps_instance

        response = authenticated_client.get(api_path("/api/user-playlists"))
        assert response.status_code == 500
        data = response.get_json()
        assert data["success"] is False


# =============================================================================
# Source Playlist Loading Tests
# =============================================================================


class TestSourcePlaylistLoading:
    """
    Verify external loading preserves every track field and occurrence.
    """

    @patch("raccoon.is_db_available")
    @patch("raccoon.routes.get_db_workspace")
    @patch("raccoon.routes.require_auth")
    @patch("raccoon.routes.workshop.PlaylistService")
    def test_external_playlist_load_returns_ordered_tracks_with_required_fields(
        self,
        mock_playlist_svc,
        mock_auth,
        mock_get_db_workspace,
        mock_db_available,
        authenticated_client,
    ):
        """The read boundary retains track metadata, order and duplicate occurrences."""
        mock_auth.return_value = Mock()
        mock_db_available.return_value = True
        mock_workspace = connected_workspace_stub()
        mock_workspace.id = 1
        mock_workspace.spotify_connection.spotify_id = "user123"
        mock_get_db_workspace.return_value = mock_workspace
        source_id = "s" * 22

        mock_playlist = Playlist(
            id=source_id,
            name="Source",
            owner_id="user123",
            tracks=[
                {
                    "id": "t1",
                    "name": "Track One",
                    "uri": "spotify:track:t1",
                    "duration_ms": 200000,
                    "is_local": False,
                    "artists": ["Artist A"],
                    "artist_urls": [
                        "https://open.spotify.com/artist/a1"
                    ],
                    "album_name": "Album A",
                    "album_image_url": "https://example.com/a1.jpg",
                    "track_url": "https://open.spotify.com/track/t1",
                },
            ],
        )

        first = mock_playlist.tracks[0]
        second = {
            **first,
            "id": "t2",
            "name": "Track Two",
            "uri": "spotify:track:t2",
            "track_url": "https://open.spotify.com/track/t2",
        }
        mock_playlist.tracks = [
            {**first, "source_position": 2},
            {**second, "source_position": 3},
            {**first, "source_position": 5},
        ]
        expected_tracks = [dict(track) for track in mock_playlist.tracks]

        mock_ps_instance = Mock()
        mock_ps_instance.get_playlist.return_value = mock_playlist
        mock_playlist_svc.return_value = mock_ps_instance

        removed = authenticated_client.get(api_path(f"/playlist/{source_id}"))
        assert removed.status_code == 404
        assert removed.get_json()["error_code"] == "not_found"
        mock_auth.assert_not_called()
        mock_playlist_svc.assert_not_called()

        response = authenticated_client.post(
            api_path("/workshop/load-external-playlist"),
            json={"url": f"https://open.spotify.com/playlist/{source_id}"},
        )
        assert response.status_code == 200
        mock_auth.assert_called_once_with()
        mock_get_db_workspace.assert_called_once_with()
        mock_playlist_svc.assert_called_once_with(mock_auth.return_value)
        mock_ps_instance.get_playlist.assert_called_once_with(source_id, import_for="user123", source_position=None)

        data = response.get_json()
        assert data["success"] is True
        assert data["mode"] == "tracks"
        assert data["playlist"] == {
            "id": source_id,
            "name": "Source",
            "owner_id": "user123",
            "description": None,
            "track_count": 3,
        }
        assert data["tracks"] == expected_tracks
        assert [track["uri"] for track in data["tracks"]] == [
            "spotify:track:t1", "spotify:track:t2", "spotify:track:t1"
        ]

        track = data["tracks"][0]
        assert "uri" in track
        assert "name" in track
        assert "artists" in track
        assert "album_image_url" in track
        assert "duration_ms" in track
        assert "id" in track
