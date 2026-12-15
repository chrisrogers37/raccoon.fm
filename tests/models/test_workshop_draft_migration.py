"""The additive draft migration leaves every old order readable."""

from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


def check_migration(engine):
    migrations = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    migration = migrations.get_revision("ae35f178db91")
    assert migration.down_revision == "121000000009"
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("CREATE TABLE workshop_sessions (id INTEGER PRIMARY KEY, track_uris_json TEXT NOT NULL)")
        conn.exec_driver_sql("CREATE INDEX test_session ON workshop_sessions (id)")
        conn.execute(sa.text("INSERT INTO workshop_sessions VALUES (1, :uris)"), {"uris": '["a", "a"]'})
        migration.module.upgrade()
        table = sa.Table("workshop_sessions", sa.MetaData(), autoload_with=conn)
        assert conn.execute(sa.select(table.c.occurrence_map)).scalar_one() is None
        mapping = {"version": 1, "sources": [1, 0], "snapshot_id": None, "baseline_count": 2, "fingerprint": "e" * 64}
        conn.execute(table.insert().values(id=2, track_uris_json='["a", "a"]', occurrence_map=mapping))
        assert conn.execute(sa.select(table.c.occurrence_map).where(table.c.id == 2)).scalar_one() == mapping
        migration.module.downgrade()
        assert [c["name"] for c in sa.inspect(conn).get_columns("workshop_sessions")] == ["id", "track_uris_json"]
        assert sa.inspect(conn).get_indexes("workshop_sessions")[0]["name"] == "test_session"
        orders = conn.exec_driver_sql("SELECT track_uris_json FROM workshop_sessions")
        assert orders.scalars().all() == ['["a", "a"]'] * 2


def test_saved_draft_migration():
    check_migration(sa.create_engine("sqlite://"))
