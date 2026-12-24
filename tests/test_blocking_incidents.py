"""Durable, privacy-safe operator signals through the normal Flask hooks."""

import json
import logging
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from flask import Flask
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import BlockingIncidentAlert, db
from raccoon.services import blocking_incidents, google_oidc, waitlist
from raccoon.services.blocking_incidents import (
    BlockingIncident,
    register_blocking_incidents,
    report_blocking_incident,
)
from raccoon.spotify.exceptions import (
    SpotifyAPIError,
    SpotifyForbiddenError,
    SpotifyGrantRevoked,
    SpotifyPartialBatchError,
    SpotifyReadRejectedError,
    SpotifyReadTransientError,
    SpotifyWriteRejectedError,
    SpotifyWriteUnverifiedError,
)


def events(caplog):
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "raccoon.services.blocking_incidents"
    ]


def alerts(app):
    with app.app_context():
        return list(db.session.scalars(select(BlockingIncidentAlert).order_by(BlockingIncidentAlert.id)))


def test_anonymous_first_blocker_is_durable_and_grouped_across_reporter_instances(app, caplog):
    caplog.set_level(logging.INFO)
    app.add_url_rule("/public/<private>", view_func=lambda private: ("", 503))

    # Simulate loss of Redis and process-local grouping state. Reporting uses
    # only the DB, as it would for two app processes pointed at the same DB.
    app.config.pop("SESSION_REDIS", None)
    for _ in range(2):
        app.extensions["blocking_incidents"] = blocking_incidents._Reporter()
        response = app.test_client().get(
            "/public/private@example.test?token=secret", headers={"Authorization": "Bearer secret"}
        )
        assert response.status_code == 503

    assert [(row.incident_code, row.state) for row in alerts(app)] == [("server_failure", "pending")]
    assert events(caplog) == [{
        "event": "blocking_incident", "incident_code": "server_failure", "alert_outcome": "queued",
    }]

    with app.app_context():
        row = db.session.get(BlockingIncidentAlert, 1)
        row.created_at -= timedelta(minutes=15)
        row.state = "sent"
        db.session.commit()
    assert app.test_client().get("/public/another").status_code == 503
    assert len(alerts(app)) == 2


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.integration)])
def alert_database(tmp_path, request):
    if request.param == "sqlite":
        yield {"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'alerts.sqlite'}"}
        return

    url = request.getfixturevalue("postgres_url")
    schema = "incident_test_" + uuid4().hex
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        options = (
            {"execution_options": {"schema_translate_map": {None: schema}}}
            if request.param == "postgres_translated"
            else {"connect_args": {"options": f"-c search_path={schema}"}}
        )
        yield {"SQLALCHEMY_DATABASE_URI": url, "SQLALCHEMY_ENGINE_OPTIONS": options}
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        engine.dispose()


def test_concurrent_reporters_and_drainers_share_the_database(alert_database):
    from raccoon.services.incident_email import drain_incident_alerts

    apps = [Flask("first"), Flask("second")]
    received = []
    for app in apps:
        app.config.update(
            **alert_database,
            BLOCKING_INCIDENT_OPERATOR_EMAIL="operator@example.test",
            EMAIL_TRANSPORT=received.append,
        )
        db.init_app(app)
        register_blocking_incidents(app)
    with apps[0].app_context():
        BlockingIncidentAlert.__table__.create(db.engine)

    def report(app):
        with app.app_context():
            report_blocking_incident(BlockingIncident.SPOTIFY_UNAVAILABLE)

    def drain(app):
        with app.app_context():
            return drain_incident_alerts(1)

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(report, apps))
        counts = list(executor.map(drain, apps))

    assert sum(outcome["sent"] for outcome in counts) == 1
    assert len(received) == 1
    assert [(row.incident_code, row.state) for row in alerts(apps[0])] == [("spotify_unavailable", "sent")]


def test_worker_groups_only_recognized_signals_without_a_recipient(app, caplog):
    caplog.set_level(logging.INFO)
    with app.app_context():
        report_blocking_incident("private@example.test")
        report_blocking_incident(BlockingIncident.WAITLIST_UNAVAILABLE)
        report_blocking_incident(BlockingIncident.WAITLIST_UNAVAILABLE)

    assert [row.incident_code for row in alerts(app)] == ["waitlist_unavailable"]
    assert events(caplog) == [{
        "event": "blocking_incident", "incident_code": "waitlist_unavailable", "alert_outcome": "queued",
    }]


def test_explicit_signal_from_non_5xx_sign_in(app, caplog):
    caplog.set_level(logging.INFO)
    app.config.update(GOOGLE_CLIENT_ID="")
    client = app.test_client()
    assert client.get("/login").status_code == 302
    assert alerts(app) == []
    assert client.get("/login?legal_consent=1").status_code == 302
    assert [row.incident_code for row in alerts(app)] == ["sign_in_unavailable"]
    assert [event["incident_code"] for event in events(caplog)] == ["sign_in_unavailable"]


@pytest.mark.parametrize("provider_unavailable", [False, True])
def test_google_callback_distinguishes_refusal_from_outage(app, monkeypatch, provider_unavailable):
    client = app.test_client()
    with client.session_transaction() as session:
        session["google_state"] = "valid"

    def exchange(**kwargs):
        raise google_oidc.GoogleSignInRefused("exchange_failed", provider_unavailable=provider_unavailable)

    monkeypatch.setattr(google_oidc, "exchange_code", exchange)
    response = client.get("/auth/google/callback?state=valid&code=synthetic")
    assert response.status_code == 302
    assert [row.incident_code for row in alerts(app)] == (
        ["sign_in_unavailable"] if provider_unavailable else []
    )


def test_anonymous_waitlist_failure_is_grouped_under_its_explicit_code(app, monkeypatch):
    def unavailable(email):
        raise SQLAlchemyError("simulated waitlist write failure")

    monkeypatch.setattr(waitlist, "join", unavailable)
    client = app.test_client()
    for _ in range(2):
        assert client.post("/api/waitlist", json={"email": "private@example.test"}).status_code == 503
    assert [row.incident_code for row in alerts(app)] == ["waitlist_unavailable"]


def test_enqueue_failure_preserves_response_and_can_recover(app, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    app.add_url_rule("/public", view_func=lambda: ("", 503))

    def unavailable(incident, engine):
        raise SQLAlchemyError("private database details")

    client = app.test_client()
    with monkeypatch.context() as patch:
        patch.setattr(blocking_incidents, "_enqueue", unavailable)
        for _ in range(2):
            assert client.get("/public").status_code == 503
    assert alerts(app) == []
    assert client.get("/public").status_code == 503
    assert len(alerts(app)) == 1
    assert [event["alert_outcome"] for event in events(caplog)] == ["enqueue_failed", "queued"]
    assert "private database details" not in caplog.text


def test_app_factory_observes_normalized_public_api_failure(app, caplog):
    caplog.set_level(logging.INFO)
    app.add_url_rule("/api/public/<private>", view_func=lambda private: "unexpected body")
    response = app.test_client().get("/api/public/private@example.test")
    assert response.status_code == 500
    assert response.json["success"] is False
    assert [event["incident_code"] for event in events(caplog)] == ["server_failure"]


def test_app_factory_records_no_incident_for_a_busy_workspace(app, caplog):
    from raccoon.spotify.dispatch_guard import SpotifyDispatchBusy

    caplog.set_level(logging.INFO)

    def busy():
        raise SpotifyDispatchBusy(retry_after=10)

    app.add_url_rule("/api/busy", view_func=busy)
    app.add_url_rule("/api/down", view_func=lambda: ("", 503))
    client = app.test_client()

    response = client.get("/api/busy")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "10"
    assert response.json["message"] == "Your workspace is busy right now. Please try again in a moment."
    assert events(caplog) == []

    # Any other 5xx answer is still a server failure.
    assert client.get("/api/down").status_code == 503
    assert [event["incident_code"] for event in events(caplog)] == ["server_failure"]


def test_pending_alerts_use_shared_email_adapter_and_ambiguous_sends_stay_fenced(app, caplog):
    caplog.set_level(logging.INFO)
    with app.app_context():
        report_blocking_incident(BlockingIncident.WAITLIST_UNAVAILABLE)
        report_blocking_incident(BlockingIncident.SIGN_IN_UNAVAILABLE)
    received = []

    def transport(message):
        received.append(message)
        if "waitlist_unavailable" in message.body:
            raise RuntimeError("provider response contained sensitive@example.test")

    runner = app.test_cli_runner()
    app.config["EMAIL_TRANSPORT"] = transport
    disabled = runner.invoke(args=["drain-incident-alerts"])
    assert disabled.exit_code == 0, disabled.exception
    assert received == []
    assert [row.state for row in alerts(app)] == ["pending", "pending"]

    app.config.update(
        BLOCKING_INCIDENT_OPERATOR_EMAIL="operator@example.test",
        WAITLIST_OPERATOR_EMAIL="operator@example.test",
    )
    response = app.test_client().post("/api/waitlist", json={"email": "applicant@example.test"})
    assert response.status_code == 202
    waitlist_dispatch = runner.invoke(args=["waitlist", "dispatch"])
    assert waitlist_dispatch.exit_code == 0, waitlist_dispatch.exception
    assert "sent=1" in waitlist_dispatch.output
    [waitlist_message] = received
    assert waitlist_message.recipient == "operator@example.test"
    assert "applicant@example.test" not in waitlist_message.body

    for counts in ({"sent": 1, "unknown": 1}, {"sent": 0, "unknown": 0}):
        result = runner.invoke(args=["drain-incident-alerts"])
        assert result.exit_code == 0, result.exception
        assert json.loads(result.output) == counts

    from raccoon.services.email_delivery import EmailMessage

    assert received[1:] == [
        EmailMessage(
            recipient="operator@example.test", subject="raccoon.fm blocking incident",
            body=f"raccoon.fm recorded a blocking incident: {code}.", delivery_id=f"blocking-incident-{index}",
        )
        for index, code in enumerate(("waitlist_unavailable", "sign_in_unavailable"), start=1)
    ]
    assert [row.state for row in alerts(app)] == ["unknown", "sent"]
    assert "sensitive@example.test" not in caplog.text


def test_waiting_alert_groups_retries_until_it_can_be_delivered(app):
    with app.app_context():
        report_blocking_incident(BlockingIncident.WAITLIST_UNAVAILABLE)
        row = db.session.get(BlockingIncidentAlert, 1)
        row.created_at -= timedelta(minutes=16)
        db.session.commit()
        report_blocking_incident(BlockingIncident.WAITLIST_UNAVAILABLE)
    assert [(row.id, row.state) for row in alerts(app)] == [(1, "pending")]


def test_drain_expires_old_alerts_and_can_pass_a_code_from_a_newer_release(alert_database):
    from raccoon.services.incident_email import drain_incident_alerts

    received = []
    app = Flask("incident-retention")
    app.config.update(
        **alert_database,
        BLOCKING_INCIDENT_OPERATOR_EMAIL="operator@example.test",
        EMAIL_TRANSPORT=received.append,
    )
    db.init_app(app)
    with app.app_context():
        BlockingIncidentAlert.__table__.create(db.engine)
        now = datetime.now(timezone.utc)
        db.session.add_all(
            BlockingIncidentAlert(incident_code="server_failure", created_at=now - timedelta(days=31), state=state)
            for state in ("pending", "unknown", "sent")
        )
        db.session.add_all([
            BlockingIncidentAlert(incident_code="future_code", created_at=now, state="pending"),
            BlockingIncidentAlert(incident_code="spotify_unavailable", created_at=now, state="pending"),
        ])
        db.session.commit()
        assert drain_incident_alerts(5) == {"sent": 1, "unknown": 0}

    assert [(row.incident_code, row.state) for row in alerts(app)] == [
        ("future_code", "pending"), ("spotify_unavailable", "sent"),
    ]
    assert [mail.delivery_id for mail in received] == ["blocking-incident-5"]


def test_request_alert_never_commits_unfinished_sqlite_work(app):
    from raccoon.models.db import User

    def fail_after_flush():
        db.session.add(User(google_sub="synthetic-uncommitted-user"))
        db.session.flush()
        return "", 503

    app.add_url_rule("/pending-write", view_func=fail_after_flush)
    assert app.test_client().get("/pending-write").status_code == 503
    assert [row.incident_code for row in alerts(app)] == ["server_failure"]
    with app.app_context():
        assert db.session.scalar(select(User.id)) is None


def test_internal_server_failure_does_not_log_request_or_exception_text(app, caplog):
    def fail(private):
        raise RuntimeError("private payload synthetic-playlist-content")

    app.add_url_rule("/public/<private>", view_func=fail)
    assert app.test_client().get("/public/private-path?code=synthetic-code").status_code == 500
    assert [row.incident_code for row in alerts(app)] == ["server_failure"]
    assert all(value not in caplog.text for value in ("private-path", "synthetic-code", "synthetic-playlist-content"))


def test_spotify_request_reports_fresh_provider_refusal_but_not_expected_disconnect(auth_client, monkeypatch):
    from raccoon.spotify.exceptions import SpotifyAppRejected, SpotifyGrantRevoked

    app = auth_client.application

    def reject(*args, **kwargs):
        raise failure

    monkeypatch.setattr("raccoon.routes.AuthService.get_authenticated_api", reject)
    failure = SpotifyGrantRevoked("synthetic revoked grant")
    response = auth_client.get("/api/user-playlists")
    assert response.status_code == 401
    assert response.json["error_code"] == "spotify_not_connected"
    assert alerts(app) == []

    failure = SpotifyAppRejected("synthetic invalid client")
    response = auth_client.get("/api/user-playlists")
    assert response.status_code == 401
    assert response.json["error_code"] == "spotify_app_broken"
    assert [row.incident_code for row in alerts(app)] == ["spotify_unavailable"]


def caused_by(error, cause):
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(("refusal", "status", "level"), [
    (SpotifyForbiddenError("API error 403: synthetic"), 403, logging.INFO),
    (SpotifyReadRejectedError("API error 400: synthetic"), 400, logging.WARNING),
    (SpotifyWriteRejectedError("API error 400: synthetic"), 400, logging.WARNING),
], ids=["forbidden", "read-rejected", "write-rejected"])
def test_a_request_spotify_refuses_is_answered_as_a_refusal_without_an_alert(
    app, raccoon_logs, refusal, status, level
):
    def refuse():
        raise refusal

    app.add_url_rule("/api/synthetic-refusal", view_func=refuse)
    response = app.test_client().get("/api/synthetic-refusal")
    assert response.status_code == status
    assert response.json["message"] == "Spotify refused this request."
    assert alerts(app) == []
    levels = [
        record.levelno for record in raccoon_logs.records
        if record.getMessage().startswith("Spotify refused the request")
    ]
    assert levels == [level]


@pytest.mark.parametrize("failure", [
    SpotifyReadTransientError("Server error 503 after 5 attempts"),
    caused_by(
        SpotifyWriteUnverifiedError("Spotify write lost its response; its outcome is unverified"),
        SpotifyGrantRevoked("synthetic withdrawn grant"),
    ),
    caused_by(
        SpotifyAPIError("The Spotify request failed."),
        SpotifyPartialBatchError(
            "playlist", "add", 1, 2, ["written"], ["remaining"], cause=SpotifyGrantRevoked("synthetic withdrawn grant"),
        ),
    ),
    SpotifyAPIError("synthetic unexpected failure"),
], ids=["server-error", "unverified-write", "partial-write-withdrawn-grant", "other"])
def test_any_other_spotify_failure_still_raises_the_spotify_alert(app, failure):
    def fail():
        raise failure

    app.add_url_rule("/api/synthetic-failure", view_func=fail)
    assert app.test_client().get("/api/synthetic-failure").status_code == 500
    assert [row.incident_code for row in alerts(app)] == ["spotify_unavailable"]


@pytest.mark.parametrize(
    "alert_database", [pytest.param("postgres", marks=pytest.mark.integration)], indirect=True,
)
@pytest.mark.parametrize("delay", ["kept_lock", "slow_statement"])
def test_a_report_gives_up_when_the_database_keeps_it_waiting(alert_database, monkeypatch, caplog, delay):
    caplog.set_level(logging.INFO)
    app = Flask("incident-wait")
    app.config.update(**alert_database)
    db.init_app(app)
    register_blocking_incidents(app)
    with app.app_context():
        BlockingIncidentAlert.__table__.create(db.engine)
        holder = db.engine.connect()
    if delay == "kept_lock":
        # Another report of the same code keeps the lock until its transaction ends.
        holder.execute(text("SELECT pg_advisory_xact_lock(12305, hashtext('spotify_unavailable'))"))
    else:
        monkeypatch.setattr(
            blocking_incidents, "prune_expired_alerts",
            lambda storage, now: storage.execute(text("SELECT pg_sleep(30)")),
        )

    def report():
        with app.app_context():
            report_blocking_incident(BlockingIncident.SPOTIFY_UNAVAILABLE)

    reporter = threading.Thread(target=report)
    started = time.monotonic()
    reporter.start()
    try:
        reporter.join(timeout=10)
        waited = time.monotonic() - started
        assert not reporter.is_alive()
    finally:
        holder.rollback()
        holder.close()
        reporter.join()
    assert waited > 1.5
    assert [event["alert_outcome"] for event in events(caplog)] == ["enqueue_failed"]
    assert alerts(app) == []


@pytest.mark.parametrize(
    "alert_database", [pytest.param("postgres_translated", marks=pytest.mark.integration)], indirect=True,
)
def test_report_can_enqueue_with_every_request_connection_checked_out(alert_database):
    app = Flask("incident-isolation")
    app.config.update(**alert_database)
    app.config["SQLALCHEMY_ENGINE_OPTIONS"].update(pool_size=1, max_overflow=0, pool_timeout=3)
    db.init_app(app)
    register_blocking_incidents(app)
    with app.app_context():
        BlockingIncidentAlert.__table__.create(db.engine)
        with db.engine.connect():
            report_blocking_incident(BlockingIncident.SERVER_FAILURE)
    assert [row.incident_code for row in alerts(app)] == ["server_failure"]


@pytest.mark.parametrize(
    "alert_database", [pytest.param("postgres", marks=pytest.mark.integration)], indirect=True,
)
def test_report_bounds_checkout_when_another_incident_uses_the_alert_connection(alert_database, caplog):
    app = Flask("incident-checkout")
    app.config.update(**alert_database)
    db.init_app(app)
    register_blocking_incidents(app)
    caplog.set_level(logging.INFO)
    with app.app_context():
        BlockingIncidentAlert.__table__.create(db.engine)
        reporter = app.extensions["blocking_incidents"]
        with reporter.enqueue_engine().connect():
            started = time.monotonic()
            report_blocking_incident(BlockingIncident.SERVER_FAILURE)
            waited = time.monotonic() - started
        assert 1.5 <= waited < 6
        assert [event["alert_outcome"] for event in events(caplog)] == ["enqueue_failed"]
        assert alerts(app) == []
        report_blocking_incident(BlockingIncident.SERVER_FAILURE)
    assert [row.incident_code for row in alerts(app)] == ["server_failure"]


@pytest.mark.parametrize(("url_mode", "effective_mode"), [
    ("prefer", "require"), ("verify-ca", "verify-ca"), ("verify-full", "verify-full"),
])
def test_incident_connection_uses_the_direct_neon_endpoint_and_preserves_tls(url_mode, effective_mode):
    app = Flask("incident-neon")
    app.config.update(
        SQLALCHEMY_DATABASE_URI=(
            "postgresql+psycopg2://fixture@ep-example-pooler.us-east-2.aws.neon.tech/fixture"
            f"?sslmode={url_mode}&sslrootcert=fixture.pem&channel_binding=require"
        ),
        SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"sslmode": "require"}},
    )
    db.init_app(app)
    register_blocking_incidents(app)
    with app.app_context():
        engine = app.extensions["blocking_incidents"].enqueue_engine()

        class CapturedConnection(Exception):
            pass

        @event.listens_for(engine, "do_connect")
        def capture(dialect, record, args, kwargs):
            assert kwargs["host"] == "ep-example.us-east-2.aws.neon.tech"
            assert kwargs["sslmode"] == effective_mode
            assert kwargs["sslrootcert"] == "fixture.pem"
            assert kwargs["channel_binding"] == "require"
            assert kwargs["connect_timeout"] == 2
            raise CapturedConnection

        with pytest.raises(CapturedConnection):
            engine.connect()
        assert db.engine.url.host == "ep-example-pooler.us-east-2.aws.neon.tech"


@pytest.mark.parametrize(
    "alert_database", [pytest.param("postgres", marks=pytest.mark.integration)], indirect=True,
)
@pytest.mark.parametrize("idle_connection", ["terminated", "slow_ping"])
def test_incident_report_replaces_a_dead_connection_and_bounds_its_pre_ping(
    alert_database, monkeypatch, caplog, idle_connection,
):
    app = Flask("incident-pre-ping")
    app.config.update(**alert_database)
    app.config["SQLALCHEMY_ENGINE_OPTIONS"]["pool_pre_ping"] = True
    db.init_app(app)
    register_blocking_incidents(app)
    caplog.set_level(logging.INFO)
    with app.app_context():
        BlockingIncidentAlert.__table__.create(db.engine)
        engine = app.extensions["blocking_incidents"].enqueue_engine()
        with engine.connect() as connection:
            pid = connection.scalar(text("SELECT pg_backend_pid()"))
        if idle_connection == "terminated":
            with db.engine.connect() as admin:
                assert admin.scalar(text("SELECT pg_terminate_backend(:pid, 2000)"), {"pid": pid})
        else:
            monkeypatch.setattr(engine.dialect, "_dialect_specific_select_one", "SELECT pg_sleep(8)")

        started = time.monotonic()
        report_blocking_incident(BlockingIncident.SERVER_FAILURE)
        waited = time.monotonic() - started
    if idle_connection == "terminated":
        assert [row.incident_code for row in alerts(app)] == ["server_failure"]
        assert [event["alert_outcome"] for event in events(caplog)] == ["queued"]
    else:
        assert 1.5 <= waited < 6
        assert alerts(app) == []
        assert [event["alert_outcome"] for event in events(caplog)] == ["enqueue_failed"]


@pytest.mark.parametrize(
    "alert_database", [pytest.param("postgres", marks=pytest.mark.integration)], indirect=True,
)
@pytest.mark.parametrize("stall", ["pre_ping", "commit"])
def test_report_abandons_a_lost_reply_and_recovers_without_duplicate_work(alert_database, caplog, stall):
    from sqlalchemy.engine import make_url

    from tests.incident_proxy import withholding_postgres_replies

    caplog.set_level(logging.INFO)
    observer = Flask("incident-durable-state")
    observer.config.update(**alert_database)
    db.init_app(observer)
    with observer.app_context():
        BlockingIncidentAlert.__table__.create(db.engine)
    direct = make_url(alert_database["SQLALCHEMY_DATABASE_URI"])
    app = Flask("incident-missing-reply")
    with withholding_postgres_replies(direct) as (url, withhold, discarded), app.app_context():
        app.config.update(**alert_database)
        app.config["SQLALCHEMY_DATABASE_URI"] = url
        app.config["SQLALCHEMY_ENGINE_OPTIONS"]["pool_pre_ping"] = True
        db.init_app(app)
        register_blocking_incidents(app)
        engine = app.extensions["blocking_incidents"].enqueue_engine()
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT 1")) == 1
        if stall == "pre_ping":
            withhold.set()
        else:
            event.listen(engine, "commit", lambda connection: withhold.set(), once=True)

        def report():
            started = time.monotonic()
            with app.app_context():
                report_blocking_incident(BlockingIncident.SERVER_FAILURE)
            return time.monotonic() - started

        with ThreadPoolExecutor(max_workers=5) as callers:
            pending = [callers.submit(report)]
            assert discarded.wait(timeout=10)
            assert sum(t.name == "incident-postgres" for t in threading.enumerate()) == 1
            pending.extend(callers.submit(report) for _ in range(4))
            durations = [call.result(timeout=10) for call in pending]
        assert 1.5 <= max(durations) < 4
        assert [e["alert_outcome"] for e in events(caplog)] == ["enqueue_failed"]
        assert [r.incident_code for r in alerts(observer)] == (["server_failure"] if stall == "commit" else [])

        # A bounded caller may return just before the driver finishes invalidating its interrupted socket.
        limit = time.monotonic() + 10
        while any(t.name == "incident-postgres" for t in threading.enumerate()) and time.monotonic() < limit:
            time.sleep(0.01)
        assert not any(t.name == "incident-postgres" for t in threading.enumerate())
        assert engine.pool.checkedout() == 0
        withhold.clear()
        report()
        assert [r.incident_code for r in alerts(observer)] == ["server_failure"]
        assert [e["alert_outcome"] for e in events(caplog)] == (
            ["enqueue_failed", "queued"] if stall == "pre_ping" else ["enqueue_failed"]
        )
        engine.dispose()


def test_report_bounds_a_postgres_connection_that_accepts_tcp_but_never_replies(caplog):
    caplog.set_level(logging.INFO)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        app = Flask("incident-connect")
        app.config.update(
            SQLALCHEMY_DATABASE_URI=f"postgresql+psycopg2://fixture@127.0.0.1:{listener.getsockname()[1]}/fixture",
        )
        db.init_app(app)
        register_blocking_incidents(app)

        def report():
            with app.app_context():
                report_blocking_incident(BlockingIncident.SERVER_FAILURE)

        reporter = threading.Thread(target=report)
        started = time.monotonic()
        reporter.start()
        listener.settimeout(10)
        conn, _ = listener.accept()
        with conn:
            reporter.join(timeout=6)
            finished = not reporter.is_alive()
        reporter.join(timeout=6)
    assert finished
    assert time.monotonic() - started >= 1
    assert [event["alert_outcome"] for event in events(caplog)] == ["enqueue_failed"]


def test_successful_send_with_failed_receipt_write_is_not_replayed(app, caplog):
    from sqlalchemy import event

    from raccoon.services.incident_email import drain_incident_alerts

    received = []

    def transport(message):
        assert [row.state for row in alerts(app)] == ["unknown"]
        received.append(message)

    def fail_receipt(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE blocking_incident_alerts") and "sent" in parameters:
            raise SQLAlchemyError("synthetic private receipt details")

    caplog.set_level(logging.INFO)
    app.config.update(
        BLOCKING_INCIDENT_OPERATOR_EMAIL="operator@example.test",
        EMAIL_TRANSPORT=transport,
    )
    with app.app_context():
        report_blocking_incident(BlockingIncident.SERVER_FAILURE)
        engine = db.engine
        event.listen(engine, "before_cursor_execute", fail_receipt)
        try:
            assert drain_incident_alerts(1) == {"sent": 0, "unknown": 1}
        finally:
            event.remove(engine, "before_cursor_execute", fail_receipt)
        assert drain_incident_alerts(1) == {"sent": 0, "unknown": 0}

    assert [row.state for row in alerts(app)] == ["unknown"]
    assert len(received) == 1
    assert events(caplog)[-1] == {
        "event": "blocking_incident", "incident_code": "server_failure",
        "alert_outcome": "delivery_unconfirmed", "alert_id": 1,
    }
    assert "synthetic private receipt details" not in caplog.text
