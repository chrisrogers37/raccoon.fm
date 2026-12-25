"""
Settings service for managing each workspace's preferences.

Handles get-or-create, update, and convenience methods
for reading specific preference values.
"""

import logging
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from raccoon.models.db import WorkspaceSettings, db
from raccoon.schemas.requests import ShuffleRequest
from raccoon.services.base import safe_commit
from raccoon.shuffle_algorithms.registry import ShuffleRegistry

logger = logging.getLogger(__name__)

# Constraints
MAX_SNAPSHOTS_LIMIT = 50
MIN_SNAPSHOTS_LIMIT = 1


class UserSettingsError(Exception):
    """Base exception for user settings operations."""

    pass


class UserSettingsService:
    """Service for managing WorkspaceSettings records."""

    @staticmethod
    def get_or_create(workspace_id: int, *, commit=True) -> WorkspaceSettings:
        """
        Get existing settings or create defaults for a workspace.

        Args:
            workspace_id: The internal database workspace ID.

        Returns:
            WorkspaceSettings instance (existing or newly created).

        Raises:
            UserSettingsError: If the operation fails.
        """
        settings = WorkspaceSettings.query.filter_by(
            workspace_id=workspace_id
        ).first()

        if settings:
            return settings

        settings = WorkspaceSettings(workspace_id=workspace_id)
        db.session.add(settings)
        if commit:
            safe_commit(
                f"create default settings for workspace {workspace_id}",
                UserSettingsError,
            )
        return settings

    @staticmethod
    def get_default_shuffle_settings(workspace_id: int) -> dict[str, Any]:
        """Return the saved method and only its valid, explicitly saved options.

        Missing or retired methods remain unselected. Missing and invalid
        options are omitted so the UI can use the algorithm's own defaults.
        Reading stale settings never rewrites the user's stored preferences.
        """
        settings = UserSettingsService.get_or_create(workspace_id)
        return UserSettingsService.valid_default_shuffle_settings(settings)

    @staticmethod
    def valid_default_shuffle_settings(settings: WorkspaceSettings) -> dict[str, Any]:
        """Return the recognised default method and its valid saved options."""
        return UserSettingsService.valid_shuffle_settings(
            settings.default_algorithm, settings.default_algorithm_params
        )

    @staticmethod
    def valid_shuffle_settings(class_name: str | None, saved_params: Any) -> dict[str, Any]:
        """Return a saved method with its valid options, or no method when it is missing or retired."""
        algorithm = next(
            (
                item for item in ShuffleRegistry.list_algorithms()
                if item["class_name"] == class_name
            ),
            None,
        )
        if algorithm is None:
            return {"algorithm": None, "params": {}}

        params = {}
        if isinstance(saved_params, dict):
            for name, metadata in algorithm["parameters"].items():
                if name not in saved_params:
                    continue
                try:
                    validated = ShuffleRequest(
                        algorithm=algorithm["class_name"],
                        **{name: saved_params[name]},
                    ).get_algorithm_params()
                except ValidationError:
                    continue
                if name not in validated:
                    continue
                value = validated[name]
                # Metadata can constrain the visible controls more narrowly
                # than the shared request schema does.
                if "min" in metadata and value < metadata["min"]:
                    continue
                if "max" in metadata and value > metadata["max"]:
                    continue
                if "options" in metadata and value not in metadata["options"]:
                    continue
                params[name] = value

        return {"algorithm": algorithm["class_name"], "params": params}

    @staticmethod
    def update(
        workspace_id: int, *, commit: bool = True, **kwargs: Any
    ) -> WorkspaceSettings:
        """
        Update specific settings for a workspace.

        Only provided keyword arguments are updated. Unknown keys
        are silently ignored to allow forward compatibility.

        Args:
            workspace_id: The internal database workspace ID.
            commit: False stages the update for a caller-owned transaction and receipt.
            **kwargs: Setting fields to update.

        Returns:
            Updated WorkspaceSettings instance.

        Raises:
            UserSettingsError: If validation or update fails.
        """
        from raccoon.services.workspace_control import lock_control
        from raccoon.spotify.dispatch_guard import check_spotify_under_lock

        # Recheck a web request's grant with the same lock that withdrawal
        # uses. Keep the lock through the settings transaction even on insert.
        lock_control(db.session, workspace_id)
        check_spotify_under_lock(db.session)
        settings = UserSettingsService.get_or_create(workspace_id, commit=False)

        # Define the set of updatable fields
        updatable_fields = {
            "default_algorithm",
            "default_algorithm_params",
            "theme",
            "notifications_enabled",
            "auto_snapshot_enabled",
            "max_snapshots_per_playlist",
            "dashboard_show_recent_activity",
            "extra",
        }

        try:
            for key, value in kwargs.items():
                if key not in updatable_fields:
                    continue

                # Validate specific fields
                if (
                    key == "default_algorithm"
                    and value is not None
                ):
                    valid = set(
                        ShuffleRegistry.get_available_algorithms().keys()
                    )
                    if value not in valid:
                        raise UserSettingsError(
                            f"Invalid algorithm '{value}'. "
                            f"Valid: "
                            f"{', '.join(sorted(valid))}"
                        )

                if key == "theme":
                    if value not in WorkspaceSettings.VALID_THEMES:
                        raise UserSettingsError(
                            f"Invalid theme '{value}'. "
                            f"Valid: "
                            f"{', '.join(sorted(WorkspaceSettings.VALID_THEMES))}"
                        )

                if key == "max_snapshots_per_playlist":
                    if not isinstance(value, int):
                        raise UserSettingsError(
                            "max_snapshots_per_playlist "
                            "must be an integer"
                        )
                    if (
                        value < MIN_SNAPSHOTS_LIMIT
                        or value > MAX_SNAPSHOTS_LIMIT
                    ):
                        raise UserSettingsError(
                            "max_snapshots_per_playlist "
                            f"must be between "
                            f"{MIN_SNAPSHOTS_LIMIT} and "
                            f"{MAX_SNAPSHOTS_LIMIT}"
                        )

                setattr(settings, key, value)

            settings.updated_at = datetime.now(timezone.utc)
            if commit:
                safe_commit(
                    f"update settings for workspace {workspace_id}: "
                    f"{list(kwargs.keys())}",
                    UserSettingsError,
                )
            else:
                db.session.flush()
            return settings

        except UserSettingsError:
            db.session.rollback()
            raise
