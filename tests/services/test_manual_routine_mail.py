"""Run now offers a Routine run email only for an opted-in verified completion."""

import sys
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

from shuffify.enums import JOB_STEPS
from shuffify.models.activity_feed import WorkspaceFeedEvent as Event
from shuffify.models.activity_feed import project_source
from shuffify.models.db import ActivityLog, JobExecution, PendingRaidTrack, RaidPlaylistLink, Workspace, db
from shuffify.services import activity_deliveries as delivery
from shuffify.services import activity_email as consent
from shuffify.services.activity_feed import FEED_TYPES, lookup_entry
from shuffify.services.agent_read import parse_ref
from shuffify.services.owner.routines import routine_evidence
from shuffify.services.source_resolver.base import ResolveResult
from tests.routes.live_review_helpers import serving
from tests.routes.test_agent_routine_run import _admit, _args, _browser, _dispatch, _friday
from tests.routes.test_agent_routine_run import worker as worker
from tests.routes.test_mcp_writes import _token
from tests.routes.test_owner_routines import Terminal
from tests.routes.test_owner_routines import browser as browser
from tests.routes.test_owner_routines import cli as cli
from tests.services.operations.test_crash_recovery import uri
from tests.services.operations.test_routine_commands import routine as routine
from tests.services.test_activity_deliveries import Sink, rows
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued
from tests.services.test_routine_incidents import MON, accepted, drain, finish, make_schedule


def _subscribe(owner):
    owner.user.email = "owner@example.test"
    owner.user.email_verified = owner.user.activity_email_claim_current = True
    start = min(MON, delivery.utcnow()) - timedelta(days=1)
    for kind in FEED_TYPES:
        consent.set_preference(db.session, owner.id, kind, True, start)
    db.session.commit()


@pytest.fixture
def sink(db_app, monkeypatch):
    fake = Sink()
    monkeypatch.setitem(db_app.config, "EMAIL_TRANSPORT", fake)
    return fake


def _event(run_id):
    db.session.expire_all()
    return db.session.scalars(select(Event).where(Event.execution_id == run_id, Event.root_id.is_(None))).one()


def _submit(agent, row, surface, monkeypatch, request):
    if surface == "mcp":
        return _admit(agent, _token(agent), row)[1]
    if surface == "web":
        client = _browser(agent)
        path = f"/api/schedules/{row.id}/run"
        with serving(agent.queued.api):
            binding = client.get(path + "-context").json["context"]["review_binding"]
        reply = client.post(path, headers={"Idempotency-Key": "manual"}, json={"reviewed_scope": binding["scope"]})
        assert reply.status_code == 202
        return reply.json["operation_id"]
    command = request.getfixturevalue("cli")
    args = _args(row)
    preview = command("routine", "run", "--routine-ref", args["routine_ref"],
                      "--expected-revision", args["expected_revision"])
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = command("preview", "apply", "--preview-ref", preview["preview_ref"], expected=6)
    return parse_ref("run", row.workspace_id, receipt["run_ref"])


@pytest.mark.parametrize("surface", ["web", "cli", "mcp"])
def test_manual_failure_has_one_linked_entry_and_no_mail(agent, sink, surface, monkeypatch, request):
    monkeypatch.setitem(agent.queued.app.extensions, "interactive_queue_limit", MagicMock())
    row = _friday(agent)
    _subscribe(agent.queued.workspace)
    run_id = _submit(agent, row, surface, monkeypatch, request)
    root = _event(run_id)
    assert not root.email_pending
    assert not delivery.reconcile_activity_email()
    agent.queued.world.revision += 1
    assert _dispatch(agent, run_id).state == "failed"
    assert not agent.queued.world.requests
    assert _event(run_id).id == root.id
    entry = lookup_entry(db.session, row.workspace_id, run_id=run_id, show_spotify=True)
    assert entry["triggered_by"] == "manual" and entry["run"]["status"] == "failed"
    assert not delivery.reconcile_activity_email()
    assert not sum(delivery.drain_activity_deliveries().values())
    assert not rows() and not sink.messages


def test_verified_change_and_no_change_offer_one_message_each(agent, sink):
    token, row = _token(agent), _friday(agent)
    _subscribe(agent.queued.workspace)
    for index in range(2):
        preview, run_id = _admit(agent, token, row)
        assert bool(preview["move_count"]) == (index == 0)
        assert not _event(run_id).email_pending
        assert _dispatch(agent, run_id).state == "succeeded"
        assert delivery.reconcile_activity_email() == 1
        assert delivery.drain_activity_deliveries()["accepted"] == 1
        run = db.session.get(JobExecution, run_id)
        assert project_source(db.session.connection(), run, historical=False) == 0
        db.session.commit()
        assert not delivery.reconcile_activity_email()
    assert [d.activity_type for d in rows()] == ["schedule_run"] * 2
    assert len(sink.messages) == 2


@pytest.mark.parametrize("change", ["dispatched", "malformed", "different_run"])
def test_delivery_rechecks_receipt_after_enrollment(agent, sink, change):
    row = _friday(agent)
    _subscribe(agent.queued.workspace)
    _, run_id = _admit(agent, _token(agent), row)
    assert _dispatch(agent, run_id).state == "succeeded"
    assert delivery.reconcile_activity_email() == 1
    # Model an older producer with the same rendered message and unresolved provider evidence.
    run = db.session.get(JobExecution, run_id, populate_existing=True)
    journal = deepcopy(run.journal)
    if change == "dispatched":
        journal["plans"][0]["batches"][0]["state"] = "dispatched"
    elif change == "malformed":
        journal["plans"][0]["batches"] = 7
    else:
        journal["result"]["execution_id"] = run_id + 1
    run.journal = journal
    db.session.commit()
    assert delivery.drain_activity_deliveries()["canceled"] == 1
    assert rows()[0].attempts == 0 and not sink.messages


@pytest.mark.parametrize("outcome", ["partial", "restored", "unverified"])
def test_manual_terminal_summary_and_older_markers_stay_silent(sink, outcome):
    schedule = make_schedule(db.session)
    _subscribe(db.session.get(Workspace, schedule.workspace_id))
    job = accepted(db.session, schedule, 0, manual=True)
    finish(db.session, job, outcome)
    kind = "schedule_run_rolled_back" if outcome == "restored" else "schedule_run"
    summary = ActivityLog(workspace_id=schedule.workspace_id, activity_type=kind, description="Manual run",
                          metadata_json={"triggered_by": "manual", "execution_id": job.id})
    db.session.add(summary)
    db.session.commit()
    event = _event(job.id)
    assert event.type == kind and event.summary_activity_id == summary.id
    assert not event.email_pending
    event.email_pending = True
    db.session.commit()
    assert not delivery.reconcile_activity_email()
    assert not sum(delivery.drain_activity_deliveries().values())
    assert not rows() and not sink.messages

    # Two consecutive unverified scheduled slots on this routine still open one episode.
    for day in (1, 2):
        finish(db.session, accepted(db.session, schedule, day), "unverified")
        db.session.commit()
        drain()
        delivery.reconcile_activity_email()
        delivery.drain_activity_deliveries()
    assert [d.activity_type for d in rows()] == ["routine_unverified"]
    assert len(sink.messages) == 1


def test_pending_manual_run_and_muted_incident_leave_scheduled_completion_independent(sink):
    schedule = make_schedule(db.session)
    owner = db.session.get(Workspace, schedule.workspace_id)
    _subscribe(owner)
    pending = accepted(db.session, schedule, 0, manual=True)
    pending.status = "running"
    pending.state = "running"
    db.session.commit()
    event = _event(pending.id)
    assert not event.email_pending
    # An older producer marked an active manual job on admission.
    event.email_pending = True
    db.session.commit()
    assert not delivery.reconcile_activity_email()
    assert not rows()
    finish(db.session, pending, "unverified")
    finish(db.session, accepted(db.session, schedule, 1), "partial")
    finish(db.session, accepted(db.session, schedule, 2), "success")
    db.session.commit()
    drain()
    assert delivery.reconcile_activity_email() == 2
    consent.set_preference(db.session, owner.id, "routine_partial", False, delivery.utcnow())
    db.session.commit()
    assert delivery.drain_activity_deliveries()["accepted"] == 1
    assert {d.activity_type: d.state for d in rows()} == {"routine_partial": "canceled", "schedule_run": "accepted"}
    assert _event(pending.id).id == event.id and len(sink.messages) == 1


@pytest.mark.parametrize("kind", list(JOB_STEPS))
@pytest.mark.parametrize("noop", [False, True], ids=["changed", "unchanged"])
def test_completed_routine_mail_uses_verified_effect(routine, sink, kind, noop, monkeypatch):
    _subscribe(routine.workspace)
    if noop:
        monkeypatch.setattr(
            "shuffify.services.source_resolver.public_scraper_pathway.request_with_deadline",
            lambda *args, **kwargs: SimpleNamespace(status_code=404, text="", headers={}),
        )
        for resource in ("source", "collection", "archive"):
            routine.world.playlists[resource]["track_uris"] = []
        if "shuffle" in JOB_STEPS[kind]:
            routine.world.playlists["target"]["track_uris"] = []
    row, _ = routine.enqueue(kind, params={"target_size": 3, "rotation_count": 1} if kind == "rotate" else {})
    completed = routine.run(row)
    assert completed.state == "succeeded"
    assert bool(routine.world.writes) is not noop
    effect, _, _ = routine_evidence(row.id, completed.state, completed.journal)
    assert effect == ("unchanged_verified" if noop else "target_verified")
    if noop:
        _assert_missing_proof_rejected(completed)
    assert delivery.reconcile_activity_email() == 1
    assert delivery.drain_activity_deliveries()["accepted"] == 1
    assert len(sink.messages) == 1


def _assert_missing_proof_rejected(completed):
    def check(journal):
        effect, positions, _ = routine_evidence(completed.id, completed.state, journal)
        assert (effect, positions) == ("unknown", None)

    journal = deepcopy(completed.journal)
    journal["boundaries"]["accepted"].pop()
    check(journal)
    journal = deepcopy(completed.journal)
    journal["boundaries"]["current"] = {"name": "extra"}
    check(journal)
    for index, boundary in enumerate(completed.journal["boundaries"]["accepted"]):
        for key in boundary["result"]["before"]:
            journal = deepcopy(completed.journal)
            journal["boundaries"]["accepted"][index]["result"]["after"][key]["snapshot_id"] = "different"
            check(journal)
        if boundary["name"] in ("raid", "drip"):
            journal = deepcopy(completed.journal)
            journal["boundaries"]["accepted"][index]["result"].pop("receipt")
            check(journal)
    if completed.journal["plans"]:
        journal = deepcopy(completed.journal)
        journal["plans"][0]["batches"] = [{"state": "dispatched"}]
        check(journal)


@pytest.mark.parametrize("mode", ["manual", "scheduler", "direct"])
@pytest.mark.parametrize("partial", [True, False])
def test_collect_source_failure_delivery_follows_its_origin(routine, sink, monkeypatch, mode, partial):
    _subscribe(routine.workspace)
    monkeypatch.setattr(
        "shuffify.services.operations.executors.raid.SourceResolver.resolve",
        lambda *args, **kwargs: ResolveResult([uri(5)] if partial else [], "fixture", False, partial=partial),
    )
    row, _ = routine.enqueue("raid", direct=mode == "direct", origin="scheduler" if mode == "scheduler" else "manual")
    completed = routine.run(row)
    assert completed.state == "failed"
    root = db.session.scalar(select(Event).where(Event.type == "raid_source_resolve_failed"))
    assert root is not None and root.email_pending is (mode != "manual")
    entry = lookup_entry(db.session, routine.workspace.id, entry_id=root.id, show_spotify=True)
    assert entry.get("triggered_by") == (None if mode == "direct" else mode)
    delivery.reconcile_activity_email()
    delivery.drain_activity_deliveries()
    submitted = [m for m in rows() if m.activity_type == root.type and m.state == "accepted"]
    assert len(submitted) == int(mode != "manual")
    if mode == "manual":
        assert not sink.messages
        assert not root.email_pending
        root.email_pending = True
        db.session.commit()
        assert not delivery.reconcile_activity_email()


def test_source_failure_delivery_rechecks_origin_before_submission(routine, sink):
    _subscribe(routine.workspace)
    source = ActivityLog(workspace_id=routine.workspace.id, activity_type="raid_source_resolve_failed",
                         description="Source lookup failed.", metadata_json={})
    db.session.add(source)
    db.session.commit()
    assert delivery.reconcile_activity_email() == 1
    source.metadata_json = {"triggered_by": "manual"}
    db.session.commit()
    assert delivery.drain_activity_deliveries()["canceled"] == 1
    assert not sink.messages


@pytest.mark.parametrize("expected_positions", [None, 0, 2], ids=["collect", "same-order", "changed-order"])
@pytest.mark.parametrize("selected", [False, True], ids=["already-present", "two-new"])
@pytest.mark.parametrize("tamper", [False, True])
def test_saved_collect_verifies_inbox_independently_of_shuffle(routine, sink, monkeypatch, expected_positions,
                                                              selected, tamper):
    _subscribe(routine.workspace)
    db.session.delete(RaidPlaylistLink.query.one())
    db.session.commit()
    if not selected:
        routine.world.playlists["source"]["track_uris"] = [uri(1), uri(2)]
    if expected_positions == 0:
        monkeypatch.setattr("shuffify.shuffle_algorithms.basic.BasicShuffle.shuffle",
                            lambda self, tracks, **kwargs: [track["uri"] for track in tracks])
    row, _ = routine.enqueue("raid" if expected_positions is None else "raid_and_shuffle")
    completed = routine.run(row)
    assert completed.state == "succeeded"
    assert {item.track_uri for item in PendingRaidTrack.query.all()} == ({uri(5), uri(7)} if selected else set())
    assert len(routine.world.writes) == (1 if expected_positions else 0)
    effect, positions, detail = routine_evidence(row.id, completed.state, completed.journal)
    expected = "inbox_verified" if selected else "unchanged_verified"
    assert effect == ("target_verified" if expected_positions else expected)
    assert positions == expected_positions
    assert detail.steps[0].bookkeeping[0].affected_count == (2 if selected else 0)
    if expected_positions == 0:
        _assert_missing_proof_rejected(completed)
        altered = deepcopy(completed.journal)
        altered["boundaries"]["accepted"][1]["result"]["result"]["tracks_added"] = 2
        assert routine_evidence(row.id, completed.state, altered)[0] == "unknown"
        altered = deepcopy(completed.journal)
        altered["result"]["result_detail"]["steps"][1]["counts"]["tracks_reordered"] = 2
        assert routine_evidence(row.id, completed.state, altered)[0] == "unknown"
    elif expected_positions:
        # An extra batch attributed to Collect cannot stand in for its local receipt.
        altered = deepcopy(completed.journal)
        altered["plans"].append(deepcopy(altered["plans"][0]))
        collect, shuffle = altered["boundaries"]["accepted"]
        collect["end"] = shuffle["start"] = 1
        shuffle["end"] = 2
        assert routine_evidence(row.id, completed.state, altered)[0] == "unknown"
    assert delivery.reconcile_activity_email() == 1
    if tamper:
        altered = deepcopy(completed.journal)
        altered["boundaries"]["accepted"][0]["result"]["receipt"]["staged_ids"] = [9]
        assert routine_evidence(row.id, completed.state, altered)[0] == "unknown"
        db.session.get(JobExecution, row.id, populate_existing=True).journal = altered
        db.session.commit()
        assert delivery.drain_activity_deliveries()["canceled"] == 1 and not sink.messages
    else:
        assert delivery.drain_activity_deliveries()["accepted"] == len(sink.messages) == 1


@pytest.mark.parametrize("kind", ["drip", "raid_and_drip"])
def test_missing_collection_cannot_complete_saved_drip(routine, sink, kind):
    _subscribe(routine.workspace)
    db.session.delete(RaidPlaylistLink.query.one())
    db.session.commit()
    row, _ = routine.enqueue(kind)
    completed = routine.run(row)
    assert completed.state == "failed" and completed.journal["result"]["error_code"] == "link_required"
    assert PendingRaidTrack.query.count() == (2 if kind == "raid_and_drip" else 0)
    assert not routine.world.writes
    assert not delivery.reconcile_activity_email()
    assert not sum(delivery.drain_activity_deliveries().values()) and not sink.messages
