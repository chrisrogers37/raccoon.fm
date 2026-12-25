"""One amount for each workspace and month. The amount of a deleted workspace stays, without its name."""

from datetime import date
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


def test_the_table_comes_and_goes():
    revisions = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    migration = revisions.get_revision("c4a700000001")
    assert migration.down_revision == "094000000001"
    with sa.create_engine("sqlite://").connect() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO workspaces VALUES (1), (2)")
        migration.module.upgrade()
        spend = sa.Table("chat_spend", sa.MetaData(), autoload_with=conn, resolve_fks=False)
        row = {"month": date(2026, 12, 1), "micros": 5}
        conn.execute(spend.insert(), [{"workspace_id": 1, **row}, {"workspace_id": 2, **row}])
        for wrong in ({"workspace_id": 1, **row}, {"workspace_id": 2, "month": date(2027, 1, 1), "micros": -1}):
            with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
                conn.execute(spend.insert(), wrong)
        conn.exec_driver_sql("DELETE FROM workspaces")
        assert conn.execute(sa.select(spend.c.workspace_id, spend.c.micros)).all() == [(None, 5), (None, 5)]
        migration.module.downgrade()
        assert sa.inspect(conn).get_table_names() == ["workspaces"]
