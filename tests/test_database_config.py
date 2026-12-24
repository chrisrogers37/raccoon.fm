"""Database URL compatibility with the PostgreSQL driver shipped by raccoon.fm."""

import runpy

import psycopg2
import pytest
from flask import Flask
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError

import config
from config import _resolve_database_url
from raccoon import _keep_existing_sqlite_database
from raccoon.models.db import db
from raccoon.services.blocking_incidents import _incident_postgres_engine
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.operations.wake import PostgresWakeListener
from raccoon.services.worker_scheduler import WorkerScheduler


@pytest.mark.parametrize("scheme", ["postgres", "postgresql"])
@pytest.mark.parametrize("source", ["environment", "fallback"])
def test_bare_postgres_constructs_engine_with_installed_driver(
    monkeypatch, scheme, source
):
    """Engine initialization must work without psycopg3 or a database connection."""
    url = f"{scheme}://fixture_user:fixture_password@db.example.test:5432/shuffify"
    if source == "environment":
        monkeypatch.setenv("DATABASE_URL", url)
        fallback = "sqlite:///:memory:"
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        fallback = url

    engine = create_engine(_resolve_database_url(fallback))
    try:
        assert engine.dialect.driver == "psycopg2"
        assert engine.dialect.dbapi is psycopg2
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("scheme", ["postgres", "postgresql"])
def test_bare_postgres_preserves_credentials_and_connection_options(
    monkeypatch, scheme
):
    suffix = (
        "fixture_user:p%40ss%2Fword@db.example.test:5432/shuffify"
        "?sslmode=require&options=-c%20statement_timeout%3D5000"
        "&application_name=shuffify%2Frecovery"
    )
    monkeypatch.setenv("DATABASE_URL", f"{scheme}://{suffix}")

    assert _resolve_database_url("sqlite:///:memory:") == (
        f"postgresql+psycopg2://{suffix}"
    )


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg2://fixture_user@db.example.test/shuffify",
        "postgresql+psycopg://fixture_user@db.example.test/shuffify",
        "postgresql+pg8000://fixture_user@db.example.test/shuffify",
        "sqlite:///:memory:",
        "sqlite:////tmp/shuffify-fixture.db",
        "",
    ],
)
def test_explicit_driver_sqlite_and_empty_urls_are_preserved(monkeypatch, url):
    monkeypatch.setenv("DATABASE_URL", url)

    assert _resolve_database_url("sqlite:///fallback.db") == url


@pytest.mark.parametrize(
    "fallback",
    [
        "sqlite:///:memory:",
        "sqlite:///shuffify_dev.db",
        "postgresql+psycopg2://fixture_user@db.example.test/shuffify",
    ],
)
def test_missing_database_url_preserves_non_bare_postgres_fallback(
    monkeypatch, fallback
):
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert _resolve_database_url(fallback) == fallback


def test_default_local_database_retains_the_existing_file(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    app = Flask(__name__, instance_path=str(tmp_path))
    name = "SQLALCHEMY_DATABASE_URI"
    app.config[name] = "sqlite:///raccoon_dev.db"
    _keep_existing_sqlite_database(app)
    assert app.config[name] == "sqlite:///raccoon_dev.db"

    (tmp_path / "shuffify_dev.db").touch()
    _keep_existing_sqlite_database(app)
    assert app.config[name] == "sqlite:///shuffify_dev.db"

    monkeypatch.setenv("DATABASE_URL", "sqlite:///raccoon_dev.db")
    app.config[name] = "sqlite:///raccoon_dev.db"
    _keep_existing_sqlite_database(app)
    assert app.config[name] == "sqlite:///raccoon_dev.db"


def _driver_settings(engine):
    """What the engine hands to the driver for a new connection. Nothing connects."""
    class Captured(Exception):
        pass

    def capture(_dialect, _record, _args, settings):
        raise Captured(settings)

    event.listen(engine, "do_connect", capture)
    with pytest.raises(Captured) as captured:
        engine.connect()
    return captured.value.args[0]


@pytest.mark.parametrize(("query", "mode"), [
    ("", "require"), ("?sslmode=disable", "require"), ("?sslmode=allow", "require"), ("?sslmode=prefer", "require"),
    ("?sslmode=require", "require"), ("?sslmode=verify-ca", "verify-ca"), ("?sslmode=verify-full", "verify-full"),
])
def test_every_production_connection_uses_tls_and_keeps_a_stricter_mode(monkeypatch, query, mode):
    url = "postgresql://user:p%40ss%2Fword@db.example.invalid/example"
    monkeypatch.setenv("DATABASE_URL", url + query)
    app = Flask("production-connections")
    app.config.from_object(runpy.run_path(config.__file__)["ProdConfig"])
    db.init_app(app)
    with app.app_context():
        repository = OperationRepository()
        listener = PostgresWakeListener(repository, lambda: None)
        connections = {
            "main": db.engine,
            "incident reporter": _incident_postgres_engine(db.engine),
            "operation locks": repository._target_lock_engine(),
            "listener": listener._engine,
            "scheduler lock": WorkerScheduler(app, repository)._engine,
        }
        settings = {name: _driver_settings(engine) for name, engine in connections.items()}
        listener.close()
    assert {name: used.get("sslmode") for name, used in settings.items()} == dict.fromkeys(connections, mode)
    assert {used["password"] for used in settings.values()} == {"p@ss/word"}


@pytest.mark.parametrize("modes", ["sslmode=verify_full", "sslmode=require&sslmode=verify-full"])
def test_a_misspelled_or_repeated_mode_is_left_for_the_driver_to_refuse(monkeypatch, modes):
    url = f"postgresql+psycopg2://user@db.example.invalid/example?{modes}"
    monkeypatch.setenv("DATABASE_URL", url)
    assert runpy.run_path(config.__file__)["ProdConfig"].SQLALCHEMY_DATABASE_URI == url
    with pytest.raises(OperationalError, match="invalid sslmode value"):
        create_engine(url).connect()
