"""Upgrading and downgrading keep existing agent grants, credentials and history intact."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


@pytest.mark.parametrize("foreign_keys", ["ON", "OFF"])
def test_cli_audience_round_trip(foreign_keys):
    migrations = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    migration = migrations.get_revision("385000000001")
    assert migration.down_revision == "c85ca8307c16"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql(f"PRAGMA foreign_keys={foreign_keys}")
        conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO workspaces VALUES (1)")
        for rev in ("123000000012", "121000000004", "121000000005", "121000000008", "121000000009"):
            migrations.get_revision(rev).module.upgrade()

        def insert_grant(ref, client_id):
            grant_id = conn.execute(sa.text(
                "INSERT INTO agent_grants (ref, workspace_id, label, scope, token_class, state, "
                "generation, created_at, expires_at) VALUES "
                "(:ref, 1, 'Device', 'workspace:read', 'oauth', 'active', 1, '2026-12-01', '2026-12-31')"
            ), {"ref": ref}).lastrowid
            args = {"ref": ref, "client": client_id, "id": grant_id}
            conn.execute(sa.text(
                "INSERT INTO agent_credentials (grant_id, generation, token_class, digest, created_at, expires_at) "
                "VALUES (:id, 1, 'oauth', :ref, '2026-12-01', '2026-12-31')"
            ), args)
            conn.execute(sa.text(
                "INSERT INTO agent_history (workspace_id, grant_ref, occurred_at, kind) "
                "VALUES (1, :ref, '2026-12-01', 'grant_created')"
            ), args)
            conn.execute(sa.text(
                "INSERT INTO agent_oauth_artifacts (kind, digest, workspace_id, client_id, created_at, expires_at) "
                "VALUES ('code', :ref, 1, :client, '2026-12-01', '2026-12-31')"
            ), args)
            conn.execute(sa.text(
                "INSERT INTO agent_previews (digest, grant_id, generation, write_version, tool, expires_at) "
                "VALUES (:ref, :id, 1, 1, 'preview_reorder', '2026-12-31')"
            ), args)

        insert_grant("agent", "agent-client")
        tables = ["agent_grants", "agent_credentials", "agent_history", "agent_oauth_artifacts", "agent_previews"]

        def rows():
            return [conn.exec_driver_sql(f"SELECT * FROM {table}").all() for table in tables]

        before = rows()
        migration.module.upgrade()
        assert conn.exec_driver_sql("SELECT audience FROM agent_grants").scalar() == "mcp"
        assert conn.exec_driver_sql("SELECT audience FROM agent_history").scalar() == "mcp"
        insert_grant("device", "raccoon-cli")
        conn.exec_driver_sql("UPDATE agent_grants SET audience='cli' WHERE ref='device'")
        conn.exec_driver_sql("UPDATE agent_history SET audience='cli' WHERE grant_ref='device'")
        migration.module.downgrade()
        assert rows() == before
    engine.dispose()
