"""Settings JSON reads and updates preserve normalized and unedited preferences."""

import json
from unittest.mock import MagicMock, patch

import pytest

from raccoon.models.db import WorkspaceSettings, db
from raccoon.spotify.api import SpotifyAPI
from tests.paths import api_path
from tests.workspaces import new_workspace, session_values, workspace_of


@pytest.fixture
def workspace(db_app):
    """Create a test user."""
    with db_app.app_context():
        workspace = new_workspace(
            spotify_id="route_test_user",
            display_name="Route Test User",
        )
        db.session.add(workspace)
        db.session.commit()
        return workspace


@pytest.fixture
def auth_client(db_app, workspace):
    """Authenticated test client with mocked Spotify auth."""
    with db_app.test_client() as client:
        with client.session_transaction() as sess:
            sess.update(session_values(workspace_of("route_test_user")))
        yield client


class TestSettingsGetRoute:
    """Tests for GET /settings."""

    @patch("raccoon.routes.AuthService")
    def test_returns_json_for_ajax_request(
        self, mock_auth, auth_client, workspace
    ):
        """Should return JSON settings data for AJAX GET."""
        mock_client = MagicMock()
        mock_auth.get_authenticated_client.return_value = (
            mock_client
        )
        mock_auth.validate_session_token.return_value = (
            True
        )

        response = auth_client.get(
            api_path("/settings"),
            headers={
                "X-Requested-With": "XMLHttpRequest"
            },
        )
        assert response.status_code == 200
        data = response.get_json()
        assert "settings" in data
        assert "algorithm_options" in data
        assert isinstance(data["algorithm_options"], list)


class TestSettingsPostRoute:
    """Tests for POST /settings."""

    @patch("raccoon.routes.require_auth")
    def test_update_settings_via_form(
        self, mock_auth, auth_client, db_app, workspace
    ):
        """Should update settings from form submission."""
        mock_auth.return_value = MagicMock()

        with db_app.app_context():
            response = auth_client.post(
                api_path("/settings"),
                data={
                    "theme": "dark",
                    "auto_snapshot_enabled": "true",
                    "notifications_enabled": "false",
                    "max_snapshots_per_playlist": "15",
                    "dashboard_show_recent_activity": "true",
                },
                headers={
                    "X-Requested-With": "XMLHttpRequest"
                },
            )

            assert response.status_code == 200
            data = response.get_json()
            assert data["success"] is True

    def test_update_settings_unauthenticated(
        self, db_app
    ):
        """Should reject unauthenticated settings updates."""
        with db_app.test_client() as client:
            response = client.post(
                api_path("/settings"),
                data={"theme": "dark"},
                headers={
                    "X-Requested-With": "XMLHttpRequest"
                },
            )
            assert response.status_code in (401, 302)


class TestSettingsHiddenInputRegression:
    """Boolean settings fields submitted as form data.

    When a hidden ``false`` and a checked ``true`` are both submitted
    for one field, the truthy value wins: the route reads every value
    with ``getlist``. A lone ``false`` or an absent field means
    unchecked.
    """

    @patch("raccoon.routes.require_auth")
    def test_route_honors_checkbox_over_hidden_default(
        self, mock_auth, auth_client, db_app, workspace
    ):
        """If both ``false`` (hidden) and ``true`` (checkbox) are
        submitted, the truthy value wins. Werkzeug's test client
        encodes a list value as multiple form fields with the
        same name: a hidden ``false`` followed by a checked ``true``."""
        mock_auth.return_value = MagicMock()

        with db_app.app_context():
            response = auth_client.post(
                api_path("/settings"),
                data={
                    "theme": "dark",
                    # Hidden ``false`` (first) + checkbox ``true``.
                    "auto_snapshot_enabled": ["false", "true"],
                },
                headers={
                    "X-Requested-With": "XMLHttpRequest"
                },
            )
            assert response.status_code == 200

            workspace = workspace_of("route_test_user")
            settings = WorkspaceSettings.query.filter_by(
                workspace_id=workspace.id
            ).first()
            assert settings is not None
            assert settings.auto_snapshot_enabled is True

    @patch("raccoon.routes.require_auth")
    def test_route_treats_hidden_only_as_unchecked(
        self, mock_auth, auth_client, db_app, workspace
    ):
        """If only ``false`` (hidden) is submitted — i.e. the
        checkbox was unchecked — the field persists as
        ``False``."""
        mock_auth.return_value = MagicMock()

        with db_app.app_context():
            workspace = workspace_of("route_test_user")
            existing = WorkspaceSettings(
                workspace_id=workspace.id,
                auto_snapshot_enabled=True,
            )
            db.session.add(existing)
            db.session.commit()

            response = auth_client.post(
                api_path("/settings"),
                data={
                    "theme": "dark",
                    "auto_snapshot_enabled": "false",
                },
                headers={
                    "X-Requested-With": "XMLHttpRequest"
                },
            )
            assert response.status_code == 200

            settings = WorkspaceSettings.query.filter_by(
                workspace_id=workspace.id
            ).first()
            assert settings.auto_snapshot_enabled is False

    @patch("raccoon.routes.require_auth")
    def test_route_treats_missing_field_as_unchecked(
        self, mock_auth, auth_client, db_app, workspace
    ):
        """If the field is absent entirely (an unchecked checkbox
        with no hidden input), the field persists as ``False``."""
        mock_auth.return_value = MagicMock()

        with db_app.app_context():
            workspace = workspace_of("route_test_user")
            existing = WorkspaceSettings(
                workspace_id=workspace.id,
                auto_snapshot_enabled=True,
            )
            db.session.add(existing)
            db.session.commit()

            response = auth_client.post(
                api_path("/settings"),
                # No auto_snapshot_enabled field at all.
                data={"theme": "dark"},
                headers={
                    "X-Requested-With": "XMLHttpRequest"
                },
            )
            assert response.status_code == 200

            settings = WorkspaceSettings.query.filter_by(
                workspace_id=workspace.id
            ).first()
            assert settings.auto_snapshot_enabled is False


class TestDedicatedSettings:
    """JSON changes preserve fields the current interface does not edit."""

    @pytest.mark.parametrize("theme,notifications,checked", [
        ("system", False, False), ("dark", True, True), ("light", True, False), ("system", False, True),
    ])
    def test_json_changes_preserve_unedited_preferences(self, auth_client, theme, notifications, checked):
        workspace_id = workspace_of("route_test_user").id
        db.session.add(WorkspaceSettings(
            workspace_id=workspace_id, theme=theme, notifications_enabled=notifications,
            default_algorithm="BasicShuffle", auto_snapshot_enabled=not checked,
            dashboard_show_recent_activity=not checked,
        ))
        db.session.commit()
        with patch("raccoon.routes.require_auth", autospec=True, return_value=object()):
            response = auth_client.post("/api/settings", json={
                "auto_snapshot_enabled": checked, "dashboard_show_recent_activity": checked,
                "max_snapshots_per_playlist": 17, "default_algorithm": None,
            })
        assert response.status_code == 200
        assert response.json["success"] is True
        settings = WorkspaceSettings.query.filter_by(workspace_id=workspace_id).one()
        assert (settings.theme, settings.notifications_enabled) == (theme, notifications)
        assert settings.auto_snapshot_enabled is checked
        # An earlier page may still send this one. The saved value stays, and the save is accepted.
        assert settings.dashboard_show_recent_activity is not checked
        assert settings.default_algorithm is None and settings.max_snapshots_per_playlist == 17

    @patch("raccoon.routes.require_auth", return_value=MagicMock(spec=SpotifyAPI))
    @pytest.mark.parametrize("payload,expected", [
        ({"default_algorithm": ""}, None),
        ({"default_algorithm": None}, None),
        ({"max_snapshots_per_playlist": 17}, "BasicShuffle"),
    ])
    def test_clearing_default_differs_from_omitting_it(
        self, mock_auth, auth_client, db_app, workspace, payload, expected,
    ):
        with db_app.app_context():
            workspace = workspace_of("route_test_user")
            workspace_id = workspace.id
            db.session.add(WorkspaceSettings(workspace_id=workspace_id, default_algorithm="BasicShuffle"))
            db.session.commit()
        response = auth_client.post(api_path("/settings"), json=payload)
        assert response.status_code == 200
        with db_app.app_context():
            saved = WorkspaceSettings.query.filter_by(workspace_id=workspace_id).one()
            assert saved.default_algorithm == expected


@pytest.mark.parametrize("field", ["extra", "default_algorithm_params"])
def test_settings_bound_counts_compact_utf8_bytes_before_writing(auth_client, field):
    # Eight bytes of JSON punctuation and key, plus 8,188 two-byte characters.
    value = {"k": "é" * 8_188}
    compact = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    assert len(compact) < 16_384 == len(compact.encode("utf-8"))
    path = api_path("/settings")
    with patch("raccoon.routes.require_auth", autospec=True, return_value=object()) as spotify:
        accepted = auth_client.post(path, json={field: value})
        assert accepted.status_code == 200 and accepted.json["settings"][field] == value
        spotify.reset_mock()
        with patch("raccoon.routes.settings.UserSettingsService.update", autospec=True) as update:
            refused = auth_client.post(path, json={field: {"k": value["k"] + "x"}})
        assert refused.status_code == 400
        assert not refused.json["success"] and refused.json["error_code"] == "invalid_request"
        assert field in refused.json["message"] and "16,384 bytes" in refused.json["message"]
        spotify.assert_not_called()
        update.assert_not_called()
        assert getattr(WorkspaceSettings.query.one(), field) == value


@pytest.mark.parametrize("field", ["extra", "default_algorithm_params"])
def test_settings_omission_and_null_preserve_an_object_and_empty_clears_it(auth_client, field):
    path = api_path("/settings")
    with patch("raccoon.routes.require_auth", autospec=True, return_value=object()):
        for payload, expected in [
            ({field: {"saved": True}}, {"saved": True}),
            ({}, {"saved": True}),
            ({field: None}, {"saved": True}),
            ({field: {}}, {}),
        ]:
            response = auth_client.post(path, json=payload)
            assert response.status_code == 200
            assert getattr(WorkspaceSettings.query.one(), field) == expected
