"""Pausing and resuming one of several linked routines, from the page."""

from datetime import datetime, timedelta, timezone

import pytest

from raccoon.models import RoutineGraph, Schedule, db
from raccoon.services.schedule_utils import schedule_revision
from raccoon.services.worker_control import WorkerControlClient
from tests.paths import api_path
from tests.routes.test_linked_routine_deletion import page as page  # noqa: F401


@pytest.fixture(autouse=True)
def worker(monkeypatch):
    """The worker keeps a timer for the first of the linked routines only, and none for a paused one."""
    due = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    def registrations(_client, ids):
        first = {graph.anchor_id for graph in RoutineGraph.query}
        return {"leader": True, "scheduler_running": True, "generation": "g", "effective_timezone": "UTC",
                "registrations": {str(row.id): {
                    "installed_revision": schedule_revision(row), "effective_timezone": row.timezone or "UTC",
                    "next_run_at": due,
                } for row in Schedule.query.filter(Schedule.id.in_(first & set(ids))) if row.is_enabled}}

    monkeypatch.setattr(WorkerControlClient, "registrations", registrations)
    monkeypatch.setattr(WorkerControlClient, "refresh", lambda _client: None)


def switch(page, index, enabled):  # noqa: F811
    reply = page.client.put(api_path(f"/routines/{page.ids[index]}/state"), json={
        "desired_enabled": enabled, "expected_revision": schedule_revision(page.row(index)),
    })
    db.session.expire_all()
    assert reply.status_code == 200, reply.json
    return reply.json


def shown(row):
    return row["state"], row["registration"], row["graph"]["reason"]


def test_a_resumed_routine_answers_with_the_state_the_list_shows(page):  # noqa: F811
    for index in (1, 2):
        assert switch(page, index, False)["state"] == "paused"
        resumed = switch(page, index, True)
        assert (resumed["state"], resumed["registration"]["status"]) == ("active", "registered")
        assert resumed["registration"]["next_run_at"] is None  # it starts after the one before it
        assert shown(resumed) == shown(page.rows()[page.ids[index]])


def test_a_resumed_routine_still_needs_attention_while_the_first_one_is_paused(page):  # noqa: F811
    switch(page, 1, False)
    switch(page, 0, False)
    resumed = switch(page, 1, True)
    assert resumed["state"] == "needs_attention" and resumed["graph"]["reason"] == "member_ineligible"
    assert shown(resumed) == shown(page.rows()[page.ids[1]])
