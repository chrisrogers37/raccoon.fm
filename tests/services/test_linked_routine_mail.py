"""Linked routines that do not start send one email together, about the routine that caused it."""

from datetime import timedelta

import pytest

from raccoon.models import RoutineGraph, RoutineGraphMember, Schedule, db
from raccoon.models.activity_email import ActivityEmailDelivery as Delivery
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.db import JobExecution
from raccoon.services import activity_deliveries as delivery
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.routine_graph_runtime import advance_graphs
from raccoon.services.routine_incidents import drain_routine_incidents
from raccoon.services.scheduled_admission import skip_entry
from tests.services.operations import test_routine_graph_runtime as graph_tests
from tests.services.operations.test_routine_graph_missed import CHAIN, fire, missed, needs_review, other_job
from tests.services.operations.test_routine_graph_runtime import (
    ACCEPTED,
    DUE,
    build,
    done,
    end,
    job_for,
    legacy_job,
    start,
)
from tests.services.operations.test_routine_graph_runtime import world as world  # noqa: F401
from tests.services.test_activity_deliveries import enabled as enabled  # noqa: F401
from tests.services.test_activity_deliveries import enroll

DAY = timedelta(days=1)
FIVE = [(1, []), (2, [1]), (3, [2]), (4, [3]), (5, [3])]
LINE = "The routines linked after it did not start either."


@pytest.fixture
def owner(enabled, world):  # noqa: F811
    """``enabled`` opens the session that the workspace has to belong to."""
    return world


@pytest.fixture
def graph(owner):
    enroll(owner, "routine_problem", at=ACCEPTED)
    return Graph(owner, CHAIN)


class Graph:
    def __init__(self, world, shape):
        self.world, self.repository = world, OperationRepository()
        _, self.bindings = build(world, shape)

    def day(self, number, *states):
        """One set time: the state of each routine in turn, or None for a first one that is not admitted."""
        due = DUE + number * DAY
        if states:
            _, _, first = start(self.repository, self.bindings, due)
            end(self.repository, first, states[0], result=states[0] == "succeeded" or None)
        else:
            assert fire(self.repository, self.bindings, due).state == "skipped"
        advance_graphs(self.repository)
        for node, state in enumerate(states[1:], 2):
            end(self.repository, job_for(self.bindings, node, due), state, result=state == "succeeded" or None)
            advance_graphs(self.repository)
        mail()

    def good_day(self, number):
        self.day(number, *["succeeded"] * len(self.bindings))

    def pause(self, node, paused=True):
        row = db.session.get(Schedule, self.bindings[node])
        # Without a time of its own the change would count from today, long after the days of these stories.
        row.is_enabled, row.definition_changed_at = not paused, row.definition_changed_at + timedelta(minutes=1)
        db.session.commit()

    def mailed(self):
        return mailed(self.bindings)


def mailed(bindings):
    """``[(node, day)]`` of the emails so far."""
    db.session.expire_all()
    nodes = {schedule_id: node for node, schedule_id in bindings.items()}
    runs = db.session.query(JobExecution).join(Event, Event.execution_id == JobExecution.id).join(
        Delivery, Delivery.event_id == Event.id).filter(JobExecution.schedule_id.in_(nodes)).order_by(Delivery.id)
    return [(nodes[run.schedule_id], ((run.scheduled_for or run.started_at) - DUE).days) for run in runs]


def mail():
    # The tests admit runs of many days in one go. In use a run is admitted at its set time.
    timed = JobExecution.query.filter(JobExecution.scheduled_for.is_not(None))
    timed.update({"admitted_at": JobExecution.scheduled_for}, synchronize_session=False)
    db.session.commit()
    while drain_routine_incidents():
        pass
    delivery.reconcile_activity_email()


def sent(sink):
    delivery.drain_activity_deliveries()
    return [(message.subject, LINE in message.body) for message in sink.messages]


def test_five_linked_routines_and_one_failure_are_one_email(owner, enabled):
    enroll(owner, "routine_problem", at=ACCEPTED)
    graph = Graph(owner, FIVE)
    first = graph.bindings[1]
    graph.day(0, "failed")
    assert missed(graph.bindings) == dict.fromkeys((2, 3, 4, 5), "upstream_failed")
    assert graph.mailed() == [(1, 0)] and sent(enabled) == [("Routine run failed", True)]
    body = enabled.messages[0].body
    assert f"The run failed.\nRoutine #{first} · Shuffle\nPlaylist: Mix\n{LINE}\n\nOpen Activity:" in body
    graph.day(1, "failed")
    assert graph.mailed() == [(1, 0)]
    graph.good_day(2)
    graph.day(3, "succeeded", "failed")
    assert graph.mailed() == [(1, 0), (2, 3)] and sent(enabled)[1:] == [("Routine run failed", True)]
    # Nothing waits for the last ones.
    graph.day(4, "succeeded", "succeeded", "succeeded", "failed")
    assert graph.mailed()[2:] == [(4, 4)] and sent(enabled)[2:] == [("Routine run failed", False)]


@pytest.mark.parametrize("told", [True, False])
def test_a_later_one_that_cannot_start_is_what_the_email_is_about(graph, enabled, told):
    needs_review(graph.world, graph.repository, "t2")
    mail()
    assert sent(enabled) == [("Routine run failed", False)]
    if not told:  # nobody has read about the operation that stops the playlist
        Delivery.query.update({"state": "refused"})
        db.session.commit()
    graph.day(0, "succeeded")
    assert graph.mailed() == ([] if told else [(2, 0)])
    graph.day(1, "succeeded")
    assert sent(enabled)[1:] == ([] if told else [("Routine run skipped", True)])
    if not told:
        assert "An earlier operation on this playlist needs review." in enabled.messages[-1].body


@pytest.mark.parametrize("state", ["rolled_back", "needs_attention"])
def test_the_email_about_any_bad_end_says_that_the_others_did_not_start(graph, enabled, state):
    graph.day(0, state)
    (_, line), = sent(enabled)
    assert line and graph.mailed() == [(1, 0)]


def test_a_playlist_that_waits_for_a_review_is_mailed_once_for_all_its_routines(owner, enabled, monkeypatch):
    """The usual graph: every step is a routine of the same playlist."""
    real = graph_tests.saved_schedule
    monkeypatch.setattr(graph_tests, "saved_schedule", lambda workspace_id, target: real(workspace_id, "same"))
    enroll(owner, "routine_problem", at=ACCEPTED)
    graph = Graph(owner, CHAIN)
    graph.day(0, "succeeded", "needs_attention")
    assert graph.mailed() == [(2, 0)] and sent(enabled)[0][1]
    for number in (1, 2):
        graph.day(number)
        assert missed(graph.bindings, DUE + number * DAY)[1] == "needs_attention"
    assert graph.mailed() == [(2, 0)]


@pytest.mark.parametrize("chosen", [False, True])
def test_an_operation_done_by_hand_is_mailed_once_for_each_playlist_it_stops(owner, enabled, chosen):
    """No email says that it needs review, so the first routine that waits does. These three are not linked."""
    enroll(owner, "routine_problem", at=ACCEPTED)
    if chosen:  # its own email goes out when it is accepted, long before anybody knows how it ends
        enroll(owner, "workshop_commit", at=ACCEPTED)
    repository = OperationRepository()
    routines = [graph_tests.saved_schedule(owner.id, target) for target in ("one", "one", "two")]
    db.session.add_all(routines)
    db.session.commit()
    bindings = {node: row.id for node, row in enumerate(routines, 1)}

    def by_hand():
        operation = repository.enqueue(kind="workshop_commit", workspace_id=owner.id, targets=["one", "two"],
                                       payload={})
        mail()
        sent(enabled)
        end(repository, operation.id, "needs_attention")

    def accept_review():
        for playlist in ("one", "two"):
            review = repository.attention_review(owner.id, playlist, "snapshot")
            assert repository.attention_review(owner.id, playlist, "snapshot", confirmation=review)

    def day(number, code=None):
        due = DUE + number * DAY
        for node, schedule_id in bindings.items():
            assert fire(repository, {1: schedule_id}, due).code == code
            if code is None:
                done(repository, job_for(bindings, node, due))
        mail()

    by_hand()
    day(0, "needs_attention")
    assert mailed(bindings) == [(1, 0), (3, 0)]
    assert sent(enabled) == [("Workshop commit", False)] * chosen + [("Routine run skipped", False)] * 2
    assert ["needs review" in message.body for message in enabled.messages] == [False] * chosen + [True] * 2
    day(1, "needs_attention")
    assert mailed(bindings) == [(1, 0), (3, 0)]
    accept_review()
    day(2)
    by_hand()
    day(3, "needs_attention")
    assert mailed(bindings)[2:] == [(1, 3), (3, 3)] and len(sent(enabled)) == 4 + 2 * chosen


def test_an_email_about_the_operation_itself_counts_for_every_playlist_it_stops(graph, enabled):
    """The entry it leads to lists them all."""
    operation = other_job(graph.world, graph.repository, "other")
    db.session.get(JobExecution, operation).targets = ["other", "t1"]
    db.session.commit()
    end(graph.repository, operation, "needs_attention")
    mail()
    graph.day(0)
    assert missed(graph.bindings)[1] == "needs_attention"
    assert graph.mailed() == [] and sent(enabled) == [("Routine run failed", False)]


def test_routines_without_an_order_stop_too_and_the_email_says_so(owner, enabled):
    enroll(owner, "routine_problem", at=ACCEPTED)
    graph = Graph(owner, [(1, []), (2, [])])
    graph.pause(2)
    graph.day(0)
    assert sent(enabled) == [("Routine run skipped", True)]
    graph.pause(2, False)
    # The other one started when only the first one failed.
    graph.day(1, "failed")
    assert sent(enabled)[1:] == [("Routine run failed", False)]


def test_a_graph_of_one_routine_has_no_others_to_tell_of(owner, enabled):
    enroll(owner, "routine_problem", at=ACCEPTED)
    alone = graph_tests.saved_schedule(owner.id, "t1")
    db.session.add(alone)
    db.session.flush()
    graph = RoutineGraph(workspace_id=owner.id, request_key="k", digest="d", anchor_id=alone.id, accepted_at=ACCEPTED,
                         plan={"nodes": [{"id": 1, "depends_on": []}]})
    db.session.add(graph)
    db.session.flush()
    db.session.add_all([
        RoutineGraphMember(graph_id=graph.id, node_id=1, schedule_id=alone.id, schedule_created_at=alone.created_at,
                           revision="r"),
        skip_entry(alone, DUE, "invalid_schedule", DUE),
    ])
    mail()
    assert sent(enabled) == [("Routine run skipped", False)]


def test_one_paused_routine_that_stops_the_others_sends_one_email(graph, enabled):
    graph.good_day(0)
    graph.pause(3)
    for number in (1, 2, 3):
        graph.day(number)
    assert graph.mailed() == [(1, 1)] and sent(enabled) == [("Routine run skipped", True)]
    assert "A routine in this graph is paused or no longer eligible." in enabled.messages[0].body
    graph.pause(3, False)
    # A failure right after it is news of its own, and so is the next stop after a good run.
    graph.day(4, "failed")
    assert graph.mailed()[1:] == [(1, 4)]
    graph.good_day(5)
    graph.pause(2)
    graph.day(6)
    graph.day(7)
    assert graph.mailed()[2:] == [(1, 6)]


def test_a_routine_that_was_failing_and_then_stops_for_another_one_sends_both(graph):
    graph.day(0, "failed")
    graph.pause(2)
    graph.day(1)
    graph.day(2)
    assert graph.mailed() == [(1, 0), (1, 1)]


def test_a_stop_is_no_missed_time_in_a_row(graph):
    graph.pause(2)
    graph.day(0)
    graph.pause(2, False)
    for number, mails in ((1, 1), (2, 2)):
        assert fire(graph.repository, graph.bindings, DUE + number * DAY, late=timedelta(hours=2)).code == "misfire"
        mail()
        assert len(graph.mailed()) == mails


def test_a_change_between_two_routines_is_mailed_at_the_next_set_time_once(graph):
    _, _, first = start(graph.repository, graph.bindings)
    done(graph.repository, first)
    graph.pause(3)
    advance_graphs(graph.repository)
    mail()
    assert missed(graph.bindings)[2] == "member_ineligible" and graph.mailed() == []
    graph.day(1)
    graph.day(2)
    assert graph.mailed() == [(1, 1)]


def test_a_graph_that_stood_still_for_weeks_sends_one_email(owner, enabled):
    """Nothing was recorded until now. The first set time after that is the first one that counts."""
    enroll(owner, "routine_problem", at=ACCEPTED)
    graph = Graph(owner, CHAIN)
    graph.pause(3)
    assert JobExecution.query.count() == 0
    for number in (30, 31, 32):
        graph.day(number)
    assert graph.mailed() == [(1, 30)] and len(sent(enabled)) == 1
    assert [len(missed(graph.bindings, DUE + number * DAY)) for number in (30, 31, 32)] == [2, 1, 1]


def test_the_choice_for_every_run_gets_the_same_emails_and_one_more_line(owner, enabled):
    enroll(owner, "schedule_run", at=ACCEPTED)
    graph = Graph(owner, CHAIN)
    graph.good_day(0)
    assert graph.mailed() == [(1, 0), (2, 0), (3, 0)] and sent(enabled) == [("Routine run", False)] * 3
    graph.day(1, "failed")
    assert graph.mailed()[3:] == [(1, 1)] and sent(enabled)[3:] == [("Routine run failed", True)]
    graph.pause(3)
    graph.day(2)
    assert len(graph.mailed()) == 4


def test_a_run_from_before_the_routines_were_linked_says_nothing_about_them(owner, enabled):
    enroll(owner, "routine_problem", at=ACCEPTED - 2 * DAY)
    graph = Graph(owner, CHAIN)
    end(graph.repository, legacy_job(graph.repository, graph.bindings[1], ACCEPTED - DAY / 2), "failed")
    mail()
    assert sent(enabled) == [("Routine run failed", False)]
