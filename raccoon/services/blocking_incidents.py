"""Privacy-safe operator signals for user-blocking failures."""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from enum import Enum
from threading import Lock
from time import monotonic

from flask import current_app, has_app_context, has_request_context, request
from sqlalchemy import create_engine, delete, func, or_, select, text
from sqlalchemy.orm import Session

from raccoon.models.db import BlockingIncidentAlert, db
from raccoon.services.base import begin_sqlite_write
from raccoon.services.incident_postgres import PostgresReports, watch_postgres_io
from raccoon.services.operations.wake import direct_url

logger = logging.getLogger(__name__)
_EXTENSION = "blocking_incidents"
_DATABASE_WAIT_SECONDS = 2
_WINDOW_SECONDS = 900
ALERT_RETENTION = timedelta(days=30)
_PRUNE_LIMIT = 100
_REQUEST_INCIDENT = "shuffify.blocking_incident"
# Set on a 5xx answer to an expected, short-lived state, which the server failure hook then passes over.
_NOT_A_SERVER_FAILURE = "shuffify_not_a_server_failure"


class BlockingIncident(str, Enum):
    SERVER_FAILURE = "server_failure"
    SIGN_IN_UNAVAILABLE = "sign_in_unavailable"
    WAITLIST_UNAVAILABLE = "waitlist_unavailable"
    SPOTIFY_UNAVAILABLE = "spotify_unavailable"
    OPERATION_UNAVAILABLE = "operation_unavailable"
    OPERATION_OUTCOME_UNKNOWN = "operation_outcome_unknown"


def _incident_postgres_engine(engine):
    # PgBouncer can wait for a backend even after the client connection succeeds.
    url = direct_url(engine.url)
    settings = current_app.config.get("SQLALCHEMY_ENGINE_OPTIONS", {})
    connect_args = {**settings.get("connect_args", {}), "connect_timeout": _DATABASE_WAIT_SECONDS}
    if connect_args.get("sslmode") == "require" and url.query.get("sslmode") in {"verify-ca", "verify-full"}:
        # Production sets a TLS floor. Keep stricter certificate verification in the database URL.
        connect_args["sslmode"] = url.query["sslmode"]
    # Apply the limits at startup so they also cover the pool's first SQL and its pre-ping.
    options = connect_args.get("options", url.query.get("options", os.getenv("PGOPTIONS", "")))
    wait = f"{_DATABASE_WAIT_SECONDS}s"
    connect_args["options"] = f"{options} -c lock_timeout={wait} -c statement_timeout={wait}".strip()
    reporter_engine = create_engine(
        url, pool_size=1, max_overflow=0, pool_timeout=_DATABASE_WAIT_SECONDS,
        pool_recycle=settings.get("pool_recycle", -1),
        hide_parameters=True, execution_options=engine.get_execution_options(), connect_args=connect_args,
    )
    watch_postgres_io(reporter_engine, pre_ping=settings.get("pool_pre_ping", False))
    return reporter_engine


class _Reporter:
    def __init__(self):
        self.local_until = {}
        self.lock = Lock()
        self.postgres_engine = None
        self.postgres_reports = PostgresReports()

    def enqueue_engine(self):
        engine = db.engine
        if engine.dialect.name != "postgresql":
            return engine
        with self.lock:
            if self.postgres_engine is None:
                # Request teardown may still hold the last slot in the application pool.
                # One separate connection bounds concurrent alert work per process.
                self.postgres_engine = _incident_postgres_engine(engine)
            return self.postgres_engine

    def log_enqueue_failure(self, incident):
        with self.lock:
            now = monotonic()
            if now < self.local_until.get(incident, 0):
                return
            self.local_until[incident] = now + _WINDOW_SECONDS
        log_incident(incident, "enqueue_failed")

    def report(self, incident, *, request_finished=False):
        try:
            if request_finished and db.engine.dialect.name == "sqlite":
                # Finish Flask's scoped DB work before opening the alert transaction.
                # File SQLite allows one writer. In-memory SQLite shares the connection.
                db.session.remove()
            engine = self.enqueue_engine()
            if engine.dialect.name == "postgresql":
                queued = self.postgres_reports.run(_DATABASE_WAIT_SECONDS, _enqueue, incident, engine)
            else:
                queued = _enqueue(incident, engine)
            if queued:
                log_incident(incident, "queued")
        except Exception:
            # A failed or uncertain commit never changes the caller's outcome.
            # The next report checks durable state before making another intent.
            self.log_enqueue_failure(incident)


def _enqueue(incident, engine):
    postgres = engine.dialect.name == "postgresql"
    with Session(engine) as storage, storage.begin():
        if postgres:
            storage.execute(
                text("SELECT pg_advisory_xact_lock(12305, hashtext(:code))"),
                {"code": incident.value},
            )
        else:
            begin_sqlite_write(storage)
        now = alert_queue_time(storage)
        recent = storage.scalar(select(BlockingIncidentAlert.id).where(
            BlockingIncidentAlert.incident_code == incident.value,
            BlockingIncidentAlert.created_at > now - ALERT_RETENTION,
            or_(
                BlockingIncidentAlert.state == "pending",
                BlockingIncidentAlert.created_at > now - timedelta(seconds=_WINDOW_SECONDS),
            ),
        ).limit(1))
        if recent is not None:
            return False
        prune_expired_alerts(storage, now)
        storage.add(BlockingIncidentAlert(
            incident_code=incident.value, created_at=now, state="pending",
        ))
    return True


def alert_queue_time(storage):
    if storage.get_bind().dialect.name == "postgresql":
        return storage.scalar(select(func.clock_timestamp()))
    return datetime.now(timezone.utc)


def prune_expired_alerts(storage, now):
    """Delete a bounded page of expired intents, including unconfirmed receipts."""
    expired = select(BlockingIncidentAlert.id).where(
        BlockingIncidentAlert.created_at <= now - ALERT_RETENTION,
    ).order_by(BlockingIncidentAlert.id).limit(_PRUNE_LIMIT)
    if storage.get_bind().dialect.name == "postgresql":
        expired = expired.with_for_update(skip_locked=True)
    storage.execute(delete(BlockingIncidentAlert).where(
        BlockingIncidentAlert.id.in_(expired),
    ).execution_options(synchronize_session=False))


def log_incident(incident, outcome, *, alert_id=None):
    """Log a fixed incident code and outcome with optional queue row ID."""
    event = {"event": "blocking_incident", "incident_code": incident.value, "alert_outcome": outcome}
    if alert_id is not None:
        event["alert_id"] = alert_id
    logger.info(json.dumps(event))


def register_blocking_incidents(app):
    app.extensions[_EXTENSION] = _Reporter()
    app.after_request(_record_server_failure)
    app.teardown_request(_report_request_incident)


def report_blocking_incident(incident: BlockingIncident) -> None:
    """Record a known blocker from a request or worker with an app context."""
    if type(incident) is not BlockingIncident or not has_app_context():
        return
    reporter = current_app.extensions.get(_EXTENSION)
    if reporter is None:
        return
    if has_request_context():
        request.environ.setdefault(_REQUEST_INCIDENT, incident)
    else:
        reporter.report(incident)


def not_a_server_failure(response):
    """Mark ``response``, a 5xx answer to an expected, short-lived state, as no server failure."""
    setattr(response, _NOT_A_SERVER_FAILURE, True)
    return response


def _record_server_failure(response):
    if 500 <= response.status_code < 600 and not getattr(response, _NOT_A_SERVER_FAILURE, False):
        report_blocking_incident(BlockingIncident.SERVER_FAILURE)
    return response


def _report_request_incident(error):
    incident = request.environ.pop(_REQUEST_INCIDENT, None)
    if incident is None and error is not None:
        incident = BlockingIncident.SERVER_FAILURE
    if incident is not None:
        current_app.extensions[_EXTENSION].report(incident, request_finished=True)
