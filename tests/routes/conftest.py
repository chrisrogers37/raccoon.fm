"""Fixtures and helpers shared by the route tests."""

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from itsdangerous import URLSafeTimedSerializer

from raccoon.models.db import RaidPlaylistLink, db
from raccoon.services.upstream_source_service import UpstreamSourceService
from tests.workspaces import workspace_of

CSRF_SESSION_TOKEN = "test-session-csrf"


@pytest.fixture
def limiter_app(monkeypatch, tmp_path):
    """Real route limits with private in-memory counters, SQLite and session files."""
    from config import TestConfig
    from raccoon import create_app

    monkeypatch.setattr(TestConfig, "REDIS_URL", None)
    monkeypatch.chdir(tmp_path)
    return create_app("testing")


@pytest.fixture
def signed_in_limiter_client(limiter_app):
    """``sign_in(spotify_id)``: a new client signed in as the person whose workspace has that Spotify account.

    Every client for one account shares that person and workspace.
    """
    from tests.workspaces import make_workspace, session_values, workspace_or_none

    def sign_in(spotify_id):
        with limiter_app.app_context():
            workspace = workspace_or_none(spotify_id) or make_workspace(spotify_id, "Workshop user")
            db.session.commit()
            values = session_values(workspace)
        client = limiter_app.test_client()
        with client.session_transaction() as session:
            session.update(values)
        return client

    return sign_in


@pytest.fixture
def csrf_client(db_app):
    """A client with Flask-WTF enforcement on and a CSRF token in its session."""
    db_app.config.update(WTF_CSRF_ENABLED=True, WTF_CSRF_TIME_LIMIT=60)
    with db_app.test_client() as client:
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF_SESSION_TOKEN
        yield client


@pytest.fixture
def csrf_headers(db_app):
    """Build headers carrying a missing, expired or valid token for that session."""

    def headers(token_state):
        if token_state == "missing":
            return {}
        serializer = URLSafeTimedSerializer(db_app.secret_key, salt="wtf-csrf-token")
        if token_state == "expired":
            with patch(
                "itsdangerous.timed.TimestampSigner.get_timestamp",
                return_value=int(time.time()) - 120,
            ):
                return {"X-CSRFToken": serializer.dumps(CSRF_SESSION_TOKEN)}
        return {"X-CSRFToken": serializer.dumps(CSRF_SESSION_TOKEN)}

    return headers


# --- Live actions -----------------------------------------------------------


@pytest.fixture
def raid_target(auth_client):
    """user123's 'target', linked to its 'collection' (Drip paused, one track per run), watching 'persisted'."""
    workspace = workspace_of("user123")
    link = RaidPlaylistLink(
        workspace_id=workspace.id, target_playlist_id="target", target_playlist_name="Saved target",
        raid_playlist_id="collection", raid_playlist_name="Saved collection",
        drip_count=1, drip_enabled=False,
    )
    db.session.add(link)
    db.session.commit()
    source = UpstreamSourceService.add_source(
        workspace.id, "target", "persisted", source_type="own", source_name="Persisted source",
    )
    return SimpleNamespace(client=auth_client, workspace=workspace, link=link, source=source)
