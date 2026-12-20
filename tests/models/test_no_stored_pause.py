"""Whether a schedule is paused is never stored: it is paused while its workspace's Spotify connection isn't ok.

``is_enabled`` stays the person's own switch, which neither marking the
connection broken nor marking it ok touches.
"""

from sqlalchemy import inspect

from raccoon.models.db import Schedule, Workspace, db
from raccoon.services.spotify_connection_health import SpotifyConnectionHealth
from tests.workspaces import make_workspace


def test_the_schedules_table_has_no_column_for_a_pause(db_app):
    columns = {column["name"] for column in inspect(db.engine).get_columns("schedules")}

    assert "is_enabled" in columns
    assert [name for name in columns if "pause" in name] == []


def test_marking_the_connection_broken_then_ok_leaves_each_schedules_switch_as_it_was(db_app):
    workspace = make_workspace("owner")
    for enabled in (True, False):
        db.session.add(Schedule(
            workspace_id=workspace.id, job_type="shuffle", target_playlist_id=f"target-{enabled}",
            algorithm_name="BasicShuffle", schedule_type="interval", schedule_value="daily", is_enabled=enabled,
        ))
    db.session.commit()

    def switches():
        db.session.expire_all()
        return [row.is_enabled for row in Schedule.query.order_by(Schedule.id)]

    connection = workspace.spotify_connection
    SpotifyConnectionHealth.mark_broken(connection, "app_rejected", connection.credential_generation)
    assert switches() == [True, False]

    SpotifyConnectionHealth.mark_ok(db.session.get(Workspace, workspace.id).spotify_connection)
    db.session.commit()
    assert switches() == [True, False]
