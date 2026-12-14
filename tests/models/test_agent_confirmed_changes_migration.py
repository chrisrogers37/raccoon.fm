"""Existing agent credentials keep their scope and start with confirmed changes off."""

from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


def test_confirmed_changes_migration_defaults_existing_grants_and_preserves_credentials():
    migrations = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    migration = migrations.get_revision("121000000008")
    assert migration.down_revision == "121000000003"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO workspaces VALUES (1)")
        for rev in ("123000000012", "121000000004", "121000000005"):
            migrations.get_revision(rev).module.upgrade()

        insert_grant = sa.text(
            "INSERT INTO agent_grants (ref, workspace_id, label, scope, token_class, state, "
            "generation, created_at, expires_at) VALUES "
            "(:ref, 1, 'Agent', 'workspace:read', :token_class, 'active', 1, '2026-12-01', '2026-12-31')"
        )
        for kind in ("manual", "oauth"):
            conn.execute(insert_grant, {"ref": kind, "token_class": kind})
        conn.exec_driver_sql(
            "INSERT INTO agent_credentials (grant_id, generation, token_class, digest, created_at, expires_at) "
            "VALUES (1, 1, 'manual', 'digest', '2026-12-01', '2026-12-31')"
        )

        credentials = conn.exec_driver_sql("SELECT * FROM agent_credentials").all()
        migration.module.upgrade()
        conn.execute(insert_grant, {"ref": "new-manual", "token_class": "manual"})
        assert conn.exec_driver_sql(
            "SELECT scope, write_enabled, write_version FROM agent_grants ORDER BY id"
        ).all() == [("workspace:read", 0, 0)] * 3

        migration.module.downgrade()
        assert conn.exec_driver_sql("SELECT * FROM agent_credentials").all() == credentials
        assert conn.exec_driver_sql("SELECT ref FROM agent_grants ORDER BY id").scalars().all() == [
            "manual", "oauth", "new-manual",
        ]
        assert "write_enabled" not in {column["name"] for column in sa.inspect(conn).get_columns("agent_grants")}
    engine.dispose()
