"""Read-only identity checks for development startup and SQLite migrations."""

from alembic.migration import MigrationContext
from sqlalchemy import inspect


def rebuild_guidance(target):
    return (
        f"Keep the original database for recovery. Point DATABASE_URL at a new, empty {target} "
        "and run `FLASK_APP=run:app SCHEDULER_ENABLED=false SHUFFIFY_MIGRATION_STEP=1 flask create-schema`."
    )


SQLITE_REBUILD = rebuild_guidance("SQLite file")
UPGRADE_COMMAND = "`FLASK_APP=run:app SCHEDULER_ENABLED=false SHUFFIFY_MIGRATION_STEP=1 flask db upgrade`."


def workspace_owner_problem(connection):
    """Check the workspace's declared owner even when SQLite foreign keys are disabled."""
    if connection.dialect.name == "sqlite" and connection.exec_driver_sql(
        "SELECT 1 FROM pragma_foreign_key_check('workspaces') WHERE parent = 'users' LIMIT 1"
    ).first():
        return f"A workspace has no matching user. Its owner cannot be determined. {SQLITE_REBUILD}"
    return None


def google_subject_problem(connection):
    if connection.exec_driver_sql("SELECT 1 FROM users WHERE google_sub IS NULL LIMIT 1").first():
        return f"A user has no Google subject. {SQLITE_REBUILD}"
    return None


def _upgrade_or_rebuild(migration, stamped, unstamped):
    """Migrate a database with migration history; replace one without it."""
    if migration.get_current_heads():
        return f"{stamped} Run {UPGRADE_COMMAND}"
    target = "SQLite file" if migration.dialect.name == "sqlite" else "PostgreSQL database"
    return f"{unstamped} {rebuild_guidance(target)}"


def startup_problem(connection, *, creates_tables):
    """Development creates missing tables without upgrading existing ones."""
    schema = inspect(connection)
    sqlite = connection.dialect.name == "sqlite"
    # Reflection does not apply SQLAlchemy's translation of the default schema.
    namespace = (connection.get_execution_options().get("schema_translate_map") or {}).get(None)
    migration = MigrationContext.configure(connection, opts={"version_table_schema": namespace})
    if sqlite and schema.has_table("workspaces"):
        problem = workspace_owner_problem(connection)
        if problem:
            return problem
    if sqlite and schema.has_table("users", schema=namespace) and any(
        col["name"] == "google_sub" and col["nullable"] for col in schema.get_columns("users", schema=namespace)
    ):
        problem = google_subject_problem(connection)
        if problem:
            return problem
    if creates_tables and schema.has_table("spotify_connections", schema=namespace) and not any(
        check["name"] == "ck_spotify_connections_app_has_grant"
        for check in schema.get_check_constraints("spotify_connections", schema=namespace)
    ):
        return _upgrade_or_rebuild(migration, "The Spotify app bindings require migration.",
                                   "This unstamped database has legacy Spotify app bindings.")
    if sqlite and creates_tables:
        execution_ddl = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'job_executions'"
        ).scalar_one_or_none()
        if execution_ddl and "AUTOINCREMENT" not in execution_ddl.upper():
            return _upgrade_or_rebuild(migration, "SQLite run IDs require migration for stable Activity links.",
                                       "This unstamped database has reusable SQLite run IDs.")
    if creates_tables and schema.has_table("users", schema=namespace) and "activity_email_claim_current" not in {
        column["name"] for column in schema.get_columns("users", schema=namespace)
    }:
        return _upgrade_or_rebuild(migration, "The sign-in schema requires migration for Activity email verification.",
                                   "This unstamped database lacks Activity email verification.")
    if creates_tables:
        for table, marker in (("workspace_feed_events", "email_pending"), ("routine_slot_facts", "email_enabled")):
            if schema.has_table(table, schema=namespace) and marker not in {
                column["name"] for column in schema.get_columns(table, schema=namespace)
            }:
                return _upgrade_or_rebuild(migration, "The Activity email queue requires migration.",
                                           "This unstamped database lacks Activity email queue markers.")
    return None
