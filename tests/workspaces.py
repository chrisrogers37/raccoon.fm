"""A person, their workspace and its Spotify connection, as the tests build them."""

import time
from unittest.mock import MagicMock
from uuid import uuid4

from cryptography.fernet import Fernet

from config import TestConfig
from raccoon.enums import ConnectionStatus
from raccoon.models.db import SpotifyConnection, User, Workspace, db
from raccoon.services.auth_service import token_binding
from raccoon.services.spotify_connection_health import SpotifyConnectionHealth

# A refresh token stored as the test app stores one, under its key.
STORED_REFRESH_TOKEN = Fernet(TestConfig.TOKEN_ENCRYPTION_KEY.encode()).encrypt(b"test-refresh-token").decode()


def new_workspace(
    spotify_id="user123",
    display_name="Test User",
    *,
    id=None,
    client_id=None,
    encrypted_refresh_token=STORED_REFRESH_TOKEN,
    country=None,
    spotify_product=None,
    spotify_uri=None,
    **person,
):
    """A person, their workspace and its Spotify connection, not yet in any session.

    The connection holds the workspace's own Spotify app: ``client_id``, or a
    client ID no other workspace has. With an account and a stored refresh
    token it is connected (status ok), so it can act; ``spotify_id=None`` or
    ``encrypted_refresh_token=None`` leaves the app ID unset (status unchecked).
    ``id`` is the workspace's. ``person`` holds the person's own columns (google_sub, email, profile_image_url,
    login_count, last_login_at, is_active, ...); the Google subject is derived
    from the Spotify account unless given. Adding the workspace to a session
    adds the person and the connection with it.
    """
    person.setdefault("google_sub", f"google-{spotify_id}" if spotify_id else f"google-{uuid4().hex}")
    workspace = Workspace(id=id, user=User(display_name=display_name, **person))
    connected = bool(spotify_id and encrypted_refresh_token)
    workspace.spotify_connection = SpotifyConnection(
        client_id=(client_id or uuid4().hex) if connected else None,
        spotify_id=spotify_id,
        spotify_display_name=display_name,
        country=country,
        spotify_product=spotify_product,
        spotify_uri=spotify_uri,
        encrypted_refresh_token=encrypted_refresh_token,
        status=ConnectionStatus.OK if connected else ConnectionStatus.UNCHECKED,
    )
    return workspace


def make_workspace(spotify_id="user123", display_name="Test User", *, session=None, **fields):
    """The rows ``new_workspace`` builds, added to ``session`` (the app's by default) and flushed."""
    workspace = new_workspace(spotify_id, display_name, **fields)
    storage = session if session is not None else db.session
    storage.add(workspace)
    storage.flush()
    return workspace


def saved_workspace(spotify_id="user123", display_name="Test User", **fields):
    """``make_workspace``, committed."""
    workspace = make_workspace(spotify_id, display_name, **fields)
    db.session.commit()
    return workspace


def break_connection(connection, reason):
    """Mark ``connection`` broken for ``reason``, as a refusal through a client built now would."""
    assert SpotifyConnectionHealth.mark_broken(connection, reason, connection.credential_generation)


def connected_workspace_stub(**attributes):
    """A stand-in workspace, for a test that patches the workspace lookup, whose Spotify connection can act."""
    workspace = MagicMock(**attributes)
    workspace.spotify_connection.status = ConnectionStatus.OK
    return workspace


def session_values(workspace, *, access_token="test_token"):
    """What a Google sign-in, then a Spotify connect, leave in a session for this workspace.

    The person, their Google subject and the workspace, and an access token
    bound to the workspace's connection; ``access_token=None`` leaves the
    token out. Read while the rows are attached to a session.
    """
    values = {
        "user_id": workspace.user.id,
        "google_sub": workspace.user.google_sub,
        "workspace_id": workspace.id,
    }
    connection = workspace.spotify_connection
    if access_token is not None and connection is not None:
        values["spotify_token"] = {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_at": time.time() + 3600,
            **token_binding(connection),
        }
    return values


def _query(spotify_id, session):
    query = (session.query(Workspace) if session is not None else Workspace.query).join(
        Workspace.spotify_connection
    )
    return query.filter(SpotifyConnection.spotify_id == spotify_id)


def workspace_of(spotify_id, *, session=None):
    """The workspace a Spotify account is connected to."""
    return _query(spotify_id, session).one()


def workspace_or_none(spotify_id, *, session=None):
    """The workspace a Spotify account is connected to, or None."""
    return _query(spotify_id, session).first()


def add_owners(engine, ids):
    """A person and a workspace under each of these ids, for tests that write rows by owner id alone."""
    ids = sorted(set(ids))
    with engine.begin() as connection:
        connection.execute(User.__table__.insert(), [{"id": i, "google_sub": f"google-owner-{i}"} for i in ids])
        connection.execute(Workspace.__table__.insert(), [{"id": i, "user_id": i} for i in ids])
