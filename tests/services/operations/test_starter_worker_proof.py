"""Phase 03 proof through a real queue, worker, and local Fake Spotify."""

from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from harness.fake_spotify import spotify_id
from raccoon.models.db import JobExecution, RoutineStarterVisit, Schedule, SpotifyGrantErasure, TrackLock, db
from raccoon.services.account_closure import maintain_page
from raccoon.services.operations import planner
from raccoon.services.operations.commands.registry import COMMAND_HANDLERS
from raccoon.services.operations.journal import DurableJournal
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.operations.runtime import OperationRuntime
from raccoon.services.operations.starter_proof import (
    durable_starter_readback,
    durable_starter_rollback,
    starter_readback_candidate,
)
from raccoon.services.routine_slot_evidence import classify
from raccoon.services.routine_starter_report import starter_cohort_report
from raccoon.services.schedule_fire_outcomes import process_scheduled_fire
from raccoon.services.scheduled_admission import GRACE_SECONDS, build_cadence
from raccoon.services.withdrawal_status import read_withdrawal_status
from raccoon.services.workspace_control import withdraw_workspace
from raccoon.shuffle_algorithms import basic
from raccoon.spotify.exceptions import SpotifyWriteRejectedError
from raccoon.worker import OperationWorker
from tests.services.operations.test_crash_recovery import requests_from_the_front
from tests.services.operations.test_read_deferral_budget import make_due
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.operations.test_worker_journal_integration import ProcessStopped
from tests.services.test_credential_refresher import add_workspace
from tests.services.test_credential_refresher import fake_spotify as fake_spotify
from tests.services.test_credential_refresher import fake_spotify_server as fake_spotify_server
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.services.test_credential_refresher import postgres_app as postgres_app

pytestmark = pytest.mark.integration
PUT = "PUT /playlists/{playlist_id}/items"
APPEND = "POST /playlists/{playlist_id}/items"


@pytest.fixture
def started(postgres_app, fake_spotify, monkeypatch, request):
    postgres_app.config.update(WORKER_CONTROL_URL="")
    requested_due_age = getattr(request, "param", timedelta())
    store = fake_spotify.config["STORE"]
    owner = add_workspace()
    target = spotify_id("playlist", "alice-morning-mix")
    playlist = store.playlists[target]
    before = [track.uri for track in store.catalog[:104]]
    before.insert(3, before[0])
    store.replace(playlist, before, "alice")
    # Control only the random draw. Exercise BasicShuffle and its pin handling.
    monkeypatch.setattr(basic, "random", SimpleNamespace(shuffle=list.reverse))
    pin = 0
    unlocked = before[:pin] + before[pin + 1 :]
    after = list(reversed(unlocked))
    after.insert(pin, before[pin])

    due = (datetime.now(timezone.utc) - requested_due_age).replace(second=0, microsecond=0)
    created = due - timedelta(hours=1)
    eligible_at = created - timedelta(minutes=1)
    repository = OperationRepository(db.engine)
    with Session(repository.engine, expire_on_commit=False) as storage, storage.begin():
        schedule = Schedule(
            workspace_id=owner.workspace,
            job_type="shuffle",
            target_playlist_id=target,
            target_playlist_name=playlist.name,
            algorithm_name="BasicShuffle",
            algorithm_params={},
            schedule_type="cron",
            schedule_value=f"{due.minute} {due.hour} * * *",
            timezone="UTC",
            created_at=created,
            definition_changed_at=created,
            starter_policy_version=1,
            starter_first_due_at=due,
        )
        storage.add_all(
            [
                schedule,
                RoutineStarterVisit(
                    workspace_id=owner.workspace,
                    eligible_at=eligible_at,
                    surface="library",
                    credential_generation=owner.binding["credential_generation"],
                    control_generation=owner.binding.get("control_generation", 0),
                ),
                TrackLock(
                    workspace_id=owner.workspace,
                    spotify_playlist_id=target,
                    track_uri=before[pin],
                    position=pin,
                    lock_tier="super",
                ),
            ]
        )
        storage.flush()
        schedule_id, cadence = schedule.id, build_cadence(schedule).fingerprint

    client = postgres_app.test_client()
    with postgres_app.app_context(), client.session_transaction() as session:
        session.update(owner.session)

    def api_request(method, path, *, status=200, **kwargs):
        # Each request releases its SQL transaction before worker execution or report reads.
        with postgres_app.app_context():
            response = client.open(path, method=method, **kwargs)
            body = response.get_json()
            assert response.status_code == status, body
            return body

    def fire(*, observed_at=due):
        return process_scheduled_fire(
            repository,
            schedule_id,
            cadence,
            due,
            clock=lambda: observed_at,
            is_leader=lambda: True,
            default_timezone="UTC",
        )

    def accept(*, manual=False):
        if manual:
            url = f"/api/schedules/{schedule_id}/run"
            review = api_request("GET", url + "-context")["context"]
            body = {"reviewed_scope": review["review_binding"]["scope"]}
            return api_request("POST", url, status=202, json=body)["operation_id"]
        result = fire()
        assert result.state == "admitted", result
        return result.operation_id

    def build():
        return OperationWorker(postgres_app, repository=repository, handlers=COMMAND_HANDLERS, heartbeat_interval=0)

    def writes():
        return [call["operation"] for call in store.calls if call["operation"] in {PUT, APPEND}]

    def withdraw():
        with Session(repository.engine) as storage, storage.begin():
            withdraw_workspace(storage, owner.workspace)

    return SimpleNamespace(
        accept=accept,
        api_request=api_request,
        build=build,
        fire=fire,
        repository=repository,
        store=store,
        playlist=playlist,
        app=fake_spotify,
        before=before,
        after=after,
        pin=pin,
        writes=writes,
        withdraw=withdraw,
        workspace_id=owner.workspace,
        schedule_id=schedule_id,
        eligible_at=eligible_at,
        due=due,
    )


def assert_outcome(case, execution_id, expected, *, count=None):
    row = case.repository.get(execution_id)
    assert row.starter_outcome_version == 1
    assert row.starter_outcome == expected
    assert row.starter_changed_positions == count
    return row


def assert_zero_conversions(case, *rows):
    as_of = case.eligible_at + timedelta(days=14)
    assert all(case.eligible_at <= row.completed_at < as_of for row in rows)
    report = starter_cohort_report(case.repository.engine, as_of=as_of)
    assert report["eligible_workspaces"] == 1
    assert report["verified_workspaces"] == 0
    assert report["mean_elapsed_seconds"] is None


def read_starter_card(case):
    body = case.api_request("GET", "/api/routines", query_string={"routine_id": case.schedule_id})
    (routine,) = (row for row in body["routines"] if row["schedule_id"] == case.schedule_id)
    return routine["starter_progress"]


def assert_exact_activity(case, row, *, outcome):
    activity = case.api_request("GET", "/api/activity", query_string={"execution_id": row.id})["execution"]
    assert activity["id"] == row.id
    assert activity["triggered_by"] == ("manual" if outcome is None else "scheduler")
    assert activity["status"] == row.status
    if outcome is None:
        assert "starter_outcome" not in activity and "starter_outcome_version" not in activity
    else:
        assert activity["starter_outcome_version"] == 1
        assert activity["starter_outcome"] == outcome
        assert activity["starter_changed_positions"] is None
    return activity


def assert_nonverified_consumers(case, row, *, outcome, card_state):
    """Every consumer sees the committed run under the same retained grant."""
    assert_zero_conversions(case, row)
    assert read_starter_card(case) == {
        "state": card_state,
        "execution_id": None if outcome is None else row.id,
        "changed_positions": None,
    }
    assert_exact_activity(case, row, outcome=outcome)


@pytest.mark.parametrize("started", [timedelta(seconds=GRACE_SECONDS + 60)], indirect=True)
def test_terminal_scheduled_skip_stays_on_card_after_manual_success(started):
    observed_at = datetime.now(timezone.utc)
    result = started.fire(observed_at=observed_at)
    assert (result.state, result.code, result.operation_id) == ("skipped", "misfire", None)
    with Session(started.repository.engine) as storage:
        skip_id = storage.scalars(
            select(JobExecution.id).where(
                JobExecution.workspace_id == started.workspace_id,
                JobExecution.schedule_id == started.schedule_id,
            )
        ).one()
    skipped = assert_outcome(started, skip_id, "skipped")
    assert skipped.status == "skipped" and skipped.kind is None
    assert skipped.started_at == started.due
    assert skipped.completed_at == observed_at
    assert started.writes() == []

    expected_card = {"state": "skipped", "execution_id": skip_id, "changed_positions": None}
    assert read_starter_card(started) == expected_card
    exact_skip = assert_exact_activity(started, skipped, outcome="skipped")
    assert exact_skip["scheduled_skip"] == {
        "scheduled_for": started.due.isoformat(),
        "reason": "The scheduler missed the time window for this run.",
    }

    manual_id = started.accept(manual=True)
    assert manual_id != skip_id
    assert started.build().run_once(manual_id)
    manual = started.repository.get(manual_id)
    assert manual.state == "succeeded" and manual.completed_at > skipped.completed_at
    assert manual.starter_incarnation is manual.starter_outcome_version is manual.starter_outcome is None
    assert started.playlist.uris == started.after and started.writes() == [PUT, APPEND]

    assert read_starter_card(started) == expected_card
    assert assert_exact_activity(started, skipped, outcome="skipped") == exact_skip
    exact_manual = assert_exact_activity(started, manual, outcome=None)
    assert "scheduled_skip" not in exact_manual
    assert_zero_conversions(started, skipped, manual)


def test_real_worker_proves_complete_acknowledged_order_with_duplicates_and_pin(started):
    operation_id = started.accept()
    assert started.writes() == []
    assert started.build().run_once(operation_id)
    changed = sum(left != right for left, right in zip(started.before, started.after))
    row = assert_outcome(started, operation_id, "verified", count=changed)
    assert row.state == "succeeded" and row.starter_incarnation
    assert row.journal["result"]["triggered_by"] == "scheduler"
    (plan,) = row.journal["plans"]
    assert [batch["direct_ack"] for batch in plan["batches"]] == [True, True]
    assert plan["batches"][-1]["snapshot_id"] == started.playlist.snapshot_id
    assert started.playlist.uris == started.after
    pinned_uri = started.before[started.pin]
    assert started.playlist.uris[started.pin] == pinned_uri
    assert started.playlist.uris.count(pinned_uri) == 2
    with Session(started.repository.engine) as storage:
        (lock,) = storage.scalars(
            select(TrackLock).where(
                TrackLock.workspace_id == started.workspace_id,
                TrackLock.spotify_playlist_id == started.playlist.id,
            )
        )
        assert (lock.track_uri, lock.position) == (pinned_uri, started.pin)
    assert Counter(started.playlist.uris) == Counter(started.before)
    assert started.writes() == [PUT, APPEND]


@pytest.mark.parametrize(("lost_reply", "track_count"), [(None, 105), ("PUT", 5), ("PUT", 105), ("POST", 105)])
def test_restart_never_replays_acknowledged_or_inferred_batch(started, monkeypatch, lost_reply, track_count):
    before_uris = started.before[:track_count]
    if track_count == 5:
        started.store.replace(started.playlist, before_uris, "alice")
    original = DurableJournal.after_http
    cut_at = lost_reply or "POST"

    def stop(observer, ticket, response):
        _plan, batch = ticket
        if batch["method"] == cut_at:
            if lost_reply is None:
                original(observer, ticket, response)
            raise ProcessStopped()
        original(observer, ticket, response)

    operation_id = started.accept()
    with monkeypatch.context() as patch:
        patch.setattr(DurableJournal, "after_http", stop)
        with pytest.raises(ProcessStopped):
            started.build().run_once(operation_id)
    before = started.repository.get(operation_id)
    assert before.starter_outcome_version is None
    assert started.writes() == ([PUT] if lost_reply == "PUT" else [PUT, APPEND])
    make_due(started, operation_id)
    assert started.build().run_once(operation_id)
    count = sum(left != right for left, right in zip(started.before, started.after))
    row = assert_outcome(
        started,
        operation_id,
        "verified" if lost_reply is None else "uncertain",
        count=count if lost_reply is None else None,
    )
    assert row.state == "succeeded"
    assert classify(row)[0] == ("unverified" if lost_reply else "success")
    methods = [batch["method"] for batch in row.journal["plans"][0]["batches"] if batch.get("inferred")]
    assert methods == ([lost_reply] if lost_reply else [])
    assert started.writes() == ([PUT] if track_count == 5 else [PUT, APPEND])
    assert sorted(started.playlist.uris) == sorted(before_uris)
    assert started.playlist.uris != before_uris
    if lost_reply:
        assert_nonverified_consumers(started, row, outcome="uncertain", card_state="uncertain")


def test_a_run_recorded_from_the_front_finishes_as_recorded_and_is_verified(started, monkeypatch):
    record = DurableJournal.after_http

    def stop_after_first(observer, ticket, response):
        record(observer, ticket, response)
        raise ProcessStopped()

    operation_id = started.accept()
    with monkeypatch.context() as patch:
        patch.setattr(planner, "replacement_requests", requests_from_the_front)
        patch.setattr(DurableJournal, "after_http", stop_after_first)
        with pytest.raises(ProcessStopped):
            started.build().run_once(operation_id)
    assert started.playlist.uris == started.after[:100]
    make_due(started, operation_id)
    assert started.build().run_once(operation_id)
    assert started.playlist.uris == started.after and started.writes() == [PUT, APPEND]
    changed = sum(left != right for left, right in zip(started.before, started.after))
    row = assert_outcome(started, operation_id, "verified", count=changed)
    assert starter_readback_candidate(row, row.journal) == (started.playlist.id, changed)

    def tampered(change):
        journal = deepcopy(row.journal)
        change(journal["plans"][0]["batches"])
        return starter_readback_candidate(row, journal)

    assert tampered(lambda batches: batches.pop()) is None
    assert tampered(lambda batches: batches.reverse()) is None
    assert tampered(lambda batches: batches[1]["body"]["uris"].reverse()) is None
    assert tampered(lambda batches: batches[1].update(path="/playlists/other/items")) is None
    assert tampered(lambda batches: batches[0].update(after_hash=batches[1]["after_hash"])) is None
    assert tampered(lambda batches: batches[1].pop("body")) is None


@pytest.mark.parametrize("case", ["matching_foreign", "previous_snapshot", "partial", "persistent_partial"])
def test_terminal_readback_requires_exact_final_acknowledged_snapshot(started, monkeypatch, case):
    verify = DurableJournal.verify_terminal
    read, ask = OperationRuntime.read_resource, OperationRuntime.read_snapshot
    corrupt_read = False

    def observe(runtime, target):
        value = read(runtime, target)
        if corrupt_read and case in {"partial", "persistent_partial"}:
            value["track_uris"] = value["track_uris"][-100:]
        if corrupt_read and case == "previous_snapshot":
            value["snapshot_id"] = runtime.journal.doc["plans"][0]["batches"][0]["snapshot_id"]
        return value

    def ask_same(runtime, target):
        value = ask(runtime, target)
        if corrupt_read and case in {"partial", "persistent_partial"}:
            value["track_count"] = 100
        if corrupt_read and case == "previous_snapshot":
            value["snapshot_id"] = runtime.journal.doc["plans"][0]["batches"][0]["snapshot_id"]
        return value

    def changed_at_verify(journal, **kwargs):
        nonlocal corrupt_read
        assert kwargs["final_snapshot_resource"] == started.playlist.id
        if case == "matching_foreign":
            started.store.replace(started.playlist, started.after, "alice")
        corrupt_read = True
        try:
            return verify(journal, **kwargs)
        finally:
            corrupt_read = False

    operation_id = started.accept()
    with monkeypatch.context() as patch:
        patch.setattr(DurableJournal, "verify_terminal", changed_at_verify)
        patch.setattr(OperationRuntime, "read_resource", observe)
        patch.setattr(OperationRuntime, "read_snapshot", ask_same)
        assert started.build().run_once(operation_id) is (case == "matching_foreign")
    assert started.writes() == [PUT, APPEND]
    if case == "matching_foreign":
        assert assert_outcome(started, operation_id, "uncertain").state == "needs_attention"
        return
    row = started.repository.get(operation_id)
    assert row.starter_outcome_version is None
    assert row.journal["read_retry"]["attempts"] == 1
    if case == "persistent_partial":
        make_due(started, operation_id, first_deferred_at=datetime.now(timezone.utc) - timedelta(hours=1))
        with monkeypatch.context() as patch:
            patch.setattr(DurableJournal, "verify_terminal", changed_at_verify)
            patch.setattr(OperationRuntime, "read_resource", observe)
            patch.setattr(OperationRuntime, "read_snapshot", ask_same)
            assert started.build().run_once(operation_id)
        row = assert_outcome(started, operation_id, "uncertain")
        assert row.state == "needs_attention"
        assert_nonverified_consumers(started, row, outcome="uncertain", card_state="uncertain")
    else:
        make_due(started, operation_id)
        assert started.build().run_once(operation_id)
        changed = sum(left != right for left, right in zip(started.before, started.after))
        assert_outcome(started, operation_id, "verified", count=changed)
    assert started.writes() == [PUT, APPEND]


@pytest.mark.parametrize("manual", [False, True])
def test_unchanged_or_manual_execution_cannot_qualify(started, monkeypatch, manual):
    if not manual:
        monkeypatch.setattr(basic, "random", SimpleNamespace(shuffle=lambda _values: None))
    operation_id = started.accept(manual=manual)
    assert started.build().run_once(operation_id)
    row = started.repository.get(operation_id)
    assert row.state == "succeeded"
    if manual:
        assert row.starter_incarnation is row.starter_outcome_version is row.starter_outcome is None
        assert started.writes() == [PUT, APPEND]
        assert_nonverified_consumers(started, row, outcome=None, card_state="pending")
    else:
        assert_outcome(started, operation_id, "unchanged")
        assert started.writes() == []
        assert_nonverified_consumers(started, row, outcome="unchanged", card_state="unchanged")


def reject_forward_append(monkeypatch):
    dispatch = OperationRuntime.dispatch

    def reject(runtime, method, path, body):
        if method == "POST" and runtime.journal.doc["phase"] == "forward":
            raise SpotifyWriteRejectedError("Rejected append")
        return dispatch(runtime, method, path, body)

    monkeypatch.setattr(OperationRuntime, "dispatch", reject)


@pytest.mark.parametrize("case", ["app_broken", "externally_edited", "rolled_back"])
def test_partial_write_and_confirmed_rollback_cannot_qualify(started, monkeypatch, case):
    if case == "app_broken":
        started.app.config["FAULTS"].arm({"operation": APPEND, "kind": "user_not_allowed"})
    else:
        reject_forward_append(monkeypatch)
    if case == "externally_edited":
        original = DurableJournal.compensate

        def external_edit_before_compensation(journal):
            assert started.playlist.uris == started.after[-100:]
            started.store.replace(started.playlist, started.playlist.uris, "alice")
            return original(journal)

        monkeypatch.setattr(DurableJournal, "compensate", external_edit_before_compensation)

    operation_id = started.accept()
    assert started.build().run_once(operation_id)
    if case == "rolled_back":
        row = assert_outcome(started, operation_id, "rolled_back")
        assert row.state == "rolled_back"
        assert classify(row) == ("restored", None)
        assert started.playlist.uris == started.before
        assert started.writes() == [PUT, PUT, APPEND]
        assert_nonverified_consumers(started, row, outcome="rolled_back", card_state="failed")
    else:
        row = assert_outcome(started, operation_id, "uncertain")
        assert row.state == "needs_attention"
        assert started.playlist.uris == started.after[-100:]
        if case == "externally_edited":
            assert started.writes() == [PUT]
            assert_nonverified_consumers(started, row, outcome="uncertain", card_state="uncertain")


@pytest.mark.parametrize("boundary", ["before_proof", "after_proof", "restart_after_proof"])
def test_grant_withdrawal_and_recovery_respect_the_terminal_proof_fence(started, monkeypatch, boundary):
    operation_id = started.accept()
    counts = []
    changed = sum(left != right for left, right in zip(started.before, started.after))

    def capture_calls():
        counts.append(len(started.store.calls))

    if boundary == "before_proof":
        persist = OperationRuntime.save_starter_terminal

        def withdraw_before_receipt(runtime, *args):
            started.withdraw()
            capture_calls()
            return persist(runtime, *args)

        monkeypatch.setattr(OperationRuntime, "save_starter_terminal", withdraw_before_receipt)
        assert started.build().run_once(operation_id)
        row = assert_outcome(started, operation_id, "uncertain")
        assert row.state == "needs_attention"
        assert row.journal["result"]["error_code"] == "spotify_access_ended"
        assert durable_starter_readback(row.journal) is None
    else:

        def stop_after_receipt(*args, **kwargs):
            assert durable_starter_readback(started.repository.get(operation_id).journal) == changed
            if boundary == "after_proof":
                started.withdraw()
            capture_calls()
            raise ProcessStopped()

        with monkeypatch.context() as patch:
            patch.setattr(started.repository, "finish", stop_after_receipt)
            with pytest.raises(ProcessStopped):
                started.build().run_once(operation_id)
        make_due(started, operation_id)
        assert started.build().run_once(operation_id)
        assert_outcome(started, operation_id, "verified", count=changed)

    assert counts == [len(started.store.calls)]
    assert started.writes() == [PUT, APPEND]
    if boundary != "restart_after_proof":
        expected = "outcome_unknown" if boundary == "before_proof" else "none"
        with Session(started.repository.engine) as storage:
            assert read_withdrawal_status(storage, started.workspace_id) == expected
            for _ in range(10):
                maintain_page(storage, limit=1)
                if started.repository.get(operation_id) is None:
                    break
            assert started.repository.get(operation_id) is None
            assert read_withdrawal_status(storage, started.workspace_id) == expected
    assert counts == [len(started.store.calls)]


def test_withdrawal_at_finish_rejects_a_durable_but_unattributed_success(started, monkeypatch):
    operation_id = started.accept()
    record_response = DurableJournal.after_http

    def lose_append_reply(observer, ticket, response):
        if ticket[1]["method"] == "POST":
            raise ProcessStopped()
        record_response(observer, ticket, response)

    with monkeypatch.context() as patch:
        patch.setattr(DurableJournal, "after_http", lose_append_reply)
        with pytest.raises(ProcessStopped):
            started.build().run_once(operation_id)
    make_due(started, operation_id)
    finish = started.repository.finish
    provider_calls = []

    def withdraw_before_finish(lease, state, **kwargs):
        if state == "succeeded":
            journal = started.repository.get(operation_id).journal
            assert journal["runtime"]["terminal_finalization"]["done"]
            assert journal["plans"][0]["batches"][-1]["inferred"]
            assert durable_starter_readback(journal) is None
            provider_calls.append(len(started.store.calls))
            started.withdraw()
        return finish(lease, state, **kwargs)

    monkeypatch.setattr(started.repository, "finish", withdraw_before_finish)
    assert started.build().run_once(operation_id)
    row = assert_outcome(started, operation_id, "uncertain")
    assert row.state == "needs_attention"
    assert row.journal["result"]["error_code"] == "spotify_access_ended"
    assert provider_calls == [len(started.store.calls)]
    assert started.writes() == [PUT, APPEND]


@pytest.mark.parametrize("boundary", ["finish_after_withdrawal", "restart_after_withdrawal", "active_restart"])
def test_verified_rollback_can_settle_locally_after_finalization(started, monkeypatch, boundary):
    reject_forward_append(monkeypatch)
    operation_id = started.accept()
    finish = started.repository.finish
    provider_calls = []

    def at_finish(lease, state, **kwargs):
        if state == "rolled_back":
            row = started.repository.get(operation_id)
            assert row.journal["runtime"]["terminal_finalization"]["done"]
            assert row.journal["status"] == "rolled_back"
            assert durable_starter_rollback(row.journal)
            assert row.starter_outcome_version is None
            assert started.playlist.uris == started.before
            assert started.writes() == [PUT, PUT, APPEND]
            provider_calls.append(list(started.store.calls))
            if boundary != "active_restart":
                started.withdraw()
            if boundary != "finish_after_withdrawal":
                raise ProcessStopped()
        return finish(lease, state, **kwargs)

    worker = started.build()
    with monkeypatch.context() as patch:
        patch.setattr(started.repository, "finish", at_finish)
        if boundary == "finish_after_withdrawal":
            assert worker.run_once(operation_id)
        else:
            with pytest.raises(ProcessStopped):
                worker.run_once(operation_id)

    if boundary != "finish_after_withdrawal":
        make_due(started, operation_id)
        worker = started.build()
        worker.api_factory = lambda _: pytest.fail("Settling a durable rollback must stay local")
        assert worker.run_once(operation_id)

    row = assert_outcome(started, operation_id, "rolled_back")
    assert row.state == "rolled_back" and row.status == "failed_rolled_back"
    assert durable_starter_readback(row.journal) is None
    if boundary == "active_restart":
        started.withdraw()
    with Session(started.repository.engine) as storage:
        assert read_withdrawal_status(storage, started.workspace_id) == "none"
        for _ in range(10):
            maintain_page(storage, limit=1)
            receipt = storage.scalar(
                select(SpotifyGrantErasure).where(
                    SpotifyGrantErasure.workspace_id == started.workspace_id,
                    SpotifyGrantErasure.local_erased_at.is_not(None),
                )
            )
            if receipt is not None:
                break
        assert receipt is not None and receipt.outcome_unknown is False
        assert started.repository.get(operation_id) is None
        assert read_withdrawal_status(storage, started.workspace_id) == "none"
    assert provider_calls == [started.store.calls]


def test_withdrawal_before_rollback_receipt_preserves_uncertainty(started, monkeypatch):
    reject_forward_append(monkeypatch)
    operation_id = started.accept()
    persist = OperationRuntime.save_starter_terminal
    provider_calls = []

    def withdraw_before_receipt(runtime, terminal):
        assert terminal["state"] == "rolled_back"
        assert started.playlist.uris == started.before
        provider_calls.append(list(started.store.calls))
        started.withdraw()
        return persist(runtime, terminal)

    monkeypatch.setattr(OperationRuntime, "save_starter_terminal", withdraw_before_receipt)
    assert started.build().run_once(operation_id)

    row = assert_outcome(started, operation_id, "uncertain")
    assert row.state == "needs_attention"
    assert row.journal["result"]["error_code"] == "spotify_access_ended"
    assert not durable_starter_rollback(row.journal)
    with Session(started.repository.engine) as storage:
        assert read_withdrawal_status(storage, started.workspace_id) == "outcome_unknown"
    assert provider_calls == [started.store.calls]
    assert started.writes() == [PUT, PUT, APPEND]
