"""
Tests for SpotifyAPI.

Tests cover all data operations: user, playlists, and tracks.
Also includes tests for caching integration and error handler decorator.
"""

import time
from unittest.mock import Mock, patch

import pytest
from sqlalchemy.exc import OperationalError

from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.auth import SpotifyAuthManager, TokenInfo
from raccoon.spotify.cache import SpotifyCache
from raccoon.spotify.credentials import SpotifyCredentials
from raccoon.spotify.dispatch_guard import guard_spotify_dispatch, raised_by_dispatch_guard
from raccoon.spotify.error_handling import api_error_handler
from raccoon.spotify.exceptions import (
    SpotifyAPIError,
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyRateLimitError,
    SpotifyReadTransientError,
    SpotifyTokenExpiredError,
)

# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def credentials():
    """Valid SpotifyCredentials for testing."""
    return SpotifyCredentials(
        client_id='test_client_id',
    )


@pytest.fixture
def auth_manager(credentials):
    """SpotifyAuthManager instance."""
    return SpotifyAuthManager(credentials)


@pytest.fixture
def valid_token_info():
    """Valid TokenInfo for testing."""
    return TokenInfo(
        access_token='test_access_token',
        token_type='Bearer',
        expires_at=time.time() + 3600,
        refresh_token='test_refresh_token'
    )


@pytest.fixture
def expired_token_info():
    """Expired TokenInfo for testing."""
    return TokenInfo(
        access_token='expired_token',
        token_type='Bearer',
        expires_at=time.time() - 100,
        refresh_token='test_refresh_token'
    )


@pytest.fixture
def sample_user():
    """Sample user data."""
    return {
        'id': 'user123',
        'display_name': 'Test User',
        'email': 'test@example.com'
    }


@pytest.fixture
def sample_playlists():
    """Sample playlists data."""
    return [
        {
            'id': 'playlist1',
            'name': 'Playlist 1',
            'owner': {'id': 'user123'},
        },
        {
            'id': 'playlist2',
            'name': 'Playlist 2',
            'owner': {'id': 'user123'},
        },
    ]


@pytest.fixture
def sample_tracks():
    """Sample tracks data."""
    return [
        {'uri': 'spotify:track:track1', 'name': 'Track 1'},
        {'uri': 'spotify:track:track2', 'name': 'Track 2'},
        {'uri': 'spotify:track:track3', 'name': 'Track 3'},
    ]


# =============================================================================
# API Error Handler Tests
# =============================================================================

class TestApiErrorHandler:
    """Tests for the api_error_handler decorator."""

    def test_passes_through_successful_calls(self):
        """Should return result for successful calls."""
        @api_error_handler
        def success_func():
            return 'success'

        result = success_func()
        assert result == 'success'

    def test_passes_through_not_found_error(self):
        """Should pass through SpotifyNotFoundError."""
        @api_error_handler
        def not_found_func():
            raise SpotifyNotFoundError("Not found")

        with pytest.raises(SpotifyNotFoundError):
            not_found_func()

    def test_passes_through_rate_limit_error(self):
        """Should pass through SpotifyRateLimitError."""
        @api_error_handler
        def rate_limit_func():
            raise SpotifyRateLimitError(
                "Rate limited", retry_after=30
            )

        with pytest.raises(SpotifyRateLimitError):
            rate_limit_func()

    def test_passes_through_token_expired_error(self):
        """Should pass through SpotifyTokenExpiredError."""
        @api_error_handler
        def token_expired_func():
            raise SpotifyTokenExpiredError("Token expired")

        with pytest.raises(SpotifyTokenExpiredError):
            token_expired_func()

    def test_passes_through_api_error(self):
        """Should pass through SpotifyAPIError."""
        @api_error_handler
        def api_error_func():
            raise SpotifyAPIError("API error")

        with pytest.raises(SpotifyAPIError):
            api_error_func()

    def test_wraps_unexpected_exceptions(self):
        """Should wrap unexpected exceptions in SpotifyAPIError, chained, without their text."""
        cause = ValueError("upstream-7f3c.internal:5432")

        @api_error_handler
        def unexpected_func():
            raise cause

        with pytest.raises(SpotifyAPIError) as exc_info:
            unexpected_func()
        assert "upstream-7f3c" not in str(exc_info.value)
        assert exc_info.value.__cause__ is cause


# =============================================================================
# SpotifyAPI Initialization Tests
# =============================================================================

class TestSpotifyAPIInit:
    """Tests for SpotifyAPI initialization."""

    def test_init_with_valid_token(
        self, valid_token_info, auth_manager
    ):
        """Should initialize with valid token."""
        with patch('raccoon.spotify.api.SpotifyHTTPClient'):
            api = SpotifyAPI(valid_token_info, auth_manager)

            assert api._token_info == valid_token_info
            assert api._auth_manager == auth_manager

    def test_init_with_expired_token_auto_refresh(
        self, expired_token_info, auth_manager
    ):
        """Should auto-refresh expired token when enabled."""
        new_token = TokenInfo(
            access_token='new_token',
            token_type='Bearer',
            expires_at=time.time() + 3600,
            refresh_token='new_refresh'
        )

        with patch.object(
            auth_manager, 'ensure_valid_token',
            return_value=new_token,
        ):
            with patch('raccoon.spotify.api.SpotifyHTTPClient'):
                api = SpotifyAPI(
                    expired_token_info, auth_manager,
                    auto_refresh=True,
                )
                assert api._token_info == new_token

    def test_init_with_expired_token_no_auto_refresh(
        self, expired_token_info, auth_manager
    ):
        """Should raise error for expired token when auto_refresh disabled."""
        with pytest.raises(SpotifyTokenExpiredError):
            SpotifyAPI(
                expired_token_info, auth_manager,
                auto_refresh=False,
            )

    def test_on_token_refresh_fired_on_construction_refresh(
        self, expired_token_info, auth_manager
    ):
        """Refreshing an expired token at construction should notify
        on_token_refresh with the new token, so the caller can persist
        it back to the session."""
        new_token = TokenInfo(
            access_token='new_token',
            token_type='Bearer',
            expires_at=time.time() + 3600,
            refresh_token='new_refresh',
        )
        received = []
        with patch.object(
            auth_manager, 'ensure_valid_token',
            return_value=new_token,
        ):
            with patch('raccoon.spotify.api.SpotifyHTTPClient'):
                SpotifyAPI(
                    expired_token_info, auth_manager,
                    auto_refresh=True,
                    on_token_refresh=received.append,
                )

        assert len(received) == 1
        assert received[0].access_token == 'new_token'

    def test_on_token_refresh_fired_on_401_retry(
        self, valid_token_info, auth_manager
    ):
        """A 401 refreshes the token outright, and notifies on_token_refresh
        so long-lived clients persist it.

        The token is unexpired by the local clock (skew, or invalidated early
        by Spotify). ensure_valid_token() returns such a token unchanged, so
        the 401 path refreshes outright instead of retrying the refused token.
        """
        new_token = TokenInfo(
            access_token='new_token_401',
            token_type='Bearer',
            expires_at=time.time() + 3600,
            refresh_token='new_refresh',
        )
        received = []
        with patch('raccoon.spotify.api.SpotifyHTTPClient'):
            api = SpotifyAPI(
                valid_token_info, auth_manager,
                auto_refresh=True,
                on_token_refresh=received.append,
            )
            assert not valid_token_info.is_expired
            with patch.object(
                auth_manager, 'refresh_token',
                return_value=new_token,
            ) as refresh:
                access_token = api._handle_token_refresh()

        refresh.assert_called_once_with(valid_token_info)
        assert access_token == 'new_token_401'
        assert api.token_info.access_token == 'new_token_401'
        assert received[-1].access_token == 'new_token_401'

    def test_token_info_property(
        self, valid_token_info, auth_manager
    ):
        """Should expose token_info property."""
        with patch('raccoon.spotify.api.SpotifyHTTPClient'):
            api = SpotifyAPI(valid_token_info, auth_manager)

            assert api.token_info == valid_token_info


# =============================================================================
# SpotifyAPI User Operations Tests
# =============================================================================

class TestSpotifyAPIUserOperations:
    """Tests for user-related API operations."""

    def test_get_current_user_success(
        self, valid_token_info, auth_manager, sample_user
    ):
        """Should return current user data."""
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = sample_user

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.get_current_user()

            assert result == sample_user
            mock_http.get.assert_called_with("/me")


# =============================================================================
# SpotifyAPI Playlist Operations Tests
# =============================================================================

class TestSpotifyAPIPlaylistOperations:
    """Tests for playlist-related API operations."""

    def test_get_user_playlists_success(
        self, valid_token_info, auth_manager,
        sample_playlists, sample_user,
    ):
        """Should return user's editable playlists."""
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = sample_user
            mock_http.get_all_pages.return_value = (
                sample_playlists
            )

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.get_user_playlists()

            assert len(result) == 2
            assert result[0]['id'] == 'playlist1'

    def test_get_user_playlists_filters_non_owned(
        self, valid_token_info, auth_manager, sample_user,
    ):
        """Should filter out playlists not owned by user."""
        playlists = [
            {
                'id': 'owned', 'name': 'Owned',
                'owner': {'id': 'user123'},
            },
            {
                'id': 'other', 'name': 'Other User',
                'owner': {'id': 'other_user'},
            },
            {
                'id': 'collab', 'name': 'Collab',
                'owner': {'id': 'other_user'},
                'collaborative': True,
            },
        ]

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = sample_user
            mock_http.get_all_pages.return_value = playlists

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.get_user_playlists()

            assert len(result) == 2
            ids = [p['id'] for p in result]
            assert 'owned' in ids
            assert 'collab' in ids
            assert 'other' not in ids

    def test_get_playlist_success(
        self, valid_token_info, auth_manager
    ):
        """Should return single playlist."""
        playlist = {
            'id': 'playlist123', 'name': 'Test Playlist',
        }

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = playlist

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.get_playlist('playlist123')

            assert result == playlist
            mock_http.get.assert_called_with(
                '/playlists/playlist123'
            )

    def test_get_playlist_tracks_success(
        self, valid_token_info, auth_manager, sample_tracks
    ):
        """Should return all playlist tracks."""
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get_all_pages.return_value = [
                {'item': t} for t in sample_tracks
            ]

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.get_playlist_tracks('playlist123')

            assert len(result) == 3
            assert result[0]['uri'] == 'spotify:track:track1'

    def test_get_playlist_tracks_filters_none_tracks(
        self, valid_token_info, auth_manager, sample_tracks
    ):
        """Should filter out None tracks."""
        items = [
            {'item': sample_tracks[0]},
            {'item': None},
            {'item': sample_tracks[1]},
        ]

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get_all_pages.return_value = items

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.get_playlist_tracks('playlist123')

            assert len(result) == 2

    def test_imported_copies_retain_positions_before_filtering(self, valid_token_info, auth_manager, sample_tracks):
        from raccoon.models.playlist import Playlist

        track_id = "x" * 22
        song = {**sample_tracks[0], "id": track_id, "uri": "spotify:track:" + track_id}
        with patch("raccoon.spotify.api.SpotifyHTTPClient", autospec=True) as http:
            meta = {"id": "playlist123", "name": "Example", "owner": {"id": "a"},
                    "snapshot_id": "revision", "items": {"total": 4}}
            rows = [
                {"item": None},
                {"item": song, "added_at": "2026-01-01T12:00:00Z"},
                {"item": {"uri": song["uri"]}},
                {"track": song, "added_at": "2026-02-01T12:00:00Z"},
            ]
            http.return_value.get.side_effect = [meta, {"offset": 0, "total": 4, "items": rows}, meta, meta]
            http.return_value.get_all_pages.return_value = rows
            api = SpotifyAPI(valid_token_info, auth_manager)
            playlist = Playlist.from_spotify(api, "playlist123", import_for="a")
            assert all("source_position" not in t for t in Playlist.from_spotify(api, "playlist123").tracks)
        assert [(t["source_position"], t["added_at"]) for t in playlist.tracks] == [
            (2, "2026-01-01T12:00:00Z"), (4, "2026-02-01T12:00:00Z"),
        ]

    def test_get_playlist_tracks_preserves_added_at(
        self, valid_token_info, auth_manager, sample_tracks
    ):
        """Should inject added_at from item wrapper into track dict."""
        items = [
            {
                'item': sample_tracks[0],
                'added_at': '2025-06-15T12:00:00Z',
            },
            {
                'item': sample_tracks[1],
                'added_at': '2025-07-20T18:30:00Z',
            },
        ]

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get_all_pages.return_value = items

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.get_playlist_tracks('playlist123')

            assert len(result) == 2
            assert result[0]['added_at'] == '2025-06-15T12:00:00Z'
            assert result[1]['added_at'] == '2025-07-20T18:30:00Z'

    def test_get_playlist_tracks_missing_added_at(
        self, valid_token_info, auth_manager, sample_tracks
    ):
        """Should handle items without added_at field."""
        items = [
            {'item': sample_tracks[0]},
        ]

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get_all_pages.return_value = items

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.get_playlist_tracks('playlist123')

            assert len(result) == 1
            assert 'added_at' not in result[0]

    def test_update_playlist_tracks_success(
        self, valid_token_info, auth_manager
    ):
        """Should update playlist tracks."""
        track_uris = ['spotify:track:1', 'spotify:track:2']

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.put.return_value = None

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.update_playlist_tracks(
                'playlist123', track_uris
            )

            assert result is True
            mock_http.put.assert_called_once()

    def test_update_playlist_tracks_empty_list(
        self, valid_token_info, auth_manager
    ):
        """Should clear playlist when given empty list."""
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.put.return_value = None

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.update_playlist_tracks(
                'playlist123', []
            )

            assert result is True
            mock_http.put.assert_called_with(
                '/playlists/playlist123/items',
                json={'uris': []},
            )

    def test_update_playlist_tracks_batches_large_lists(
        self, valid_token_info, auth_manager
    ):
        """Should batch large track lists (>100)."""
        track_uris = [
            f'spotify:track:{i}' for i in range(150)
        ]

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.put.return_value = None
            mock_http.post.return_value = None

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.update_playlist_tracks(
                'playlist123', track_uris
            )

            assert result is True
            assert mock_http.put.call_count == 1
            assert mock_http.post.call_count == 1


# =============================================================================
# SpotifyAPI playlist_add_items / playlist_remove_items Tests
# =============================================================================

class TestPlaylistAddItems:
    """Tests for playlist_add_items."""

    def test_add_items_empty_list_returns_early(
        self, valid_token_info, auth_manager
    ):
        """Should return immediately for empty list."""
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value

            api = SpotifyAPI(valid_token_info, auth_manager)
            api.playlist_add_items('playlist123', [])

            mock_http.post.assert_not_called()

    def test_add_items_posts_uris(
        self, valid_token_info, auth_manager
    ):
        """Should POST uris in correct format."""
        uris = ['spotify:track:1', 'spotify:track:2']

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.post.return_value = None

            api = SpotifyAPI(valid_token_info, auth_manager)
            api.playlist_add_items('playlist123', uris)

            mock_http.post.assert_called_once_with(
                '/playlists/playlist123/items',
                json={'uris': uris},
            )

    def test_add_items_wraps_api_errors(
        self, valid_token_info, auth_manager
    ):
        """Should wrap errors via api_error_handler."""
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.post.side_effect = SpotifyAPIError(
                "API error 500: Server error"
            )

            api = SpotifyAPI(valid_token_info, auth_manager)
            with pytest.raises(SpotifyAPIError):
                api.playlist_add_items(
                    'playlist123', ['spotify:track:1']
                )

    def test_add_items_with_position(
        self, valid_token_info, auth_manager
    ):
        """Should include position in JSON body."""
        uris = [
            'spotify:track:1',
            'spotify:track:2',
        ]

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.post.return_value = None

            api = SpotifyAPI(
                valid_token_info, auth_manager
            )
            api.playlist_add_items(
                'playlist123', uris, position=0
            )

            mock_http.post.assert_called_once_with(
                '/playlists/playlist123/items',
                json={
                    'uris': uris,
                    'position': 0,
                },
            )


class TestPlaylistRemoveItems:
    """Tests for playlist_remove_items."""

    def test_remove_items_sends_items_format(
        self, valid_token_info, auth_manager
    ):
        """Should DELETE /items with an {items: [{uri: ...}]} body.

        The deprecated /tracks endpoint read a {tracks: [...]} body; the
        current /items endpoint reads {items: [...]}, so the path and the
        key move together.
        """
        uris = ['spotify:track:1', 'spotify:track:2']

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.delete.return_value = None

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.playlist_remove_items(
                'playlist123', uris
            )

            assert result is True
            mock_http.delete.assert_called_once_with(
                '/playlists/playlist123/items',
                json={
                    'items': [
                        {'uri': 'spotify:track:1'},
                        {'uri': 'spotify:track:2'},
                    ]
                },
            )

    def test_remove_items_empty_list_returns_true(
        self, valid_token_info, auth_manager
    ):
        """Should return True immediately for empty list."""
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.playlist_remove_items(
                'playlist123', []
            )

            assert result is True
            mock_http.delete.assert_not_called()

    def test_remove_items_batches_large_lists(
        self, valid_token_info, auth_manager
    ):
        """Should batch removals for >100 tracks."""
        uris = [
            f'spotify:track:{i}' for i in range(150)
        ]

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.delete.return_value = None

            api = SpotifyAPI(valid_token_info, auth_manager)
            result = api.playlist_remove_items(
                'playlist123', uris
            )

            assert result is True
            assert mock_http.delete.call_count == 2
            # Verify body format is {items: [{uri: ...}]}
            first_call = mock_http.delete.call_args_list[0]
            assert 'items' in first_call[1]['json']
            assert len(
                first_call[1]['json']['items']
            ) == 100


# =============================================================================
# Caching Integration Tests
# =============================================================================

@pytest.fixture
def mock_cache():
    """Mock SpotifyCache for testing."""
    cache = Mock(spec=SpotifyCache)
    cache.get_user.return_value = None
    cache.get_playlists.return_value = None
    cache.get_playlist.return_value = None
    cache.get_playlist_tracks.return_value = None
    cache.set_user.return_value = True
    cache.set_playlists.return_value = True
    cache.set_playlist.return_value = True
    cache.set_playlist_tracks.return_value = True
    cache.invalidate_playlist.return_value = True
    cache.invalidate_user_playlists.return_value = True
    return cache


class TestSpotifyAPIPlaylistSummary:
    """get_playlist_summary: one fresh, field-limited read, with no /me read and no cache use."""

    @pytest.mark.parametrize("summary", [
        {"id": "pl1", "name": "Mine", "owner": {"id": "user123"}, "collaborative": False},
        {"id": "pl1", "name": "Shared", "owner": {"id": "friend"}, "collaborative": True},
        {"id": "pl1", "name": "Theirs", "owner": {"id": "stranger"}, "collaborative": False},
    ])
    def test_reads_only_the_summary_fields_uncached(
        self, valid_token_info, auth_manager, mock_cache, summary
    ):
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient', autospec=True
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = summary

            api = SpotifyAPI(
                valid_token_info, auth_manager, cache=mock_cache,
            )
            assert api.get_playlist_summary('pl1') == summary

            mock_http.get.assert_called_once_with(
                '/playlists/pl1',
                params={'fields': 'id,name,owner(id),collaborative'},
            )
            assert mock_cache.method_calls == []

    @pytest.mark.parametrize("failure", [
        SpotifyNotFoundError("API error 404: Not found"),
        SpotifyForbiddenError("API error 403: Forbidden"),
    ])
    def test_a_missing_or_forbidden_playlist_raises_as_spotify_answered(
        self, valid_token_info, auth_manager, mock_cache, failure
    ):
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient', autospec=True
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.side_effect = failure

            api = SpotifyAPI(
                valid_token_info, auth_manager, cache=mock_cache,
            )
            with pytest.raises(type(failure)):
                api.get_playlist_summary('pl1')
            assert mock_http.get.call_count == 1
            assert mock_cache.method_calls == []


class TestSpotifyAPICaching:
    """Tests for SpotifyAPI caching integration."""

    def test_init_with_cache(
        self, valid_token_info, auth_manager, mock_cache
    ):
        """Should initialize with cache enabled."""
        with patch('raccoon.spotify.api.SpotifyHTTPClient'):
            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )

            assert api._cache is mock_cache
            assert api.cache is mock_cache

    def test_get_user_playlists_uses_cache(
        self, valid_token_info, auth_manager,
        mock_cache, sample_playlists,
    ):
        """Should return cached playlists when available."""
        mock_cache.get_playlists.return_value = (
            sample_playlists
        )

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = {'id': 'user123'}

            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )
            result = api.get_user_playlists()

            assert result == sample_playlists
            mock_http.get_all_pages.assert_not_called()

    def test_get_user_playlists_caches_result(
        self, valid_token_info, auth_manager,
        mock_cache, sample_playlists, sample_user,
    ):
        """Should cache playlists on API fetch."""
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = sample_user
            mock_http.get_all_pages.return_value = (
                sample_playlists
            )

            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )
            api.get_user_playlists()

            mock_cache.set_playlists.assert_called_once()

    def test_get_user_playlists_skip_cache(
        self, valid_token_info, auth_manager,
        mock_cache, sample_playlists, sample_user,
    ):
        """Should skip cache when skip_cache=True."""
        mock_cache.get_playlists.return_value = (
            sample_playlists
        )

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = sample_user
            mock_http.get_all_pages.return_value = (
                sample_playlists
            )

            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )
            api.get_user_playlists(skip_cache=True)

            mock_http.get_all_pages.assert_called_once_with("/me/playlists", require_complete=True)

    def test_refresh_with_missing_next_does_not_replace_library_cache(
        self, valid_token_info, auth_manager, mock_cache, sample_playlists,
    ):
        api = SpotifyAPI(valid_token_info, auth_manager, cache=mock_cache)
        api._user_id = "user123"
        first = {"items": sample_playlists[:1], "total": 2, "limit": 1, "offset": 0, "next": None}
        with patch.object(api._http, "_request", return_value=first):
            with pytest.raises(SpotifyReadTransientError):
                api.get_user_playlists(skip_cache=True)
        mock_cache.set_playlists.assert_not_called()

    def test_get_current_user_playlists_is_strict_unfiltered_and_uncached(
        self, valid_token_info, auth_manager,
        mock_cache, sample_playlists, sample_user,
    ):
        """Returns the whole library from strict pages with no cache or filtering."""
        mock_cache.get_playlists.return_value = sample_playlists
        followed = {
            'id': 'followed1', 'name': 'Followed',
            'owner': {'id': 'someone_else'}, 'collaborative': False,
        }
        library = list(sample_playlists) + [followed]

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient', autospec=True,
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get_all_pages.return_value = library

            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )
            result = api.get_current_user_playlists()

            assert result == library
            mock_http.get_all_pages.assert_called_once_with(
                "/me/playlists", require_complete=True,
            )
            mock_http.get.assert_not_called()
            mock_cache.get_playlists.assert_not_called()
            mock_cache.set_playlists.assert_not_called()

    def test_match_sees_owned_and_followed_namesakes_as_ambiguous(
        self, valid_token_info, auth_manager, mock_cache,
    ):
        """A followed playlist sharing an owned one's name is not a unique match."""
        from raccoon.services.agent_playlist_match import (
            MatchError,
            resolve,
        )

        owned_id = "AaAaAaAaAaAaAaAaAaAaA1"
        followed_id = "BbBbBbBbBbBbBbBbBbBbB2"
        owned = {
            'id': owned_id, 'name': 'Mix',
            'owner': {'id': 'user123'}, 'collaborative': False,
        }
        followed = {
            'id': followed_id, 'name': 'Mix',
            'owner': {'id': 'someone_else'}, 'collaborative': False,
        }

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient', autospec=True,
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get_all_pages.return_value = [owned, followed]

            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )
            with pytest.raises(MatchError) as caught:
                resolve(api, 'user123', {'name': 'Mix'})

            assert caught.value.code == 'ambiguous'
            mock_http.get_all_pages.assert_called_once_with(
                "/me/playlists", require_complete=True,
            )
            mock_http.get.assert_not_called()

    def test_get_user_playlists_still_returns_only_editable(
        self, valid_token_info, auth_manager,
        mock_cache, sample_user,
    ):
        """The original editable-only filter and plain cache are unchanged."""
        mock_cache.get_playlists.return_value = None
        owned = {'id': 'a', 'owner': {'id': 'user123'}}
        collab = {
            'id': 'b', 'owner': {'id': 'x'}, 'collaborative': True,
        }
        followed = {
            'id': 'c', 'owner': {'id': 'x'}, 'collaborative': False,
        }

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient', autospec=True,
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = sample_user
            mock_http.get_all_pages.return_value = [
                owned, collab, followed,
            ]

            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )
            result = api.get_user_playlists()

            assert result == [owned, collab]
            mock_http.get_all_pages.assert_called_once_with(
                "/me/playlists",
            )
            mock_cache.set_playlists.assert_called_once()

    def test_get_playlist_uses_cache(
        self, valid_token_info, auth_manager, mock_cache
    ):
        """Should return cached playlist when available."""
        cached_playlist = {
            'id': 'pl1', 'name': 'Cached Playlist',
        }
        mock_cache.get_playlist.return_value = cached_playlist

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = {'id': 'user123'}

            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )
            result = api.get_playlist('pl1')

            assert result == cached_playlist
            # Establish identity with /me, but never fetch cached content.
            mock_http.get.assert_called_once_with('/me')
            mock_cache.get_playlist.assert_called_once_with(
                'pl1', user_id='user123'
            )

    def test_get_playlist_tracks_uses_cache(
        self, valid_token_info, auth_manager,
        mock_cache, sample_tracks,
    ):
        """Should return cached tracks when available."""
        mock_cache.get_playlist_tracks.return_value = (
            sample_tracks
        )

        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.get.return_value = {'id': 'user123'}

            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )
            result = api.get_playlist_tracks('pl1')

            assert result == sample_tracks
            mock_http.get_all_pages.assert_not_called()

    def test_update_playlist_invalidates_cache(
        self, valid_token_info, auth_manager, mock_cache
    ):
        """Should invalidate cache after updating playlist."""
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient'
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.put.return_value = None

            api = SpotifyAPI(
                valid_token_info, auth_manager,
                cache=mock_cache,
            )
            api._user_id = 'user123'
            api.update_playlist_tracks(
                'pl1', ['spotify:track:1']
            )

            mock_cache.invalidate_playlist \
                .assert_called_once_with('pl1')
            mock_cache.invalidate_user_playlists \
                .assert_called_once_with('user123')


# =============================================================================
# Endpoints Spotify does not serve to Development Mode apps
# =============================================================================


class TestCurrentEndpointsOnly:
    """POST /users/{id}/playlists and GET /tracks are unavailable to
    Development Mode apps; the client calls POST /me/playlists and
    GET /tracks/{id} instead."""

    def test_create_playlist_posts_to_me_playlists(
        self, valid_token_info, auth_manager
    ):
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient', autospec=True
        ) as MockHTTP:
            mock_http = MockHTTP.return_value
            mock_http.post.return_value = {'id': 'new'}

            api = SpotifyAPI(valid_token_info, auth_manager)
            assert api.create_user_playlist(
                'Mix [Archive]', public=False, description='d'
            ) == {'id': 'new'}

            mock_http.post.assert_called_once_with(
                '/me/playlists',
                json={
                    'name': 'Mix [Archive]',
                    'public': False,
                    'description': 'd',
                },
            )

    @staticmethod
    def _http_with_tracks(MockHTTP, found, fail=None):
        """GET /tracks/{id} answers from ``found``; ids in ``fail`` raise it."""
        def get(path):
            track_id = path.rsplit('/', 1)[1]
            if fail and track_id in fail[0]:
                raise fail[1]
            if track_id not in found:
                raise SpotifyNotFoundError(path)
            return {'uri': f'spotify:track:{track_id}', 'name': found[track_id]}

        mock_http = MockHTTP.return_value
        mock_http.get.side_effect = get
        return mock_http

    def test_get_tracks_fetches_each_track_in_order(
        self, valid_token_info, auth_manager
    ):
        a, c, gone = 'A' * 22, 'C' * 22, 'G' * 22
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient', autospec=True
        ) as MockHTTP:
            mock_http = self._http_with_tracks(MockHTTP, {a: 'A', c: 'C'})

            api = SpotifyAPI(valid_token_info, auth_manager)
            tracks = api.get_tracks([
                f'spotify:track:{c}',
                f'spotify:episode:{a}',  # not a track
                f'spotify:track:{gone}',  # Spotify cannot find it
                'spotify:track:',  # malformed: never put in a URL
                f'spotify:track:{a}?ids=x',
                f'spotify:track:{a}',
            ])

            assert [t['name'] for t in tracks] == ['C', 'A']
            assert [call.args[0] for call in mock_http.get.call_args_list] == [
                f'/tracks/{c}', f'/tracks/{gone}', f'/tracks/{a}',
            ]

    def test_get_tracks_keeps_what_it_fetched_when_spotify_stops_answering(
        self, valid_token_info, auth_manager
    ):
        ids = [ch * 22 for ch in 'ABCD']
        limited = SpotifyRateLimitError('Rate limited', retry_after=30)
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient', autospec=True
        ) as MockHTTP:
            mock_http = self._http_with_tracks(
                MockHTTP, {i: i[0] for i in ids}, fail=({ids[2]}, limited)
            )

            api = SpotifyAPI(valid_token_info, auth_manager)
            tracks = api.get_tracks([f'spotify:track:{i}' for i in ids])

            assert [t['name'] for t in tracks] == ['A', 'B']
            assert mock_http.get.call_count == 3  # stopped, did not press on

    def test_get_tracks_raises_when_it_fetched_nothing(
        self, valid_token_info, auth_manager
    ):
        down = SpotifyAPIError('Server error 503 after 5 attempts')
        with patch(
            'raccoon.spotify.api.SpotifyHTTPClient', autospec=True
        ) as MockHTTP:
            self._http_with_tracks(MockHTTP, {}, fail=({'A' * 22}, down))

            api = SpotifyAPI(valid_token_info, auth_manager)
            with pytest.raises(SpotifyAPIError, match='503'):
                api.get_tracks([f'spotify:track:{"A" * 22}'])


# =============================================================================
# Playlist track counts, in either response shape
# =============================================================================


class TestPlaylistItemCount:
    """A playlist's count is read from ``items``, else ``tracks``, else 0."""

    @pytest.mark.parametrize(
        "playlist, expected",
        [
            ({"items": {"total": 3}}, 3),
            ({"tracks": {"total": 4}}, 4),
            ({"items": {"total": 5}, "tracks": {"total": 9}}, 5),
            ({}, 0),
            ({"items": None}, 0),
            ({"tracks": {"href": "no total"}}, 0),
            (None, 0),
        ],
    )
    def test_reads_either_shape(self, playlist, expected):
        from raccoon.spotify.api import playlist_item_count

        assert playlist_item_count(playlist) == expected


def test_profile_read_preserves_database_failure_from_dispatch_guard(valid_token_info):
    failure = OperationalError(None, None, RuntimeError("database unavailable"))

    def check():
        raise failure

    api = SpotifyAPI(valid_token_info)
    with guard_spotify_dispatch(check), pytest.raises(OperationalError) as raised:
        api.get_current_user()

    assert raised.value is failure
    assert raised_by_dispatch_guard(failure)
