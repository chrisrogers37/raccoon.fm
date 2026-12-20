"""Explicit opt-in qualification against fake Spotify, fake Google, PostgreSQL and a TLS SMTP sink."""

from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from config import HarnessConfig
from raccoon import create_app
from raccoon.models.activity_email import ActivityEmailDelivery as Delivery
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.db import JobExecution
from raccoon.services.activity_deliveries import drain_activity_deliveries, reconcile_activity_email
from tests.e2e.conftest import APP, FAKE_GOOGLE, App, pid
from tests.e2e.test_activity_incident_journey import (
    LONG,
    MIX,
    create_daily,
    eventually,
    existing_before_monday,
    fire,
    restart_inside_held_slot,
    run,
    three_days,
    verified_partial_hold,
    writes,
)
from tests.e2e.test_activity_incident_journey import hold_slot as hold_slot
from tests.e2e.test_pages import CHROMIUM_ARGS, CHROMIUM_SANDBOX, Visit
from tests.loopback_mail import listen_mail


def _enroll(owner, workspace_id, kind, enabled):
    return owner.ok("post", "/activity/email", json={
        "action": "preference", "workspace_id": workspace_id, "type": kind, "enabled": enabled,
    })


def _check_browser_link(link, fake, title):
    from playwright.sync_api import sync_playwright

    assert urlsplit(link).hostname == "raccoon.fm"
    App("bob", fake.display_name("bob")).http.close()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=CHROMIUM_ARGS, chromium_sandbox=CHROMIUM_SANDBOX)
        try:
            visit = Visit(browser, "phone")
            # A test-only redirect keeps the exact mail URL and fragment, and
            # directs the single first-party navigation to the loopback app.
            visit.context.route("https://raccoon.fm/activity", lambda route: route.fulfill(
                status=302, headers={"Location": f"{APP}/activity"}))
            for user, expected in [("alice", title), ("bob", "This activity is unavailable.")]:
                if user == "bob":
                    csrf = visit.context.request.get(f"{APP}/api/session").json()["csrf_token"]
                    assert visit.context.request.post(f"{APP}/logout", headers={"X-CSRFToken": csrf},
                                                      max_redirects=0).status == 302
                visit.page.goto(link)
                visit.page.check("#reconnect-consent")
                visit.page.get_by_role("button", name="Continue with Google").click()
                visit.page.wait_for_url(f"{FAKE_GOOGLE}/o/oauth2/v2/auth*")
                visit.page.click(f"a.user[data-user={user}]")
                visit.page.wait_for_url(f"{APP}/activity#{urlsplit(link).fragment}")
                visit.page.get_by_text(expected, exact=True).first.wait_for()
            assert visit.page.get_by_text(title, exact=True).count() == 0
            assert visit.problems == []
            visit.close()
        finally:
            browser.close()


def test_activity_opt_in_mail_gate(alice, fake, record_property, hold_slot):
    HarnessConfig.assert_safe()
    assert HarnessConfig.EMAIL_SMTP_HOST == "127.0.0.1"
    assert HarnessConfig.EMAIL_TRANSPORT_BACKEND == "smtp"
    state = Path(__file__).resolve().parents[2] / ".harness"
    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI, poolclass=NullPool)
    app = create_app("harness")
    try:
        port = int(HarnessConfig.EMAIL_SMTP_PORT)
        with listen_mail(state / "mail-cert.pem", state / "mail-key.pem", port=port) as sink:
            workspace_id = alice._session()["workspace"]["id"]
            settings = alice.ok("get", "/activity/email")
            recipient = settings["recipient"]
            assert recipient and settings["available"]
            assert not any(option["enabled"] for option in settings["types"])
            _enroll(alice, workspace_id, "routine_partial", True)
            monday, tuesday, wednesday = three_days()
            schedule = create_daily(alice, LONG, tuesday)
            release = hold_slot(engine, schedule, tuesday)
            existing_before_monday(engine, [schedule], monday)
            operation, opened = verified_partial_hold(alice, engine, schedule, monday)

            def tick():
                with app.app_context():
                    reconcile_activity_email()
                    drain_activity_deliveries()

            def deliveries(kind):
                with Session(engine) as storage:
                    return storage.scalars(select(Delivery).where(
                        Delivery.workspace_id == workspace_id, Delivery.activity_type == kind,
                    ).order_by(Delivery.id)).all()

            before = writes(fake)
            tick()
            assert len(sink.messages) == 1 and sink.submissions == 1
            envelope, message = sink.messages[0]
            assert envelope == recipient == message["To"]
            assert message["Subject"] == opened["title"]
            body = message.get_content()
            link = f"https://raccoon.fm/activity#entry-{opened['id']}"
            assert link in body and opened["description"] in body and "https://raccoon.fm/settings" in body
            with Session(engine) as storage:
                source = storage.get(JobExecution, operation["id"])
                assert source.scheduled_for == monday and source.state == "needs_attention"
                opening = storage.scalars(select(Event).where(
                    Event.workspace_id == workspace_id, Event.execution_id == source.id, Event.transition == "opened",
                )).one()
                event_id = opening.id
                assert opening.root_id == opened["id"]
            row, = deliveries("routine_partial")
            assert (row.event_id, row.state, row.attempts) == (event_id, "accepted", 1)
            alice.ok("post", f"/activity/feed/{opened['id']}/review", json={"workspace_id": workspace_id})
            release()
            assert fire(engine, schedule, tuesday).code == "needs_attention"
            assert fire(engine, schedule, tuesday).code == "needs_attention"
            tick()
            assert len(deliveries("routine_partial")) == sink.submissions == 1
            assert writes(fake) == before
            # Release through the original playlist's signed recovery action.
            # The new leader still sees a recoverable due instant and its durable held disposition.
            hold = f"/playlist/{LONG}/operation-review"
            token = alice.ok("get", hold)["review"]
            assert token
            alice.ok("post", hold, json={"review": token})
            restart_inside_held_slot(engine, [schedule], [schedule], tuesday)
            assert fire(engine, schedule, tuesday).code == "needs_attention"
            tick()
            assert writes(fake) == before
            assert len(deliveries("routine_partial")) == sink.submissions == len(sink.messages) == 1
            record_property("tuesday_writes_after_release_restart_and_replay", len(writes(fake)) - len(before))
            record_property("additional_opening_emails_after_restart", sink.submissions - 1)

            playlist = fake.uris(LONG)
            next_run = run(alice, engine, schedule, wednesday)
            assert next_run["state"] == "succeeded" and next_run["id"] != operation["id"]
            assert sorted(fake.uris(LONG)) == sorted(playlist) and fake.uris(LONG) != playlist
            completed_writes = writes(fake)
            assert len(completed_writes) > len(before)
            assert fire(engine, schedule, wednesday).operation_id == next_run["id"]
            tick()
            assert writes(fake) == completed_writes
            with Session(engine) as storage:
                commands = storage.scalars(select(JobExecution).where(
                    JobExecution.schedule_id == schedule, JobExecution.scheduled_for.in_((tuesday, wednesday)),
                )).all()
                assert [(j.id, j.scheduled_for) for j in commands] == [(next_run["id"], wednesday)]
                skips = storage.scalars(select(JobExecution).where(
                    JobExecution.schedule_id == schedule, JobExecution.started_at == tuesday,
                    JobExecution.status == "skipped",
                )).all()
                assert len(skips) == 1 and skips[0].result_json["schedule_skip_code"] == "needs_attention"
            delivered, = deliveries("routine_partial")
            assert (delivered.event_id, delivered.state, delivered.attempts) == (event_id, "accepted", 1)
            assert sink.submissions == len(sink.messages) == 1
            record_property("wednesday_verified_shuffle_batches", len(completed_writes) - len(before))
            record_property("wednesday_command_count", len(commands))
            record_property("opening_emails_through_wednesday", sink.submissions)
            _check_browser_link(link, fake, opened["title"])

            # A recorded routine definition is another prospective feed type.
            # Older routine definitions and pre-opt-in history stay feed-only.
            _enroll(alice, workspace_id, "schedule_create", True)
            sink.behavior = "refuse"
            create_daily(alice, MIX, tuesday)
            before = writes(fake)
            tick()
            refused, = deliveries("schedule_create")
            assert refused.state == "retryable" and refused.attempts == 1
            _enroll(alice, workspace_id, "schedule_create", False)
            tick()
            assert deliveries("schedule_create")[0].state == "canceled"
            assert writes(fake) == before and len(sink.messages) == 1
            _enroll(alice, workspace_id, "schedule_create", True)
            sink.behavior = "disconnect_after_acceptance"
            create_daily(alice, MIX, tuesday)
            before = writes(fake)
            tick()
            tick()
            assert [row.state for row in deliveries("schedule_create")] == ["canceled", "unknown"]
            assert len(sink.messages) == 2 and sink.submissions == 3
            assert writes(fake) == before
            record_property("partial_execution_id", operation["id"])
            record_property("unique_opening_intents", len(deliveries("routine_partial")))
            record_property("sink_submissions", sink.submissions)
            record_property("sink_accepted", len(sink.messages))
            record_property("database_accepted", 1)
            record_property("database_unknown", 1)
            record_property("database_canceled_after_refusal", 1)
            record_property("duplicate_opening_emails", len(deliveries("routine_partial")) - 1)
            record_property("additional_spotify_writes_during_retry", len(writes(fake)) - len(before))

            # Both accounts have a definite SMTP refusal awaiting retry. Closing
            # Alice's account must cancel her work without consuming Bob's claim.
            bob = App("bob", fake.display_name("bob"))
            bob_id = bob._session()["workspace"]["id"]
            assert bob_id != workspace_id
            _enroll(bob, bob_id, "schedule_create", True)
            sink.behavior = "refuse"
            create_daily(alice, MIX, tuesday)
            create_daily(bob, pid("bob-road-trip"), tuesday)
            before = writes(fake)
            tick()
            with Session(engine) as storage:
                waiting = storage.scalars(select(Delivery).where(Delivery.state == "retryable")).all()
                expected = {row.workspace_id: row.id for row in waiting}
                assert len(waiting) == 2 and expected.keys() == {workspace_id, bob_id}
                assert all(row.attempts == 1 for row in waiting)
            assert sink.submissions == 5 and len(sink.messages) == 2
            closed = alice.ok("post", "/account/close", json={})
            assert closed["state"] in ("closing", "closed")
            with Session(engine) as storage:
                own = storage.get(Delivery, expected[workspace_id])
                foreign = storage.get(Delivery, expected[bob_id])
                assert (own.state, own.attempts) == ("canceled", 1)
                assert (foreign.state, foreign.attempts) == ("retryable", 1)
            tick()
            assert sink.submissions == 5 and len(sink.messages) == 2 and writes(fake) == before
            assert bob.ok("get", "/account/status")["state"] == "active"
            assert next(option["enabled"] for option in bob.ok("get", "/activity/email")["types"]
                        if option["value"] == "schedule_create")
            record_property("http_closure_canceled_retry", 1)
            record_property("foreign_retry_preserved", 1)
            record_property("sink_submissions_through_closure", sink.submissions)
            record_property("sink_accepted_through_closure", len(sink.messages))
    finally:
        engine.dispose()


def test_activity_opt_in_mail_gate_alternate_uses_worker_transport(alice, fake, record_property):
    HarnessConfig.assert_safe()
    state = Path(__file__).resolve().parents[2] / ".harness"
    port = int(HarnessConfig.EMAIL_SMTP_PORT)
    recipient = "alternate@example.test"
    workspace_id = alice._session()["workspace"]["id"]
    args = {"workspace_id": workspace_id}
    with listen_mail(state / "mail-cert.pem", state / "mail-key.pem", port=port) as sink:
        settings = alice.ok("get", "/activity/email")
        assert settings["available"] and settings["recipient"] != recipient
        pause = alice.ok("post", "/activity/email", json={**args, "action": "replace", "address": recipient})
        assert pause["pending"] == recipient
        # Only the actual worker process owns SMTP in this harness. Wait for
        # its housekeeping tick so the API's lack of a transport is exercised.
        eventually(lambda: sink.messages, timeout=75)
        envelope, challenge = sink.messages[0]
        assert envelope == challenge["To"] == recipient
        link = next(line for line in challenge.get_content().splitlines() if line.startswith("https://"))
        prefix = "https://raccoon.fm/settings#verify-activity-email="
        assert link.startswith(prefix)
        token = link.removeprefix(prefix)
        confirmed = alice.ok("post", "/activity/email", json={**args, "action": "confirm", "token": token})
        assert confirmed["pending"] is None and confirmed["recipient"] == recipient and confirmed["alternate"]
        _enroll(alice, workspace_id, "schedule_create", True)
        _, tuesday, _ = three_days()
        create_daily(alice, MIX, tuesday)
        before = writes(fake)
        app = create_app("harness")
        with app.app_context():
            reconcile_activity_email()
            drain_activity_deliveries()
        assert len(sink.messages) == sink.submissions == 2
        assert sink.messages[1][0] == recipient
        assert "https://raccoon.fm/activity#entry-" in sink.messages[1][1].get_content()
        assert writes(fake) == before
        record_property("alternate_challenges_submitted_by_worker", 1)
        record_property("activity_received_by_verified_alternate", 1)
