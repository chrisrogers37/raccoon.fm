"""
Tests for the PlaylistPreference model.

Covers creation, defaults, unique constraint, to_dict,
and repr.
"""

import pytest
from sqlalchemy.exc import IntegrityError

from raccoon.models.db import PlaylistPreference, db
from tests.workspaces import new_workspace


@pytest.fixture
def workspace(app_ctx):
    """Create a test user."""
    workspace = new_workspace(
        spotify_id="pref_test_user",
        display_name="Pref Test User",
    )
    db.session.add(workspace)
    db.session.commit()
    return workspace


class TestPlaylistPreferenceModel:
    """Tests for PlaylistPreference model."""

    def test_create_with_defaults(
        self, app_ctx, workspace
    ):
        """Should create with correct defaults."""
        pref = PlaylistPreference(
            workspace_id=workspace.id,
            spotify_playlist_id="abc123",
        )
        db.session.add(pref)
        db.session.commit()

        assert pref.id is not None
        assert pref.sort_order == 0
        assert pref.is_hidden is False
        assert pref.is_pinned is False
        assert pref.created_at is not None
        assert pref.updated_at is not None

    def test_unique_constraint(
        self, app_ctx, workspace
    ):
        """Duplicate user+playlist should raise."""
        pref1 = PlaylistPreference(
            workspace_id=workspace.id,
            spotify_playlist_id="abc123",
        )
        db.session.add(pref1)
        db.session.commit()

        pref2 = PlaylistPreference(
            workspace_id=workspace.id,
            spotify_playlist_id="abc123",
        )
        db.session.add(pref2)
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_to_dict(self, app_ctx, workspace):
        """to_dict should include all fields."""
        pref = PlaylistPreference(
            workspace_id=workspace.id,
            spotify_playlist_id="xyz789",
            sort_order=3,
            is_hidden=True,
            is_pinned=True,
        )
        db.session.add(pref)
        db.session.commit()

        d = pref.to_dict()
        assert "workspace_id" not in d
        assert d["spotify_playlist_id"] == "xyz789"
        assert d["sort_order"] == 3
        assert d["is_hidden"] is True
        assert d["is_pinned"] is True
        assert d["created_at"] is not None
        assert d["updated_at"] is not None

    def test_repr(self, app_ctx, workspace):
        """repr should include key fields."""
        pref = PlaylistPreference(
            workspace_id=workspace.id,
            spotify_playlist_id="abc123",
            sort_order=2,
            is_hidden=True,
            is_pinned=False,
        )
        db.session.add(pref)
        db.session.commit()

        r = repr(pref)
        assert "PlaylistPreference" in r
        assert "abc123" in r
        assert "hidden" in r
        assert "unpinned" in r

    def test_user_relationship(
        self, app_ctx, workspace
    ):
        """Backref should be accessible from User."""
        pref = PlaylistPreference(
            workspace_id=workspace.id,
            spotify_playlist_id="abc123",
        )
        db.session.add(pref)
        db.session.commit()

        prefs = workspace.playlist_preferences.all()
        assert len(prefs) == 1
        assert prefs[0].spotify_playlist_id == "abc123"
