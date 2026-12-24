"""
Tests for shared service base utilities.

Tests cover safe_commit, commit_or_stage, get_workspace_or_raise,
get_owned_entity and ensure_private.
"""

import logging
import traceback
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from raccoon.models.db import (
    SpotifyConnection,
    UpstreamSource,
    User,
    WorkshopSession,
    db,
)
from raccoon.services.base import (
    commit_or_stage,
    ensure_private,
    get_owned_entity,
    get_workspace_or_raise,
    safe_commit,
)
from raccoon.spotify.api import SpotifyAPI
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.test_sentry_egress import _init_recording, _RecordedConfig
from tests.test_sentry_egress import sentry_client_teardown as sentry_client_teardown
from tests.workspaces import new_workspace, workspace_of, workspace_or_none


class FakeError(Exception):
    """Fake exception class for verifying exception behavior."""

    pass


class FakeNotFoundError(Exception):
    """Fake exception for not-found scenarios."""

    pass


@pytest.fixture
def workspace(app_ctx):
    """Create a test user in the database."""
    workspace = new_workspace(
        spotify_id="base_test_user",
        display_name="Base Test User",
    )
    db.session.add(workspace)
    db.session.commit()
    return workspace


class TestSafeCommit:
    """Tests for safe_commit utility."""

    def test_success(self, app_ctx, workspace):
        """Should commit and persist changes."""
        user2 = new_workspace(
            spotify_id="new_user",
            display_name="New User",
        )
        db.session.add(user2)
        safe_commit("create test user", FakeError)

        found = workspace_or_none("new_user")
        assert found is not None
        assert found.user.display_name == "New User"

    def test_rollback_on_failure(
        self, app_ctx, workspace
    ):
        """Should rollback and raise on commit failure."""
        duplicate = new_workspace(
            spotify_id="base_test_user",
            display_name="Duplicate",
        )
        db.session.add(duplicate)

        with pytest.raises(FakeError, match="Failed to"):
            safe_commit("create duplicate user", FakeError)

    def test_session_clean_after_rollback(
        self, app_ctx, workspace
    ):
        """After failed safe_commit, session should be clean."""
        duplicate = new_workspace(
            spotify_id="base_test_user",
            display_name="Duplicate",
        )
        db.session.add(duplicate)

        with pytest.raises(FakeError):
            safe_commit("create duplicate", FakeError)

        # Session should be usable after rollback
        user2 = new_workspace(
            spotify_id="after_rollback",
            display_name="After Rollback",
        )
        db.session.add(user2)
        db.session.commit()
        found = workspace_or_none("after_rollback")
        assert found is not None

    def test_default_exception_class(
        self, app_ctx, workspace
    ):
        """Should raise plain Exception when no class given."""
        duplicate = new_workspace(
            spotify_id="base_test_user",
            display_name="Duplicate",
        )
        db.session.add(duplicate)

        with pytest.raises(Exception, match="Failed to"):
            safe_commit("create duplicate user")

    def test_custom_exception_class(
        self, app_ctx, workspace
    ):
        """Should raise the specified custom exception."""
        duplicate = new_workspace(
            spotify_id="base_test_user",
            display_name="Duplicate",
        )
        db.session.add(duplicate)

        with pytest.raises(FakeError):
            safe_commit("create duplicate", FakeError)


class TestCommitOrStage:
    """commit=True is safe_commit; commit=False flushes and leaves the transaction to the caller."""

    def test_committing_is_safe_commit(self, app_ctx, workspace):
        db.session.add(new_workspace(spotify_id="committed", display_name="Committed"))
        commit_or_stage(True, "create a user", FakeError)
        db.session.rollback()
        assert workspace_or_none("committed") is not None
        db.session.add(new_workspace(spotify_id="base_test_user", display_name="Duplicate"))
        with pytest.raises(FakeError, match="Failed to create a duplicate"):
            commit_or_stage(True, "create a duplicate", FakeError)
        assert SpotifyConnection.query.filter_by(spotify_id="base_test_user").count() == 1

    def test_staging_flushes_without_committing(self, app_ctx, workspace):
        db.session.add(new_workspace(spotify_id="staged", display_name="Staged"))
        with patch.object(db.session, "commit") as commit:
            commit_or_stage(False, "stage a user", FakeError)
        commit.assert_not_called()
        assert workspace_of("staged").id is not None
        db.session.rollback()
        assert workspace_or_none("staged") is None

    def test_a_staging_error_propagates_unwrapped_and_is_not_rolled_back(self, app_ctx, workspace):
        db.session.add(new_workspace(spotify_id="base_test_user", display_name="Duplicate"))
        with patch.object(db.session, "rollback") as rollback, pytest.raises(IntegrityError):
            commit_or_stage(False, "stage a duplicate", FakeError)
        rollback.assert_not_called()
        db.session.rollback()


class TestGetUserOrRaise:
    """Tests for get_workspace_or_raise utility."""

    def test_returns_user_when_found(
        self, app_ctx, workspace
    ):
        """Should return the workspace when found."""
        workspace = get_workspace_or_raise(
            workspace.id, FakeError
        )
        assert workspace is not None
        assert workspace.spotify_connection.spotify_id == "base_test_user"

    def test_raises_when_not_found(self, app_ctx):
        """Should raise when the workspace is not found."""
        with pytest.raises(
            FakeError, match="Workspace 987654 not found"
        ):
            get_workspace_or_raise(987654, FakeError)

    def test_returns_none_when_no_exception_class(
        self, app_ctx
    ):
        """Should return None when no exception class."""
        result = get_workspace_or_raise(987654)
        assert result is None

    def test_exception_message_contains_the_workspace_id(
        self, app_ctx
    ):
        """Should include the workspace id in the error message."""
        with pytest.raises(
            FakeError, match="987654"
        ):
            get_workspace_or_raise(
                987654, FakeError
            )

    def test_returns_user_without_exception_class(
        self, app_ctx, workspace
    ):
        """Should return the workspace even when no exception class."""
        workspace = get_workspace_or_raise(workspace.id)
        assert workspace is not None
        assert workspace.spotify_connection.spotify_id == "base_test_user"


class TestGetOwnedEntity:
    """Tests for get_owned_entity utility."""

    def test_returns_entity_when_owned(
        self, app_ctx, workspace
    ):
        """Should return entity when ownership matches."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="p1",
            session_name="Test",
        )
        ws.track_uris = ["spotify:track:a"]
        db.session.add(ws)
        db.session.commit()

        result = get_owned_entity(
            WorkshopSession,
            ws.id,
            workspace.id,
            FakeNotFoundError,
        )
        assert result.id == ws.id

    def test_raises_when_not_found(
        self, app_ctx, workspace
    ):
        """Should raise when entity does not exist."""
        with pytest.raises(FakeNotFoundError):
            get_owned_entity(
                WorkshopSession,
                99999,
                workspace.id,
                FakeNotFoundError,
            )

    def test_raises_when_wrong_owner(
        self, app_ctx, workspace
    ):
        """Should raise when user_id does not match."""
        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id="p1",
            session_name="Test",
        )
        ws.track_uris = ["spotify:track:a"]
        db.session.add(ws)
        db.session.commit()

        with pytest.raises(FakeNotFoundError):
            get_owned_entity(
                WorkshopSession,
                ws.id,
                99999,
                FakeNotFoundError,
            )

    def test_exception_message_contains_class_name(
        self, app_ctx, workspace
    ):
        """Should include entity class name in message."""
        with pytest.raises(
            FakeNotFoundError,
            match="WorkshopSession",
        ):
            get_owned_entity(
                WorkshopSession,
                99999,
                workspace.id,
                FakeNotFoundError,
            )


class TestEnsurePrivate:
    """The follow-up PUT that keeps a created playlist private."""

    def test_confirms_a_private_playlist(self):
        api = Mock(spec=SpotifyAPI)
        assert ensure_private(api, "pl1") is True
        api.update_playlist_details.assert_called_once_with("pl1", public=False)

    def test_a_failure_is_logged_and_reported_never_raised(self, caplog):
        api = Mock(spec=SpotifyAPI)
        api.update_playlist_details.side_effect = RuntimeError("timed out")
        assert ensure_private(api, "pl1") is False
        assert "Could not make playlist pl1 private" in caplog.text


class TestCommitFailureText:
    """The raised text names the operation only; the driver's message stays in the log and cause."""

    def _fail(self):
        failure = IntegrityError("INSERT INTO t (c) VALUES (?)", ("SENTINEL-VALUE",), Exception("db.sentinel.invalid"))
        return failure, patch.object(db.session, "commit", side_effect=failure)

    def test_message_has_no_driver_text_and_chains_the_cause(self, app_ctx):
        from raccoon.services.base import is_commit_failure

        failure, armed = self._fail()
        with armed, pytest.raises(FakeError) as raised:
            safe_commit("create a thing", FakeError)
        assert str(raised.value) == "Failed to create a thing"
        assert raised.value.__cause__ is failure
        assert is_commit_failure(raised.value)

    def test_failure_is_logged_with_its_traceback(self, app_ctx, caplog):
        failure, armed = self._fail()
        with armed, caplog.at_level("ERROR"), pytest.raises(FakeError):
            safe_commit("create a thing", FakeError)
        record = next(r for r in caplog.records if r.name == "raccoon.services.base")
        assert record.exc_info[1] is failure
        assert "SENTINEL-VALUE" in record.getMessage() or "db.sentinel.invalid" in record.getMessage()

    def test_deliberate_errors_are_not_commit_failures(self):
        from raccoon.services.base import is_commit_failure

        assert not is_commit_failure(FakeError("Invalid theme"))

    def test_delete_schedule_message_and_cause(self, app_ctx):
        from raccoon.models.db import Schedule
        from raccoon.services import ScheduleError, SchedulerService

        workspace = new_workspace(spotify_id="sched_owner", display_name="Owner")
        db.session.add(workspace)
        db.session.commit()
        schedule = Schedule(
            workspace_id=workspace.id, job_type="shuffle", target_playlist_id="t", target_playlist_name="T",
            algorithm_name="BasicShuffle", algorithm_params={},
        )
        db.session.add(schedule)
        db.session.commit()
        failure, armed = self._fail()
        with armed, pytest.raises(ScheduleError) as raised:
            SchedulerService.delete_schedule(schedule.id, workspace.id)
        assert str(raised.value) == f"Failed to delete schedule {schedule.id}"
        assert raised.value.__cause__ is failure


# Two lines: a text cut at the end of a line would still show the second one.
VALUE = "Marker name 7e2a\nand its second line 7e2a"


@pytest.mark.integration
@pytest.mark.parametrize(("rows", "kind", "reason"), [
    (lambda: [User(google_sub=VALUE), User(google_sub=VALUE)], "UniqueViolation", "uq_users_google_sub"),
    (lambda: [UpstreamSource(
        workspace=new_workspace(), target_playlist_id="target", source_type="other", source_name=VALUE,
    )], "CheckViolation", "ck_upstream_source_type"),
    (lambda: [User(display_name=VALUE)], "NotNullViolation", "violates not-null constraint"),
], ids=["duplicate", "failed-check", "empty-column"])
def test_a_rejected_save_is_logged_and_reported_without_its_values(
    make_postgres_app, sentry_client_teardown, raccoon_logs, rows, kind, reason,
):
    app = make_postgres_app(hide_parameters=True)
    _, transport = _init_recording(_RecordedConfig)
    with app.app_context():
        db.session.add_all(rows())
        with pytest.raises(FakeError) as raised:
            safe_commit("save the rows", FakeError)
    [record] = [r for r in raccoon_logs.records if r.name == "raccoon.services.base" and r.levelname == "ERROR"]
    logged = logging.Formatter().format(record)
    assert "Failed to save the rows" in logged and "Traceback (most recent call last)" in logged
    for written in (logged, transport.payload(), "".join(traceback.format_exception(raised.value))):
        assert kind in written and reason in written
        assert "7e2a" not in written


@pytest.mark.integration
def test_a_rejected_statement_is_not_quoted_with_its_values(make_postgres_app):
    app = make_postgres_app(hide_parameters=True)
    with app.app_context(), pytest.raises(ProgrammingError) as raised:
        db.session.execute(text("SELECT :name, no_such_column"), {"name": VALUE})
    assert 'column "no_such_column" does not exist' in str(raised.value)
    assert "7e2a" not in str(raised.value)
