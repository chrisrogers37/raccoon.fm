"""The mail migration preserves feed activity and never queues existing history."""

from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from raccoon.identity_schema import startup_problem


@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.integration)])
def test_existing_feed_needs_mail_migration_and_keeps_backlog_off(backend, request):
    engine = sa.create_engine(request.getfixturevalue("postgres_url") if backend == "postgres" else "sqlite://")
    revision = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations")).get_revision("302000000005")
    try:
        with engine.begin() as conn:
            if backend == "postgres":
                schema = f"delivery_{uuid4().hex}"
                conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
                conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            conn.exec_driver_sql("CREATE TABLE workspaces(id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("CREATE TABLE workspace_feed_events(id INTEGER PRIMARY KEY, workspace_id INTEGER, "
                                 "UNIQUE(workspace_id,id))")
            conn.exec_driver_sql("CREATE TABLE routine_slot_facts(id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("INSERT INTO workspace_feed_events VALUES(7,3)")
            conn.exec_driver_sql("INSERT INTO routine_slot_facts VALUES(15)")
            assert "unstamped" in startup_problem(conn, creates_tables=True)
            conn.exec_driver_sql("CREATE TABLE alembic_version(version_num VARCHAR(32) PRIMARY KEY)")
            conn.exec_driver_sql("INSERT INTO alembic_version VALUES('302000000004')")
            assert "flask db upgrade" in startup_problem(conn, creates_tables=True)
            with Operations.context(MigrationContext.configure(conn)):
                revision.module.upgrade()
                assert startup_problem(conn, creates_tables=True) is None
                assert not conn.exec_driver_sql("SELECT email_pending FROM workspace_feed_events").scalar_one()
                assert not conn.exec_driver_sql("SELECT email_enabled FROM routine_slot_facts").scalar_one()
                assert conn.exec_driver_sql("SELECT count(*) FROM activity_email_deliveries").scalar_one() == 0
                revision.module.downgrade()
                assert conn.exec_driver_sql("SELECT * FROM workspace_feed_events").all() == [(7, 3)]
                assert conn.exec_driver_sql("SELECT * FROM routine_slot_facts").all() == [(15,)]
            if backend == "postgres":
                conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
    finally:
        engine.dispose()
