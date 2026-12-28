"""Committed feed evidence, dispatch fences and reception uncertainty for owner mail."""

import smtplib
from datetime import timedelta

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import or_, select

from raccoon.enums import BrokenReason
from raccoon.models.activity_email import ActivityEmailDelivery as Delivery
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.activity_feed import project_source
from raccoon.models.db import ActivityLog, BlockingIncidentAlert, JobExecution, Workspace, db
from raccoon.models.routine_graph import RoutineGraph
from raccoon.services import activity_deliveries as delivery
from raccoon.services import activity_email as consent
from raccoon.services.connection_incidents import record_break
from raccoon.services.email_delivery import (
    EmailAcceptance,
    EmailTransportError,
    PermanentEmailRefusal,
    TransientEmailRefusal,
)
from raccoon.services.execution_result_service import SCHEDULE_SKIP_REASONS
from raccoon.services.workspace_control import cancel_queued, withdraw_workspace
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_routine_incidents import DAY, MON, accepted, drain, events, finish, make_schedule, skip
from tests.services.test_scheduler_state_lock import threaded_app as threaded_app
from tests.workspaces import make_workspace


class Sink:
    def __init__(self):
        self.messages = []
        self.reply = EmailAcceptance("smtp")

    def __call__(self, message):
        self.messages.append(message)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def enroll(workspace, kind="shuffle", *, at=MON - timedelta(days=10)):
    user = workspace.user
    user.email = "owner@example.test"
    user.email_verified = user.activity_email_claim_current = True
    consent.set_preference(db.session, workspace.id, kind, True, at)
    db.session.commit()


def record(owner, *, at=None):
    source = ActivityLog(workspace_id=owner, activity_type="shuffle", description="Recorded shuffle.",
                         playlist_name="Sunday mix", created_at=at or delivery.utcnow())
    db.session.add(source)
    db.session.commit()
    return source


@pytest.fixture
def enabled(db_app, monkeypatch):
    sink = Sink()
    monkeypatch.setitem(db_app.config, "EMAIL_TRANSPORT", sink)
    with db_app.app_context():
        yield sink


def rows():
    db.session.expire_all()
    return list(db.session.scalars(select(Delivery).order_by(Delivery.id)))


def settle():
    db.session.commit()
    drain()
    delivery.reconcile_activity_email()


def run_mail(schedule, *outcomes):
    """Settle one scheduled run a day and return the runs.

    ("by hand", outcome) is a run started by hand between two days, a skip code a run that never started, "review" one
    whose saved history could not be confirmed, "gate" one that a closed Drip gate ended and "late gate" the same after
    a Collect that added songs.
    """
    runs = []
    for outcome in outcomes:
        manual = isinstance(outcome, tuple)
        timed = or_(JobExecution.scheduled_for.is_not(None), JobExecution.kind.is_(None))
        day = schedule.executions.filter(timed).count()
        if outcome in SCHEDULE_SKIP_REASONS:
            runs.append(skip(db.session, schedule, day, outcome, metadata={"triggered_by": "scheduler"}))
        else:
            run = accepted(db.session, schedule, day - 0.5 if manual else day, manual=manual)
            ended = outcome[1] if manual else {"review": "partial", "gate": "unchanged",
                                                    "late gate": "partial"}.get(outcome, outcome)
            run = finish(db.session, run, ended)
            run.state = "needs_attention" if outcome == "review" else run.state
            run.status = "skipped" if outcome in ("gate", "late gate") else run.status
            runs.append(run)
        settle()
    return runs


def mailed_runs():
    return [db.session.get(Event, row.event_id).execution_id for row in rows()]


def test_feed_reconciliation_preserves_event_identity_and_scope(enabled):
    owner = make_workspace()
    other = make_workspace("second")
    enroll(owner)
    record(other.id)
    record(owner.id, at=MON - timedelta(days=15))
    source = record(owner.id)
    assert delivery.reconcile_activity_email() == 1
    row, = rows()
    root = db.session.get(Event, row.event_id)
    assert root.activity_id == source.id and row.workspace_id == owner.id
    assert row.state == "pending" and "owner@" not in str(row.__dict__)
    assert delivery.drain_activity_deliveries()["accepted"] == 1
    assert enabled.messages[0].recipient == "owner@example.test"
    assert f"https://raccoon.fm/activity#entry-{root.id}" in enabled.messages[0].body
    assert project_source(db.session.connection(), source, historical=False) == 0
    db.session.commit()
    assert delivery.reconcile_activity_email() == 0
    assert sum(delivery.drain_activity_deliveries().values()) == 0
    assert rows()[0].attempts == 1 and JobExecution.query.count() == 0


def test_historical_and_disabled_captures_never_send(enabled, monkeypatch, db_app):
    owner = make_workspace()
    enroll(owner)
    with monkeypatch.context() as m:
        m.delitem(db_app.config, "EMAIL_TRANSPORT")
        record(owner.id)
    source = record(owner.id)
    Event.query.filter_by(activity_id=source.id).delete()
    assert project_source(db.session.connection(), source, historical=True) == 1
    db.session.commit()
    assert delivery.reconcile_activity_email() == 0 and rows() == []


@pytest.mark.parametrize("reason", ["opt_out", "replace", "withdraw", "content", "transport", "pause"])
def test_pending_eligibility_changes_cancel_without_submission(enabled, reason, db_app, monkeypatch):
    owner = make_workspace()
    enroll(owner)
    source = record(owner.id)
    assert delivery.reconcile_activity_email() == 1
    now = delivery.utcnow()
    if reason == "opt_out":
        consent.set_preference(db.session, owner.id, "shuffle", False, now)
        consent.set_preference(db.session, owner.id, "shuffle", True, now)
    elif reason == "replace":
        consent.request_replacement(db.session, owner.id, "new@example.test", now)
        consent.change_recipient(db.session, owner.id, "cancel", None, now)
    elif reason == "withdraw":
        withdraw_workspace(db.session, owner.id)
    elif reason == "content":
        source.playlist_name = "Changed name"
    elif reason == "transport":
        monkeypatch.setitem(db_app.config, "EMAIL_TRANSPORT_BACKEND", "smtp")
        monkeypatch.setitem(db_app.config, "EMAIL_SMTP_HOST", "different-host")
    else:
        monkeypatch.delitem(db_app.config, "EMAIL_TRANSPORT")
    db.session.commit()
    delivery.reconcile_activity_email()
    delivery.drain_activity_deliveries()
    row, = rows()
    assert row.state == "canceled" and not enabled.messages


def test_definitive_transient_refusals_have_a_budget_and_stable_request(enabled, monkeypatch):
    owner = make_workspace()
    enroll(owner)
    record(owner.id)
    assert delivery.reconcile_activity_email() == 1
    enabled.reply = TransientEmailRefusal("temporary")
    now = delivery.utcnow()
    monkeypatch.setattr(delivery, "utcnow", lambda: now)
    for state in ("retryable", "retryable", "refused"):
        assert delivery.drain_activity_deliveries()[state] == 1
        now += timedelta(minutes=3)
    assert sum(delivery.drain_activity_deliveries().values()) == 0
    row, = rows()
    assert row.state == "refused" and row.attempts == 3
    assert enabled.messages == [enabled.messages[0]] * 3
    assert JobExecution.query.count() == 0


def unconfirmed(logs):
    """The warnings about unsent email, and the incidents the operator is told about."""
    warnings = [record.getMessage() for record in logs.records if record.levelname == "WARNING"
                and "email was not confirmed" in record.getMessage()]
    return warnings, list(db.session.scalars(select(BlockingIncidentAlert.incident_code)))


@pytest.mark.parametrize(("reply", "state", "reason"), [
    (EmailTransportError("Refused owner@example.test", status=401), "unknown",
     "EmailTransportError, provider status 401"),
    (PermanentEmailRefusal("Refused owner@example.test", status=550), "refused",
     "PermanentEmailRefusal, provider status 550"),
    (smtplib.SMTPAuthenticationError(535, b"owner@example.test"), "unknown",
     "SMTPAuthenticationError, provider status 535"),
    (TimeoutError("owner@example.test"), "unknown", "TimeoutError, provider status unknown"),
    (None, "unknown", "EmailTransportError, provider status unknown"),
])
def test_an_unconfirmed_email_leaves_one_warning_and_one_incident(enabled, raccoon_logs, reply, state, reason):
    owner = make_workspace()
    enroll(owner)
    record(owner.id)
    delivery.reconcile_activity_email()
    enabled.reply = reply
    assert delivery.drain_activity_deliveries()[state] == 1
    assert not any(delivery.drain_activity_deliveries().values())  # no second attempt
    assert unconfirmed(raccoon_logs) == (
        [f"Activity email was not confirmed as sent ({reason})"], ["email_unavailable"])
    assert "owner@example.test" not in raccoon_logs.text


def test_a_refusal_is_reported_only_once_its_attempts_are_used_up(enabled, monkeypatch, raccoon_logs):
    owner = make_workspace()
    enroll(owner)
    record(owner.id)
    delivery.reconcile_activity_email()
    now = delivery.utcnow()
    monkeypatch.setattr(delivery, "utcnow", lambda: now)
    enabled.reply = TransientEmailRefusal("temporary", status=429)
    for reported in (0, 0, 1):
        delivery.drain_activity_deliveries()
        assert [len(found) for found in unconfirmed(raccoon_logs)] == [reported, reported]
        now += timedelta(minutes=3)
    enabled.reply = EmailAcceptance("smtp")
    record(owner.id, at=now)
    delivery.reconcile_activity_email()
    assert delivery.drain_activity_deliveries()["accepted"] == 1
    assert [len(found) for found in unconfirmed(raccoon_logs)] == [1, 1]


@pytest.mark.parametrize("failure", ["no_receipt", "exception", "claim_crash", "receipt_commit"])
def test_ambiguous_submissions_stay_unknown_through_restart(enabled, failure, db_app, monkeypatch):
    owner = make_workspace()
    enroll(owner)
    record(owner.id)
    assert delivery.reconcile_activity_email() == 1
    if failure == "claim_crash":
        def die_before_sending(_):
            raise SystemExit()

        monkeypatch.setitem(db_app.config, "EMAIL_TRANSPORT", die_before_sending)
        with pytest.raises(SystemExit):
            delivery.drain_activity_deliveries()
    else:
        if failure == "no_receipt":
            enabled.reply = None
        if failure == "exception":
            enabled.reply = TimeoutError()

        def fail_receipt(_mapper, _connection, row):
            if failure == "receipt_commit" and row.state == "accepted":
                raise RuntimeError("receipt write unavailable")

        sql_event.listen(Delivery, "before_update", fail_receipt)
        try:
            assert delivery.drain_activity_deliveries()["unknown"] == 1
        finally:
            sql_event.remove(Delivery, "before_update", fail_receipt)
    assert rows()[0].state == "unknown"
    assert sum(delivery.drain_activity_deliveries().values()) == 0
    assert len(enabled.messages) == (0 if failure == "claim_crash" else 1)
    assert JobExecution.query.count() == 0


@pytest.mark.parametrize("already_accepted", [False, True])
def test_authoritative_busy_correction_cancels_only_unsubmitted_openings(enabled, already_accepted):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    enroll(owner, "routine_busy")
    first = skip(db.session, schedule, 0)
    second = skip(db.session, schedule, 1)
    drain()
    opened, = events(db.session, "opened")
    assert opened.execution_id == second.id
    assert delivery.reconcile_activity_email() == 1
    if already_accepted:
        assert delivery.drain_activity_deliveries()["accepted"] == 1
    finish(db.session, accepted(db.session, schedule, 0), "success")
    drain()
    assert events(db.session, "corrected")[0].root_id == opened.root_id
    assert db.session.get(JobExecution, first.id).status == "skipped"
    assert not delivery.reconcile_activity_email()
    assert not sum(delivery.drain_activity_deliveries().values())
    assert len(enabled.messages) == int(already_accepted)
    assert rows()[0].state == ("accepted" if already_accepted else "canceled")


def test_delayed_projection_preserves_disabled_terminal_source_and_opening_only(enabled, db_app, monkeypatch):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    for kind in ("schedule_run", "routine_partial"):
        enroll(owner, kind)
    with monkeypatch.context() as m:
        m.delitem(db_app.config, "EMAIL_TRANSPORT")
        finish(db.session, accepted(db.session, schedule, 0), "partial")
    finish(db.session, accepted(db.session, schedule, 1), "partial")
    drain()
    assert len(events(db.session, "opened")) == 2
    assert delivery.reconcile_activity_email() == 1
    assert delivery.drain_activity_deliveries()["accepted"] == 1
    assert [d.activity_type for d in rows()] == ["routine_partial"]


@pytest.mark.integration
def test_concurrent_postgres_delivery_workers_submit_once(postgres_app, monkeypatch):
    from tests.services.operations.test_repository import race

    sink = Sink()
    monkeypatch.setitem(postgres_app.config, "EMAIL_TRANSPORT", sink)
    with postgres_app.app_context():
        owner = make_workspace()
        enroll(owner)
        record(owner.id)

    def reconcile_then_send(_):
        with postgres_app.app_context():
            delivery.reconcile_activity_email()
            return delivery.drain_activity_deliveries()["accepted"]

    assert sum(race(reconcile_then_send)) == len(sink.messages) == 1
    with postgres_app.app_context():
        row, = rows()
        assert row.state == "accepted" and row.attempts == 1


@pytest.mark.parametrize("change", ["opt_out", "replacement", "closure"])
def test_owner_change_after_reservation_precedes_any_provider_submission(enabled, change):
    from raccoon.services import account_closure

    owner = make_workspace()
    enroll(owner)
    record(owner.id)
    delivery.reconcile_activity_email()
    claim = delivery._claim()
    assert claim and rows()[0].state == "pending"
    if change == "closure":
        account_closure.request_close(db.session, owner.user_id, None)
    elif change == "opt_out":
        consent.set_preference(db.session, owner.id, "shuffle", False, delivery.utcnow())
    else:
        consent.request_replacement(db.session, owner.id, "second@example.test", delivery.utcnow())
    db.session.commit()
    assert delivery._deliver(claim) == "canceled" and enabled.messages == []
    assert rows()[0].state == "canceled" and JobExecution.query.count() == 0


def test_grant_scrub_removes_delivery_records_and_account_erasure_preserves_other_owners(enabled):
    from raccoon.services import account_closure
    from raccoon.services.workspace_control import read_control

    owner = make_workspace()
    other = make_workspace("other-scope")
    enroll(owner)
    enroll(other)
    record(owner.id)
    record(other.id)
    assert delivery.reconcile_activity_email() == 2
    assert delivery.drain_activity_deliveries()["accepted"] == 2
    owner_id, user_id, other_id = owner.id, owner.user_id, other.id
    withdraw_workspace(db.session, owner_id)
    db.session.commit()
    for _ in range(25):
        account_closure._erase_grant_page(db.session, owner_id, user_id, 1)
        db.session.commit()
        generation = read_control(db.session, owner_id).generation
        receipt = db.session.get(account_closure.SpotifyGrantErasure, (owner_id, generation))
        if receipt and receipt.local_erased_at:
            break
    assert [d.workspace_id for d in rows()] == [other_id]
    lifecycle = account_closure.request_close(db.session, user_id, None)
    db.session.flush()
    account_closure._erase(db.session, owner.user, lifecycle)
    db.session.commit()
    assert [d.workspace_id for d in rows()] == [other_id]


def test_stale_retryable_mail_is_canceled_when_consent_is_revoked(enabled):
    owner = make_workspace()
    enroll(owner)
    record(owner.id)
    delivery.reconcile_activity_email()
    enabled.reply = TransientEmailRefusal("known refusal")
    assert delivery.drain_activity_deliveries()["retryable"] == 1
    consent.set_preference(db.session, owner.id, "shuffle", False, delivery.utcnow())
    db.session.commit()
    assert rows()[0].state == "canceled"
    assert sum(delivery.drain_activity_deliveries().values()) == 0 and len(enabled.messages) == 1


def wait_for_blocked_transaction(pid):
    import time

    from sqlalchemy import text

    deadline = time.monotonic() + 10
    with db.engine.connect() as observer:
        while not observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
            assert time.monotonic() < deadline, "the competing transaction never reached its fence"
            time.sleep(0.01)


@pytest.mark.parametrize("app_fixture", ["threaded_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
@pytest.mark.parametrize("change", ["opt_out", "closure"])
def test_explicit_revocation_waits_without_blocking_dispatch(app_fixture, change, request, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue
    from threading import Event as ThreadEvent

    from sqlalchemy import text

    from raccoon.routes import activity_email as settings_route
    from raccoon.services import account_closure
    from raccoon.services.activity_mail_fence import fence_account_mail
    from raccoon.services.workspace_control import nonblocking_workspace_dispatch, reserve_operation_dispatch
    from tests.workspaces import session_values

    app = request.getfixturevalue(app_fixture)
    provider_entered, finish_contact = ThreadEvent(), ThreadEvent()
    revoker_pid = Queue()
    submitted = []

    def transport(message):
        submitted.append(message)
        provider_entered.set()
        assert finish_contact.wait(30)
        return EmailAcceptance("smtp")

    def observe_fence(storage, user_id):
        postgres = storage.get_bind().dialect.name == "postgresql"
        revoker_pid.put(storage.scalar(text("SELECT pg_backend_pid()")) if postgres else None)
        return fence_account_mail(storage, user_id)

    monkeypatch.setattr(settings_route if change == "opt_out" else account_closure, "fence_account_mail", observe_fence)
    monkeypatch.setitem(app.config, "EMAIL_TRANSPORT", transport)
    with app.app_context():
        owner = make_workspace()
        enroll(owner)
        owner_id, browser = owner.id, session_values(owner, access_token=None)
        record(owner_id)
        record(owner_id)
        assert delivery.reconcile_activity_email() == 2

    def send():
        with app.app_context():
            return delivery.drain_activity_deliveries(limit=1)

    def revoke():
        with app.test_client() as client:
            with client.session_transaction() as session:
                session.update(browser)
            if change == "opt_out":
                return client.post("/api/activity/email", json={"workspace_id": owner_id, "action": "preference",
                                                                "type": "shuffle", "enabled": False}).status_code
            return client.post("/api/account/close").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempt = pool.submit(send)
        assert provider_entered.wait(10)
        revoked = pool.submit(revoke)
        try:
            with app.app_context():
                pid = revoker_pid.get(timeout=10)
                if pid is not None:
                    wait_for_blocked_transaction(pid)
                with nonblocking_workspace_dispatch(), reserve_operation_dispatch(db.engine, owner_id):
                    assert not revoked.done()
        finally:
            finish_contact.set()
        assert attempt.result(timeout=10)["accepted"] == 1
        assert revoked.result(timeout=10) == 200
    with app.app_context():
        assert [row.state for row in rows()] == ["accepted", "canceled"]
        assert sum(delivery.drain_activity_deliveries().values()) == 0
    assert len(submitted) == 1


def two_busy_episodes(enrollment_limit=2):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    enroll(owner, "routine_busy")
    for day in (0, 1, 3, 4):
        skip(db.session, schedule, day)
    drain()
    survivor, redundant = events(db.session, "opened")
    openings = [survivor.id, redundant.id][:enrollment_limit]
    # The entries of missed runs are looked at too and send nothing. Only the first run of each pair has one in the
    # queue: the second became the opening while the first was handled.
    queued = db.session.scalars(select(Event.id).where(Event.email_pending.is_(True)).order_by(Event.id)).all()
    assert delivery.reconcile_activity_email(limit=queued.index(openings[-1]) + 1) == enrollment_limit
    assert [row.event_id for row in rows()] == openings
    return schedule, survivor, redundant


@pytest.mark.parametrize("before", ["pending", "retryable", "accepted", "unknown"])
def test_late_busy_bridge_cancels_only_unsubmitted_redundant_opening(enabled, before):
    schedule, survivor, redundant = two_busy_episodes()
    assert delivery.drain_activity_deliveries(limit=1)["accepted"] == 1
    if before != "pending":
        enabled.reply = {"retryable": TransientEmailRefusal("rate limited"), "accepted": EmailAcceptance("smtp"),
                         "unknown": TimeoutError()}[before]
        assert delivery.drain_activity_deliveries(limit=1)[before] == 1
    assert [row.state for row in rows()] == ["accepted", before]
    submissions_before_bridge = list(enabled.messages)
    bridge = skip(db.session, schedule, 2)
    drain()
    correction, = events(db.session, "corrected")
    assert (correction.root_id, correction.execution_id) == (redundant.root_id, bridge.id)
    expected = "canceled" if before in ("pending", "retryable") else before
    assert [(row.event_id, row.state) for row in rows()] == [(survivor.id, "accepted"), (redundant.id, expected)]
    assert delivery.reconcile_activity_email() == 0
    assert not sum(delivery.drain_activity_deliveries().values())
    assert enabled.messages == submissions_before_bridge


def test_corrected_streak_member_keeps_supported_opening_eligible(enabled):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    enroll(owner, "routine_busy")
    for day in range(6):
        skip(db.session, schedule, day)
    drain()
    survivor, = events(db.session, "opened")
    assert delivery.reconcile_activity_email() == 1

    admitted = finish(db.session, accepted(db.session, schedule, 2), "success")
    drain()
    correction, = events(db.session, "member_corrected")
    assert (correction.root_id, correction.execution_id) == (survivor.root_id, admitted.id)
    assert not events(db.session, "corrected")
    first, second = events(db.session, "opened")
    assert first.id == survivor.id
    assert [(row.event_id, row.state) for row in rows()] == [(survivor.id, "pending")]
    assert delivery.reconcile_activity_email() == 1
    assert delivery.drain_activity_deliveries()["accepted"] == 2
    assert [msg.delivery_id for msg in enabled.messages] == [row.delivery_key for row in rows()]
    assert [row.event_id for row in rows()] == [survivor.id, second.id]


@pytest.mark.integration
@pytest.mark.parametrize("stage", ["enrollment", "inflight_refusal"])
def test_late_bridge_serializes_enrollment_and_invalidates_definitive_refusal(postgres_app, monkeypatch, stage):
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue
    from threading import Event as ThreadEvent

    from sqlalchemy import text

    from raccoon.models.db import Schedule

    sink = Sink()
    delivery_entered, release_delivery = ThreadEvent(), ThreadEvent()
    correction_pid = Queue()
    monkeypatch.setitem(postgres_app.config, "EMAIL_TRANSPORT", sink)
    with postgres_app.app_context():
        schedule, _, _ = two_busy_episodes(1 if stage == "enrollment" else 2)
        schedule_id = schedule.id
        assert delivery.drain_activity_deliveries(limit=1)["accepted"] == 1

    def rendezvous():
        delivery_entered.set()
        assert release_delivery.wait(30)

    if stage == "enrollment":
        original = delivery._message

        def after_consent(*args):
            result = original(*args)
            rendezvous()
            return result

        monkeypatch.setattr(delivery, "_message", after_consent)
    else:
        def refuse(message):
            rendezvous()
            raise TransientEmailRefusal("not accepted")

        monkeypatch.setitem(postgres_app.config, "EMAIL_TRANSPORT", refuse)

    def enroll_or_send():
        with postgres_app.app_context():
            if stage == "enrollment":
                return delivery.reconcile_activity_email()
            return sum(delivery.drain_activity_deliveries(limit=1).values())

    def correct():
        with postgres_app.app_context():
            skip(db.session, db.session.get(Schedule, schedule_id), 2)
            correction_pid.put(db.session.scalar(text("SELECT pg_backend_pid()")))
            drain()

    with ThreadPoolExecutor(max_workers=2) as pool, postgres_app.app_context():
        sending = pool.submit(enroll_or_send)
        assert delivery_entered.wait(10)
        correcting = pool.submit(correct)
        try:
            if stage == "enrollment":
                wait_for_blocked_transaction(correction_pid.get(timeout=10))
            else:
                correcting.result(timeout=10)
        finally:
            release_delivery.set()
        assert sending.result(timeout=10) == 1
        correcting.result(timeout=10)
        assert [row.state for row in rows()] == ["accepted", "canceled"]


def test_abandoned_reservation_expires_without_spending_a_provider_attempt(enabled, monkeypatch):
    owner = make_workspace()
    enroll(owner)
    record(owner.id)
    delivery.reconcile_activity_email()
    stale = delivery._claim()
    assert stale and rows()[0].attempts == 0
    monkeypatch.setattr(delivery, "utcnow", lambda: stale[-1] + timedelta(seconds=1))
    assert delivery.drain_activity_deliveries()["accepted"] == 1
    assert delivery._deliver(stale) == "canceled"
    assert len(enabled.messages) == rows()[0].attempts == 1


def test_definitive_permanent_refusal_stops_after_one_submission(enabled):
    owner = make_workspace()
    enroll(owner)
    record(owner.id)
    delivery.reconcile_activity_email()
    enabled.reply = PermanentEmailRefusal()
    assert delivery.drain_activity_deliveries()["refused"] == 1
    assert not any(delivery.drain_activity_deliveries().values())
    assert rows()[0].state == "refused"
    assert len(enabled.messages) == rows()[0].attempts == 1


@pytest.mark.integration
@pytest.mark.parametrize("verification", [False, True])
def test_owner_lock_timeout_keeps_unsent_mail_available(postgres_app, monkeypatch, verification):
    from sqlalchemy.orm import Session

    from raccoon.models.activity_email import ActivityEmailRecipient
    from raccoon.services import credential_refresher
    from raccoon.services.account_closure import lock_account

    sink = Sink()
    monkeypatch.setitem(postgres_app.config, "EMAIL_TRANSPORT", sink)
    monkeypatch.setattr(credential_refresher, "LOCK_TIMEOUT_SECONDS", 0.1)
    with postgres_app.app_context():
        owner = make_workspace()
        enroll(owner)
        workspace_id, user_id = owner.id, owner.user_id
        if verification:
            consent.request_replacement(db.session, workspace_id, "alternate@example.test", delivery.utcnow())
            db.session.commit()
            drain_mail = consent.drain_verification_emails
        else:
            record(workspace_id)
            delivery.reconcile_activity_email()
            drain_mail = delivery.drain_activity_deliveries
        with Session(db.engine) as other, other.begin():
            lock_account(other, user_id)
            assert not any(drain_mail().values()) and not sink.messages
            if verification:
                assert db.session.get(ActivityEmailRecipient, workspace_id).challenge_digest is None
            else:
                row, = rows()
                assert (row.state, row.attempts, row.submitted_at) == ("pending", 0, None)
                retry_at = row.available_at
                monkeypatch.setattr(delivery, "utcnow", lambda: retry_at)
        assert drain_mail()["sent" if verification else "accepted"] == 1
        assert not any(drain_mail().values())
        assert len(sink.messages) == 1 and JobExecution.query.count() == 0


@pytest.mark.parametrize("app_fixture", ["threaded_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
@pytest.mark.parametrize("verification", [False, True])
def test_slow_mail_leaves_workspace_available_for_spotify_dispatch(app_fixture, verification, request, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as ThreadEvent

    from raccoon.services.workspace_control import nonblocking_workspace_dispatch, reserve_operation_dispatch

    app = request.getfixturevalue(app_fixture)
    entered, release = ThreadEvent(), ThreadEvent()

    def slow_mail(_):
        entered.set()
        assert release.wait(30)
        return EmailAcceptance("smtp")

    monkeypatch.setitem(app.config, "EMAIL_TRANSPORT", slow_mail)
    with app.app_context():
        owner = make_workspace()
        enroll(owner)
        workspace_id = owner.id
        if verification:
            consent.request_replacement(db.session, workspace_id, "alternate@example.test", delivery.utcnow())
            db.session.commit()
        else:
            record(workspace_id)
            assert delivery.reconcile_activity_email() == 1

    def drain_mail():
        with app.app_context():
            return consent.drain_verification_emails() if verification else delivery.drain_activity_deliveries()

    with app.app_context(), ThreadPoolExecutor(max_workers=1) as workers:
        sending = workers.submit(drain_mail)
        try:
            assert entered.wait(10)
            with nonblocking_workspace_dispatch(), reserve_operation_dispatch(db.engine, workspace_id):
                assert not release.is_set()
        finally:
            release.set()
        assert sending.result(timeout=10)["sent" if verification else "accepted"] == 1


@pytest.mark.parametrize("app_fixture", ["threaded_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
@pytest.mark.parametrize("revoked", [False, True])
def test_provider_failure_commits_while_mail_is_in_flight(app_fixture, revoked, request, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as ThreadEvent

    from raccoon.enums import BrokenReason, ConnectionStatus
    from raccoon.services.spotify_connection_health import SpotifyConnectionHealth
    from raccoon.services.workspace_control import nonblocking_workspace_dispatch, read_control, reserve_grant_dispatch
    from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked
    from raccoon.spotify.exceptions import SpotifyAppRejected, SpotifyGrantRevoked

    app = request.getfixturevalue(app_fixture)
    entered, release = ThreadEvent(), ThreadEvent()
    submitted = []

    def refuse_after_release(message):
        submitted.append(message)
        entered.set()
        assert release.wait(30)
        raise TransientEmailRefusal("not accepted")

    monkeypatch.setitem(app.config, "EMAIL_TRANSPORT", refuse_after_release)

    def grant(workspace):
        conn = workspace.spotify_connection
        return workspace.id, conn.id, conn.credential_generation, conn.control_generation

    with app.app_context():
        schedule = make_schedule(db.session)
        owner = db.session.get(Workspace, schedule.workspace_id)
        workspace_id = owner.id
        enroll(owner)
        enroll(owner, "connection_paused")
        observe = SpotifyConnectionHealth.failure_hook(owner.spotify_connection)
        affected, unaffected = grant(owner), grant(make_workspace("unrelated"))
        record(workspace_id)
        record(workspace_id)
        assert delivery.reconcile_activity_email() == 2
        claim = delivery._claim()
        # Reserve the second message too. The authoritative transition must cancel it.
        stale_claim = delivery._claim()
        assert stale_claim

    def attempt():
        with app.app_context():
            return delivery._deliver(claim)

    def report_failure():
        with app.app_context():
            observe(SpotifyGrantRevoked("invalid grant") if revoked else SpotifyAppRejected("invalid client"))

    with ThreadPoolExecutor(max_workers=2) as pool, app.app_context():
        sending = pool.submit(attempt)
        try:
            assert entered.wait(10)
            pool.submit(report_failure).result(timeout=10)
            with nonblocking_workspace_dispatch(), reserve_grant_dispatch(*unaffected):
                assert not release.is_set()
            with nonblocking_workspace_dispatch(), pytest.raises(SpotifyDispatchBlocked):
                with reserve_grant_dispatch(*affected):
                    pytest.fail("The affected grant allowed a write")
            assert [row.state for row in rows()] == ["unknown", "canceled"]
            assert delivery._deliver(stale_claim) == "canceled"
            root, = events(db.session, "opened")
            assert root.type == "connection_paused" and root.local_only
            if revoked:
                assert read_control(db.session, workspace_id).state == "withdrawn"
                assert events(db.session, "grant_ended")[0].root_id == root.id
            else:
                conn = db.session.get(Workspace, workspace_id).spotify_connection
                assert (conn.status, conn.broken_reason) == (ConnectionStatus.BROKEN, BrokenReason.APP_REJECTED)
            assert delivery.reconcile_activity_email() == 1
        finally:
            release.set()
        assert sending.result(timeout=10) == "canceled"
        assert [row.state for row in rows()] == ["canceled", "canceled", "pending"]
        # Changing the displayed repair reason cannot invalidate the one local opening.
        if not revoked:
            from raccoon.spotify.exceptions import SpotifyUserNotAllowed

            observe(SpotifyUserNotAllowed("not allowed"))
        sink = Sink()
        monkeypatch.setitem(app.config, "EMAIL_TRANSPORT", sink)
        assert delivery.drain_activity_deliveries()["accepted"] == 1
        assert len(submitted) == len(sink.messages) == 1
        assert "Check your workspace" in sink.messages[0].body
        assert not any(delivery.drain_activity_deliveries().values())


@pytest.mark.parametrize("broken", ["unchanged", "restored", "partial"])
def test_the_problem_choice_mails_the_first_failure_of_a_streak(enabled, broken):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    enroll(owner, "routine_problem")
    runs = run_mail(schedule, "success", broken, broken, broken, "success", broken)
    assert mailed_runs() == [runs[1].id, runs[5].id]
    assert delivery.drain_activity_deliveries()["accepted"] == 2


def test_a_good_run_by_hand_or_a_changed_routine_starts_a_new_streak(enabled):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    enroll(owner, "routine_problem")
    good = ("by hand", "success")
    runs = run_mail(schedule, ("by hand", "unchanged"), "unchanged", good, "unchanged", "unchanged", good, "unchanged")
    # Incidents join scheduled failures across a run by hand, so the third and the fifth repeat for them.
    assert mailed_runs() == [runs[1].id, runs[3].id, runs[6].id]
    schedule.definition_changed_at = runs[6].started_at + DAY / 2
    db.session.commit()
    runs += run_mail(schedule, "unchanged", "unchanged")
    assert mailed_runs() == [runs[1].id, runs[3].id, runs[6].id, runs[7].id]
    # An edit between a run and its mail does not hide the runs before it.
    late = finish(db.session, accepted(db.session, schedule, 6), "unchanged")
    schedule.definition_changed_at = late.started_at + DAY / 2
    settle()
    assert mailed_runs() == [runs[1].id, runs[3].id, runs[6].id, runs[7].id]


def test_the_next_failure_counts_as_the_first_once_the_choice_is_turned_on(enabled):
    schedule = make_schedule(db.session)
    runs = run_mail(schedule, "success", "unchanged", "unchanged")
    enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem", at=runs[2].started_at + DAY / 2)
    assert mailed_runs() == []
    runs += run_mail(schedule, "unchanged", "unchanged")
    assert mailed_runs() == [runs[3].id]


def test_nothing_from_before_the_choice_was_turned_on_counts(enabled):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    enroll(owner, "schedule_run")
    failed, missed = run_mail(schedule, "unchanged", "misfire")
    sent, = rows()
    sent.state, sent.created_at = "accepted", failed.started_at
    turned_on = missed.started_at + DAY / 2
    consent.set_preference(db.session, owner.id, "schedule_run", False, turned_on)
    enroll(owner, "routine_problem", at=turned_on)
    _, fails_again = run_mail(schedule, "misfire", "unchanged")
    assert mailed_runs() == [failed.id, fails_again.id]


def test_a_run_canceled_while_queued_is_no_failure(enabled):
    schedule = make_schedule(db.session)
    enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem")
    run_mail(schedule, "success")
    accepted(db.session, schedule, 1)
    cancel_queued(db.session, schedule.workspace_id, MON + DAY, {"message": "The workspace was paused."})
    _, broken = run_mail(schedule, "misfire", "unchanged")
    assert mailed_runs() == [broken.id]


@pytest.mark.parametrize(("story", "mailed"), [
    # What waits for somebody is mailed at once, then not again before a good run.
    (["invalid_schedule", "invalid_schedule", "success", "invalid_schedule"], [0, 3]),
    (["needs_attention", "needs_attention", "misfire", "misfire"], [0]),
    # What passes by itself is mailed the second time in a row, whatever the reasons.
    (["misfire", "success", "misfire", "busy", "fire_conflict", "outstanding_operation_limit"], [3]),
    (["misfire", ("by hand", "success"), "misfire"], []),
    ([("by hand", "unchanged"), "misfire"], []),
    # A routine that is failing is known. A failure after missed runs is news of its own.
    (["unchanged", "misfire", "misfire", "invalid_schedule"], [0]),
    (["misfire", "busy", "unchanged", "misfire", "misfire"], [1, 2]),
    # A run that needs review always is news, and the runs that wait for it are not.
    (["unchanged", "review", "needs_attention", "needs_attention"], [0, 1]),
    (["unverified", "unverified", "needs_attention"], [0, 1]),
    (["gate", "gate", "late gate", "app_broken", "app_broken"], []),
])
def test_the_problem_choice_covers_runs_that_never_start_and_reviews(enabled, story, mailed):
    schedule = make_schedule(db.session)
    enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem")
    runs = run_mail(schedule, *story)
    assert mailed_runs() == [runs[i].id for i in mailed]


@pytest.mark.parametrize("app_fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_the_problem_choice_reads_a_long_history_alike_on_both_databases(request, monkeypatch, app_fixture):
    app = request.getfixturevalue(app_fixture)
    monkeypatch.setitem(app.config, "EMAIL_TRANSPORT", Sink())
    with app.app_context():
        schedule = make_schedule(db.session)
        enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem")
        db.session.add(RoutineGraph(workspace_id=schedule.workspace_id, request_key="k", digest="d", plan={"nodes": []},
                                    anchor_id=schedule.id, accepted_at=MON - DAY))
        runs = run_mail(schedule, "misfire", "busy", "unchanged", "unchanged", ("by hand", "success"), "unchanged",
                        "review", "late gate", "success", "invalid_schedule", "misfire", "member_ineligible",
                        "member_modified")
        assert mailed_runs() == [runs[i].id for i in (1, 2, 5, 6, 9, 11)]


def test_a_run_that_never_started_is_named_as_skipped_and_only_the_problem_choice_mails_it(enabled):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    enroll(owner, "schedule_run")
    run_mail(schedule, "invalid_schedule", "misfire", "misfire", "gate")
    assert rows() == []
    enroll(owner, "routine_problem")
    run_mail(schedule, "success", "invalid_schedule")
    assert delivery.drain_activity_deliveries()["accepted"] == 2
    assert enabled.messages[-1].subject == "Routine run skipped"
    assert "The routine could not be run with its saved settings." in enabled.messages[-1].body


@pytest.mark.parametrize(("zone", "time"), [
    ("America/New_York", "07:00 EST"), (None, "21:00 JST"), ("Nowhere/Unknown", "12:00 UTC"),
])
def test_the_email_about_a_run_names_the_routine_and_uses_its_time_zone(enabled, db_app, monkeypatch, zone, time):
    monkeypatch.setitem(db_app.config, "SCHEDULER_TIMEZONE", "Asia/Tokyo")
    schedule = make_schedule(db.session)
    schedule.timezone, schedule.target_playlist_name = zone, "Sunday mix"
    enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem")
    run_mail(schedule, "invalid_schedule")
    assert delivery.drain_activity_deliveries()["accepted"] == 1
    body = enabled.messages[0].body
    assert f"\n2026-12-07 {time}\n" in body
    assert f"\nRoutine #{schedule.id} · Shuffle\nPlaylist: Sunday mix\n" in body


@pytest.mark.parametrize("settled", [True, False])
def test_two_records_of_one_missed_run_count_once(enabled, settled):
    schedule = make_schedule(db.session)
    enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem")
    runs = []
    for day, code in ((0, "outstanding_operation_limit"), (0, "busy"), (1, "outstanding_operation_limit"), (1, "busy"),
                      (2, "misfire")):
        runs.append(skip(db.session, schedule, day, code, metadata={"triggered_by": "scheduler"}))
        if settled or code == "busy":
            settle()
    # Without a look in between, the later record is the one that is seen.
    assert mailed_runs() == [runs[2 if settled else 3].id]


@pytest.mark.parametrize("state", ["canceled", "refused", "unknown"])
def test_an_email_that_is_not_known_to_have_gone_out_keeps_nothing_quiet(enabled, state):
    schedule = make_schedule(db.session)
    enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem")
    dropped, = run_mail(schedule, "unchanged")
    row, = rows()
    row.state = state
    told, _ = run_mail(schedule, "unchanged", "unchanged")
    assert mailed_runs() == [dropped.id, told.id]


def test_queued_mail_for_two_streaks_is_sent_in_full(enabled):
    schedule = make_schedule(db.session)
    enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem")
    run_mail(schedule, "unchanged", "success", "unchanged", "success", "misfire", "misfire")
    assert len(rows()) == 3 and delivery.drain_activity_deliveries()["accepted"] == 3


@pytest.mark.parametrize(("ended", "mailed"), [("unchanged", 1), ("partial", 0)])
def test_a_streak_sends_one_email_when_the_choice_is_turned_on_during_a_run(enabled, ended, mailed):
    schedule = make_schedule(db.session)
    queued = accepted(db.session, schedule, 0)
    enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem",
           at=queued.started_at + timedelta(minutes=1))
    # The worker takes the run later and rewrites its start. One that stops partway is news when it ends.
    queued.admitted_at, queued.started_at = queued.started_at, queued.started_at + timedelta(minutes=2)
    finish(db.session, queued, ended)
    settle()
    runs = [queued, *run_mail(schedule, "unchanged", "unchanged")]
    assert mailed_runs() == [runs[mailed].id]


@pytest.mark.parametrize(("reason", "changed", "mailed"), [
    ("schedule_disabled", True, False), ("configuration_changed", True, False), ("configuration_changed", False, True),
])
def test_a_queued_run_that_its_owner_stopped_by_pausing_or_changing_the_routine_is_no_problem(
    enabled, reason, changed, mailed,
):
    schedule = make_schedule(db.session)
    enroll(db.session.get(Workspace, schedule.workspace_id), "routine_problem")
    run = accepted(db.session, schedule, 0)
    if changed:
        schedule.definition_changed_at = run.started_at + timedelta(seconds=1)
    finish(db.session, run, "unchanged", reason=reason)
    settle()
    assert mailed_runs() == ([run.id] if mailed else [])


def test_the_problem_choice_covers_reviews_repeated_skips_and_a_paused_connection(enabled):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    enroll(owner, "routine_problem")
    runs = run_mail(schedule, "unchanged", "unverified")
    assert mailed_runs() == [run.id for run in runs]

    other = make_schedule(db.session, "second")
    enroll(db.session.get(Workspace, other.workspace_id), "routine_problem")
    skip(db.session, other, 0)
    settle()
    assert len(rows()) == 2
    second_busy = skip(db.session, other, 1)
    settle()
    assert (len(rows()), rows()[-1].activity_type, mailed_runs()[-1]) == (3, "routine_busy", second_busy.id)
    skip(db.session, other, 2)
    settle()
    assert len(rows()) == 3

    record_break(db.session, owner.spotify_connection, BrokenReason.APP_REJECTED, delivery.utcnow())
    settle()
    assert [row.activity_type for row in rows()] == [
        "schedule_run", "routine_unverified", "routine_busy", "connection_paused",
    ]
    assert delivery.drain_activity_deliveries()["accepted"] == 4


def test_one_run_sends_one_mail_when_both_choices_are_on(enabled):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    enroll(owner, "schedule_run")
    enroll(owner, "routine_problem")
    runs = run_mail(schedule, "success", "unchanged", "success", "unchanged", "unchanged", "unchanged")
    # The fifth run opens an incident and the sixth repeats it.
    assert mailed_runs() == [run.id for run in runs[:4]]
