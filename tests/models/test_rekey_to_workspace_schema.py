"""The workspace revision gives every product table a workspace owner and refuses a database with rows.

The chain starts from the schema `flask create-schema` built at the identity
revision's parent, kept as the DDL create_all emitted for each dialect
(``schema_41b97c86ad20.<dialect>.sql``). Upgraded through the identity
revision, this one and every later one, it must be what create_all builds
from the models today: every table, column, key, constraint, index and
sequence, by name.

The snapshot is taken from the models at the identity revision's parent, so a
chain whose identity revision moves onto a new parent needs a new snapshot:
the DDL a mock engine records from ``db.metadata.create_all`` at that commit.
"""

import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from alembic.util import CommandError

from raccoon.models.db import db
from tests.postgres_server import LOCAL_HOSTS

HERE = Path(__file__).resolve().parent
SCRIPT = ScriptDirectory(str(HERE.parents[1] / "migrations"))
REVISION = "cd5eff54070c"
# The revisions after this one, which the chain runs to reach the models' schema.
LATER_REVISIONS = ("430c4a295400", "a088c6ae8a9a", "7c24a910db3e", "b2c8a94e17f6", "e6c7f3a92d10")
IDENTITY_REVISION = "2dbd3eab76c1"
SNAPSHOT_REVISION = "41b97c86ad20"
SNAPSHOT_PATH = HERE / "schema_41b97c86ad20.{dialect}.sql"

# The person and every table that changes owner, by their names before the
# revision.
OWNED_TABLES = (
    "users",
    "user_settings",
    "workshop_sessions",
    "upstream_sources",
    "schedules",
    "routine_activation_receipts",
    "playlist_snapshots",
    "activity_log",
    "playlist_pairs",
    "raid_playlist_links",
    "playlist_preferences",
    "track_locks",
    "pending_raid_tracks",
    "job_executions",
)
NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
FILLERS = {int: 1, str: "x", bool: False, datetime: NOW, dict: {}, list: []}
# Values the tables' checks accept, for the columns a filler would break.
CHECKED_VALUES = {
    ("user_settings", "theme"): "system",
    ("upstream_sources", "source_type"): "own",
    ("schedules", "job_type"): "shuffle",
    ("schedules", "schedule_type"): "interval",
    ("playlist_snapshots", "snapshot_type"): "manual",
    ("pending_raid_tracks", "status"): "pending",
}


def test_new_revision_extends_the_identity_revision_without_a_fork():
    assert LATER_REVISIONS[-1] in {revision.revision for revision in SCRIPT.walk_revisions()}
    assert SCRIPT.get_revision(REVISION).down_revision == IDENTITY_REVISION
    assert [SCRIPT.get_revision(later).down_revision for later in LATER_REVISIONS] == [
        REVISION, *LATER_REVISIONS[:-1]
    ]


def test_the_snapshot_is_the_schema_at_the_identity_revisions_parent():
    assert SCRIPT.get_revision(IDENTITY_REVISION).down_revision == SNAPSHOT_REVISION


def test_migration_moves_no_row():
    text = Path(SCRIPT.get_revision(REVISION).path).read_text()
    assert not re.search(r"\b(DELETE|INSERT|UPDATE)\b", text, re.IGNORECASE)
    assert "bulk_insert" not in text


def test_downgrade_refuses():
    with pytest.raises(NotImplementedError):
        SCRIPT.get_revision(REVISION).module.downgrade()


def snapshot_statements(dialect):
    """The snapshot's statements, its comment lines left out."""
    text = SNAPSHOT_PATH.with_name(SNAPSHOT_PATH.name.format(dialect=dialect)).read_text()
    kept = "\n".join(line for line in text.splitlines() if not line.startswith("--"))
    return [statement.strip() for statement in kept.split(";") if statement.strip()]


def upgrade(connection, revision):
    with Operations.context(MigrationContext.configure(connection)):
        SCRIPT.get_revision(revision).module.upgrade()


def build_before(connection):
    """The schema at the identity revision: the snapshot, upgraded through it."""
    for statement in snapshot_statements(connection.dialect.name):
        connection.exec_driver_sql(statement)
    upgrade(connection, IDENTITY_REVISION)


def upgrade_to_head(connection):
    """This revision, then every later one."""
    later = list(SCRIPT.iterate_revisions(SCRIPT.get_current_head(), REVISION))
    for revision in (REVISION, *(item.revision for item in reversed(later))):
        upgrade(connection, revision)


def build_reference(connection):
    db.metadata.create_all(connection)


def unqualified(default, schema):
    """A reflected column default without the schema name that reflection writes into a sequence's name."""
    if default is None or schema is None:
        return default
    return default.replace(f'"{schema}".', "").replace(f"{schema}.", "")


def options(index):
    return tuple(sorted((key, str(value)) for key, value in index.get("dialect_options", {}).items()))


def describe(connection, schema=None):
    """Every table's columns, keys, constraints and indexes, and the sequences, as the database reports them."""
    inspector = sa.inspect(connection)
    described = {}
    for name in inspector.get_table_names(schema=schema):
        primary_key = inspector.get_pk_constraint(name, schema=schema)
        described[name] = {
            "columns": {
                column["name"]: (str(column["type"]), column["nullable"], unqualified(column["default"], schema))
                for column in inspector.get_columns(name, schema=schema)
            },
            "primary_key": (primary_key["name"], tuple(primary_key["constrained_columns"])),
            "unique": sorted(
                (constraint["name"], tuple(constraint["column_names"]))
                for constraint in inspector.get_unique_constraints(name, schema=schema)
            ),
            "check": sorted(
                (constraint["name"], " ".join(constraint["sqltext"].split()))
                for constraint in inspector.get_check_constraints(name, schema=schema)
            ),
            "indexes": sorted(
                (
                    index["name"], tuple(str(column) for column in index["column_names"]),
                    tuple(index.get("expressions") or ()), bool(index["unique"]), options(index),
                )
                for index in inspector.get_indexes(name, schema=schema)
            ),
            "foreign_keys": sorted(
                (
                    foreign_key["name"] or "",
                    tuple(foreign_key["constrained_columns"]),
                    foreign_key["referred_table"],
                    tuple(foreign_key["referred_columns"]),
                    foreign_key["options"].get("ondelete") or "",
                )
                for foreign_key in inspector.get_foreign_keys(name, schema=schema)
            ),
        }
    if connection.dialect.name == "postgresql":
        described["sequences"] = sorted(inspector.get_sequence_names(schema=schema))
    return described


def assert_names_are_described(described):
    """The description sees the renamed names, so two equal descriptions are not two empty ones."""
    assert "user_settings" not in described
    settings = described["workspace_settings"]
    assert {name for name, _ in settings["check"]} == {
        "ck_workspace_settings_theme", "ck_workspace_settings_max_snapshots",
    }
    assert ("ix_workspace_settings_workspace_id", ("workspace_id",), (), True) in [
        index[:4] for index in settings["indexes"]
    ]
    assert [key[0] for key in settings["foreign_keys"]] == ["fk_workspace_settings_workspace_id"]
    assert "fk_job_executions_workspace_id" in [key[0] for key in described["job_executions"]["foreign_keys"]]
    assert described["job_executions"]["columns"]["workspace_id"][1] is False
    assert ("uq_workspace_production_playlist", ("workspace_id", "production_playlist_id")) in (
        described["playlist_pairs"]["unique"]
    )
    for column in ("spotify_id", "country", "spotify_product", "spotify_uri", "encrypted_refresh_token"):
        assert column not in described["users"]["columns"]
    assert ("uq_users_google_sub", ("google_sub",)) in described["users"]["unique"]


def a_row(connection, table, schema=None):
    """A row for ``table`` with every required column filled in, its key and owner included."""
    reflected = sa.Table(table, sa.MetaData(), autoload_with=connection, schema=schema)
    row = {}
    for column in reflected.columns:
        if column.primary_key or column.nullable or column.server_default is not None:
            continue
        row[column.name] = CHECKED_VALUES.get((table, column.name), FILLERS[column.type.python_type])
    return reflected, row


def assert_refused(connection, table, schema=None):
    reflected, row = a_row(connection, table, schema)
    connection.execute(reflected.insert(), [row])
    before = describe(connection, schema)

    with pytest.raises(CommandError, match=rf"{table} has rows.*flask create-schema"):
        upgrade(connection, REVISION)

    assert describe(connection, schema) == before
    assert connection.scalar(sa.select(sa.func.count()).select_from(reflected)) == 1


@pytest.mark.parametrize("table", OWNED_TABLES)
def test_a_row_in_the_person_or_any_owned_table_refuses_the_upgrade_on_sqlite(table):
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            build_before(connection)
            assert_refused(connection, table)
    finally:
        engine.dispose()


def test_the_chain_builds_the_models_schema_on_sqlite():
    upgraded_engine = sa.create_engine("sqlite://")
    reference_engine = sa.create_engine("sqlite://")
    try:
        with upgraded_engine.begin() as connection:
            build_before(connection)
            upgrade_to_head(connection)
            upgraded = describe(connection)
        with reference_engine.begin() as connection:
            build_reference(connection)
            reference = describe(connection)
    finally:
        upgraded_engine.dispose()
        reference_engine.dispose()
    assert_names_are_described(reference)
    assert upgraded == reference


def in_scratch_schemas(postgres_url, *steps):
    """Run each step on its own new schema inside one transaction that is rolled back, returning their results."""
    assert sa.make_url(postgres_url).host in LOCAL_HOSTS
    engine = sa.create_engine(postgres_url)
    results = []
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                token = uuid4().hex
                for number, step in enumerate(steps):
                    schema = f"rekey_{number}_{token}"
                    connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
                    connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
                    results.append(step(connection, schema))
            finally:
                transaction.rollback()
    finally:
        engine.dispose()
    return results


@pytest.mark.integration
def test_the_chain_builds_the_models_schema_on_postgres(postgres_url):
    def upgraded(connection, schema):
        build_before(connection)
        upgrade_to_head(connection)
        return describe(connection, schema)

    def reference(connection, schema):
        build_reference(connection)
        return describe(connection, schema)

    upgraded_schema, reference_schema = in_scratch_schemas(postgres_url, upgraded, reference)
    assert_names_are_described(reference_schema)
    assert upgraded_schema == reference_schema


@pytest.mark.integration
@pytest.mark.parametrize("table", ["users", "job_executions"])
def test_a_row_in_the_person_or_the_queue_refuses_the_upgrade_on_postgres(postgres_url, table):
    def refused(connection, schema):
        build_before(connection)
        assert_refused(connection, table, schema)

    in_scratch_schemas(postgres_url, refused)
