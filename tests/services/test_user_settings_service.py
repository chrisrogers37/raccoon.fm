"""
Tests for UserSettingsService.

Tests cover get-or-create, update, validation, and convenience methods.
"""

import pytest

from raccoon.models.db import DEFAULT_SNAPSHOTS_LIMIT, WorkspaceSettings, db
from raccoon.services.user_settings_service import (
    UserSettingsError,
    UserSettingsService,
)
from tests.workspaces import new_workspace


@pytest.fixture
def workspace(app_ctx):
    """Create a test user in the database."""
    workspace = new_workspace(
        spotify_id="settings_test_user",
        display_name="Settings Test User",
    )
    db.session.add(workspace)
    db.session.commit()
    return workspace


class TestGetOrCreate:
    """Tests for get_or_create."""

    def test_creates_default_settings(
        self, app_ctx, workspace
    ):
        """Should create settings with defaults for new user."""
        settings = UserSettingsService.get_or_create(
            workspace.id
        )

        assert settings is not None
        assert settings.workspace_id == workspace.id
        assert settings.theme == "system"
        assert settings.default_algorithm is None
        assert settings.notifications_enabled is False
        assert settings.auto_snapshot_enabled is True
        assert settings.max_snapshots_per_playlist == DEFAULT_SNAPSHOTS_LIMIT
        assert (
            settings.dashboard_show_recent_activity is True
        )
        assert settings.extra is None

    def test_returns_existing_settings(
        self, app_ctx, workspace
    ):
        """Should return existing settings on second call."""
        first = UserSettingsService.get_or_create(
            workspace.id
        )
        first_id = first.id

        second = UserSettingsService.get_or_create(
            workspace.id
        )

        assert second.id == first_id
        # Only one record should exist
        count = WorkspaceSettings.query.filter_by(
            workspace_id=workspace.id
        ).count()
        assert count == 1

    def test_different_users_get_separate_settings(
        self, app_ctx, workspace
    ):
        """Each user gets their own settings record."""
        user2 = new_workspace(
            spotify_id="settings_test_user_2",
            display_name="User 2",
        )
        db.session.add(user2)
        db.session.commit()

        s1 = UserSettingsService.get_or_create(
            workspace.id
        )
        s2 = UserSettingsService.get_or_create(user2.id)

        assert s1.id != s2.id
        assert s1.workspace_id == workspace.id
        assert s2.workspace_id == user2.id


class TestUpdate:
    """Tests for update."""

    def test_update_theme(self, app_ctx, workspace):
        """Should update theme setting."""
        settings = UserSettingsService.update(
            workspace.id, theme="dark"
        )
        assert settings.theme == "dark"

    def test_update_default_algorithm(
        self, app_ctx, workspace
    ):
        """Should update default algorithm."""
        settings = UserSettingsService.update(
            workspace.id,
            default_algorithm="BalancedShuffle",
        )
        assert (
            settings.default_algorithm == "BalancedShuffle"
        )

    def test_update_multiple_fields(
        self, app_ctx, workspace
    ):
        """Should update multiple fields at once."""
        settings = UserSettingsService.update(
            workspace.id,
            theme="light",
            notifications_enabled=True,
            max_snapshots_per_playlist=20,
        )
        assert settings.theme == "light"
        assert settings.notifications_enabled is True
        assert settings.max_snapshots_per_playlist == 20

    def test_update_auto_creates_settings(
        self, app_ctx, workspace
    ):
        """Should create settings if they do not exist."""
        # No explicit get_or_create call first
        settings = UserSettingsService.update(
            workspace.id, theme="dark"
        )
        assert settings.theme == "dark"
        assert settings.workspace_id == workspace.id

    def test_update_clear_default_algorithm(
        self, app_ctx, workspace
    ):
        """Should allow clearing the default algorithm."""
        UserSettingsService.update(
            workspace.id,
            default_algorithm="BasicShuffle",
        )
        settings = UserSettingsService.update(
            workspace.id, default_algorithm=None
        )
        assert settings.default_algorithm is None

    def test_update_ignores_unknown_keys(
        self, app_ctx, workspace
    ):
        """Should silently ignore keys not in updatable set."""
        settings = UserSettingsService.update(
            workspace.id,
            theme="dark",
            nonexistent_field="value",
        )
        assert settings.theme == "dark"
        assert not hasattr(settings, "nonexistent_field")

    def test_update_invalid_theme_raises(
        self, app_ctx, workspace
    ):
        """Should raise for invalid theme value."""
        with pytest.raises(
            UserSettingsError, match="Invalid theme"
        ):
            UserSettingsService.update(
                workspace.id, theme="neon"
            )

    def test_update_invalid_algorithm_raises(
        self, app_ctx, workspace
    ):
        """Should raise for invalid algorithm name."""
        with pytest.raises(
            UserSettingsError, match="Invalid algorithm"
        ):
            UserSettingsService.update(
                workspace.id,
                default_algorithm="FakeAlgorithm",
            )

    def test_update_snapshots_too_high_raises(
        self, app_ctx, workspace
    ):
        """Should raise if max_snapshots exceeds limit."""
        with pytest.raises(
            UserSettingsError,
            match="max_snapshots_per_playlist must be",
        ):
            UserSettingsService.update(
                workspace.id,
                max_snapshots_per_playlist=999,
            )

    def test_update_snapshots_too_low_raises(
        self, app_ctx, workspace
    ):
        """Should raise if max_snapshots is below minimum."""
        with pytest.raises(
            UserSettingsError,
            match="max_snapshots_per_playlist must be",
        ):
            UserSettingsService.update(
                workspace.id,
                max_snapshots_per_playlist=0,
            )

    def test_update_snapshots_not_int_raises(
        self, app_ctx, workspace
    ):
        """Should raise if max_snapshots is not an integer."""
        with pytest.raises(
            UserSettingsError,
            match="must be an integer",
        ):
            UserSettingsService.update(
                workspace.id,
                max_snapshots_per_playlist="ten",
            )

    def test_update_boolean_fields(
        self, app_ctx, workspace
    ):
        """Should correctly update boolean fields."""
        settings = UserSettingsService.update(
            workspace.id,
            notifications_enabled=True,
            auto_snapshot_enabled=False,
            dashboard_show_recent_activity=False,
        )
        assert settings.notifications_enabled is True
        assert settings.auto_snapshot_enabled is False
        assert (
            settings.dashboard_show_recent_activity is False
        )

    def test_update_extra_json_field(
        self, app_ctx, workspace
    ):
        """Should store arbitrary JSON in extra field."""
        extra_data = {
            "beta_features": True,
            "layout": "grid",
        }
        settings = UserSettingsService.update(
            workspace.id, extra=extra_data
        )
        assert settings.extra == extra_data


class TestUserSettingsModel:
    """Tests for WorkspaceSettings model methods."""

    def test_to_dict(self, app_ctx, workspace):
        """Should serialize settings to dictionary."""
        settings = UserSettingsService.get_or_create(
            workspace.id
        )
        d = settings.to_dict()

        assert "workspace_id" not in d
        assert d["theme"] == "system"
        assert d["default_algorithm"] is None
        assert d["default_algorithm_params"] == {}
        assert d["notifications_enabled"] is False
        assert d["auto_snapshot_enabled"] is True
        assert d["max_snapshots_per_playlist"] == DEFAULT_SNAPSHOTS_LIMIT
        assert d["dashboard_show_recent_activity"] is True
        assert d["extra"] == {}
        assert "created_at" in d
        assert "updated_at" in d

    def test_repr(self, app_ctx, workspace):
        """Should have readable repr."""
        settings = UserSettingsService.get_or_create(
            workspace.id
        )
        repr_str = repr(settings)
        assert "WorkspaceSettings" in repr_str
        assert str(workspace.id) in repr_str

    def test_cascade_delete(self, app_ctx, workspace):
        """Settings should be deleted when the workspace is deleted."""
        UserSettingsService.get_or_create(workspace.id)
        assert (
            WorkspaceSettings.query.filter_by(
                workspace_id=workspace.id
            ).count()
            == 1
        )

        db.session.delete(workspace)
        db.session.commit()

        assert (
            WorkspaceSettings.query.filter_by(
                workspace_id=workspace.id
            ).count()
            == 0
        )

    def test_user_relationship(self, app_ctx, workspace):
        """Workspace.settings should return the settings row."""
        UserSettingsService.get_or_create(workspace.id)
        # Refresh from DB
        db.session.expire(workspace)
        assert workspace.settings is not None
        assert workspace.settings.theme == "system"
