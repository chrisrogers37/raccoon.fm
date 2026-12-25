"""One shuffle method for each playlist of a workspace, in a table that leaves again without a trace."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


def test_the_table_comes_and_goes():
    revisions = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    migration = revisions.get_revision("094000000001")
    assert migration.down_revision == "385000000002"
    with sa.create_engine("sqlite://").begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
        migration.module.upgrade()
        methods = sa.Table("playlist_shuffle_methods", sa.MetaData(), autoload_with=conn, resolve_fks=False)
        row = {"spotify_playlist_id": "mix", "algorithm": "BasicShuffle", "params": {"keep_first": 2}}
        conn.execute(methods.insert(), [{"workspace_id": 1, **row}, {"workspace_id": 2, **row}])
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            conn.execute(methods.insert(), {"workspace_id": 1, **row})
        assert conn.scalars(sa.select(methods.c.params)).all() == [{"keep_first": 2}] * 2
        migration.module.downgrade()
        assert sa.inspect(conn).get_table_names() == ["workspaces"]
