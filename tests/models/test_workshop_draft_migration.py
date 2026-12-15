"""The additive draft migration leaves every old order readable."""

from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


def check_migration(conn):
    migrations = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    migration = migrations.get_revision("ae35f178db91")
    receipts = migrations.get_revision("c85ca8307c16")
    assert receipts.down_revision == migration.revision
    assert migration.down_revision == "121000000009"
    with Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO workspaces VALUES (1)")
        conn.exec_driver_sql("CREATE TABLE workshop_sessions (id INTEGER PRIMARY KEY, track_uris_json TEXT NOT NULL)")
        conn.exec_driver_sql("CREATE INDEX test_session ON workshop_sessions (id)")
        conn.execute(sa.text("INSERT INTO workshop_sessions VALUES (1, :uris)"), {"uris": '["a", "a"]'})
        migration.module.upgrade()
        table = sa.Table("workshop_sessions", sa.MetaData(), autoload_with=conn)
        assert conn.execute(sa.select(table.c.occurrence_map)).scalar_one() is None
        mapping = {"version": 1, "sources": [1, 0], "snapshot_id": None, "baseline_count": 2, "fingerprint": "e" * 64}
        conn.execute(table.insert().values(id=2, track_uris_json='["a", "a"]', occurrence_map=mapping))
        assert conn.execute(sa.select(table.c.occurrence_map).where(table.c.id == 2)).scalar_one() == mapping
        receipts.module.upgrade()
        assert conn.exec_driver_sql("SELECT revision FROM workshop_sessions").scalars().all() == [None, None]
        conn.exec_driver_sql("INSERT INTO workshop_draft_writes VALUES (1, 'request', 'playlist', 'digest')")
        assert conn.exec_driver_sql("SELECT write_id FROM workshop_draft_writes").scalar_one() == "request"
        receipts.module.downgrade()
        assert "workshop_draft_writes" not in sa.inspect(conn).get_table_names()
        migration.module.downgrade()
        assert [c["name"] for c in sa.inspect(conn).get_columns("workshop_sessions")] == ["id", "track_uris_json"]
        assert sa.inspect(conn).get_indexes("workshop_sessions")[0]["name"] == "test_session"
        orders = conn.exec_driver_sql("SELECT track_uris_json FROM workshop_sessions")
        assert orders.scalars().all() == ['["a", "a"]'] * 2


def test_saved_draft_migration():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        check_migration(conn)
    engine.dispose()


@pytest.mark.integration
def test_saved_draft_migration_postgres(postgres_url):
    engine = sa.create_engine(postgres_url)
    schema = "draft_migration_" + uuid4().hex
    try:
        with engine.begin() as conn:
            conn.execute(sa.schema.CreateSchema(schema))
            conn.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
            check_migration(conn)
            conn.execute(sa.schema.DropSchema(schema, cascade=True))
    finally:
        engine.dispose()
