"""The agent-access revisions follow the live waitlist revision and leave its rows alone."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

MIGRATIONS = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))


def test_agent_revisions_follow_main_head_with_one_head():
    ids = [MIGRATIONS.get_revision(rev) for rev in ("123000000012", "123000000013")]
    assert [r.down_revision for r in ids] == ["121000000002", "123000000012"]
    assert "agent_access" in ids[0].path and "job_execution_admitted_at" in ids[1].path
    heads = MIGRATIONS.get_heads()
    assert len(heads) == 1
    assert MIGRATIONS.get_revision("121000000003").down_revision == "121000000005"
    assert MIGRATIONS.get_revision("121000000005").down_revision == "121000000004"
    assert MIGRATIONS.get_revision("121000000004").down_revision == "123000000013"
    lineage = {r.revision for r in MIGRATIONS.iterate_revisions(heads[0], "base")}
    assert {"121000000002", "121000000003", "123000000011", "123000000012", "123000000013"} <= lineage


def test_agent_tables_keep_existing_waitlist_rows():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn, conn.begin():
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        with Operations.context(MigrationContext.configure(conn)):
            conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
            for rev in ("123000000001", "123000000002", "123000000011"):
                MIGRATIONS.get_revision(rev).module.upgrade()
            conn.exec_driver_sql(
                "INSERT INTO waitlist_entries (email, created_at, created_by_operator) "
                "VALUES ('kept@example.test', '2026-12-05 00:00:00+00:00', 1)"
            )
            before = conn.exec_driver_sql("SELECT * FROM waitlist_entries").all()
            MIGRATIONS.get_revision("123000000012").module.upgrade()
            assert conn.exec_driver_sql("SELECT * FROM waitlist_entries").all() == before
            assert {"agent_grants", "agent_credentials", "agent_history", "agent_workspace_access"} <= set(
                sa.inspect(conn).get_table_names()
            )
    engine.dispose()


def test_admitted_at_upgrade_copies_started_at_for_queued_rows_only():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn, conn.begin():
        with Operations.context(MigrationContext.configure(conn)):
            conn.exec_driver_sql(
                "CREATE TABLE job_executions "
                "(id INTEGER PRIMARY KEY, kind VARCHAR(80), state VARCHAR(32), started_at TIMESTAMP)"
            )
            conn.exec_driver_sql(
                "INSERT INTO job_executions (id, kind, state, started_at) VALUES "
                "(1, 'shuffle', 'queued', '2026-12-01 10:00:00'), "
                "(2, 'shuffle', 'completed', '2026-12-02 10:00:00'), "
                "(3, NULL, 'queued', '2026-12-03 10:00:00')"
            )
            MIGRATIONS.get_revision("123000000013").module.upgrade()
            rows = dict(conn.exec_driver_sql("SELECT id, admitted_at FROM job_executions").all())
    engine.dispose()
    assert rows == {1: "2026-12-01 10:00:00", 2: None, 3: None}


def test_oauth_revision_keeps_manual_grants_and_downgrade_drops_oauth_ones():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn, conn.begin():
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        with Operations.context(MigrationContext.configure(conn)):
            conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("INSERT INTO workspaces (id) VALUES (1)")
            for rev in ("123000000012", "121000000004"):
                MIGRATIONS.get_revision(rev).module.upgrade()
            grant = (
                "INSERT INTO agent_grants (ref, workspace_id, label, scope, token_class, state, generation, "
                "created_at, expires_at) VALUES ('%s', 1, 'x', 'workspace:read', '%s', 'active', 1, "
                "'2026-12-01 00:00:00+00:00', '2026-12-31 00:00:00+00:00')"
            )
            conn.exec_driver_sql(grant % ("m" * 22, "manual"))
            with pytest.raises(sa.exc.IntegrityError):
                conn.exec_driver_sql(grant % ("o" * 22, "oauth"))
            module = MIGRATIONS.get_revision("121000000005").module
            module.upgrade()
            conn.exec_driver_sql(grant % ("o" * 22, "oauth"))
            assert "agent_oauth_artifacts" in sa.inspect(conn).get_table_names()
            module.downgrade()
            assert conn.exec_driver_sql("SELECT token_class FROM agent_grants").all() == [("manual",)]
            assert "agent_oauth_artifacts" not in sa.inspect(conn).get_table_names()
    engine.dispose()


def test_oauth_revision_keeps_credentials_and_autoincrement_with_foreign_keys_on():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn, conn.begin():
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        with Operations.context(MigrationContext.configure(conn)):
            conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("INSERT INTO workspaces (id) VALUES (1)")
            for rev in ("123000000012", "121000000004"):
                MIGRATIONS.get_revision(rev).module.upgrade()
            conn.exec_driver_sql(
                "INSERT INTO agent_grants (ref, workspace_id, label, scope, token_class, state, generation, "
                "created_at, expires_at) VALUES ('" + "m" * 22 + "', 1, 'x', 'workspace:read', 'manual', 'active', "
                "1, '2026-12-01 00:00:00+00:00', '2026-12-31 00:00:00+00:00')"
            )
            conn.exec_driver_sql(
                "INSERT INTO agent_credentials (grant_id, generation, token_class, digest, created_at, expires_at) "
                "VALUES (1, 1, 'manual', 'd1', '2026-12-01 00:00:00+00:00', '2026-12-31 00:00:00+00:00')"
            )
            credentials = conn.exec_driver_sql("SELECT * FROM agent_credentials").all()
            module = MIGRATIONS.get_revision("121000000005").module
            module.upgrade()
            assert conn.exec_driver_sql("SELECT * FROM agent_credentials").all() == credentials
            assert "AUTOINCREMENT" in conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE name = 'agent_grants'"
            ).scalar()
            module.downgrade()
            assert conn.exec_driver_sql("SELECT * FROM agent_credentials").all() == credentials
            assert "AUTOINCREMENT" in conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE name = 'agent_grants'"
            ).scalar()
            assert conn.exec_driver_sql("SELECT count(*) FROM agent_grants").scalar() == 1
            MIGRATIONS.get_revision("121000000004").module.downgrade()
            assert conn.exec_driver_sql("SELECT * FROM agent_credentials").all() == credentials
    engine.dispose()


def test_oauth_revision_keeps_grant_id_high_water_with_no_surviving_grants():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn, conn.begin():
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        with Operations.context(MigrationContext.configure(conn)):
            conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("INSERT INTO workspaces (id) VALUES (1)")
            for rev in ("123000000012", "121000000004"):
                MIGRATIONS.get_revision(rev).module.upgrade()
            conn.exec_driver_sql(
                "INSERT INTO agent_grants (id, ref, workspace_id, label, scope, token_class, state, generation, "
                "created_at, expires_at) VALUES (42, '" + "m" * 22 + "', 1, 'x', 'workspace:read', 'manual', "
                "'active', 1, '2026-12-01 00:00:00+00:00', '2026-12-31 00:00:00+00:00')"
            )
            conn.exec_driver_sql("DELETE FROM agent_grants")
            seq = "SELECT seq FROM sqlite_sequence WHERE name = 'agent_grants'"
            assert conn.exec_driver_sql(seq).scalar() == 42
            module = MIGRATIONS.get_revision("121000000005").module
            module.upgrade()
            assert conn.exec_driver_sql(seq).scalar() == 42
            module.downgrade()
            assert conn.exec_driver_sql(seq).scalar() == 42
    engine.dispose()
