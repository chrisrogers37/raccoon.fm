"""Display labels survive both directions. A legacy comma is never interpreted as a boundary."""

from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


def test_inbox_artists_old_and_new_writers():
    revisions = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    migration = revisions.get_revision("385000000002")
    assert migration.down_revision == "385000000001"
    with sa.create_engine("sqlite://").begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("CREATE TABLE pending_raid_tracks (id INTEGER PRIMARY KEY, track_artists TEXT)")
        insert = "INSERT INTO pending_raid_tracks (track_artists) VALUES ('First, Last')"
        conn.exec_driver_sql(insert)
        migration.module.upgrade()
        conn.exec_driver_sql(insert)
        rows = sa.Table("pending_raid_tracks", sa.MetaData(), autoload_with=conn)
        conn.execute(rows.insert().values(track_artists="First, Last", track_artist_names=["First, Last"]))
        assert conn.scalars(sa.select(rows.c.track_artist_names).order_by(rows.c.id)).all() == [
            None, None, ["First, Last"],
        ]
        migration.module.downgrade()
        assert conn.exec_driver_sql("SELECT * FROM pending_raid_tracks").all() == [
            (1, "First, Last"), (2, "First, Last"), (3, "First, Last"),
        ]
