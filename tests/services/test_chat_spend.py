"""The caps cover every call that was sent, also one still under way and one whose answer never came."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from time import monotonic, sleep

import pytest
from sqlalchemy import func, select, text, update

from raccoon.models.chat_spend import ChatSpend
from raccoon.models.db import AccountClosure, Workspace, db
from raccoon.services import account_closure, chat_spend
from raccoon.services.chat_spend import CapReached, book, settle
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.workspaces import saved_workspace

DECEMBER = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
JANUARY = datetime(2027, 1, 1, tzinfo=timezone.utc)


def person(name):
    return saved_workspace(name, name).id


def total():
    return db.session.scalar(select(func.sum(ChatSpend.micros)))


def refused(workspace, micros, **caps):
    with pytest.raises(CapReached) as reached:
        book(workspace, micros, now=DECEMBER, **caps)
    return reached.value.scope


def test_a_call_is_booked_at_its_most_and_corrected_to_its_cost(db_app):
    alice, caps = person("alice"), {"month_cap": 100, "person_cap": 100}
    first = book(alice, 60, now=DECEMBER, **caps)
    assert refused(alice, 41, **caps) == "month"
    settle(first, 10)
    # Nothing came back for this one. It keeps its full amount.
    book(alice, 90, now=DECEMBER, **caps)
    assert refused(alice, 1, **caps) == "month"
    assert total() == 100


def test_each_person_and_everybody_together_have_a_cap(db_app):
    alice, bob, caps = person("alice"), person("bob"), {"month_cap": 100, "person_cap": 70}
    book(alice, 70, now=DECEMBER, **caps)
    assert refused(alice, 1, **caps) == "person"
    assert refused(bob, 31, **caps) == "month"
    book(bob, 30, now=DECEMBER, **caps)
    assert total() == 100


def test_a_month_starts_from_nothing_and_a_late_answer_corrects_its_own_month(db_app):
    alice, caps = person("alice"), {"month_cap": 100, "person_cap": 100}
    late = book(alice, 100, now=DECEMBER, **caps)
    book(alice, 100, now=JANUARY, **caps)
    settle(late, 40)
    assert db.session.execute(select(ChatSpend.month, ChatSpend.micros).order_by(ChatSpend.month)).all() == [
        (DECEMBER.date().replace(day=1), 40), (JANUARY.date(), 100),
    ]


@pytest.mark.parametrize("caps", [{"month_cap": 0, "person_cap": 100}, {"month_cap": 100, "person_cap": 0}])
def test_a_cap_of_nothing_allows_nothing(db_app, caps):
    refused(person("alice"), 1, **caps)
    assert total() is None


@pytest.mark.parametrize("micros", [0, -5, 1.5, True, None])
def test_only_a_whole_positive_amount_can_be_booked(db_app, micros):
    with pytest.raises(ValueError):
        book(person("alice"), micros, month_cap=100, person_cap=100)
    assert total() is None


@pytest.mark.parametrize("micros", [-5, 1.5, True, None])
def test_only_a_whole_amount_can_be_a_cost(db_app, micros):
    booking = book(person("alice"), 60, month_cap=100, person_cap=100)
    with pytest.raises(ValueError):
        settle(booking, micros)
    assert total() == 60


def test_a_deleted_account_leaves_the_months_total_and_no_name(db_app):
    caps = {"month_cap": 100, "person_cap": 100}
    for name in ("alice", "bob"):
        workspace = db.session.get(Workspace, person(name))
        book(workspace.id, 40, now=DECEMBER, **caps)
        lifecycle = AccountClosure(user_id=workspace.user_id, session_epoch=name, changed_at=DECEMBER)
        db.session.add(lifecycle)
        db.session.flush()
        account_closure._erase(db.session, workspace.user, lifecycle)
        db.session.commit()
    assert db.session.execute(select(ChatSpend.workspace_id, ChatSpend.micros)).all() == [(None, 40), (None, 40)]
    assert refused(person("carol"), 21, **caps) == "month"


@pytest.mark.integration
@pytest.mark.parametrize("action,outcome", [("book", ("month", 70)), ("settle", (None, 20))])
def test_whoever_comes_second_waits_and_then_counts_what_the_first_one_wrote(make_postgres_app, action, outcome):
    app, caps = make_postgres_app(), {"month_cap": 100, "person_cap": 100}
    waits = text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")

    def second(workspace, booking):
        with app.app_context():
            try:
                return book(workspace, 40, now=DECEMBER, **caps) if action == "book" else settle(booking, 10)
            except CapReached as reached:
                return reached.scope

    with app.app_context():
        alice = person("alice")
        booking = book(alice, 60, now=DECEMBER, **caps)
        with ThreadPoolExecutor(1) as pool, db.engine.connect() as first:
            first.execute(select(func.pg_advisory_xact_lock(chat_spend._LOCK)))
            later, end = pool.submit(second, alice, booking), monotonic() + 8
            while not first.scalar(waits):
                assert not later.done() and monotonic() < end
                sleep(0.01)
            first.execute(update(ChatSpend).values(micros=ChatSpend.micros + 10))
            first.commit()
            assert (later.result(timeout=30), total()) == outcome
