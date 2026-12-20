"""
Tests for SQLAlchemy database models.

Tests cover model creation, relationships, serialization, and
constraints.
"""

import json
from datetime import datetime, timezone

import pytest

from raccoon.models.db import LoginHistory, UpstreamSource, User, WorkshopSession, db
from tests.workspaces import new_workspace


@pytest.fixture
def db_session(db_app):
    """Provide a database session within app context."""
    with db_app.app_context():
        yield db.session


class TestUserModel:
    """Tests for the User model: the person. The Spotify account is on the workspace's connection."""

    def test_create_user(self, db_session):
        """Should create a user with required fields."""
        user = User(google_sub="google-sub-1",
            display_name="Test User",
            email="test@example.com",
            profile_image_url="https://example.com/avatar.jpg",
        )
        db_session.add(user)
        db_session.commit()

        assert user.id is not None
        assert user.display_name == "Test User"
        assert user.created_at is not None
        assert user.updated_at is not None

    def test_to_dict(self, db_session):
        """Should serialize all fields to a dictionary."""
        user = User(google_sub="google-sub-1", display_name="Test User", email="test@example.com")
        db_session.add(user)
        db_session.commit()

        d = user.to_dict()
        assert d["display_name"] == "Test User"
        assert d["email"] == "test@example.com"
        assert "created_at" in d
        assert "updated_at" in d
        assert not {"spotify_id", "country", "spotify_product", "spotify_uri"} & set(d)

    def test_repr(self, db_session):
        """Should have a useful string representation."""
        user = User(google_sub="google-sub-1", display_name="Test User")
        db_session.add(user)
        db_session.commit()
        assert repr(user) == f"<User {user.id} (Test User)>"

    def test_nullable_optional_fields(self, db_session):
        """Should allow null for optional fields."""
        user = User(google_sub="google-sub-1")
        db_session.add(user)
        db_session.commit()

        assert user.display_name is None
        assert user.email is None
        assert user.profile_image_url is None

    def test_new_fields_defaults(self, db_session):
        """Should have correct defaults for login and status fields."""
        user = User(google_sub="google-sub-1")
        db_session.add(user)
        db_session.commit()

        assert user.login_count == 0
        assert user.is_active is True
        assert user.last_login_at is None

    def test_create_user_with_all_fields(self, db_session):
        """Should create a user with all optional fields populated."""
        now = datetime.now(timezone.utc)
        user = User(google_sub="google-sub-1",
            display_name="Full User",
            email="full@example.com",
            profile_image_url="https://example.com/img.jpg",
            last_login_at=now,
            login_count=5,
            is_active=True,
        )
        db_session.add(user)
        db_session.commit()

        assert user.last_login_at == now
        assert user.login_count == 5
        assert user.is_active is True

    def test_to_dict_includes_new_fields(self, db_session):
        """Should include login and status fields in serialized dict."""
        now = datetime.now(timezone.utc)
        user = User(google_sub="google-sub-1", last_login_at=now, login_count=3, is_active=True)
        db_session.add(user)
        db_session.commit()

        d = user.to_dict()
        assert d["last_login_at"] == now.isoformat()
        assert d["login_count"] == 3
        assert d["is_active"] is True

    def test_to_dict_null_new_fields(self, db_session):
        """Should serialize defaults for unpopulated login and status fields."""
        user = User(google_sub="google-sub-1")
        db_session.add(user)
        db_session.commit()

        d = user.to_dict()
        assert d["last_login_at"] is None
        assert d["login_count"] == 0
        assert d["is_active"] is True

    def test_is_active_can_be_set_false(self, db_session):
        """Should allow setting is_active to False."""
        user = User(google_sub="google-sub-1", display_name="Inactive User", is_active=False)
        db_session.add(user)
        db_session.commit()

        fetched = db_session.get(User, user.id)
        assert fetched.is_active is False


class TestWorkshopSessionModel:
    """Tests for the WorkshopSession model."""

    @pytest.fixture
    def workspace(self, db_session):
        """Create a test workspace."""
        workspace = new_workspace("user123", "Test User")
        db_session.add(workspace)
        db_session.commit()
        return workspace

    def test_create_workshop_session(self, db_session, workspace):
        """Should create a workshop session with track URIs."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="playlist456",
            session_name="My Arrangement",
        )
        ws.track_uris = [
            "spotify:track:a",
            "spotify:track:b",
            "spotify:track:c",
        ]

        db_session.add(ws)
        db_session.commit()

        assert ws.id is not None
        assert ws.track_uris == [
            "spotify:track:a",
            "spotify:track:b",
            "spotify:track:c",
        ]
        assert ws.session_name == "My Arrangement"

    def test_track_uris_property_getter(
        self, db_session, workspace
    ):
        """Should deserialize JSON to list."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="p1",
            session_name="Test",
            track_uris_json='["uri1", "uri2"]',
        )
        db_session.add(ws)
        db_session.commit()

        assert ws.track_uris == ["uri1", "uri2"]

    def test_track_uris_property_setter(
        self, db_session, workspace
    ):
        """Should serialize list to JSON."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="p1",
            session_name="Test",
        )
        ws.track_uris = ["a", "b", "c"]
        db_session.add(ws)
        db_session.commit()

        assert json.loads(ws.track_uris_json) == [
            "a",
            "b",
            "c",
        ]

    def test_track_uris_empty_json(self, db_session, workspace):
        """Should return empty list for empty JSON."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="p1",
            session_name="Test",
            track_uris_json="",
        )
        assert ws.track_uris == []

    def test_track_uris_invalid_json(self, db_session, workspace):
        """Should return empty list for invalid JSON."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="p1",
            session_name="Test",
            track_uris_json="not valid json",
        )
        assert ws.track_uris == []

    def test_to_dict(self, db_session, workspace):
        """Should serialize with track count."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="p1",
            session_name="My Session",
        )
        ws.track_uris = ["uri1", "uri2", "uri3"]
        db_session.add(ws)
        db_session.commit()

        d = ws.to_dict()
        assert d["session_name"] == "My Session"
        assert d["track_count"] == 3
        assert d["track_uris"] == ["uri1", "uri2", "uri3"]
        assert d["playlist_id"] == "p1"

    def test_user_relationship(self, db_session, workspace):
        """Should link to the parent Workspace."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="p1",
            session_name="Test",
            track_uris_json="[]",
        )
        db_session.add(ws)
        db_session.commit()

        assert ws.workspace.spotify_connection.spotify_id == "user123"
        assert len(workspace.workshop_sessions) == 1

    def test_cascade_delete(self, db_session, workspace):
        """Deleting workspace should delete workshop sessions."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="p1",
            session_name="Test",
            track_uris_json="[]",
        )
        db_session.add(ws)
        db_session.commit()
        ws_id = ws.id

        db_session.delete(workspace)
        db_session.commit()

        assert db_session.get(WorkshopSession, ws_id) is None


class TestUpstreamSourceModel:
    """Tests for the UpstreamSource model."""

    @pytest.fixture
    def workspace(self, db_session):
        """Create a test workspace."""
        workspace = new_workspace("user123", "Test User")
        db_session.add(workspace)
        db_session.commit()
        return workspace

    def test_create_upstream_source(self, db_session, workspace):
        """Should create an upstream source with required fields."""
        source = UpstreamSource(
            workspace_id=workspace.id,
            target_playlist_id="target_p1",
            source_playlist_id="source_p2",
            source_type="external",
            source_name="Cool Playlist",
        )
        db_session.add(source)
        db_session.commit()

        assert source.id is not None
        assert source.source_type == "external"
        assert source.source_name == "Cool Playlist"

    def test_to_dict(self, db_session, workspace):
        """Should serialize all fields."""
        source = UpstreamSource(
            workspace_id=workspace.id,
            target_playlist_id="target",
            source_playlist_id="source",
            source_type="own",
            source_url=(
                "https://open.spotify.com/playlist/source"
            ),
            source_name="My Source",
        )
        db_session.add(source)
        db_session.commit()

        d = source.to_dict()
        assert d["source_type"] == "own"
        assert d["source_url"] == (
            "https://open.spotify.com/playlist/source"
        )
        assert d["source_name"] == "My Source"

    def test_user_relationship(self, db_session, workspace):
        """Should link to parent Workspace."""
        source = UpstreamSource(
            workspace_id=workspace.id,
            target_playlist_id="target",
            source_playlist_id="source",
            source_type="external",
        )
        db_session.add(source)
        db_session.commit()

        assert source.workspace.spotify_connection.spotify_id == "user123"
        assert len(workspace.upstream_sources) == 1

    def test_cascade_delete(self, db_session, workspace):
        """Deleting workspace should delete upstream sources."""
        source = UpstreamSource(
            workspace_id=workspace.id,
            target_playlist_id="target",
            source_playlist_id="source",
            source_type="external",
        )
        db_session.add(source)
        db_session.commit()
        source_id = source.id

        db_session.delete(workspace)
        db_session.commit()

        assert (
            db_session.get(UpstreamSource, source_id) is None
        )

    def test_default_source_type(self, db_session, workspace):
        """Should default source_type to 'external'."""
        source = UpstreamSource(
            workspace_id=workspace.id,
            target_playlist_id="target",
            source_playlist_id="source",
        )
        db_session.add(source)
        db_session.commit()

        assert source.source_type == "external"


class TestLoginHistoryModel:
    """Tests for the LoginHistory model."""

    @pytest.fixture
    def user(self, db_session):
        """Create a test user."""
        user = User(google_sub="google-sub-1",
            display_name="Test User"
        )
        db_session.add(user)
        db_session.commit()
        return user

    def test_create_login_history(self, db_session, user):
        """Should create a login history record."""
        entry = LoginHistory(
            user_id=user.id,
            ip_address="192.168.1.1",
            user_agent="TestBrowser/1.0",
            session_id="sess_abc123",
            login_type="oauth_initial",
        )
        db_session.add(entry)
        db_session.commit()

        assert entry.id is not None
        assert entry.user_id == user.id
        assert entry.ip_address == "192.168.1.1"
        assert entry.user_agent == "TestBrowser/1.0"
        assert entry.session_id == "sess_abc123"
        assert entry.login_type == "oauth_initial"
        assert entry.logged_in_at is not None
        assert entry.logged_out_at is None

    def test_login_type_required(self, db_session, user):
        """Should require login_type field."""
        entry = LoginHistory(
            user_id=user.id,
        )
        db_session.add(entry)

        with pytest.raises(Exception):  # IntegrityError
            db_session.commit()
        db_session.rollback()

    def test_nullable_fields(self, db_session, user):
        """Should allow null for optional fields."""
        entry = LoginHistory(
            user_id=user.id,
            login_type="oauth_initial",
        )
        db_session.add(entry)
        db_session.commit()

        assert entry.ip_address is None
        assert entry.user_agent is None
        assert entry.session_id is None
        assert entry.logged_out_at is None

    def test_logged_out_at_update(self, db_session, user):
        """Should allow setting logged_out_at after creation."""
        entry = LoginHistory(
            user_id=user.id,
            login_type="oauth_initial",
        )
        db_session.add(entry)
        db_session.commit()

        entry.logged_out_at = datetime.now(timezone.utc)
        db_session.commit()

        assert entry.logged_out_at is not None

    def test_to_dict(self, db_session, user):
        """Should serialize every field but the stored session digest."""
        entry = LoginHistory(
            user_id=user.id,
            ip_address="10.0.0.1",
            user_agent="Chrome/100",
            session_id="sess_xyz",
            login_type="oauth_initial",
        )
        db_session.add(entry)
        db_session.commit()

        d = entry.to_dict()
        assert d["user_id"] == user.id
        assert d["ip_address"] == "10.0.0.1"
        assert d["user_agent"] == "Chrome/100"
        assert "session_id" not in d
        assert d["login_type"] == "oauth_initial"
        assert d["logged_in_at"] is not None
        assert d["logged_out_at"] is None

    def test_repr(self, db_session, user):
        """Should have a useful string representation."""
        entry = LoginHistory(
            user_id=user.id,
            login_type="oauth_initial",
        )
        db_session.add(entry)
        db_session.commit()

        r = repr(entry)
        assert "LoginHistory" in r
        assert "oauth_initial" in r

    def test_user_relationship(self, db_session, user):
        """Should link to parent User."""
        entry = LoginHistory(
            user_id=user.id,
            login_type="oauth_initial",
        )
        db_session.add(entry)
        db_session.commit()

        assert entry.user.display_name == "Test User"
        assert len(user.login_history) == 1

    def test_cascade_delete(self, db_session, user):
        """Deleting user should delete login history."""
        entry = LoginHistory(
            user_id=user.id,
            login_type="oauth_initial",
        )
        db_session.add(entry)
        db_session.commit()
        entry_id = entry.id

        db_session.delete(user)
        db_session.commit()

        assert db_session.get(LoginHistory, entry_id) is None

    def test_multiple_login_entries(self, db_session, user):
        """Should support multiple login records per user."""
        for i in range(5):
            entry = LoginHistory(
                user_id=user.id,
                login_type="oauth_initial",
                ip_address=f"10.0.0.{i}",
            )
            db_session.add(entry)
        db_session.commit()

        assert len(user.login_history) == 5
