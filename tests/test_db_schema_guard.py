"""Tests for the production schema guard.

These run against the repository's real ``migrations/`` directory rather than
a synthetic chain -- the head revision the guard compares against is the one
that actually ships, so a migration added without a corresponding stamp is
caught here.
"""

import json
import os
import sys
from uuid import uuid4

import pytest
import sqlalchemy as sa
from flask import Flask
from sqlalchemy import text

from raccoon import (
    MIGRATION_STEP_VAR,
    SCHEMA_DRIFT_OVERRIDE_VAR,
    SchemaOutOfDateError,
    _env_is_true,
    _init_database,
    _schema_revision_state,
    _verify_schema_at_head,
)
from raccoon.cli import PREDEPLOY_CREATE_SCHEMA_VAR
from tests.postgres_server import LOCAL_HOSTS

MIGRATIONS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "migrations"
)


@pytest.fixture
def real_head():
    """The actual head revision of the shipped migration chain."""
    from alembic.script import ScriptDirectory

    heads = ScriptDirectory(MIGRATIONS_DIR).get_heads()
    assert len(heads) == 1, f"expected a single migration head, got {heads}"
    return heads[0]


@pytest.fixture
def schema_app(tmp_path):
    """A non-TESTING app on a real file-backed SQLite database.

    TestConfig sets TESTING=True, which routes _init_database to create_all()
    and never reaches the guard. The guard needs a real engine it can stamp.
    """
    from raccoon.models.db import db

    app = _bare_app(tmp_path)
    db.init_app(app)
    with app.app_context():
        yield app


def _bare_app(tmp_path, name="schema.db", migrate_on_startup=False):
    """A non-TESTING app with no SQLAlchemy instance registered yet.

    _init_database calls db.init_app itself; binding it here first would make
    that call raise, and the generic handler would absorb it.
    """
    app = Flask(__name__)
    app.config["TESTING"] = False
    app.config["MIGRATE_ON_STARTUP"] = migrate_on_startup
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / name}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    return app


@pytest.fixture
def routing_calls(monkeypatch):
    """Spy on which schema strategy _init_database dispatches to."""
    calls = []
    monkeypatch.setattr("raccoon._upgrade_schema", lambda: calls.append("upgrade"))
    monkeypatch.setattr(
        "raccoon._verify_schema_at_head", lambda _dir: calls.append("verify")
    )
    return calls


@pytest.fixture
def production_env(monkeypatch, tmp_path, production_redis):
    """Environment for booting a real create_app("production").

    ProdConfig reads DATABASE_URL when config is imported, so the database is
    also set on the class. Redis is conftest's stand-in.
    """
    from config import ProdConfig

    def _configure(db_name, url=None):
        url = url or f"sqlite:///{tmp_path / db_name}"
        monkeypatch.setenv("SECRET_KEY", "test-secret-key")
        monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setattr(ProdConfig, "SQLALCHEMY_DATABASE_URI", url)
        monkeypatch.setenv("SCHEDULER_ENABLED", "false")

    return _configure


CLEARED_VARS = (
    SCHEMA_DRIFT_OVERRIDE_VAR,
    MIGRATION_STEP_VAR,
    PREDEPLOY_CREATE_SCHEMA_VAR,
    "SHUFFIFY_ALLOW_SCHEMA_DRIFT",
    "SHUFFIFY_MIGRATION_STEP",
    "SHUFFIFY_PREDEPLOY_CREATE_SCHEMA",
)


@pytest.fixture(autouse=True)
def _clear_override():
    """Keep the override and the two pre-deploy variables out of unrelated tests."""
    for var in CLEARED_VARS:
        os.environ.pop(var, None)
    yield
    for var in CLEARED_VARS:
        os.environ.pop(var, None)


def _stamp(app, revision):
    """Write ``revision`` into alembic_version, as a real upgrade would."""
    from raccoon.models.db import db

    with db.engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS alembic_version "
                "(version_num VARCHAR(32) NOT NULL)"
            )
        )
        conn.execute(text("DELETE FROM alembic_version"))
        conn.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:r)"),
            {"r": revision},
        )


class TestSchemaRevisionState:
    """_schema_revision_state reads real state from both sides."""

    def test_reads_head_from_shipped_migration_chain(self, schema_app, real_head):
        _, heads = _schema_revision_state(MIGRATIONS_DIR)
        assert heads == {real_head}

    def test_current_is_none_on_never_migrated_database(self, schema_app):
        current, _ = _schema_revision_state(MIGRATIONS_DIR)
        assert current is None

    def test_current_reflects_stamped_revision(self, schema_app, real_head):
        _stamp(schema_app, real_head)
        current, _ = _schema_revision_state(MIGRATIONS_DIR)
        assert current == real_head


class TestVerifySchemaAtHead:
    """The guard itself."""

    def test_passes_when_stamped_at_head(self, schema_app, real_head):
        _stamp(schema_app, real_head)
        _verify_schema_at_head(MIGRATIONS_DIR)  # must not raise

    def test_raises_when_database_never_migrated(self, schema_app):
        with pytest.raises(SchemaOutOfDateError) as exc:
            _verify_schema_at_head(MIGRATIONS_DIR)
        assert "never migrated" in str(exc.value)

    def test_raises_when_stamped_behind_head(self, schema_app, real_head):
        _stamp(schema_app, "0000deadbeef")
        with pytest.raises(SchemaOutOfDateError) as exc:
            _verify_schema_at_head(MIGRATIONS_DIR)
        assert "0000deadbeef" in str(exc.value)
        assert real_head in str(exc.value)

    def test_message_names_the_override(self, schema_app):
        with pytest.raises(SchemaOutOfDateError) as exc:
            _verify_schema_at_head(MIGRATIONS_DIR)
        assert SCHEMA_DRIFT_OVERRIDE_VAR in str(exc.value)

    def test_message_includes_the_production_migration_marker(self, schema_app):
        with pytest.raises(SchemaOutOfDateError) as exc:
            _verify_schema_at_head(MIGRATIONS_DIR)
        assert "SCHEDULER_ENABLED=false RACCOON_MIGRATION_STEP=1 flask db upgrade" in str(exc.value)


class TestBreakGlassOverride:
    """The guard must be clearable without a code change."""

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
    def test_override_downgrades_failure_to_a_log(self, schema_app, caplog, value):
        os.environ[SCHEMA_DRIFT_OVERRIDE_VAR] = value
        with caplog.at_level("ERROR"):
            _verify_schema_at_head(MIGRATIONS_DIR)  # must not raise
        assert SCHEMA_DRIFT_OVERRIDE_VAR in caplog.text

    @pytest.mark.parametrize("value", ["", "false", "no", "0", "maybe"])
    def test_non_truthy_override_still_fails(self, schema_app, value):
        os.environ[SCHEMA_DRIFT_OVERRIDE_VAR] = value
        with pytest.raises(SchemaOutOfDateError):
            _verify_schema_at_head(MIGRATIONS_DIR)


class TestInitDatabaseRouting:
    """_init_database picks its schema strategy from config, not a call site."""

    def test_verifies_when_migrate_on_startup_is_false(self, tmp_path, routing_calls):
        _init_database(_bare_app(tmp_path, migrate_on_startup=False))
        assert routing_calls == ["verify"]

    def test_migrates_when_migrate_on_startup_is_true(self, tmp_path, routing_calls):
        _init_database(_bare_app(tmp_path, migrate_on_startup=True))
        assert routing_calls == ["upgrade"]

    def test_production_config_verifies_rather_than_migrating(
        self, tmp_path, routing_calls
    ):
        """The shipped ProdConfig must resolve to the verify branch."""
        from config import ProdConfig

        app = _bare_app(tmp_path, name="prod.db")
        app.config["MIGRATE_ON_STARTUP"] = ProdConfig.MIGRATE_ON_STARTUP
        _init_database(app)
        assert routing_calls == ["verify"]

    def test_testing_config_bypasses_both(self, tmp_path, routing_calls):
        """TESTING=True still builds tables straight from the models."""
        app = _bare_app(tmp_path, name="testing.db")
        app.config["TESTING"] = True
        _init_database(app)
        assert routing_calls == []

    @pytest.mark.parametrize(
        "config",
        [{"TESTING": True}, {"MIGRATE_ON_STARTUP": True}, {"MIGRATE_ON_STARTUP": False}],
    )
    def test_the_migration_step_leaves_the_schema_to_the_step(
        self, tmp_path, routing_calls, monkeypatch, config
    ):
        """The step's own commands build, upgrade and stamp; the factory touches nothing."""
        from sqlalchemy import inspect

        from raccoon.models.db import db

        monkeypatch.setenv(MIGRATION_STEP_VAR, "1")
        app = _bare_app(tmp_path, name="step.db")
        app.config.update(config)
        _init_database(app)
        assert routing_calls == []
        with app.app_context():
            assert inspect(db.engine).get_table_names() == []


class TestSchemaErrorIsNotSwallowed:
    """A stale schema must reach the caller.

    _init_database wraps everything in a broad `except Exception` that logs
    and continues; left to it, a stale schema would serve traffic. These tests
    pin the one exception that must escape it.
    """

    def test_schema_error_propagates_out_of_init_database(self, tmp_path, monkeypatch):
        def _boom(_dir):
            raise SchemaOutOfDateError("schema is behind head")

        monkeypatch.setattr("raccoon._verify_schema_at_head", _boom)

        with pytest.raises(SchemaOutOfDateError):
            _init_database(_bare_app(tmp_path))

    def test_schema_error_propagates_out_of_create_app(self, production_env):
        """End to end: a stale schema stops the app factory in production."""
        production_env("prod.db")

        from raccoon import create_app

        with pytest.raises(SchemaOutOfDateError):
            create_app("production")

    def test_other_database_errors_remain_non_fatal(self, tmp_path, monkeypatch):
        """Non-schema init failures degrade quietly."""

        def _boom(_dir):
            raise RuntimeError("connection reset")

        monkeypatch.setattr("raccoon._verify_schema_at_head", _boom)

        _init_database(_bare_app(tmp_path))  # must not raise


ENTRYPOINT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "docker-entrypoint.sh",
)


PREDEPLOY = os.path.join(os.path.dirname(ENTRYPOINT), "pre-deploy.sh")


def run_entrypoint(tmp_path, stub_body, env=None, *, script=ENTRYPOINT, command=None):
    """Run a real process boundary with controlled Flask outcome and environment."""
    import subprocess

    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "flask"
    stub.write_text(f"#!/bin/sh\n{stub_body}\n")
    stub.chmod(0o755)

    environ = dict(os.environ)
    environ["PATH"] = f"{stub_dir}:{environ['PATH']}"
    for var in CLEARED_VARS:
        environ.pop(var, None)
    environ.update(env or {})

    return subprocess.run(
        ["sh", script, *(command if command is not None else ["echo", "SERVER-STARTED"])],
        capture_output=True,
        text=True,
        env=environ,
    )


class TestDockerEntrypoint:
    """Startup forwards the selected process without taking over schema ownership."""

    def test_startup_never_invokes_flask(self, tmp_path):
        result = run_entrypoint(tmp_path, 'echo "UNEXPECTED-FLASK"; exit 91')
        assert result.returncode == 0
        assert result.stdout == "SERVER-STARTED\n"

    def test_startup_does_not_invent_a_migration_marker(self, tmp_path):
        result = run_entrypoint(
            tmp_path, "exit 91", command=[sys.executable, "-c",
                f"import os; print(repr(os.getenv('{MIGRATION_STEP_VAR}')))"]
        )
        assert result.returncode == 0
        assert result.stdout.strip() == "None"


class TestPredeploy:
    """A distinct upgrade failure blocks deployment without starting a service."""

    def test_runs_only_the_explicit_upgrade(self, tmp_path):
        result = run_entrypoint(
            tmp_path, 'echo "stub flask: $*"', script=PREDEPLOY, command=[]
        )
        assert result.returncode == 0
        assert result.stdout.splitlines() == ["stub flask: db upgrade"]
        assert "SERVER-STARTED" not in result.stdout

    @pytest.mark.parametrize("override", ["true", "false"])
    def test_failed_upgrade_is_not_bypassed_by_the_runtime_guard_override(self, tmp_path, override):
        result = run_entrypoint(
            tmp_path, "exit 17", env={SCHEMA_DRIFT_OVERRIDE_VAR: override},
            script=PREDEPLOY, command=[]
        )
        assert result.returncode == 17
        assert "SERVER-STARTED" not in result.stdout

    def test_missing_schema_is_never_silently_bootstrapped(self, tmp_path):
        result = run_entrypoint(
            tmp_path, 'if [ "$1" = create-schema ]; then exit 91; fi; echo "stub flask: $*"',
            script=PREDEPLOY, command=[]
        )
        assert result.returncode == 0
        assert result.stdout.strip() == "stub flask: db upgrade"

    def test_an_empty_create_schema_variable_runs_only_the_upgrade(self, tmp_path):
        result = run_entrypoint(
            tmp_path, 'echo "stub flask: $*"',
            env={PREDEPLOY_CREATE_SCHEMA_VAR: ""}, script=PREDEPLOY, command=[]
        )
        assert result.returncode == 0
        assert result.stdout.splitlines() == ["stub flask: db upgrade"]

    @pytest.mark.parametrize("flag", [PREDEPLOY_CREATE_SCHEMA_VAR, "SHUFFIFY_PREDEPLOY_CREATE_SCHEMA"])
    def test_a_failed_create_schema_blocks_the_deploy(self, tmp_path, flag):
        result = run_entrypoint(
            tmp_path, 'if [ "$1" = create-schema ]; then exit 23; fi; echo "stub flask: $*"',
            env={flag: "ep-made-up-123456"},
            script=PREDEPLOY, command=[]
        )
        assert result.returncode == 23
        assert "stub flask: db upgrade" not in result.stdout

    def test_migration_runs_with_the_scheduler_disabled(self, tmp_path):
        result = run_entrypoint(
            tmp_path, 'echo "SCHEDULER_ENABLED=$SCHEDULER_ENABLED"',
            env={"SCHEDULER_ENABLED": "true"}, script=PREDEPLOY, command=[]
        )
        assert result.stdout.strip() == "SCHEDULER_ENABLED=false"


class TestMigrationStepIsExempt:
    """The migration step must not be blocked by the schema it will fix.

    `flask db upgrade` imports run.py and builds the whole app. Without an
    exemption the guard refuses the build, the upgrade never runs, and the
    schema can never reach head -- a deploy that cannot be unwedged by
    redeploying.
    """

    @pytest.mark.parametrize("flag", [MIGRATION_STEP_VAR, "SHUFFIFY_MIGRATION_STEP"])
    def test_migration_step_bypasses_the_guard(self, schema_app, flag):
        os.environ[flag] = "1"
        _verify_schema_at_head(MIGRATIONS_DIR)  # stale schema, must not raise

    @pytest.mark.parametrize("value", ["", "false", "0", "no"])
    def test_falsey_migration_step_does_not_bypass(self, schema_app, value):
        os.environ[MIGRATION_STEP_VAR] = value
        with pytest.raises(SchemaOutOfDateError):
            _verify_schema_at_head(MIGRATIONS_DIR)

    def test_app_factory_builds_for_the_migration_step(
        self, monkeypatch, production_env
    ):
        """Production config + never-migrated database must build."""
        production_env("unmigrated.db")
        monkeypatch.setenv(MIGRATION_STEP_VAR, "1")

        from raccoon import create_app

        assert create_app("production") is not None

    def test_predeploy_sets_the_migration_step_marker(self, tmp_path):
        """Only the explicit migration process bypasses the schema guard."""
        result = run_entrypoint(
            tmp_path, f'echo "MARKER=${MIGRATION_STEP_VAR}"', script=PREDEPLOY, command=[]
        )
        markers = {line for line in result.stdout.splitlines() if line.startswith("MARKER=")}
        assert markers == {"MARKER=1"}


OVERRIDE_VALUES = [
    ("true", True),
    ("TRUE", True),
    ("1", True),
    ("yes", True),
    ("on", True),
    (" true", True),
    ("true ", True),
    ("  TRUE  ", True),
    ("\ttrue", True),
    ("", False),
    ("   ", False),
    ("false", False),
    ("no", False),
    ("0", False),
    ("maybe", False),
    ("truthy", False),
]


class TestSchemaDriftOverride:
    """The app factory evaluates the runtime guard override; startup preserves its value."""

    @pytest.mark.parametrize("value,expected", OVERRIDE_VALUES)
    def test_app_factory_reading(self, monkeypatch, value, expected):
        monkeypatch.setenv(SCHEMA_DRIFT_OVERRIDE_VAR, value)
        assert _env_is_true(SCHEMA_DRIFT_OVERRIDE_VAR) is expected

    @pytest.mark.parametrize("value,_expected", OVERRIDE_VALUES)
    def test_entrypoint_preserves_the_runtime_value_without_migrating(self, tmp_path, value, _expected):
        result = run_entrypoint(
            tmp_path, 'echo "UNEXPECTED-FLASK"; exit 91', env={SCHEMA_DRIFT_OVERRIDE_VAR: value},
            command=[sys.executable, "-c",
                     f"import json,os; print(json.dumps(os.getenv('{SCHEMA_DRIFT_OVERRIDE_VAR}')))"]
        )
        assert result.returncode == 0
        assert json.loads(result.stdout) == value


def _build_migration_step_app(monkeypatch):
    """A production app built as the migration step builds it.

    Flask-Migrate finds migrations/ relative to the working directory, as the
    harness and the pre-deploy process run it. env.py applies alembic.ini's
    logging config, which would disable the loggers later tests capture from.
    """
    import logging.config

    monkeypatch.setenv(MIGRATION_STEP_VAR, "1")
    monkeypatch.chdir(os.path.dirname(MIGRATIONS_DIR))
    monkeypatch.setattr(logging.config, "fileConfig", lambda *args, **kwargs: None)

    from raccoon import create_app

    return create_app("production")


@pytest.fixture
def new_database_app(monkeypatch, production_env, tmp_path):
    """A production app on an empty database, built as the migration step builds it."""
    production_env("new.db")
    app = _build_migration_step_app(monkeypatch)
    assert app.config["SQLALCHEMY_DATABASE_URI"].startswith(f"sqlite:///{tmp_path}")
    return app


def _tables(app):
    from sqlalchemy import inspect

    from raccoon.models.db import db

    with app.app_context():
        return set(inspect(db.engine).get_table_names())


def _revision(app):
    with app.app_context():
        current, _ = _schema_revision_state(MIGRATIONS_DIR)
    return current


POOLED_NEON_URL = "postgresql://ep-made-up-123456-pooler.us-east-2.aws.neon.tech/shuffify"
OTHER_NEON_URL = "postgresql://ep-other-654321.us-east-2.aws.neon.tech/shuffify"


def _put_on_neon(monkeypatch, app, url):
    """Make the app's engine report ``url`` while it keeps its real connections."""
    from raccoon.models.db import db

    with app.app_context():
        monkeypatch.setattr(db.engine, "url", sa.make_url(url))


def _assert_nothing_built(app):
    from raccoon.models.db import db

    assert _revision(app) is None
    assert not set(db.metadata.tables) & _tables(app)


class TestCreateSchema:
    """`flask create-schema` is how a database gets its schema."""

    def test_builds_a_new_database_and_stamps_it_at_head(self, new_database_app, real_head):
        from raccoon.models.db import db

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code == 0, result.output
        assert set(db.metadata.tables) <= _tables(new_database_app)
        assert _revision(new_database_app) == real_head

    def test_leaves_a_database_with_a_revision_as_it_is(self, new_database_app, real_head):
        from raccoon.models.db import db

        with new_database_app.app_context():
            _stamp(new_database_app, real_head)

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code == 0, result.output
        assert "nothing to build" in result.output
        assert not set(db.metadata.tables) & _tables(new_database_app)

    def test_refuses_model_tables_without_a_revision(self, new_database_app):
        from raccoon.models.db import db

        with new_database_app.app_context():
            db.metadata.tables["activity_log"].create(db.engine)

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code != 0
        assert "refusing to stamp" in result.output
        assert _revision(new_database_app) is None

    def test_refuses_unrelated_tables_without_a_revision(self, new_database_app):
        from raccoon.models.db import db

        with new_database_app.app_context(), db.engine.begin() as conn:
            conn.execute(text("CREATE TABLE unrelated_notes (id INTEGER PRIMARY KEY)"))

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code != 0
        assert "unrelated_notes" in result.output
        assert "refusing to stamp" in result.output
        _assert_nothing_built(new_database_app)

    def test_refuses_tables_beside_an_empty_version_table(self, new_database_app):
        from raccoon.models.db import db

        with new_database_app.app_context(), db.engine.begin() as conn:
            conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            conn.execute(text("CREATE TABLE unrelated_notes (id INTEGER PRIMARY KEY)"))

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code != 0
        assert "(unrelated_notes)" in result.output
        _assert_nothing_built(new_database_app)

    def test_with_the_variable_set_builds_the_endpoint_it_names(
        self, new_database_app, real_head, monkeypatch
    ):
        from raccoon.models.db import db

        monkeypatch.setenv(PREDEPLOY_CREATE_SCHEMA_VAR, "ep-made-up-123456")
        _put_on_neon(monkeypatch, new_database_app, POOLED_NEON_URL)

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code == 0, result.output
        assert _revision(new_database_app) == real_head
        assert set(db.metadata.tables) <= _tables(new_database_app)
        assert real_head in result.output
        assert "ep-made-up-123456" in result.output
        assert "neon.tech" not in result.output

    def test_with_the_variable_set_refuses_another_endpoint(self, new_database_app, monkeypatch):
        monkeypatch.setenv(PREDEPLOY_CREATE_SCHEMA_VAR, "ep-made-up-123456")
        _put_on_neon(monkeypatch, new_database_app, OTHER_NEON_URL)

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code != 0
        assert "ep-made-up-123456" in result.output
        assert "ep-other-654321" in result.output
        _assert_nothing_built(new_database_app)

    def test_with_the_variable_set_refuses_a_host_that_isnt_neons(
        self, new_database_app, monkeypatch
    ):
        monkeypatch.setenv(PREDEPLOY_CREATE_SCHEMA_VAR, "ep-made-up-123456")

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code != 0
        assert "ep-made-up-123456" in result.output
        _assert_nothing_built(new_database_app)

    def test_a_variable_that_isnt_an_endpoint_id_refuses_to_build(
        self, new_database_app, monkeypatch
    ):
        monkeypatch.setenv(PREDEPLOY_CREATE_SCHEMA_VAR, "1")
        _put_on_neon(monkeypatch, new_database_app, POOLED_NEON_URL)

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code != 0
        assert "endpoint id" in result.output
        _assert_nothing_built(new_database_app)

    def test_a_variable_holding_a_url_is_never_echoed(self, new_database_app, monkeypatch):
        value = "postgresql://ep-made-up-123456.us-east-2.aws.neon.tech/shuffify"
        monkeypatch.setenv(PREDEPLOY_CREATE_SCHEMA_VAR, value)
        _put_on_neon(monkeypatch, new_database_app, POOLED_NEON_URL)

        result = new_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code != 0
        assert value not in result.output
        _assert_nothing_built(new_database_app)


@pytest.fixture
def postgres_database_app(monkeypatch, production_env, postgres_url):
    """A production app on its own new, empty PostgreSQL database.

    create-schema reads every schema of its database, so a scratch schema in a
    shared database can't isolate it, as it does the other PostgreSQL tests.
    Creating the database needs a role that may create one.
    """
    assert sa.make_url(postgres_url).host in LOCAL_HOSTS
    name = "create_schema_" + uuid4().hex[:12]
    admin = sa.create_engine(postgres_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        from raccoon.models.db import db

        url = sa.make_url(postgres_url).set(database=name)
        production_env("new.db", url=url.render_as_string(hide_password=False))
        app = _build_migration_step_app(monkeypatch)
        yield app
        with app.app_context():
            db.engine.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.mark.integration
class TestCreateSchemaOnPostgreSQL:
    """The same command on PostgreSQL, where schemas other than the default exist."""

    def test_builds_a_new_database_and_stamps_it_at_head(self, postgres_database_app, real_head):
        from raccoon.models.db import db

        result = postgres_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code == 0, result.output
        assert _revision(postgres_database_app) == real_head
        assert set(db.metadata.tables) <= _tables(postgres_database_app)

    def test_refuses_a_table_in_another_schema(self, postgres_database_app):
        from raccoon.models.db import db

        with postgres_database_app.app_context(), db.engine.begin() as conn:
            conn.execute(text("CREATE SCHEMA other_app"))
            conn.execute(text("CREATE TABLE other_app.notes (id integer)"))

        result = postgres_database_app.test_cli_runner().invoke(args=["create-schema"])

        assert result.exit_code != 0
        assert "other_app.notes" in result.output
        _assert_nothing_built(postgres_database_app)

    def test_a_refused_upgrade_leaves_the_database_buildable(
        self, postgres_database_app, real_head
    ):
        from raccoon.models.db import db

        runner = postgres_database_app.test_cli_runner()
        upgrade = runner.invoke(args=["db", "upgrade"])

        result = runner.invoke(args=["create-schema"])

        assert upgrade.exit_code == 1
        assert result.exit_code == 0, result.output
        assert _revision(postgres_database_app) == real_head
        assert set(db.metadata.tables) <= _tables(postgres_database_app)


@pytest.mark.integration
class TestUpgradeOverRowsOnPostgreSQL:
    """The chain upgraded from the schema before the identity revision, over a database that holds rows."""

    def test_the_upgrade_is_refused_and_rolled_back_whole(self, postgres_database_app, caplog):
        from raccoon.models.db import db
        from tests.models.test_rekey_to_workspace_schema import SNAPSHOT_REVISION, describe, snapshot_statements

        with postgres_database_app.app_context():
            with db.engine.begin() as conn:
                for statement in snapshot_statements("postgresql"):
                    conn.exec_driver_sql(statement)
                conn.execute(text(
                    "INSERT INTO users (spotify_id, login_count, is_active, created_at, updated_at) "
                    "VALUES ('alice', 0, true, now(), now())"
                ))
            _stamp(postgres_database_app, SNAPSHOT_REVISION)
            with db.engine.connect() as conn:
                before = describe(conn, "public")

        result = postgres_database_app.test_cli_runner().invoke(args=["db", "upgrade"])

        assert result.exit_code == 1
        assert "users has rows" in caplog.text and "flask create-schema" in caplog.text
        assert _revision(postgres_database_app) == SNAPSHOT_REVISION
        with postgres_database_app.app_context(), db.engine.connect() as conn:
            # The identity revision ran first in the same transaction: its tables are gone with it.
            assert describe(conn, "public") == before
            assert "workspaces" not in before
            assert conn.scalar(text("SELECT spotify_id FROM users")) == "alice"


def configure_development_database(monkeypatch, database_app):
    from config import DevConfig

    monkeypatch.setattr(DevConfig, "SQLALCHEMY_DATABASE_URI", database_app.config["SQLALCHEMY_DATABASE_URI"])
    monkeypatch.setattr(DevConfig, "REDIS_URL", "")
    monkeypatch.setattr(DevConfig, "SENTRY_DSN", "")
    monkeypatch.setattr(DevConfig, "SCHEDULER_ENABLED", False)
    monkeypatch.delenv(MIGRATION_STEP_VAR)


@pytest.mark.integration
@pytest.mark.parametrize("stamped_revision", [None, "a088c6ae8a9a", "b2c8a94e17f6"])
def test_postgres_development_refuses_legacy_bindings_before_serving(
    postgres_database_app, monkeypatch, stamped_revision,
):
    from raccoon import create_app
    from raccoon.models.db import db
    from tests.models.test_one_workspace_per_spotify_app_schema import REVISION, connection_row, seeded
    from tests.models.test_rekey_to_workspace_schema import upgrade

    with postgres_database_app.app_context(), db.engine.begin() as conn:
        tables = seeded(conn)
        upgrade(conn, REVISION)
        if stamped_revision == "b2c8a94e17f6":
            upgrade(conn, "7c24a910db3e")
            upgrade(conn, stamped_revision)
        apps = tables["spotify_connections"]
        conn.execute(apps.insert().values(connection_row(1)))
        old_row = conn.execute(sa.select(apps)).one()
    if stamped_revision:
        with postgres_database_app.app_context():
            _stamp(postgres_database_app, stamped_revision)
    configure_development_database(monkeypatch, postgres_database_app)
    guidance = "flask db upgrade" if stamped_revision else "new, empty PostgreSQL database.*flask create-schema"
    with pytest.raises(SchemaOutOfDateError, match=guidance):
        create_app("development")
    with postgres_database_app.app_context(), db.engine.connect() as conn:
        assert conn.execute(sa.select(apps)).one() == old_row
    assert _revision(postgres_database_app) == stamped_revision

    if stamped_revision:
        monkeypatch.setenv(MIGRATION_STEP_VAR, "1")
        result = create_app("development").test_cli_runner().invoke(args=["db", "upgrade"])
        assert result.exit_code == 0, result.output
        monkeypatch.delenv(MIGRATION_STEP_VAR)
        app = create_app("development")
        with app.app_context(), db.engine.connect() as conn:
            row = conn.execute(sa.select(apps)).one()
            assert row.client_id is None and row.workspace_id == old_row.workspace_id


class TestSQLiteIdentityUpgrades:
    @pytest.mark.parametrize("revision", ["430c4a295400", "a088c6ae8a9a"])
    def test_orphan_blocks_development_startup_and_upgrade_before_writes(
        self, new_database_app, monkeypatch, caplog, revision
    ):
        from raccoon import create_app
        from raccoon.models.db import db
        from tests.models.test_one_workspace_per_spotify_app_schema import connection_row
        from tests.models.test_require_google_sub_schema import DELETED, seeded, sqlite_data, upgrade

        with new_database_app.app_context(), db.engine.begin() as conn:
            tables = seeded(conn, second_subject="old-google-sub")
            upgrade(conn, "430c4a295400")
            if revision == "a088c6ae8a9a":
                upgrade(conn, revision)
            tables["spotify_connections"] = sa.Table("spotify_connections", sa.MetaData(), autoload_with=conn)
            conn.execute(tables["spotify_connections"].insert(), [connection_row(DELETED)])
            # Reproduce the rows the old SQLite migration left after deleting a subject-less user.
            conn.execute(tables["login_history"].delete().where(tables["login_history"].c.user_id == DELETED))
            conn.execute(tables["users"].delete().where(tables["users"].c.id == DELETED))
            before = sqlite_data(conn, tables)
        with new_database_app.app_context():
            _stamp(new_database_app, revision)

        configure_development_database(monkeypatch, new_database_app)
        with pytest.raises(SchemaOutOfDateError, match="workspace has no matching user.*new, empty SQLite file"):
            create_app("development")

        # The CLI can still construct the app. Its pending revision refuses too,
        # including at the intermediate version preceding the Spotify connection purge.
        monkeypatch.setenv(MIGRATION_STEP_VAR, "1")
        cli = create_app("development").test_cli_runner()
        result = cli.invoke(args=["db", "upgrade"])
        assert result.exit_code == 1
        assert "workspace has no matching user" in caplog.text
        assert _revision(new_database_app) == revision
        with new_database_app.app_context(), db.engine.connect() as conn:
            assert sqlite_data(conn, tables) == before

    def test_create_all_refuses_an_unstamped_legacy_app_binding_before_adding_tables(self, tmp_path):
        app = _bare_app(tmp_path)
        app.config["TESTING"] = True
        engine = sa.create_engine(app.config["SQLALCHEMY_DATABASE_URI"])
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql("CREATE TABLE spotify_connections (client_id TEXT NOT NULL)")
                connection.exec_driver_sql("INSERT INTO spotify_connections VALUES ('old-client')")
            guidance = "unstamped database.*new, empty SQLite file.*flask create-schema"
            with pytest.raises(SchemaOutOfDateError, match=guidance):
                _init_database(app)
            with engine.connect() as connection:
                assert sa.inspect(connection).get_table_names() == ["spotify_connections"]
                saved = connection.exec_driver_sql("SELECT client_id FROM spotify_connections").scalar_one()
                assert saved == "old-client"
        finally:
            engine.dispose()


class TestUpgradeNeverBuildsADatabase:
    """The base revision creates nothing, so a database joins the chain by stamp."""

    def test_upgrade_refuses_a_database_with_no_revision(self, new_database_app, caplog):
        from raccoon.models.db import db

        result = new_database_app.test_cli_runner().invoke(args=["db", "upgrade"])

        assert result.exit_code == 1
        assert "Refusing to upgrade a database that has no Alembic revision" in caplog.text
        assert _revision(new_database_app) is None
        assert not set(db.metadata.tables) & _tables(new_database_app)

    def test_a_refused_upgrade_leaves_the_database_buildable(
        self, new_database_app, real_head
    ):
        runner = new_database_app.test_cli_runner()
        runner.invoke(args=["db", "upgrade"])

        result = runner.invoke(args=["create-schema"])

        assert result.exit_code == 0, result.output
        assert _revision(new_database_app) == real_head

    def test_upgrade_at_head_changes_nothing(self, new_database_app, real_head):
        with new_database_app.app_context():
            _stamp(new_database_app, real_head)

        result = new_database_app.test_cli_runner().invoke(args=["db", "upgrade"])

        assert result.exit_code == 0, result.output
        assert _revision(new_database_app) == real_head


@pytest.mark.parametrize("stamped", [True, False])
def test_development_preserves_legacy_run_ids_until_explicit_upgrade(new_database_app, monkeypatch, stamped):
    from raccoon import create_app
    from raccoon.models.db import JobExecution, db
    from tests.workspaces import make_workspace

    runner = new_database_app.test_cli_runner()
    assert runner.invoke(args=["create-schema"]).exit_code == 0
    with new_database_app.app_context():
        workspace = make_workspace()
        run = JobExecution(workspace_id=workspace.id, status="success")
        db.session.add(run)
        db.session.commit()
        run_id = run.id
    result = runner.invoke(args=["db", "downgrade", "301000000001"])
    assert result.exit_code == 0, result.output
    with new_database_app.app_context(), db.engine.begin() as conn:
        if not stamped:
            conn.exec_driver_sql("DROP TABLE alembic_version")
        before = list(conn.connection.driver_connection.iterdump())
        assert not sa.inspect(conn).has_table("workspace_feed_events")
    configure_development_database(monkeypatch, new_database_app)
    guidance = ("flask db upgrade" if stamped else
                "Keep the original database.*new, empty SQLite file.*flask create-schema")
    with pytest.raises(SchemaOutOfDateError, match=guidance):
        create_app("development")
    with new_database_app.app_context(), db.engine.connect() as conn:
        assert list(conn.connection.driver_connection.iterdump()) == before

    if stamped:
        monkeypatch.setenv(MIGRATION_STEP_VAR, "1")
        result = create_app("development").test_cli_runner().invoke(args=["db", "upgrade"])
        assert result.exit_code == 0, result.output
        monkeypatch.delenv(MIGRATION_STEP_VAR)
        with create_app("development").app_context(), db.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT id, status FROM job_executions").one() == (run_id, "success")
            assert sa.inspect(conn).has_table("workspace_feed_events")


def test_fresh_unstamped_development_database_supports_stable_run_ids(new_database_app, monkeypatch):
    from raccoon import create_app
    from raccoon.models.db import db

    configure_development_database(monkeypatch, new_database_app)
    create_app("development")
    with create_app("development").app_context(), db.engine.connect() as conn:
        ddl = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name = 'job_executions'").scalar_one()
        assert "AUTOINCREMENT" in ddl.upper()
        assert sa.inspect(conn).has_table("workspace_feed_events")


@pytest.fixture(params=["new_database_app", pytest.param("postgres_database_app", marks=pytest.mark.integration)])
def consent_database_app(request):
    return request.getfixturevalue(request.param)


@pytest.mark.parametrize("stamped", [True, False])
def test_development_refuses_prior_consent_schema_before_creating_tables(consent_database_app, monkeypatch, stamped):
    from raccoon import create_app
    from raccoon.models.db import db
    from raccoon.services.activity_email import verified_sign_in
    from raccoon.services.user_service import UserService
    from tests.services.test_user_service import identity
    from tests.workspaces import make_workspace

    runner = consent_database_app.test_cli_runner()
    assert runner.invoke(args=["create-schema"]).exit_code == 0
    with consent_database_app.app_context():
        existing = make_workspace()
        subject, workspace_id = existing.user.google_sub, existing.id
        db.session.commit()
    previous = "302000000003"
    result = runner.invoke(args=["db", "downgrade", previous])
    assert result.exit_code == 0, result.output
    with consent_database_app.app_context(), db.engine.begin() as conn:
        if not stamped:
            conn.exec_driver_sql("DROP TABLE alembic_version")
        tables = set(sa.inspect(conn).get_table_names())
        target = "SQLite file" if conn.dialect.name == "sqlite" else "PostgreSQL database"
    configure_development_database(monkeypatch, consent_database_app)
    guidance = ("Activity email verification.*flask db upgrade" if stamped else
                f"unstamped database lacks Activity email verification.*new, empty {target}.*flask create-schema")
    with pytest.raises(SchemaOutOfDateError, match=guidance):
        create_app("development")
    with consent_database_app.app_context(), db.engine.connect() as conn:
        assert set(sa.inspect(conn).get_table_names()) == tables
        assert conn.exec_driver_sql("SELECT google_sub FROM users").scalar_one() == subject
        assert not any(c["name"] == "activity_email_claim_current" for c in sa.inspect(conn).get_columns("users"))
    assert _revision(consent_database_app) == (previous if stamped else None)

    if stamped:
        monkeypatch.setenv(MIGRATION_STEP_VAR, "1")
        result = create_app("development").test_cli_runner().invoke(args=["db", "upgrade"])
        assert result.exit_code == 0, result.output
        monkeypatch.delenv(MIGRATION_STEP_VAR)
        with create_app("development").app_context():
            person = UserService.sign_in_with_google(identity(
                sub=subject, email="verified@example.test", hosted_domain="example.test",
            ))
            assert person.workspace.id == workspace_id
            assert verified_sign_in(person.workspace.user) == "verified@example.test"


def test_fresh_development_database_accepts_first_verified_sign_in(consent_database_app, monkeypatch):
    from raccoon import create_app
    from raccoon.services.activity_email import verified_sign_in
    from raccoon.services.user_service import UserService
    from tests.services.test_user_service import identity

    configure_development_database(monkeypatch, consent_database_app)
    with create_app("development").app_context():
        result = UserService.sign_in_with_google(identity(email="new@example.test", hosted_domain="example.test"))
        assert result.is_new
        assert verified_sign_in(result.workspace.user) == "new@example.test"
