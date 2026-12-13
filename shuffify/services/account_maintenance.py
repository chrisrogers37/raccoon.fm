"""Run account housekeeping independently of browser sessions and routine schedules."""

import logging
import threading
from contextlib import contextmanager

from shuffify.models.db import db
from shuffify.services import agent_grants
from shuffify.services.blocking_incidents import BlockingIncident, report_blocking_incident
from shuffify.services.grant_probe import probe_one

logger = logging.getLogger(__name__)
TICK_SECONDS = 30
AGENT_HISTORY_BATCH_SIZE = 500


def _run_task(callback):
    try:
        return callback()
    except Exception as exc:
        db.session.rollback()
        # Provider and SQL exception messages can contain personal information.
        logger.warning("Account maintenance step failed (%s)", type(exc).__name__)
        report_blocking_incident(BlockingIncident.SERVER_FAILURE)


def _drain_agent_history():
    # Calls accumulate faster than closure candidates. Give history a separate bounded page and transaction.
    agent_grants.prune_history(db.session, AGENT_HISTORY_BATCH_SIZE)
    db.session.commit()


def advance(closure_cursor=0, grant_cursor=0):
    from shuffify.services.account_closure import maintain_page
    from shuffify.services.activity_deliveries import reconcile_activity_email
    from shuffify.services.routine_incidents import drain_routine_incidents

    result = _run_task(lambda: maintain_page(
        db.session, after_id=closure_cursor, grant_after_id=grant_cursor, limit=25,
    ))
    _run_task(_drain_agent_history)
    _run_task(probe_one)
    _run_task(drain_routine_incidents)
    _run_task(reconcile_activity_email)
    if result is None:
        return closure_cursor, grant_cursor
    return result["next_after_id"] or 0, result["next_grant_after_id"] or 0


@contextmanager
def account_maintenance(app):
    stop = threading.Event()

    def advance_accounts():
        cursors = (0, 0)
        while not stop.is_set():
            with app.app_context():
                cursors = advance(*cursors)
            stop.wait(TICK_SECONDS)

    def deliver_email():
        from shuffify.services.activity_deliveries import drain_activity_deliveries
        from shuffify.services.activity_email import drain_verification_emails
        from shuffify.services.incident_email import drain_incident_alerts
        from shuffify.services.invitations import dispatch

        while not stop.is_set():
            with app.app_context():
                _run_task(lambda: drain_incident_alerts(limit=5))
                _run_task(lambda: dispatch(limit=5))
                _run_task(lambda: drain_verification_emails(limit=5))
                _run_task(lambda: drain_activity_deliveries(limit=5))
            stop.wait(TICK_SECONDS)

    threads = [threading.Thread(target=advance_accounts, name="account-maintenance", daemon=True)]
    configured = app.config.get("EMAIL_TRANSPORT_BACKEND", "disabled") != "disabled"
    if configured or callable(app.config.get("EMAIL_TRANSPORT")):
        threads.append(threading.Thread(target=deliver_email, name="email-delivery", daemon=True))
    for thread in threads:
        thread.start()
    try:
        yield
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=20)
