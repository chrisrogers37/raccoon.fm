"""
Tests for PlaylistPairService.

Tests cover CRUD operations for playlist pairs and to_dict
serialization.
"""

from unittest.mock import patch

import pytest

from raccoon.models.db import db
from raccoon.services.playlist_pair_service import (
    PlaylistPairExistsError,
    PlaylistPairNotFoundError,
    PlaylistPairService,
)
from tests.workspaces import saved_workspace


@pytest.fixture
def workspace(db_app):
    """Provide a test user."""
    with db_app.app_context():
        result = saved_workspace("user123", "Test User")
        yield result


@pytest.fixture
def user2(db_app):
    """Provide a second test user."""
    with db_app.app_context():
        result = saved_workspace("user456", "Test User 2")
        yield result


# =============================================================================
# Create Pair
# =============================================================================


class TestCreatePair:
    """Tests for PlaylistPairService.create_pair."""

    def test_create_pair_success(self, workspace):
        pair = PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
            production_playlist_name="My Playlist",
            archive_playlist_name="My Playlist [Archive]",
        )
        assert pair.id is not None
        assert pair.production_playlist_id == "prod1"
        assert pair.archive_playlist_id == "arch1"
        assert pair.auto_archive_on_remove is True

    def test_create_pair_duplicate_raises(self, workspace):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        with pytest.raises(PlaylistPairExistsError):
            PlaylistPairService.create_pair(
                workspace_id=workspace.id,
                production_playlist_id="prod1",
                archive_playlist_id="arch2",
            )

    def test_create_pair_different_playlists_ok(self, workspace):
        p1 = PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        p2 = PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod2",
            archive_playlist_id="arch2",
        )
        assert p1.id != p2.id

    def test_create_pair_different_users_same_playlist(
        self, workspace, user2
    ):
        p1 = PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        p2 = PlaylistPairService.create_pair(
            workspace_id=user2.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch_other",
        )
        assert p1.id != p2.id

    def test_create_pair_without_names(self, workspace):
        pair = PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        assert pair.production_playlist_name is None
        assert pair.archive_playlist_name is None

    def test_create_pair_with_auto_archive_off(self, workspace):
        pair = PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
            auto_archive_on_remove=False,
        )
        assert pair.auto_archive_on_remove is False


# =============================================================================
# Get Pair
# =============================================================================


class TestGetPair:
    """Tests for PlaylistPairService.get_pair_for_playlist."""

    def test_get_pair_found(self, workspace):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        pair = PlaylistPairService.get_pair_for_playlist(
            workspace.id, "prod1"
        )
        assert pair is not None
        assert pair.production_playlist_id == "prod1"

    def test_get_pair_not_found(self, workspace):
        pair = PlaylistPairService.get_pair_for_playlist(
            workspace.id, "nonexistent"
        )
        assert pair is None

    def test_get_pair_wrong_user(self, workspace, user2):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        pair = PlaylistPairService.get_pair_for_playlist(
            user2.id, "prod1"
        )
        assert pair is None


# =============================================================================
# List Pairs
# =============================================================================


class TestListPairs:
    """Tests for PlaylistPairService.get_pairs_for_workspace."""

    def test_list_multiple(self, workspace):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod2",
            archive_playlist_id="arch2",
        )
        pairs = PlaylistPairService.get_pairs_for_workspace(workspace.id)
        assert len(pairs) == 2

    def test_list_empty(self, workspace):
        pairs = PlaylistPairService.get_pairs_for_workspace(workspace.id)
        assert pairs == []

    def test_list_scoped_to_user(self, workspace, user2):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        PlaylistPairService.create_pair(
            workspace_id=user2.id,
            production_playlist_id="prod2",
            archive_playlist_id="arch2",
        )
        pairs = PlaylistPairService.get_pairs_for_workspace(workspace.id)
        assert len(pairs) == 1
        assert pairs[0].production_playlist_id == "prod1"


# =============================================================================
# Delete Pair
# =============================================================================


class TestDeletePair:
    """Tests for PlaylistPairService.delete_pair."""

    def test_delete_success(self, workspace):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        PlaylistPairService.delete_pair(workspace.id, "prod1")
        pair = PlaylistPairService.get_pair_for_playlist(
            workspace.id, "prod1"
        )
        assert pair is None

    def test_delete_nonexistent_raises(self, workspace):
        with pytest.raises(PlaylistPairNotFoundError):
            PlaylistPairService.delete_pair(
                workspace.id, "nonexistent"
            )

    def test_delete_wrong_user_raises(self, workspace, user2):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        with pytest.raises(PlaylistPairNotFoundError):
            PlaylistPairService.delete_pair(
                user2.id, "prod1"
            )


# =============================================================================
# PlaylistPair.to_dict Serialization
# =============================================================================


class TestPlaylistPairToDict:
    """Tests for PlaylistPair.to_dict()."""

    def test_to_dict_contains_expected_keys(self, workspace):
        pair = PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
            production_playlist_name="My Playlist",
            archive_playlist_name="My Playlist [Archive]",
        )
        d = pair.to_dict()
        assert d["id"] == pair.id
        assert d["production_playlist_id"] == "prod1"
        assert d["archive_playlist_id"] == "arch1"
        assert d["production_playlist_name"] == "My Playlist"
        assert d["archive_playlist_name"] == "My Playlist [Archive]"
        assert d["auto_archive_on_remove"] is True
        assert "created_at" in d
        assert "updated_at" in d


# =============================================================================
# Update Pair
# =============================================================================


class TestUpdatePair:
    """Tests for PlaylistPairService.update_pair."""

    def test_update_auto_archive_true(self, workspace):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        pair = PlaylistPairService.update_pair(
            workspace.id, "prod1",
            auto_archive_on_remove=False,
        )
        assert pair.auto_archive_on_remove is False

    def test_update_auto_archive_false(self, workspace):
        pair = PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        # Default is True, toggle to False then True
        PlaylistPairService.update_pair(
            workspace.id, "prod1",
            auto_archive_on_remove=False,
        )
        pair = PlaylistPairService.update_pair(
            workspace.id, "prod1",
            auto_archive_on_remove=True,
        )
        assert pair.auto_archive_on_remove is True

    def test_update_nonexistent_raises(self, workspace):
        with pytest.raises(PlaylistPairNotFoundError):
            PlaylistPairService.update_pair(
                workspace.id, "nonexistent",
                auto_archive_on_remove=True,
            )

    def test_update_wrong_user_raises(
        self, workspace, user2
    ):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        with pytest.raises(PlaylistPairNotFoundError):
            PlaylistPairService.update_pair(
                user2.id, "prod1",
                auto_archive_on_remove=False,
            )

    def test_update_none_skips_field(self, workspace):
        PlaylistPairService.create_pair(
            workspace_id=workspace.id,
            production_playlist_id="prod1",
            archive_playlist_id="arch1",
        )
        pair = PlaylistPairService.update_pair(
            workspace.id, "prod1",
            auto_archive_on_remove=None,
        )
        # None values are skipped, default remains True
        assert pair.auto_archive_on_remove is True


class TestStagedWrites:
    """commit=False flushes, lets errors propagate and leaves the transaction to the caller."""

    def test_staged_create_and_update_flush_without_committing(self, workspace):
        with patch("raccoon.services.base.safe_commit") as commit:
            pair = PlaylistPairService.create_pair(workspace.id, "prod1", "arch1", commit=False)
            PlaylistPairService.update_pair(
                workspace.id, "prod1", archive_playlist_id="arch2", auto_archive_on_remove=False, commit=False
            )
        commit.assert_not_called()
        assert pair.id is not None
        staged = PlaylistPairService.get_pair_for_playlist(workspace.id, "prod1")
        assert (staged.archive_playlist_id, staged.auto_archive_on_remove) == ("arch2", False)
        db.session.rollback()
        assert PlaylistPairService.get_pair_for_playlist(workspace.id, "prod1") is None

    def test_a_staged_delete_flushes_before_a_repair_and_errors_do_not_roll_back(self, workspace):
        PlaylistPairService.create_pair(workspace.id, "prod1", "arch1")
        with patch("raccoon.services.base.safe_commit") as commit:
            PlaylistPairService.delete_pair(workspace.id, "prod1", commit=False)
            assert PlaylistPairService.get_pair_for_playlist(workspace.id, "prod1") is None
            PlaylistPairService.create_pair(workspace.id, "prod1", "arch2", commit=False)
            with pytest.raises(PlaylistPairExistsError):
                PlaylistPairService.create_pair(workspace.id, "prod1", "arch3", commit=False)
            with pytest.raises(PlaylistPairNotFoundError):
                PlaylistPairService.delete_pair(workspace.id, "prod2", commit=False)
        commit.assert_not_called()
        assert PlaylistPairService.get_pair_for_playlist(workspace.id, "prod1").archive_playlist_id == "arch2"
        db.session.rollback()
        assert PlaylistPairService.get_pair_for_playlist(workspace.id, "prod1").archive_playlist_id == "arch1"
