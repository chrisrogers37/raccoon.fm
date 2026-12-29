"""A page whose read fails answers with the failure, and a page doesn't fail over a read it shows nothing of."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import event

from raccoon.models.db import ActivityLog, JobExecution, Schedule, UpstreamSource, db
from raccoon.models.playlist import Playlist
from raccoon.routes import contexts
from raccoon.services import ActivityLogService, DashboardService, PlaylistPairService, UpstreamSourceService
from raccoon.services.playlist_service import PlaylistService
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.workspaces import make_workspace, session_values


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.integration)])
def served(request):
    """The app on each database. PostgreSQL also refuses whatever a request reads after a failed statement."""
    if request.param == "sqlite":
        return request.getfixturevalue("db_app")
    return request.getfixturevalue("make_postgres_app")()


@pytest.fixture
def owner(served):
    """Signed in, with two shuffles, one routine that ran once, and one source for the playlist "target"."""
    with served.app_context():
        workspace = make_workspace("user123", last_login_at=datetime.now(timezone.utc) - timedelta(days=2))
        schedule = Schedule(workspace_id=workspace.id, job_type="shuffle", target_playlist_id="target")
        db.session.add(schedule)
        db.session.flush()
        db.session.add_all([
            ActivityLog(workspace_id=workspace.id, activity_type="shuffle", description="First"),
            ActivityLog(workspace_id=workspace.id, activity_type="shuffle", description="Second"),
            JobExecution(workspace_id=workspace.id, schedule_id=schedule.id, status="success"),
            UpstreamSource(workspace_id=workspace.id, target_playlist_id="target", source_playlist_id="source"),
        ])
        db.session.commit()
        identity = session_values(workspace)
    client = served.test_client()
    with client.session_transaction() as session:
        session.update(identity)
    target = {"id": "target", "name": "Target", "images": [], "external_urls": {}, "items": {"total": 3}}
    with patch("raccoon.routes.require_auth", autospec=True, return_value=object()), patch(
        "raccoon.routes.contexts.PlaylistService", autospec=PlaylistService
    ) as playlists:
        playlists.return_value.get_playlist.return_value = Playlist(id="target", name="Target", owner_id="user123")
        playlists.return_value.get_user_playlists.return_value = [target]
        yield client


@pytest.fixture
def refuse(served):
    """``with refuse(service, name):`` the database refuses every statement which that read sends."""
    inside = []

    def send(_connection, _cursor, statement, parameters, _context, _many):
        return ("SELECT * FROM a_table_that_is_not_there", ()) if inside else (statement, parameters)

    def failing(service, name):
        read = getattr(service, name)

        def run(*args, **kwargs):
            inside.append(name)
            try:
                return read(*args, **kwargs)
            finally:
                inside.pop()

        return patch.object(service, name, side_effect=run)

    with served.app_context():
        engine = db.engine
    event.listen(engine, "before_cursor_execute", send, retval=True)
    yield failing
    event.remove(engine, "before_cursor_execute", send)


ACTIVITY = ("/api/activity", (2, 2, 1), lambda page: (
    page["stats"]["total_shuffles"], len(page["activities"]), len(page["executions"])))
FEED = ("/api/activity/feed", 2, lambda page: page["stats"]["total_shuffles"])
LIBRARY = ("/api/library", 2, lambda page: page["greeting"]["activity_since_last_login_count"])
WORKSHOP = ("/api/workshop/target", ["source"], lambda page: [
    source["source_playlist_id"] for source in page["upstream_sources"]["target"]])


@pytest.mark.parametrize("page, service, read", [
    pytest.param(page, service, read, id=f"{page[0]}-{read}") for page, service, read in [
        (ACTIVITY, DashboardService, "get_quick_stats"),
        (ACTIVITY, ActivityLogService, "get_recent"),
        (ACTIVITY, DashboardService, "get_recent_executions"),
        (FEED, DashboardService, "get_quick_stats"),
        (LIBRARY, DashboardService, "count_activity_since"),
        (LIBRARY, contexts, "problem_routines"),
        (WORKSHOP, UpstreamSourceService, "list_all_sources_for_workspace"),
    ]
])
def test_a_failed_read_is_reported_as_what_it_was_and_the_next_try_shows_everything(
    served, owner, refuse, raccoon_logs, page, service, read,
):
    path, everything, shown = page
    with refuse(service, read) as reads:
        failed = owner.get(path)
    assert reads.called
    assert (failed.status_code, failed.json["success"]) == (500, False)
    assert failed.json["message"] == "An unexpected error occurred."
    # One line, with the kind of the error that started it and none of its text.
    with served.app_context():
        kind = {"sqlite": "OperationalError", "postgresql": "ProgrammingError"}[db.engine.dialect.name]
    lines = [record.getMessage() for record in raccoon_logs.records if record.levelname in ("WARNING", "ERROR")]
    assert len(lines) == 1 and lines[0].endswith(f"({kind})")
    assert "a_table_that_is_not_there" not in failed.get_data(as_text=True) + lines[0]

    again = owner.get(path)
    assert again.status_code == 200 and shown(again.json) == everything


@pytest.mark.parametrize("path, service, read", [
    ("/api/library", DashboardService, "get_quick_stats"),
    ("/api/library", DashboardService, "get_recent_executions"),
    ("/api/workshop/target", PlaylistPairService, "get_pairs_for_workspace"),
], ids=lambda value: getattr(value, "__name__", value))
def test_a_page_loads_without_the_reads_it_shows_nothing_of(owner, refuse, path, service, read):
    with refuse(service, read) as reads:
        assert owner.get(path).status_code == 200
    reads.assert_not_called()
