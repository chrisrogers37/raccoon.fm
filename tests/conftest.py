"""
Pytest configuration and shared fixtures for raccoon.fm tests.

This module provides common fixtures used across all test modules,
including mock Spotify clients, sample data, and Flask app contexts.
"""

import logging
import time
from unittest.mock import Mock

import pytest

# tests/network_guard.py keeps every test on this machine; pytester
# runs the guard's own teardown check in a nested session;
# tests/undo_receipt_guard.py fails a test whose operation wrote an Undo receipt that nothing finds again;
# tests/playlist_setup_fixtures.py holds the playlist setup tests' fixtures;
# tests/postgres_server.py provides the test PostgreSQL the integration tests use;
# tests/fail_on_skip.py adds the --fail-on-skip flag;
# tests/journey_report.py reports the journeys a run covered.
pytest_plugins = [
    "tests.network_guard",
    "pytester",
    "tests.undo_receipt_guard",
    "tests.playlist_setup_fixtures",
    "tests.postgres_server",
    "tests.fail_on_skip",
    "tests.journey_report",
]

# =============================================================================
# Sample Data Fixtures
# =============================================================================


@pytest.fixture
def sample_token():
    """A valid Spotify OAuth token."""
    return {
        "access_token": "test_access_token_12345",
        "token_type": "Bearer",
        "expires_in": 3600,
        "expires_at": time.time() + 3600,
        "refresh_token": "test_refresh_token_67890",
        "scope": "playlist-read-private playlist-modify-public",
    }


@pytest.fixture
def expired_token():
    """An expired Spotify OAuth token."""
    return {
        "access_token": "expired_access_token",
        "token_type": "Bearer",
        "expires_in": 3600,
        "expires_at": time.time() - 100,  # Expired
        "refresh_token": "test_refresh_token",
    }


@pytest.fixture
def invalid_token():
    """A token missing required fields."""
    return {
        "token_type": "Bearer",
        # Missing 'access_token'
    }


@pytest.fixture
def sample_user():
    """Sample Spotify user data."""
    return {
        "id": "user123",
        "display_name": "Test User",
        "email": "test@example.com",
        "images": [{"url": "https://example.com/avatar.jpg"}],
        "country": "US",
        "product": "premium",
        "uri": "spotify:user:user123",
    }


@pytest.fixture
def sample_playlist_data():
    """Sample Spotify playlist data."""
    return {
        "id": "playlist123",
        "name": "My Test Playlist",
        "description": "A playlist for testing",
        "owner": {"id": "user123"},
        "tracks": {"total": 10},
        "images": [{"url": "https://example.com/cover.jpg"}],
    }


@pytest.fixture
def sample_playlists():
    """List of sample playlists."""
    return [
        {
            "id": "playlist1",
            "name": "Playlist One",
            "owner": {"id": "user123"},
            "tracks": {"total": 25},
            "collaborative": False,
        },
        {
            "id": "playlist2",
            "name": "Playlist Two",
            "owner": {"id": "user123"},
            "tracks": {"total": 50},
            "collaborative": False,
        },
        {
            "id": "playlist3",
            "name": "Collab Playlist",
            "owner": {"id": "other_user"},
            "tracks": {"total": 15},
            "collaborative": True,
        },
    ]


@pytest.fixture
def sample_tracks():
    """Sample track data for a playlist."""
    return [
        {
            "id": f"track{i}",
            "name": f"Track {i}",
            "uri": f"spotify:track:track{i}",
            "duration_ms": 180000 + (i * 1000),
            "is_local": False,
            "artists": [
                {
                    "name": f"Artist {i}",
                    "external_urls": {
                        "spotify": f"https://open.spotify.com/artist/artist{i}"
                    },
                }
            ],
            "album": {
                "name": f"Album {i}",
                "images": [{"url": f"https://example.com/album{i}.jpg"}],
            },
            "external_urls": {"spotify": f"https://open.spotify.com/track/track{i}"},
        }
        for i in range(1, 11)
    ]


@pytest.fixture
def sample_track_uris(sample_tracks):
    """List of track URIs from sample tracks."""
    return [track["uri"] for track in sample_tracks]


# =============================================================================
# Mock Fixtures
# =============================================================================


@pytest.fixture
def mock_spotify_api(
    sample_user,
    sample_playlists,
    sample_playlist_data,
    sample_tracks,
):
    """A mock SpotifyAPI with pre-configured responses."""
    mock = Mock()

    # Configure method responses
    mock.get_current_user.return_value = sample_user
    mock.get_user_playlists.return_value = sample_playlists
    mock.get_playlist.return_value = sample_playlist_data
    mock.get_playlist_tracks.return_value = sample_tracks
    mock.update_playlist_tracks.return_value = True
    return mock


@pytest.fixture
def mock_session():
    """A mock Flask session (dict-like with modified flag)."""

    class MockSession(dict):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.modified = False

    return MockSession()


@pytest.fixture
def session_with_token(mock_session, sample_token):
    """A mock session pre-populated with a valid token."""
    mock_session["spotify_token"] = sample_token
    return mock_session


@pytest.fixture
def session_with_state(mock_session, sample_token, sample_track_uris):
    """A mock session with token and playlist state history."""
    mock_session["spotify_token"] = sample_token
    mock_session["playlist_states"] = {
        "playlist123": {
            "states": [
                sample_track_uris,  # Original state
                sample_track_uris[::-1],  # Reversed (after shuffle)
            ],
            "current_index": 1,
        }
    }
    return mock_session


# =============================================================================
# Flask App Fixtures
# =============================================================================


@pytest.fixture
def app():
    """Create a Flask application for testing."""
    import os

    os.environ["SECRET_KEY"] = "test-secret-key-for-testing"
    os.environ.pop("DATABASE_URL", None)

    from raccoon import create_app

    app = create_app("testing")

    with app.app_context():
        from raccoon.models.db import db

        db.create_all()

    return app


@pytest.fixture
def app_context(app):
    """Provide Flask application context."""
    with app.app_context():
        yield app


@pytest.fixture
def client(app):
    """Provide Flask test client."""
    return app.test_client()


@pytest.fixture
def authenticated_client(app):
    """Flask test client with a valid session token pre-set."""
    with app.test_client() as test_client:
        with test_client.session_transaction() as sess:
            sess["spotify_token"] = {
                "access_token": "test_access_token",
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_token": "test_refresh_token",
            }
        yield test_client


@pytest.fixture
def no_schema_check(monkeypatch):
    """Neutralize the production schema guard for this test.

    create_app("production") verifies the database is at Alembic head and
    refuses to build otherwise. Tests that construct a
    production-configured app only to inspect session backends or response
    headers are not exercising a production boot, and must not depend on
    whatever migration state the local SQLite file happens to be in.
    """
    monkeypatch.setattr("raccoon._verify_schema_at_head", lambda _dir: None)


@pytest.fixture
def production_redis(monkeypatch):
    """A Redis URL on ProdConfig and a stand-in client for it.

    A production app refuses to build without Redis, and no test reaches a
    real one. Both the session client and limiter use this stand-in.
    """
    from unittest.mock import MagicMock

    import redis

    from config import ProdConfig

    client = MagicMock(spec=redis.Redis)
    monkeypatch.setattr(ProdConfig, "REDIS_URL", "redis://localhost:6379/0")
    client.ping.return_value = True
    client.register_script.return_value.return_value = 1
    monkeypatch.setattr(redis, "from_url", Mock(spec=redis.from_url, return_value=client))
    return client


@pytest.fixture
def production_boot_env(monkeypatch):
    """Synthetic credentials and an isolated database for production factory tests."""
    from config import ProdConfig

    monkeypatch.setattr(ProdConfig, "SQLALCHEMY_DATABASE_URI", "sqlite:///:memory:")
    monkeypatch.setattr(ProdConfig, "SQLALCHEMY_ENGINE_OPTIONS", {})
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-for-testing")


# =============================================================================
# Algorithm Fixtures
# =============================================================================

# =============================================================================
# Database App Fixtures (shared across route/service/model tests)
# =============================================================================


@pytest.fixture
def db_app():
    """Create a Flask app with in-memory SQLite for DB-dependent tests.

    This fixture creates a fresh database for each test, ensuring
    complete isolation. Use this instead of the lighter `app` fixture
    when tests need to write to the database.

    Uses TestConfig so the engine is created with the in-memory URI
    from the start, ensuring Flask-SQLAlchemy auto-configures
    StaticPool (all connections share the same in-memory database).
    """
    import os

    os.environ.pop("DATABASE_URL", None)

    from raccoon import create_app
    from raccoon.models.db import db

    app = create_app("testing")

    with app.app_context():
        db.drop_all()
        db.create_all()
        yield app
        db.session.remove()
        try:
            db.drop_all()
        except Exception:
            pass
        db.engine.dispose()


@pytest.fixture
def app_ctx(db_app):
    """Provide app context for service/model tests."""
    with db_app.app_context():
        yield


@pytest.fixture
def auth_client(db_app):
    """A test client signed in, with a workspace whose Spotify connection can act.

    The person signed in with Google. Their workspace's connection holds the
    Spotify account user123 and a stored refresh token, and the session holds
    an access token bound to it. Use for route tests that require
    authentication.
    """
    from raccoon.models.db import db
    from raccoon.services.user_settings_service import UserSettingsService
    from tests.workspaces import make_workspace, session_values

    with db_app.app_context():
        workspace = make_workspace("user123", "Test User")
        db.session.commit()
        UserSettingsService.get_or_create(workspace.id)
        values = session_values(workspace)

    with db_app.test_client() as client:
        with client.session_transaction() as sess:
            sess.update(values)
        yield client


@pytest.fixture
def raccoon_logs(caplog):
    """Capture every log record at DEBUG, with raccoon.fm's loggers enabled.

    A migration run applies alembic.ini's logging config, which disables the
    loggers that exist by then, raccoon.fm's among them. A disabled logger drops
    its records silently, so a test that asserts something is absent from the
    logs would pass while proving nothing. This turns them back on first.
    """
    for name in list(logging.root.manager.loggerDict):
        if name == "raccoon" or name.startswith("raccoon."):
            logging.getLogger(name).disabled = False
    caplog.set_level(logging.DEBUG)
    return caplog


# =============================================================================
# Algorithm Fixtures
# =============================================================================


@pytest.fixture
def basic_algorithm():
    """An instance of BasicShuffle algorithm."""
    from raccoon.shuffle_algorithms.basic import BasicShuffle

    return BasicShuffle()


@pytest.fixture
def all_algorithms():
    """Dictionary of all available algorithms."""
    from raccoon.shuffle_algorithms.registry import ShuffleRegistry

    return ShuffleRegistry.get_available_algorithms()
