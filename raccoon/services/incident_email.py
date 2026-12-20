"""Dispatch durable operator alerts through the shared email adapter."""

from flask import current_app
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from raccoon.models.db import BlockingIncidentAlert, db
from raccoon.services.base import begin_sqlite_write
from raccoon.services.blocking_incidents import (
    ALERT_RETENTION,
    BlockingIncident,
    alert_queue_time,
    log_incident,
    prune_expired_alerts,
)
from raccoon.services.email_delivery import EmailMessage, get_email_transport
from raccoon.services.waitlist import normalize_email


def drain_incident_alerts(limit):
    """Try a bounded number of pending alerts and return counts by outcome."""
    counts = {"sent": 0, "unknown": 0}
    with Session(db.engine) as storage, storage.begin():
        prune_expired_alerts(storage, alert_queue_time(storage))

    recipient = normalize_email(current_app.config.get("BLOCKING_INCIDENT_OPERATOR_EMAIL"))
    if not recipient:
        return counts
    transport = get_email_transport()
    if transport is None:
        return counts

    for _ in range(limit):
        claimed = _claim()
        if claimed is None:
            break
        alert_id, incident = claimed
        message = EmailMessage(
            recipient=recipient,
            subject="raccoon.fm blocking incident",
            body=f"raccoon.fm recorded a blocking incident: {incident.value}.",
            delivery_id=f"blocking-incident-{alert_id}",
        )
        try:
            transport(message)
            with Session(db.engine) as storage, storage.begin():
                receipt_recorded = storage.execute(update(BlockingIncidentAlert).where(
                    BlockingIncidentAlert.id == alert_id,
                    BlockingIncidentAlert.state == "unknown",
                ).values(state="sent")).rowcount == 1
        except Exception:
            # The durable claim is already fenced, even if saving the receipt fails.
            receipt_recorded = False
        if receipt_recorded:
            counts["sent"] += 1
        else:
            counts["unknown"] += 1
            log_incident(incident, "delivery_unconfirmed", alert_id=alert_id)
    return counts


def _claim():
    with Session(db.engine) as storage, storage.begin():
        postgres = db.engine.dialect.name == "postgresql"
        if not postgres:
            begin_sqlite_write(storage)
        statement = select(BlockingIncidentAlert).where(
            BlockingIncidentAlert.state == "pending",
            BlockingIncidentAlert.incident_code.in_([incident.value for incident in BlockingIncident]),
            BlockingIncidentAlert.created_at > alert_queue_time(storage) - ALERT_RETENTION,
        ).order_by(BlockingIncidentAlert.id).limit(1)
        if postgres:
            statement = statement.with_for_update(skip_locked=True)
        row = storage.scalar(statement)
        if row is None:
            return None
        claim = row.id, BlockingIncident(row.incident_code)
        row.state = "unknown"
    return claim
