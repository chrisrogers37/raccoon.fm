"""
Tests for SpotifyAPI.search_playlists().

Covers successful searches, empty results, caching, and error handling.
"""

import time
from unittest.mock import Mock, patch

import pytest

from raccoon.schemas.requests import WorkshopSearchRequest
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.auth import SpotifyAuthManager, TokenInfo
from raccoon.spotify.cache import SpotifyCache
from raccoon.spotify.credentials import SpotifyCredentials
from tests.spotify.test_private_playlist_cache import MemoryRedis

# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def credentials():
    """Valid SpotifyCredentials."""
    return SpotifyCredentials(
        client_id="test_client_id",
    )


@pytest.fixture
def auth_manager(credentials):
    """SpotifyAuthManager instance."""
    return SpotifyAuthManager(credentials)


@pytest.fixture
def valid_token():
    """Valid TokenInfo."""
    return TokenInfo(
        access_token="test_access_token",
        token_type="Bearer",
        expires_at=time.time() + 3600,
        refresh_token="test_refresh_token",
    )


@pytest.fixture
def mock_http():
    """Mock SpotifyHTTPClient instance."""
    return Mock()


@pytest.fixture
def api(valid_token, auth_manager, mock_http):
    """SpotifyAPI with mocked HTTP client."""
    with patch(
        "raccoon.spotify.api.SpotifyHTTPClient",
        return_value=mock_http,
    ):
        return SpotifyAPI(valid_token, auth_manager)


@pytest.fixture
def sample_search_response():
    """Sample Spotify search API response for playlists."""
    return {
        "playlists": {
            "items": [
                {
                    "id": "playlist_abc",
                    "name": "Jazz Vibes",
                    "owner": {"display_name": "Spotify"},
                    "images": [{"url": "https://example.com/jazz.jpg"}],
                    "tracks": {"total": 50},
                },
                {
                    "id": "playlist_def",
                    "name": "Smooth Jazz",
                    "owner": {"display_name": "JazzFan42"},
                    "images": [],
                    "tracks": {"total": 30},
                },
                {
                    "id": "playlist_ghi",
                    "name": "Jazz Classics",
                    "owner": {},
                    "images": None,
                    "tracks": {},
                },
            ]
        }
    }


# =============================================================================
# Tests
# =============================================================================


class TestSearchPlaylists:
    """Tests for SpotifyAPI.search_playlists()."""

    def test_search_returns_formatted_results(
        self, api, mock_http, sample_search_response
    ):
        """Search should return formatted playlist summaries."""
        mock_http.get.return_value = sample_search_response

        results = api.search_playlists("jazz")

        assert len(results) == 3
        assert results[0]["id"] == "playlist_abc"
        assert results[0]["name"] == "Jazz Vibes"
        assert results[0]["owner_display_name"] == "Spotify"
        assert results[0]["image_url"] == "https://example.com/jazz.jpg"
        assert results[0]["total_tracks"] == 50

    def test_search_handles_missing_images(
        self, api, mock_http, sample_search_response
    ):
        """Playlists without images should have None."""
        mock_http.get.return_value = sample_search_response

        results = api.search_playlists("jazz")

        assert results[1]["image_url"] is None

    def test_search_handles_missing_owner(self, api, mock_http, sample_search_response):
        """Playlists with missing owner show 'Unknown'."""
        mock_http.get.return_value = sample_search_response

        results = api.search_playlists("jazz")

        assert results[2]["owner_display_name"] == "Unknown"

    def test_search_handles_missing_track_total(
        self, api, mock_http, sample_search_response
    ):
        """Playlists with missing track total default to 0."""
        mock_http.get.return_value = sample_search_response

        results = api.search_playlists("jazz")

        assert results[2]["total_tracks"] == 0

    def test_search_reads_the_track_total_in_the_current_shape(self, api, mock_http):
        """A playlist's track total is read from its "items" field."""
        mock_http.get.return_value = {"playlists": {"items": [
            {"id": "p1", "name": "New Shape", "owner": {"id": "o", "display_name": "O"},
             "images": [], "items": {"href": "https://example.invalid", "total": 17}},
        ]}}

        assert api.search_playlists("new shape")[0]["total_tracks"] == 17

    def test_search_empty_results(self, api, mock_http):
        """Empty search results should return empty list."""
        mock_http.get.return_value = {"playlists": {"items": []}}

        results = api.search_playlists("xyznonexistent")

        assert results == []
        mock_http.get.assert_called_once_with(
            "/search",
            params={
                "q": "xyznonexistent",
                "type": "playlist",
                "limit": 10,
            },
        )

    def test_search_skips_none_items(self, api, mock_http):
        """None items in search results should be skipped."""
        mock_http.get.return_value = {
            "playlists": {
                "items": [
                    None,
                    {
                        "id": "valid",
                        "name": "Valid Playlist",
                        "owner": {"display_name": "User"},
                        "images": [],
                        "tracks": {"total": 5},
                    },
                    None,
                ]
            }
        }

        results = api.search_playlists("test")

        assert len(results) == 1
        assert results[0]["id"] == "valid"

    def test_search_respects_limit(self, api, mock_http):
        """Limit parameter should be passed to API."""
        mock_http.get.return_value = {"playlists": {"items": []}}

        api.search_playlists("test", limit=5)

        mock_http.get.assert_called_once_with(
            "/search",
            params={
                "q": "test",
                "type": "playlist",
                "limit": 5,
            },
        )

    def test_search_clamps_limit_min(self, api, mock_http):
        """Limit below 1 should be clamped to 1."""
        mock_http.get.return_value = {"playlists": {"items": []}}

        api.search_playlists("test", limit=0)

        mock_http.get.assert_called_once_with(
            "/search",
            params={
                "q": "test",
                "type": "playlist",
                "limit": 1,
            },
        )

    def test_search_clamps_limit_max(self, api, mock_http):
        """Playlist search honors the workshop schema's maximum limit."""
        mock_http.get.return_value = {"playlists": {"items": []}}

        api.search_playlists("test", limit=100)

        mock_http.get.assert_called_once_with(
            "/search",
            params={
                "q": "test",
                "type": "playlist",
                "limit": 10,
            },
        )

    @pytest.mark.parametrize("method,result_type", [
        ("search_playlists", "playlists"),
        ("search_tracks", "tracks"),
    ])
    @pytest.mark.parametrize("requested,expected", [(0, 1), (1, 1), (10, 10), (11, 10), (100, 10)])
    def test_search_clamp_matches_request_schema(self, api, mock_http, method, result_type, requested, expected):
        mock_http.get.return_value = {result_type: {"items": []}}

        getattr(api, method)("test", limit=requested)

        forwarded_limit = mock_http.get.call_args.kwargs["params"]["limit"]
        assert forwarded_limit == expected
        assert WorkshopSearchRequest(query="test", limit=forwarded_limit).limit == expected

    def test_search_calls_http_client(self, api, mock_http):
        """Search should call HTTP client with params."""
        mock_http.get.return_value = {"playlists": {"items": []}}

        api.search_playlists("my query", limit=10)

        mock_http.get.assert_called_once_with(
            "/search",
            params={
                "q": "my query",
                "type": "playlist",
                "limit": 10,
            },
        )


class TestSearchPlaylistsWithCache:
    """Tests for search_playlists caching behavior."""

    def test_search_returns_cached_results(self, valid_token, auth_manager, mock_http):
        """Cached results should be returned without API."""
        import redis as redis_lib

        mock_redis = Mock(spec=redis_lib.Redis)
        cache = SpotifyCache(mock_redis)

        mock_redis.get.return_value = b'[{"id": "cached", "name": "Cached Playlist"}]'

        with patch(
            "raccoon.spotify.api.SpotifyHTTPClient",
            return_value=mock_http,
        ):
            api = SpotifyAPI(valid_token, auth_manager, cache=cache)
            results = api.search_playlists("jazz")

        assert len(results) == 1
        assert results[0]["id"] == "cached"
        mock_http.get.assert_not_called()

    def test_search_skip_cache(self, valid_token, auth_manager, mock_http):
        """skip_cache=True should bypass cache."""
        import redis as redis_lib

        mock_redis = Mock(spec=redis_lib.Redis)
        cache = SpotifyCache(mock_redis)
        mock_redis.get.return_value = b'[{"id": "cached"}]'

        mock_http.get.return_value = {
            "playlists": {
                "items": [
                    {
                        "id": "fresh",
                        "name": "Fresh",
                        "owner": {"display_name": "User"},
                        "images": [],
                        "tracks": {"total": 1},
                    }
                ]
            }
        }

        with patch(
            "raccoon.spotify.api.SpotifyHTTPClient",
            return_value=mock_http,
        ):
            api = SpotifyAPI(valid_token, auth_manager, cache=cache)
            results = api.search_playlists("jazz", skip_cache=True)

        assert results[0]["id"] == "fresh"
        mock_http.get.assert_called_once()


@pytest.mark.parametrize("method,key", [("search_tracks", "tracks"), ("search_playlists", "playlists")])
def test_private_search_skips_reads_and_writes_without_changing_default_cache(
    valid_token, auth_manager, mock_http, caplog, method, key,
):
    """A small owner selection page must never replace another caller's cached search results."""
    import redis

    caplog.set_level("DEBUG", logger="raccoon.spotify")
    query = "private search phrase"
    provider_label = "private provider title"
    client = Mock(spec=redis.Redis)
    client.get.return_value = None
    mock_http.get.return_value = {key: {"items": [{"id": "fresh", "name": provider_label, "uri": "private-uri"}]}}
    with patch("raccoon.spotify.api.SpotifyHTTPClient", autospec=True, return_value=mock_http):
        search = getattr(SpotifyAPI(valid_token, auth_manager, cache=SpotifyCache(client)), method)
        assert search(query, limit=1, skip_cache=True)[0]["id"] == "fresh"
        client.get.assert_not_called()
        client.setex.assert_not_called()
        assert search(query)[0]["id"] == "fresh"
        client.get.assert_called_once()
        client.setex.assert_called_once()
        client.get.return_value = b'[{"id":"cached"}]'
        assert search(query)[0]["id"] == "cached"
        client.get.side_effect = client.setex.side_effect = redis.RedisError(query)
        assert search(query)[0]["id"] == "fresh"
    assert query not in caplog.text and provider_label not in caplog.text


def test_a_cached_search_answers_only_a_request_for_the_same_page(valid_token, auth_manager, mock_http):
    """A shorter page must not stand in for a longer one: the next page would begin after tracks nobody has read."""
    found = [{"id": f"track{number}", "uri": f"spotify:track:track{number}"} for number in range(10)]
    mock_http.get.side_effect = lambda path, params: {"tracks": {"items": found[:params["limit"]]}}
    with patch("raccoon.spotify.api.SpotifyHTTPClient", autospec=True, return_value=mock_http):
        api = SpotifyAPI(valid_token, auth_manager, cache=SpotifyCache(MemoryRedis()))
    for _ in range(2):
        assert api.search_tracks("jazz", limit=5) == found[:5]
        assert api.search_tracks("jazz", limit=10) == found
    assert mock_http.get.call_count == 2
