"""
Tests for WorkshopSessionService.

Tests cover save, list, get, update, delete, and limit enforcement.
"""

import pytest

from shuffify.services.workshop_session_service import (
    MAX_SESSIONS_PER_PLAYLIST,
    WorkshopSessionError,
    WorkshopSessionLimitError,
    WorkshopSessionNotFoundError,
    WorkshopSessionService,
)
from tests.services.operations.test_repository import postgres_repository  # noqa: F401 - pytest fixture
from tests.workspaces import saved_workspace, workspace_of

# An id no workspace in these tests has.
MISSING_WORKSPACE_ID = 987654


def owner_id(spotify_id="user123"):
    """The id of the workspace a signed-in Spotify account is connected to."""
    return workspace_of(spotify_id).id


@pytest.fixture
def app_ctx(db_app):
    """Provide app context with a test user."""
    with db_app.app_context():
        saved_workspace("user123", "Test User")
        yield


class TestWorkshopSessionServiceSave:
    """Tests for save_session."""

    def test_save_session(self, app_ctx):
        """Should save a new workshop session."""
        uris = ["spotify:track:a", "spotify:track:b"]
        ws = WorkshopSessionService.save_session(
            owner_id(), "playlist1", "My Save", uris
        )

        assert ws.id is not None
        assert ws.session_name == "My Save"
        assert ws.track_uris == uris
        assert ws.playlist_id == "playlist1"

    def test_save_session_strips_name(self, app_ctx):
        """Should strip whitespace from session name."""
        ws = WorkshopSessionService.save_session(
            owner_id(), "p1", "  Padded Name  ", ["uri"]
        )
        assert ws.session_name == "Padded Name"

    def test_save_session_empty_name_raises(self, app_ctx):
        """Should reject empty session name."""
        with pytest.raises(
            WorkshopSessionError, match="cannot be empty"
        ):
            WorkshopSessionService.save_session(
                owner_id(), "p1", "", ["uri"]
            )

    def test_save_session_whitespace_name_raises(
        self, app_ctx
    ):
        """Should reject whitespace-only session name."""
        with pytest.raises(
            WorkshopSessionError, match="cannot be empty"
        ):
            WorkshopSessionService.save_session(
                owner_id(), "p1", "   ", ["uri"]
            )

    def test_save_session_unknown_user_raises(self, app_ctx):
        """Should raise error when user not found."""
        with pytest.raises(
            WorkshopSessionError, match=f"Workspace {MISSING_WORKSPACE_ID} not found"
        ):
            WorkshopSessionService.save_session(
                MISSING_WORKSPACE_ID, "p1", "Test", ["uri"]
            )

    def test_save_session_limit_enforcement(self, app_ctx):
        """Should reject saves beyond the per-playlist limit."""
        for i in range(MAX_SESSIONS_PER_PLAYLIST):
            WorkshopSessionService.save_session(
                owner_id(), "p1", f"Session {i}", [f"uri{i}"]
            )

        with pytest.raises(
            WorkshopSessionLimitError, match="Maximum"
        ):
            WorkshopSessionService.save_session(
                owner_id(), "p1", "One Too Many", ["uri"]
            )

    def test_save_session_limit_is_per_playlist(
        self, app_ctx
    ):
        """Limit should be per-playlist, not global."""
        for i in range(MAX_SESSIONS_PER_PLAYLIST):
            WorkshopSessionService.save_session(
                owner_id(),
                "playlist_A",
                f"Session {i}",
                [f"uri{i}"],
            )

        # Should succeed on a different playlist
        ws = WorkshopSessionService.save_session(
            owner_id(), "playlist_B", "Session on B", ["uri"]
        )
        assert ws.id is not None

    def test_save_session_empty_uris(self, app_ctx):
        """Should allow saving with an empty track list."""
        ws = WorkshopSessionService.save_session(
            owner_id(), "p1", "Empty Session", []
        )
        assert ws.track_uris == []


class TestWorkshopSessionServiceList:
    """Tests for list_sessions."""

    def test_list_sessions_returns_sessions(self, app_ctx):
        """Should return all sessions for user and playlist."""
        WorkshopSessionService.save_session(
            owner_id(), "p1", "A", ["uri_a"]
        )
        WorkshopSessionService.save_session(
            owner_id(), "p1", "B", ["uri_b"]
        )

        sessions = WorkshopSessionService.list_sessions(
            owner_id(), "p1"
        )
        assert len(sessions) == 2

    def test_list_sessions_filters_by_playlist(
        self, app_ctx
    ):
        """Should only return sessions for the playlist."""
        WorkshopSessionService.save_session(
            owner_id(), "p1", "A", ["a"]
        )
        WorkshopSessionService.save_session(
            owner_id(), "p2", "B", ["b"]
        )

        sessions = WorkshopSessionService.list_sessions(
            owner_id(), "p1"
        )
        assert len(sessions) == 1
        assert sessions[0].session_name == "A"

    def test_list_sessions_unknown_user_returns_empty(
        self, app_ctx
    ):
        """Should return empty list for unknown user."""
        sessions = WorkshopSessionService.list_sessions(
            MISSING_WORKSPACE_ID, "p1"
        )
        assert sessions == []

    def test_list_sessions_ordered_by_most_recent(
        self, app_ctx
    ):
        """Should return most recent first."""
        WorkshopSessionService.save_session(
            owner_id(), "p1", "First", ["a"]
        )
        WorkshopSessionService.save_session(
            owner_id(), "p1", "Second", ["b"]
        )

        sessions = WorkshopSessionService.list_sessions(
            owner_id(), "p1"
        )
        # Most recent first
        assert sessions[0].session_name == "Second"


class TestWorkshopSessionServiceGet:
    """Tests for get_session."""

    def test_get_session_success(self, app_ctx):
        """Should return the session by ID."""
        ws = WorkshopSessionService.save_session(
            owner_id(), "p1", "Test", ["uri"]
        )

        result = WorkshopSessionService.get_session(
            ws.id, owner_id()
        )
        assert result.session_name == "Test"

    def test_get_session_wrong_user_raises(self, app_ctx):
        """Should raise when session belongs to another user."""
        ws = WorkshopSessionService.save_session(
            owner_id(), "p1", "Test", ["uri"]
        )

        # Create another user
        saved_workspace("other_user", "Other")

        with pytest.raises(WorkshopSessionNotFoundError):
            WorkshopSessionService.get_session(
                ws.id, "other_user"
            )

    def test_get_session_nonexistent_id_raises(
        self, app_ctx
    ):
        """Should raise for non-existent session ID."""
        with pytest.raises(WorkshopSessionNotFoundError):
            WorkshopSessionService.get_session(
                99999, owner_id()
            )


class TestWorkshopSessionServiceUpdate:
    """Tests for update_session."""

    def test_update_track_uris(self, app_ctx):
        """Should update the track URIs."""
        ws = WorkshopSessionService.save_session(
            owner_id(), "p1", "Original", ["old_uri"]
        )

        updated = WorkshopSessionService.update_session(
            ws.id, owner_id(), ["new_uri_a", "new_uri_b"]
        )
        assert updated.track_uris == [
            "new_uri_a",
            "new_uri_b",
        ]

    def test_update_session_name(self, app_ctx):
        """Should update the session name."""
        ws = WorkshopSessionService.save_session(
            owner_id(), "p1", "Old Name", ["uri"]
        )

        updated = WorkshopSessionService.update_session(
            ws.id,
            owner_id(),
            ["uri"],
            session_name="New Name",
        )
        assert updated.session_name == "New Name"


class TestWorkshopSessionServiceDelete:
    """Tests for delete_session."""

    def test_delete_session(self, app_ctx):
        """Should delete the session."""
        ws = WorkshopSessionService.save_session(
            owner_id(), "p1", "To Delete", ["uri"]
        )
        ws_id = ws.id

        result = WorkshopSessionService.delete_session(
            ws_id, owner_id()
        )
        assert result is True

        with pytest.raises(WorkshopSessionNotFoundError):
            WorkshopSessionService.get_session(
                ws_id, owner_id()
            )

    def test_delete_session_wrong_user_raises(
        self, app_ctx
    ):
        """Should raise when session belongs to another user."""
        ws = WorkshopSessionService.save_session(
            owner_id(), "p1", "Test", ["uri"]
        )

        saved_workspace("other_user", "Other")

        with pytest.raises(WorkshopSessionNotFoundError):
            WorkshopSessionService.delete_session(
                ws.id, "other_user"
            )


def test_mapping_is_replaced_atomically_and_legacy_update_clears_it(app_ctx):
    service = WorkshopSessionService
    mapping = {"version": 1, "baseline_count": 2, "sources": [1], "snapshot_id": None, "fingerprint": "a" * 64}
    saved = service.save_session(owner_id(), "p1", "Order", ["uri"], occurrence_map=mapping)
    with pytest.raises(WorkshopSessionNotFoundError):
        service.update_session(saved.id, MISSING_WORKSPACE_ID, [], occurrence_map=None)
    assert service.get_session(saved.id, owner_id()).occurrence_map == mapping
    other = {**mapping, "sources": [0]}
    assert service.update_session(saved.id, owner_id(), ["uri"], occurrence_map=other).occurrence_map == other
    assert service.update_session(saved.id, owner_id(), []).occurrence_map is None


@pytest.mark.parametrize("mapped", [False, True], ids=["legacy", "mapped"])
@pytest.mark.parametrize("stale_change", ["update", "delete"])
@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.integration)])
def test_racing_writers_compare_the_fresh_revision_under_lock(
    backend, mapped, stale_change, monkeypatch, request, tmp_path,
):
    """The losing writer has a stale ORM object from its own DB connection."""
    from config import TestConfig
    from shuffify import create_app
    from shuffify.models.db import WorkshopSession, db
    from shuffify.services import workshop_session_service as service_module

    if backend == "postgres":
        engine = request.getfixturevalue("postgres_repository").engine
        monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", engine.url.render_as_string(hide_password=False))
        monkeypatch.setattr(TestConfig, "SQLALCHEMY_ENGINE_OPTIONS",
                            {"execution_options": engine.get_execution_options()})
    else:
        monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", f"sqlite:///{tmp_path / 'draft-writers.db'}")
    app = create_app("testing")
    service = WorkshopSessionService
    original = {"version": 1, "sources": [0, 1], "baseline_count": 2,
                "snapshot_id": None, "fingerprint": "a" * 64}
    winning = {**original, "sources": [1, 0], "fingerprint": "b" * 64}
    lock = service_module.lock_storage_inventory

    try:
        with app.app_context():
            db.create_all()
            owner = saved_workspace("racing-draft-owner").id
            session = service.save_session(owner, "playlist", "Draft", ["x", "y"],
                                           occurrence_map=original if mapped else None)
            if not mapped:
                session.revision = None  # A record that predates the schema migration.
                db.session.commit()
            stale_revision, draft_id = session.version, session.id
            stale_connection = db.session.connection().connection.driver_connection

            def win_before_stale_lock(storage, workspace_id):
                # Enter another Flask app context, with a separate scoped session.
                monkeypatch.setattr(service_module, "lock_storage_inventory", lock)
                with app.app_context():
                    assert db.session.connection().connection.driver_connection is not stale_connection
                    winner = service.update_session(
                        draft_id, owner, ["y", "x"], occurrence_map=winning,
                        expected_revision=stale_revision,
                    )
                    assert winner.version != stale_revision
                lock(storage, workspace_id)

            monkeypatch.setattr(service_module, "lock_storage_inventory", win_before_stale_lock)
            with pytest.raises(service_module.WorkshopSessionConflict, match="saved draft changed"):
                if stale_change == "update":
                    service.update_session(
                        draft_id, owner, ["x", "y"], occurrence_map=original,
                        expected_revision=stale_revision,
                    )
                else:
                    service.delete_session(draft_id, owner, expected_revision=stale_revision)

            db.session.remove()
            survivor = db.session.get(WorkshopSession, draft_id)
            assert survivor.track_uris == ["y", "x"]
            assert survivor.occurrence_map == winning
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
