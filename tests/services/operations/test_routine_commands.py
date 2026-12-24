"""One queued identity owns routine steps, accepted receipts, and terminal reporting."""

import importlib
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from raccoon.enums import SnapshotType
from raccoon.models.db import (
    ActivityLog,
    JobExecution,
    PendingRaidTrack,
    PlaylistPair,
    PlaylistSnapshot,
    RaidPlaylistLink,
    Schedule,
    TrackLock,
    UpstreamSource,
    db,
)
from raccoon.schemas.playlist_setup_requests import DRIP_COUNT_RANGE
from raccoon.services.operations import journal
from raccoon.services.operations.commands.routine_capture import capture_direct, capture_schedule
from raccoon.services.operations.commands.routine_facts import input_key, plan_key
from raccoon.services.operations.executors import rotate
from raccoon.services.operations.journal import READ_DEADLINE_LIMIT, READ_DEFERRAL_LIMIT, READ_DEFERRAL_WINDOW_SECONDS
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.operations.runtime import OperationRuntime
from raccoon.services.source_resolver.base import ResolveResult
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.auth import TokenInfo
from raccoon.spotify.deadline import SpotifyDeadlineError
from raccoon.spotify.exceptions import SpotifyForbiddenError, SpotifyRateLimitError
from raccoon.worker import OperationWorker
from tests.playlist_setup_fixtures import collect_sources
from tests.services.operations.recovery_faults import (
    after_batches,
    assert_both_held,
    crash_after_checkpoint,
    crash_after_commit,
    exhaust_recovery_reads,
    fail_journal_read,
    fail_reads,
    proof_saved,
    recovery_deadline,
)
from tests.services.operations.test_crash_recovery import Crash, World, expire_lease, uri
from tests.services.operations.test_read_deferral_budget import make_due
from tests.workspaces import new_workspace


def asked_only_about_access(routine, row):
    """Whether Spotify was asked for nothing but the details of the run's own playlists, before its turn."""
    return len(routine.factories) == 1 and routine.reads == sorted(row.targets) and routine.world.writes == []


def handlers():
    module = importlib.import_module("raccoon.services.operations.commands.routines")
    return {name: getattr(module, name) for name in ("schedule_run", "raid_now", "drip_now", "raid_and_drip")}


@pytest.fixture
def routine(db_app, sample_token, monkeypatch):
    from raccoon.shuffle_algorithms.basic import BasicShuffle

    monkeypatch.setattr(
        BasicShuffle, "shuffle", lambda self, tracks, **kwargs: [track["uri"] for track in reversed(tracks)]
    )
    workspace = new_workspace(spotify_id="owner")
    db.session.add(workspace)
    db.session.commit()
    rows = [
        RaidPlaylistLink(
            workspace_id=workspace.id,
            target_playlist_id="target",
            target_playlist_name="Target",
            raid_playlist_id="collection",
            raid_playlist_name="Collection",
            drip_count=2,
            drip_enabled=True,
        ),
        PlaylistPair(
            workspace_id=workspace.id,
            production_playlist_id="target",
            production_playlist_name="Target",
            archive_playlist_id="archive",
            archive_playlist_name="Archive",
        ),
        UpstreamSource(
            workspace_id=workspace.id,
            target_playlist_id="target",
            source_playlist_id="source",
            source_type="own",
            source_name="Source",
            raid_count=2,
        ),
    ]
    db.session.add_all(rows)
    db.session.commit()
    world = World([uri(1), uri(2), uri(3)])
    for resource, values in [("collection", [uri(4), uri(4)]), ("archive", [uri(6)]), ("source", [uri(5), uri(7)])]:
        world.playlists[resource] = deepcopy(world.playlists["target"])
        world.playlists[resource]["track_uris"] = values
        world.playlists[resource]["metadata"]["name"] = resource.title()
    repository = OperationRepository()
    factories, reads, source_reads = [], [], []

    def factory(_user):
        factories.append(_user.id)
        api = SpotifyAPI(TokenInfo.from_dict(sample_token), auto_refresh=False)

        def metadata(resource, **kwargs):
            reads.append(resource)
            value = world.read(resource)
            return {
                "id": resource,
                "owner": {"id": "owner"},
                "collaborative": False,
                "items": {"total": len(value["track_uris"])},
                "snapshot_id": value["snapshot_id"],
                "description": None,
                **value["metadata"],
            }

        def tracks(resource, **kwargs):
            reads.append(resource)
            if resource == "source":
                source_reads.append(resource)
            return [
                {"uri": value, "name": value, "artists": [], "type": "track"}
                for value in world.read(resource)["track_uris"]
            ]

        def items(resource, limit=100, offset=0, fields=None):
            values = tracks(resource)
            dates = world.playlists[resource].get("track_added_at", ["2026-01-01T00:00:00Z"] * len(values))
            return {
                "offset": offset,
                "total": len(values),
                "next": (
                    f"https://api.spotify.com/v1/playlists/{resource}/items?offset={offset + limit}&limit={limit}"
                    if offset + limit < len(values) else None
                ),
                "items": [
                    {"added_at": dates[index], "track": value}
                    for index, value in enumerate(values[offset : offset + limit], start=offset)
                ],
            }

        def send(method, url, **kwargs):
            value = world.dispatch(method, urlsplit(url).path.removeprefix("/v1"), kwargs["json"])
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(value).encode() if value else b""
            return response

        api.get_playlist = api.get_playlist_summary = metadata
        api.get_playlist_tracks, api.get_playlist_items_raw = tracks, items
        api.get_tracks = lambda values: [{"uri": value, "name": value, "artists": []} for value in values]
        api._http._session.request = send
        return api

    def enqueue(kind="raid", *, direct=False, enabled=True, origin="manual", params=None, reviewed=None,
                source_ids=None, algorithm="BasicShuffle"):
        if direct:
            with Session(db.engine) as storage:
                command = capture_direct(storage, workspace.id, "target", kind, reviewed=reviewed)
        else:
            schedule = Schedule(
                workspace_id=workspace.id,
                target_playlist_id="target",
                target_playlist_name="Target",
                job_type=kind,
                algorithm_name=algorithm,
                algorithm_params=params or {},
                source_playlist_ids=source_ids or [],
                is_enabled=enabled,
                schedule_type="interval",
                schedule_value="daily",
            )
            db.session.add(schedule)
            db.session.commit()
            with Session(db.engine) as storage:
                command = capture_schedule(storage, workspace.id, schedule.id, triggered_by=origin, reviewed=reviewed)
        row = repository.enqueue(
            kind=command.kind,
            workspace_id=workspace.id,
            targets=command.reserved_targets,
            schedule_id=command.definition.schedule_id,
            scheduled_for=datetime.now(timezone.utc) if origin == "scheduler" else None,
            payload={"version": 1, "command": command.model_dump(mode="json")},
        )
        return row, command

    def run(row, *, finished=True):
        worker = OperationWorker(
            db_app, repository=repository, handlers=handlers(), api_factory=factory, heartbeat_interval=0
        )
        assert worker.run_once(row.id) is finished, (repository.get(row.id).state, len(world.writes))
        return repository.get(row.id)

    return SimpleNamespace(
        workspace=workspace,
        repository=repository,
        world=world,
        factory=factory,
        factories=factories,
        reads=reads,
        source_reads=source_reads,
        enqueue=enqueue,
        run=run,
        app=db_app,
    )


@pytest.mark.parametrize("kind", ["raid", "shuffle", "raid_and_shuffle", "raid_and_drip", "rotate", "drip"])
def test_all_saved_routines_use_one_identity_and_explicit_terminal_receipts(routine, kind):
    params = {"target_size": 3, "rotation_count": 1} if kind == "rotate" else {}
    row, command = routine.enqueue(kind, params=params)
    completed = routine.run(row)
    assert completed.state == "succeeded"
    result = completed.journal["result"]
    assert result["execution_id"] == row.id
    assert result["execution_state"] == "recorded"
    assert result["triggered_by"] == "manual"
    assert result["status"] == "success"
    assert result["result_detail"]["detail_status"] == "available"
    assert JobExecution.query.count() == 1
    assert len(routine.factories) == 1
    assert len(completed.journal["boundaries"]["accepted"]) == len(command.steps)
    assert all(snapshot.job_execution_id == row.id for snapshot in PlaylistSnapshot.query.all())
    assert ActivityLog.query.filter_by(activity_type="schedule_run").count() == 1


@pytest.fixture
def resumed_swap(routine, monkeypatch):
    row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    read = routine.world.read

    def pause_after_adds(resource):
        if len(routine.world.writes) == 2:
            raise SpotifyDeadlineError("Both adds landed")
        return read(resource)

    with monkeypatch.context() as patch:
        patch.setattr(routine.world, "read", pause_after_adds)
        routine.run(row, finished=False)
    assert len(routine.world.writes) == 2
    make_due(routine, row.id)
    return row


def timeout_verification(monkeypatch, *, retry_after=None):
    verify = rotate.verify_resources

    def verify_after_writes(runtime, desired, label):
        # Earlier playlists succeed on each resume and must not reset the last one's budget.
        items = runtime.api.get_playlist_items_raw
        last = next(reversed(desired))

        def timeout(resource, **kwargs):
            if resource == last:
                if retry_after is not None:
                    raise SpotifyRateLimitError("Long wait", retry_after=retry_after)
                raise SpotifyDeadlineError("Spotify retry would exceed the request deadline.")
            return items(resource, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(runtime.api, "get_playlist_items_raw", timeout)
            return verify(runtime, desired, label)

    monkeypatch.setattr(rotate, "verify_resources", verify_after_writes)


def advance_journal_clock(patch, seconds):
    class Advanced(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=seconds)

    patch.setattr(journal, "datetime", Advanced)


@pytest.mark.parametrize("external_edit", [False, True])
def test_resumed_swap_defers_final_read_without_repeating_writes(routine, resumed_swap, monkeypatch, external_edit):
    row = resumed_swap
    with monkeypatch.context() as patch:
        timeout_verification(patch)
        waiting = routine.run(row, finished=False)
    assert waiting.state == "running" and waiting.lease_owner is None
    assert "accept.rotate" not in waiting.journal["runtime"]["local_steps"]
    assert [method for method, _, _ in routine.world.writes] == ["POST", "POST", "DELETE", "DELETE"]
    if external_edit:
        routine.world.playlists["target"].update(track_uris=[uri(99)], snapshot_id="external")
    expected = deepcopy(routine.world.playlists)
    make_due(routine, row.id)
    completed = routine.run(row)
    assert len(routine.world.writes) == 4 and routine.world.playlists == expected
    if external_edit:
        assert completed.state == "needs_attention"
        assert "accept.rotate" not in completed.journal["runtime"]["local_steps"]
    else:
        assert completed.state == "succeeded"
        assert "read_retry" not in completed.journal
        assert [step["name"] for step in completed.journal["boundaries"]["accepted"]] == ["rotate"]
        assert "accept.rotate" in completed.journal["runtime"]["local_steps"]
        assert ActivityLog.query.filter_by(activity_type="schedule_run").count() == 1
        following, _ = routine.enqueue("shuffle", origin="scheduler")
        assert following.state == "queued"


def defer_until_verification_limit(routine, row, monkeypatch, *, elapsed=False):
    """Leave the next worker to exhaust the deadline count or the elapsed window."""
    timeout_verification(monkeypatch)
    attempts = 1 if elapsed else READ_DEADLINE_LIMIT - 1
    first = datetime.now(timezone.utc) - timedelta(seconds=READ_DEFERRAL_WINDOW_SECONDS + 1) if elapsed else None
    for attempt in range(1, attempts + 1):
        retry = routine.run(row, finished=False).journal["read_retry"]
        assert retry["deadline_expiries"] == attempt
        make_due(routine, row.id, first_deferred_at=first)


@pytest.mark.parametrize("expiry", ["deadline", "restart", "elapsed"])
def test_exhausted_swap_verification_keeps_acknowledged_writes(routine, resumed_swap, monkeypatch, expiry):
    row = resumed_swap
    defer_until_verification_limit(routine, row, monkeypatch, elapsed=expiry == "elapsed")
    if expiry == "restart":
        crash_after_checkpoint(routine, row, monkeypatch, lambda document: document.get("abort"))

    completed = routine.run(row)
    assert completed.state == "needs_attention"
    assert completed.journal["recovery"]["reason"] == "read_retry_exhausted"
    assert completed.journal["result"]["error_code"] == "needs_attention"
    assert "accept.rotate" not in completed.journal["runtime"]["local_steps"]
    assert not completed.journal["compensation"]
    assert len(routine.world.writes) == 4


def test_stale_final_verification_is_bounded_despite_fresh_reconciliation(routine, resumed_swap, monkeypatch):
    row = resumed_swap
    verify = rotate.verify_resources
    before_removals = deepcopy(routine.world.playlists["target"])

    def stale(runtime, desired, label):
        with monkeypatch.context() as patch:
            patch.setitem(routine.world.playlists, "target", before_removals)
            return verify(runtime, desired, label)

    monkeypatch.setattr(rotate, "verify_resources", stale)
    for attempt in range(1, READ_DEFERRAL_LIMIT):
        retry = routine.run(row, finished=False).journal["read_retry"]
        assert retry["attempts"] == attempt
        make_due(routine, row.id)
    completed = routine.run(row)
    assert completed.state == "needs_attention"
    assert completed.journal["recovery"]["reason"] == "read_retry_exhausted"
    assert len(routine.world.writes) == 4


@pytest.mark.parametrize("expiry", ["deadline", "elapsed"])
def test_parked_swap_verification_survives_reconciliation_outage(routine, resumed_swap, monkeypatch, expiry):
    row = resumed_swap
    with monkeypatch.context() as patch:
        timeout_verification(patch)
        routine.run(row, finished=False)
    first = datetime.now(timezone.utc) - timedelta(seconds=READ_DEFERRAL_WINDOW_SECONDS - 60)
    make_due(routine, row.id, first_deferred_at=first)
    if expiry == "elapsed":
        fail_reads(routine, monkeypatch, 1, lambda: SpotifyRateLimitError("Long wait", retry_after=120),
                   then_read=False)
    else:
        fail_reads(routine, monkeypatch, READ_DEADLINE_LIMIT, recovery_deadline)
    for _ in range(1 if expiry == "elapsed" else READ_DEADLINE_LIMIT - 1):
        retry = routine.run(row, finished=False).journal["read_retry"]
        assert retry["parked"]
        make_due(routine, row.id)
    if expiry == "elapsed":
        cutoff = first + timedelta(seconds=READ_DEFERRAL_WINDOW_SECONDS)
        assert datetime.fromisoformat(retry["next_attempt_at"]) <= cutoff
        advance_journal_clock(monkeypatch, 120)

    completed = routine.run(row)
    assert completed.state == "needs_attention"
    assert completed.journal["recovery"]["reason"] == "read_retry_exhausted"
    assert len(routine.world.writes) == 4


def test_swap_verification_hold_checkpoint_outage(routine, resumed_swap, monkeypatch):
    row = resumed_swap
    defer_until_verification_limit(routine, row, monkeypatch, elapsed=True)
    checkpoint = routine.repository.checkpoint

    def fail_hold(lease, document, **options):
        if document.get("abort"):
            raise OperationalError("Saving review", {}, Exception())
        return checkpoint(lease, document, **options)

    with monkeypatch.context() as patch:
        patch.setattr(routine.repository, "checkpoint", fail_hold)
        routine.run(row, finished=False)
    expire_lease(routine.repository, row.id)
    completed = routine.run(row)
    assert completed.state == "needs_attention"
    assert completed.journal["recovery"]["reason"] == "read_retry_exhausted"
    assert len(routine.world.writes) == 4


def swap_with_failed_checkpoint(routine, monkeypatch, outage):
    row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    first_retry = outage in ("initial", "rate_limit")
    if not first_retry:
        with monkeypatch.context() as patch:
            timeout_verification(patch)
            routine.run(row, finished=False)
        make_due(routine, row.id)

    if outage == "reconciliation_release":
        def timeout(resource):
            raise recovery_deadline()

        with monkeypatch.context() as patch:
            patch.setattr(routine.world, "read", timeout)
            waiting = routine.run(row, finished=False)
        assert waiting.journal["read_retry"]["parked"]
        make_due(routine, row.id)

    checkpoint = routine.repository.checkpoint
    failed = False

    def fail_once(lease, document, **options):
        nonlocal failed
        retry = document.get("read_retry", {})
        saving_retry = first_retry and retry
        clearing_reconciliation = outage == "reconciliation_release" and retry and "key" not in retry
        clearing_verification = outage in ("verification_release", "lost_release_reply") and not retry
        if not failed and (saving_retry or clearing_reconciliation or clearing_verification):
            failed = True
            if outage == "lost_release_reply":
                checkpoint(lease, document, **options)
            advance_journal_clock(patch, 10)
            raise OperationalError("Saving read retry", {}, Exception())
        return checkpoint(lease, document, **options)

    with monkeypatch.context() as patch:
        if first_retry:
            timeout_verification(patch, retry_after=120 if outage == "rate_limit" else None)
        patch.setattr(routine.repository, "checkpoint", fail_once)
        started = datetime.now(timezone.utc)
        waiting = routine.run(row, finished=False)
    assert failed and len(routine.world.writes) == 4
    if outage == "rate_limit":
        assert waiting.lease_expires_at.replace(tzinfo=timezone.utc) >= started + timedelta(seconds=119)
    make_due(routine, row.id)
    return row


@pytest.mark.parametrize("outage", ["initial", "rate_limit", "reconciliation_release", "verification_release"])
def test_swap_retry_checkpoint_outage_preserves_writes_until_acceptance(routine, monkeypatch, outage):
    row = swap_with_failed_checkpoint(routine, monkeypatch, outage)
    completed = routine.run(row)
    assert completed.state == "succeeded"
    assert "accept.rotate" in completed.journal["runtime"]["local_steps"]
    assert len(routine.world.writes) == 4


@pytest.mark.parametrize("interruption", [
    "initial", "lost_release_reply", "prefix", "last_ack", "proof", "legacy_prefix", "legacy_last_ack",
])
def test_interrupted_swap_only_compensates_a_partial_swap_on_read_exhaustion(routine, monkeypatch, interruption):
    if interruption in ("initial", "lost_release_reply"):
        row = swap_with_failed_checkpoint(routine, monkeypatch, interruption)
    else:
        row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})

        boundary = interruption.removeprefix("legacy_")

        stop = {"prefix": after_batches(2), "last_ack": after_batches(4), "proof": proof_saved}[boundary]
        saved = crash_after_checkpoint(routine, row, monkeypatch, stop)
        assert proof_saved(saved) is (boundary == "proof")
        if interruption.startswith("legacy_"):
            document = deepcopy(routine.repository.get(row.id).journal)
            document["boundaries"]["current"].pop("verification_end")
            with routine.repository.engine.begin() as connection:
                connection.execute(update(JobExecution).where(JobExecution.id == row.id).values(journal=document))

    completed = exhaust_recovery_reads(routine, row, monkeypatch, routine.run)
    assert "accept.rotate" not in completed.journal["runtime"]["local_steps"]
    assert not completed.journal["boundaries"]["accepted"]
    calls = [write[:2] for write in routine.world.writes]
    assert calls[:2] == [("POST", "/playlists/archive/items"), ("POST", "/playlists/target/items")]
    if interruption in ("prefix", "legacy_prefix"):
        assert completed.state == "rolled_back"
        assert calls[2:] == [("PUT", "/playlists/archive/items"), ("PUT", "/playlists/target/items")]
        assert routine.world.playlists["target"]["track_uris"] == [uri(1), uri(2), uri(3)]
        assert routine.world.playlists["archive"]["track_uris"] == [uri(6)]
        assert routine.enqueue("shuffle")[0].state == "queued"
        return
    assert completed.state == "needs_attention"
    assert completed.journal["recovery"]["reason"] == "read_retry_exhausted"
    assert calls[2:] == [("DELETE", "/playlists/target/items"), ("DELETE", "/playlists/archive/items")]
    outgoing, = routine.world.writes[0][2]["uris"]
    original = [uri(1), uri(2), uri(3)]
    original.remove(outgoing)
    assert routine.world.playlists["target"]["track_uris"] == [*original, uri(6)]
    assert routine.world.playlists["archive"]["track_uris"] == [outgoing]
    assert_both_held(routine, row)


@pytest.mark.parametrize("cause", ["refused write", "read exhaustion"])
def test_a_swap_stopped_after_a_removal_returns_the_track_before_it_rewrites_a_playlist(routine, monkeypatch, cause):
    row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    if cause == "refused write":
        dispatch, refusals = routine.world.dispatch, [SpotifyForbiddenError("Refused")]

        def refuse_the_last_write(method, path, body):
            if len(routine.world.writes) == 3 and refusals:
                raise refusals.pop()
            return dispatch(method, path, body)

        monkeypatch.setattr(routine.world, "dispatch", refuse_the_last_write)
        completed = routine.run(row)
    else:
        crash_after_checkpoint(routine, row, monkeypatch, after_batches(3))
        completed = exhaust_recovery_reads(routine, row, monkeypatch, routine.run)

    assert completed.state == "rolled_back"
    removed, returned, *rewritten = routine.world.writes[2:]
    assert removed[:2] == ("DELETE", "/playlists/target/items")
    assert returned == ("POST", "/playlists/target/items", {"uris": routine.world.writes[0][2]["uris"]})
    assert [write[:2] for write in rewritten] == [
        ("PUT", "/playlists/archive/items"), ("PUT", "/playlists/target/items"),
    ]
    assert routine.world.playlists["target"]["track_uris"] == [uri(1), uri(2), uri(3)]
    assert routine.world.playlists["archive"]["track_uris"] == [uri(6)]


@pytest.mark.parametrize("fail_at", [2, 3, 4], ids=["runtime", "journal", "recovery"])
def test_swap_recovery_startup_read_outage_keeps_acknowledged_writes(routine, monkeypatch, fail_at):
    row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    crash_after_checkpoint(routine, row, monkeypatch, after_batches(4))
    with monkeypatch.context() as patch:
        fail_journal_read(routine, patch, fail_at)
        waiting = routine.run(row, finished=False)
    assert waiting.state == "running" and waiting.lease_owner is None
    assert not waiting.journal.get("compensation") and len(routine.world.writes) == 4
    make_due(routine, row.id)
    completed = routine.run(row)
    assert completed.state == "succeeded" and "accept.rotate" in completed.journal["runtime"]["local_steps"]
    assert len(routine.world.writes) == 4


def test_interrupted_swap_batch_retry_cannot_mask_proof_publication_failure(routine, monkeypatch):
    row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    before_batch = journal.DurableJournal._before_batch

    def deadline():
        raise SpotifyDeadlineError("Before the final dispatch")

    def before_last(self, step, item):
        result = before_batch(self, step, item)
        if len(routine.world.writes) == 3:
            patch.setattr(journal, "check_deadline", deadline)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(journal.DurableJournal, "_before_batch", before_last)
        waiting = routine.run(row, finished=False)
    assert waiting.journal["read_retry"]["key"].startswith("forward:batch:")
    make_due(routine, row.id)
    crash_after_checkpoint(routine, row, monkeypatch, after_batches(4))
    checkpoint = routine.repository.checkpoint

    def fail_proof(lease, document, **options):
        current = document.get("boundaries", {}).get("current") or {}
        if current.get("verified"):
            raise OperationalError("Publishing proof", {}, Exception())
        return checkpoint(lease, document, **options)

    monkeypatch.setattr(routine.repository, "checkpoint", fail_proof)
    completed = routine.run(row)
    assert completed.state == "needs_attention"
    assert not completed.journal.get("compensation") and len(routine.world.writes) == 4


@pytest.mark.parametrize("outage", ["lost_ack_reply", "reconciliation", "status"])
def test_swap_post_write_checkpoint_outage_defers_without_compensation(routine, monkeypatch, outage):
    row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    checkpoint = routine.repository.checkpoint
    saves = 0
    fail_at = {"lost_ack_reply": 1, "reconciliation": 2, "status": 3}[outage]

    def fail_once(lease, document, **options):
        nonlocal saves
        if document.get("progress", {}).get("batches_done") == 4:
            saves += 1
            if saves == fail_at:
                if outage == "lost_ack_reply":
                    checkpoint(lease, document, **options)
                raise OperationalError("Saving completed swap", {}, Exception())
        return checkpoint(lease, document, **options)

    with monkeypatch.context() as patch:
        patch.setattr(routine.repository, "checkpoint", fail_once)
        routine.run(row, finished=False)
    assert saves == fail_at and len(routine.world.writes) == 4
    make_due(routine, row.id)
    assert routine.run(row).state == "succeeded"
    assert len(routine.world.writes) == 4


@pytest.mark.parametrize("fail_at", [1, 2], ids=["control", "baseline"])
def test_swap_verification_journal_read_outage_preserves_writes(routine, monkeypatch, fail_at):
    row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    verify = rotate.verify_resources

    def verify_during_outage(runtime, desired, label):
        with monkeypatch.context() as patch:
            fail_journal_read(routine, patch, fail_at)
            return verify(runtime, desired, label)

    with monkeypatch.context() as patch:
        patch.setattr(rotate, "verify_resources", verify_during_outage)
        routine.run(row, finished=False)
    assert len(routine.world.writes) == 4
    make_due(routine, row.id)
    completed = routine.run(row)
    assert completed.state == "succeeded" and "accept.rotate" in completed.journal["runtime"]["local_steps"]
    assert len(routine.world.writes) == 4


def test_exhausted_verification_without_writes_does_not_hold_playlists(routine, monkeypatch):
    routine.world.playlists["archive"]["track_uris"] = []
    row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    defer_until_verification_limit(routine, row, monkeypatch)
    completed = routine.run(row)
    assert completed.state == "failed"
    assert completed.journal["abort"]["reason"] == "read_retry_exhausted"
    assert not routine.world.writes
    following, _ = routine.enqueue("shuffle", origin="scheduler")
    assert following.state == "queued"


@pytest.mark.parametrize("mode", [
    "fresh", "lost_reply", "legacy_lost_reply", "legacy_without_dates", "mapped_without_dates",
])
def test_pre_upgrade_scheduled_shuffle_reconciles_duplicate_pin_dates_after_replacement(routine, monkeypatch, mode):
    from raccoon.services.operations.commands import routine_capture
    from raccoon.shuffle_algorithms.newest_first import NewestFirstShuffle

    duplicate, other, newest = uri(1), uri(2), uri(3)
    before_dates = [f"2026-01-0{day}T00:00:00Z" for day in (3, 1, 2, 5, 4, 6)]
    after_dates = ["2026-02-01T00:00:00Z"] * 6
    target = routine.world.playlists["target"]
    target.update(track_uris=[duplicate, other, duplicate, newest, duplicate, uri(4)], track_added_at=before_dates)
    pins = [
        TrackLock(
            workspace_id=routine.workspace.id,
            spotify_playlist_id="target",
            track_uri=target["track_uris"][source],
            position=position,
            occurrence_added_at=datetime.fromisoformat(before_dates[source]),
        )
        for position, source in [(2, 2), (0, 0), (5, 5)]
    ]
    db.session.add_all(pins)
    db.session.commit()
    held_id, other_pin_id, unique_id = (pin.id for pin in pins)

    legacy = mode.startswith("legacy")
    mapped_without_dates = mode == "mapped_without_dates"
    if mapped_without_dates:
        pins[0].occurrence_snapshot_id = target["snapshot_id"]
        db.session.commit()
    if legacy or mapped_without_dates:
        capture_config = routine_capture._config
        prepare = OperationRuntime.prepare

        def capture_legacy(storage, workspace_id, target_id, now, **kwargs):
            return capture_config(storage, workspace_id, target_id, now)

        def freeze_legacy(self, key, calculate):
            if key != plan_key("shuffle"):
                return prepare(self, key, calculate)

            def legacy_plan():
                value = calculate()
                if legacy:
                    value.pop("sources")
                if mode == "legacy_without_dates" or mapped_without_dates:
                    value["before"]["target"].pop("track_added_at")
                else:
                    value["desired"]["target"]["track_added_at"] = before_dates
                return value

            return prepare(self, key, legacy_plan)

        if legacy:
            monkeypatch.setattr(routine_capture, "_config", capture_legacy)
        monkeypatch.setattr(OperationRuntime, "prepare", freeze_legacy)

    dispatch = routine.world.dispatch

    def replace(method, path, body):
        response = dispatch(method, path, body)
        assert (method, path) == ("PUT", "/playlists/target/items")
        target["track_added_at"] = after_dates
        if mode != "fresh":
            raise Crash()
        return response

    monkeypatch.setattr(routine.world, "dispatch", replace)
    row, _ = routine.enqueue("shuffle", origin="scheduler", params={"jitter": 1}, algorithm="NewestFirstShuffle")
    # Simulate a v1 worker freezing the original replacement. Recovery runs the current worker.
    from raccoon.services.operations.commands.routine_schemas import RoutineDefinition
    with monkeypatch.context() as old:
        old.setattr(RoutineDefinition, "exact_newest_first", False)
        if mode == "fresh":
            completed = routine.run(row)
        else:
            with pytest.raises(Crash):
                routine.run(row)
    if mode != "fresh":
        expire_lease(routine.repository, row.id)
        if legacy:
            monkeypatch.setattr(routine_capture, "_config", capture_config)
        monkeypatch.setattr(
            NewestFirstShuffle, "shuffle_indices", lambda *args, **kwargs: pytest.fail("Shuffle already frozen")
        )

        completed = routine.run(row)
    assert completed.state == "succeeded"
    assert target["track_uris"] == [duplicate, newest, duplicate, duplicate, other, uri(4)]
    assert len(routine.world.writes) == 1
    with Session(db.engine) as storage:
        unique = storage.get(TrackLock, unique_id)
        held, other_pin = storage.get(TrackLock, held_id), storage.get(TrackLock, other_pin_id)
        if mode == "legacy_without_dates":
            # The replacement changed every date and the old plan recorded no row proof.
            assert unique is None and held is None and other_pin is None
            return
        if mapped_without_dates:
            assert (held.position, held.occurrence_added_at, held.occurrence_snapshot_id) == (
                2, datetime.fromisoformat(after_dates[2]), target["snapshot_id"],
            )
            assert other_pin is None
            return
        assert (unique.position, unique.occurrence_added_at) == (5, datetime.fromisoformat(after_dates[5]))
        if mode == "legacy_lost_reply":
            # Both dated observations survived the restart, but no source maps the re-stamped duplicates.
            assert held is None and other_pin is None
            return
        assert (held.position, held.occurrence_added_at) == (2, datetime.fromisoformat(after_dates[2]))
        assert (other_pin.position, other_pin.occurrence_added_at) == (0, datetime.fromisoformat(after_dates[0]))


@pytest.mark.parametrize("ordered", [False, True])
def test_scheduled_shuffle_keeps_pin_identity_when_duplicate_uri_order_does_not_change(routine, monkeypatch, ordered):
    from raccoon.services.operations.planner import advance

    duplicate = uri(1)
    dates = [f"2026-01-0{day}T00:00:00Z" for day in (1, 2, 3)]
    if ordered:
        dates.reverse()
    playlist = routine.world.playlists["target"]
    playlist.update(track_uris=[duplicate] * 3, track_added_at=dates)

    def move(method, path, body):
        assert "range_start" in body and body["snapshot_id"] == playlist["snapshot_id"]
        routine.world.writes.append((method, path, body))
        playlist.update(advance(playlist, {"method": method, "path": path, "body": body}))
        playlist["snapshot_id"] = f"snapshot-{len(routine.world.writes)}"
        return {"snapshot_id": playlist["snapshot_id"]}

    monkeypatch.setattr(routine.world, "dispatch", move)
    pin = TrackLock(
        workspace_id=routine.workspace.id,
        spotify_playlist_id="target",
        track_uri=duplicate,
        position=1,
        occurrence_added_at=datetime.fromisoformat(dates[1]),
    )
    db.session.add(pin)
    db.session.commit()
    pin_id = pin.id

    row, _ = routine.enqueue("shuffle", origin="scheduler", params={"jitter": 1}, algorithm="NewestFirstShuffle")
    assert routine.run(row).state == "succeeded"
    assert len(routine.world.writes) == (0 if ordered else 2)
    assert playlist["track_added_at"] == sorted(dates, reverse=True)
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, pin_id)
        assert (saved.position, saved.occurrence_added_at) == (1, datetime.fromisoformat(dates[1]))


def test_scheduled_shuffle_refuses_a_frozen_legacy_plan_that_moves_a_held_row(routine, monkeypatch):
    from raccoon.services.operations.executors import shuffle

    db.session.add_all([
        TrackLock(workspace_id=routine.workspace.id, spotify_playlist_id="target", track_uri=uri(track), position=0)
        for track in (1, 2)
    ])
    db.session.commit()
    row, _ = routine.enqueue("shuffle", origin="scheduler")
    prepare = OperationRuntime.prepare

    def stop_after_freezing(runtime, name, calculate):
        value = prepare(runtime, name, calculate)
        if name == plan_key("shuffle"):
            raise Crash()
        return value

    with monkeypatch.context() as old:
        old.setattr(shuffle, "pin_slots_need_observation", lambda locks: False)
        old.setattr(OperationRuntime, "prepare", stop_after_freezing)
        with pytest.raises(Crash):
            routine.run(row)
    frozen = routine.repository.get(row.id).journal
    assert frozen["runtime"]["prepared"][plan_key("shuffle")]["sources"] == [2, 1, 0]
    assert frozen["plans"] == []

    expire_lease(routine.repository, row.id)
    completed = routine.run(row)

    assert completed.state == "failed"
    assert completed.journal["result"]["error_code"] == "configuration_changed"
    assert routine.world.writes == []
    assert PlaylistSnapshot.query.count() == 0


def test_scheduled_shuffle_resolves_unique_moved_pin(routine):
    duplicate = uri(1)
    date, other = "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"
    target = routine.world.playlists["target"]
    target.update(track_uris=[duplicate, uri(2), duplicate, uri(3)],
                  track_added_at=[date, other, other, other], snapshot_id="original")
    db.session.add(TrackLock(
        workspace_id=routine.workspace.id, spotify_playlist_id="target", track_uri=duplicate,
        position=0, occurrence_added_at=datetime.fromisoformat(date),
    ))
    db.session.commit()
    row, _ = routine.enqueue("shuffle", origin="scheduler")
    target.update(track_added_at=[other, other, date, other], snapshot_id="external")

    completed = routine.run(row)

    assert completed.state == "succeeded"
    frozen = completed.journal["runtime"]["prepared"][plan_key("shuffle")]
    assert frozen["sources"][2] == 2
    assert frozen["sources"][0] != 0


@pytest.mark.parametrize("provider_change", ["no_match", "missing_date", "missing_sibling", "same_date_tie"])
@pytest.mark.parametrize("legacy_inputs", [False, True])
def test_scheduled_shuffle_rejects_a_dated_pin_mismatch_before_writing(
    routine, monkeypatch, provider_change, legacy_inputs,
):
    from raccoon.services.operations.commands import routine_capture

    duplicate, other = uri(1), uri(2)
    dates = [f"2026-01-0{day}T00:00:00Z" for day in (1, 2, 3)]
    target = routine.world.playlists["target"]
    target.update(track_uris=[duplicate, other, duplicate, uri(3)],
                  track_added_at=[dates[1], dates[0], dates[2], "2026-01-04T00:00:00Z"])
    pin = TrackLock(
        workspace_id=routine.workspace.id,
        spotify_playlist_id="target",
        track_uri=duplicate,
        position=0,
        occurrence_added_at=datetime.fromisoformat(dates[1]),
    )
    db.session.add(pin)
    db.session.commit()
    pin_id = pin.id

    with monkeypatch.context() as old_worker:
        if legacy_inputs:
            capture_config = routine_capture._config
            prepare = OperationRuntime.prepare

            def capture_legacy(storage, workspace_id, target_id, now, **kwargs):
                return capture_config(storage, workspace_id, target_id, now)

            def stop_before_plan(self, key, calculate):
                if key == plan_key("shuffle"):
                    raise Crash()
                return prepare(self, key, calculate)

            old_worker.setattr(routine_capture, "_config", capture_legacy)
            old_worker.setattr(OperationRuntime, "prepare", stop_before_plan)
        row, command = routine.enqueue("shuffle", origin="scheduler", params={"jitter": 1},
                                       algorithm="NewestFirstShuffle")
        if legacy_inputs:
            with pytest.raises(Crash):
                routine.run(row)
            saved = routine.repository.get(row.id).journal["runtime"]["prepared"]
            assert saved[input_key("shuffle")]["command"]["config"]["locks"] == [
                {"position": 0, "track_uri": duplicate},
            ]
            assert plan_key("shuffle") not in saved
            expire_lease(routine.repository, row.id)
        else:
            assert command.config.dated_locks == ((0, duplicate, datetime.fromisoformat(dates[1]).isoformat()),)
    first, sibling = {
        "no_match": (dates[2], dates[2]),
        "missing_date": (None, dates[2]),
        "missing_sibling": (dates[1], None),
        "same_date_tie": (dates[1], dates[1]),
    }[provider_change]
    target["track_added_at"][:3] = [first, dates[0], sibling]

    completed = routine.run(row)

    assert completed.state == "failed"
    assert completed.journal["result"]["error_code"] == "configuration_changed"
    assert "Remove the affected lock in Workshop" in completed.journal["result"]["message"]
    assert completed.journal["plans"] == []
    prepared = completed.journal["runtime"]["prepared"]
    assert plan_key("shuffle") not in prepared
    assert prepared[input_key("shuffle")]["command"]["config"]["locks"][0]["occurrence_added_at"] == (
        datetime.fromisoformat(dates[1]).isoformat()
    )
    assert routine.world.writes == []
    assert PlaylistSnapshot.query.count() == 0
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, pin_id)
        assert (saved.position, saved.occurrence_added_at) == (0, datetime.fromisoformat(dates[1]))


@pytest.mark.parametrize("kind", ["raid", "drip", "raid_and_drip"])
def test_explicit_actions_share_the_same_step_executor_and_recorded_identity(routine, kind):
    row, command = routine.enqueue(kind, direct=True)
    completed = routine.run(row)
    assert completed.state == "succeeded"
    assert completed.schedule_id is None
    assert completed.journal["result"]["execution_id"] == row.id
    assert len(completed.journal["boundaries"]["accepted"]) == len(command.steps)
    assert JobExecution.query.count() == 1


def test_partial_collect_is_accepted_and_stops_the_dependent_drip(routine, monkeypatch):
    from raccoon.services.source_resolver.base import ResolveResult

    monkeypatch.setattr(
        "raccoon.services.operations.executors.raid.SourceResolver.resolve",
        lambda *args, **kwargs: ResolveResult([uri(5)], "fixture", False, partial=True),
    )
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    completed = routine.run(row)
    result = completed.journal["result"]
    assert completed.state == "failed"
    assert [step["name"] for step in completed.journal["boundaries"]["accepted"]] == ["raid"]
    assert result["operation"]["steps"][1]["status"] == "not_started"
    assert result["operation"]["steps"][1]["error_code"] == "previous_step_incomplete"
    assert result["operation"]["error_code"] == "source_resolution_failed"
    assert PendingRaidTrack.query.one().track_uri == uri(5)
    assert routine.world.playlists["target"]["track_uris"] == [uri(1), uri(2), uri(3)]
    assert routine.world.playlists["collection"]["track_uris"] == [uri(4), uri(4), uri(5)]


def test_empty_source_collects_nothing_and_the_dependent_drip_runs(routine, monkeypatch):
    # The owner's source playlist has no tracks and, like a private playlist, no public page.
    monkeypatch.setattr(
        "raccoon.services.source_resolver.public_scraper_pathway.request_with_deadline",
        lambda *args, **kwargs: SimpleNamespace(status_code=404, text="", headers={}),
    )
    routine.world.playlists["source"]["track_uris"] = []
    row, _ = routine.enqueue("raid_and_drip")
    completed = routine.run(row)
    steps = completed.journal["result"]["operation"]["steps"]
    assert completed.state == "succeeded"
    assert [(step["step"], step["status"]) for step in steps] == [("raid", "complete"), ("drip", "complete")]
    assert routine.world.playlists["target"]["track_uris"] == [uri(4), uri(4), uri(1), uri(2), uri(3)]
    assert [entry.activity_type for entry in ActivityLog.query.all()] == ["schedule_run"]
    source = UpstreamSource.query.one()
    db.session.refresh(source)
    assert (source.last_resolve_pathway, source.last_resolve_status) == ("direct_api", "success")
    assert source.last_track_count == 0


@pytest.mark.parametrize("origin,enabled,expected", [("manual", False, "succeeded"), ("scheduler", False, "failed")])
def test_only_scheduled_origin_requires_an_enabled_schedule(routine, origin, enabled, expected):
    row, _ = routine.enqueue("raid", origin=origin, enabled=enabled)
    completed = routine.run(row)
    assert completed.state == expected
    if origin == "scheduler":
        assert asked_only_about_access(routine, row)
        db.session.expire_all()
        assert db.session.get(Schedule, row.schedule_id).last_run_at is None


def test_saved_drip_closed_gate_is_recorded_skipped_and_does_not_log_mutation(routine):
    RaidPlaylistLink.query.one().drip_enabled = False
    db.session.commit()
    row, _ = routine.enqueue("drip")
    completed = routine.run(row)
    assert completed.state == "failed"
    assert completed.status == "skipped"
    assert completed.journal["result"]["skipped_reason"] == "drip_disabled"
    assert routine.world.writes == []
    assert ActivityLog.query.count() == 0


def test_review_or_config_refusal_never_fabricates_a_schedule_run_or_reads_more_than_access(routine):
    row, command = routine.enqueue("raid")
    source = UpstreamSource.query.one()
    source.raid_count += 1
    db.session.commit()
    completed = routine.run(row)
    assert completed.state == "failed"
    assert asked_only_about_access(routine, row)
    assert completed.journal["result"]["operation"]["error_code"] == "configuration_changed"
    db.session.expire_all()
    assert db.session.get(Schedule, command.definition.schedule_id).last_run_at is None
    assert ActivityLog.query.count() == 0


def test_lost_accepted_collect_reply_does_not_repeat_append_snapshot_or_staging(routine, monkeypatch):
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    crash_after_commit(routine, row, monkeypatch, "accept.raid", routine.run)
    completed = routine.run(row)
    assert completed.state == "succeeded"
    assert routine.source_reads == ["source"]
    assert PendingRaidTrack.query.count() == 2
    assert (
        sum(path == "/playlists/collection/items" and method == "POST" for method, path, _ in routine.world.writes) == 1
    )
    assert ActivityLog.query.filter_by(activity_type="schedule_run").count() == 1


def test_later_drip_failure_restores_only_drip_and_reports_retained_collect(routine):
    dispatch = routine.world.dispatch
    rejected = []

    def reject(method, path, body):
        if method == "DELETE" and path == "/playlists/collection/items" and not rejected:
            rejected.append(True)
            from raccoon.spotify.exceptions import SpotifyWriteRejectedError

            raise SpotifyWriteRejectedError("Example rejection")
        return dispatch(method, path, body)

    # Return a real provider rejection through the transport while preserving the actual HTTP observer.
    factory = routine.factory

    def api(workspace):
        value = factory(workspace)
        send = value._http._session.request

        def transport(*args, **kwargs):
            try:
                return send(*args, **kwargs)
            except Exception as error:
                from raccoon.spotify.exceptions import SpotifyWriteRejectedError

                if not isinstance(error, SpotifyWriteRejectedError):
                    raise
                response = requests.Response()
                response.status_code, response._content = 400, b"{}"
                return response

        value._http._session.request = transport
        return value

    routine.world.dispatch = reject
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    runner = OperationWorker(
        routine.app, repository=routine.repository, handlers=handlers(), api_factory=api, heartbeat_interval=0
    )
    assert runner.run_once(row.id) is True
    completed = routine.repository.get(row.id)
    assert completed.state == "rolled_back"
    result = completed.journal["result"]
    assert result["status"] == "failed_rolled_back"
    assert result["tracks_raided"] == 2
    assert result["tracks_dripped"] == 0
    assert result["operation"]["steps"][1]["status"] == "restored"
    assert result["operation"]["error_code"] == "write_rejected"
    assert routine.world.playlists["target"]["track_uris"] == [uri(1), uri(2), uri(3)]
    assert routine.world.playlists["collection"]["track_uris"] == [uri(4), uri(4), uri(5), uri(7)]
    assert PendingRaidTrack.query.count() == 2
    assert all(row.status == "pending" for row in PendingRaidTrack.query.all())
    assert ActivityLog.query.filter_by(activity_type="schedule_run_rolled_back").count() == 1


def test_required_promotion_failure_preserves_verified_drip_facts_without_compensation(routine, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ValueError("promotion unavailable")

    monkeypatch.setattr("raccoon.services.operations.executors.collect_storage.promote_pending", unavailable)
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    completed = routine.run(row)
    assert completed.state == "needs_attention"
    result = completed.journal["result"]
    assert result["error_code"] == "required_bookkeeping_failed"
    assert result["tracks_dripped"] == 2
    target = next(value for value in result["operation"]["resources"] if value["resource"] == "target")
    assert target["status"] == "complete"
    assert target["current_track_uris"] == routine.world.playlists["target"]["track_uris"]
    assert len(routine.world.writes) == 3
    assert PendingRaidTrack.query.count() == 2
    assert all(value.status == "pending" for value in PendingRaidTrack.query.all())


def test_no_link_composite_retains_database_collect_before_refusing_drip(routine):
    db.session.delete(RaidPlaylistLink.query.one())
    db.session.commit()
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    completed = routine.run(row)
    assert completed.state == "failed"
    result = completed.journal["result"]
    assert result["tracks_raided"] == 2
    assert result["operation"]["steps"][1]["status"] == "not_started"
    assert result["error_code"] == "link_required"
    assert PendingRaidTrack.query.count() == 2
    assert routine.world.writes == []


def test_terminal_recovery_updates_existing_activity_after_external_edit(routine, monkeypatch):
    row, _ = routine.enqueue("raid")
    finish = routine.repository.finish
    monkeypatch.setattr(routine.repository, "finish", lambda *args, **kwargs: (_ for _ in ()).throw(Crash()))
    runner = OperationWorker(
        routine.app,
        repository=routine.repository,
        handlers=handlers(),
        api_factory=routine.factory,
        heartbeat_interval=0,
    )
    with pytest.raises(Crash):
        runner.run_once(row.id)
    assert ActivityLog.query.filter_by(activity_type="schedule_run").count() == 1
    first = ActivityLog.query.filter_by(activity_type="schedule_run").one().id
    routine.world.playlists["target"].update(track_uris=[uri(99)], snapshot_id="external")
    written = deepcopy(routine.world.writes)
    monkeypatch.setattr(routine.repository, "finish", finish)
    with routine.repository.engine.begin() as connection:
        connection.execute(
            update(JobExecution)
            .where(JobExecution.id == row.id)
            .values(
                lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            )
        )
    completed = routine.run(row)
    assert completed.state == "needs_attention"
    assert completed.journal["result"]["tracks_total"] is None
    assert routine.world.writes == written
    db.session.expire_all()
    assert ActivityLog.query.filter_by(activity_type="schedule_run").one().id == first
    assert (
        ActivityLog.query.filter_by(activity_type="schedule_run").one().metadata_json["aggregate_status"] == "unknown"
    )
    assert db.session.get(Schedule, row.schedule_id).last_status == "failed"


def test_rejected_collection_is_failed_while_only_changed_target_is_restored(routine):
    factory = routine.factory

    def api(workspace):
        value = factory(workspace)
        send = value._http._session.request

        def transport(method, url, **kwargs):
            if method == "DELETE" and "/collection/items" in url:
                response = requests.Response()
                response.status_code, response._content = 400, b"{}"
                return response
            return send(method, url, **kwargs)

        value._http._session.request = transport
        return value

    row, _ = routine.enqueue("drip", direct=True)
    runner = OperationWorker(
        routine.app, repository=routine.repository, handlers=handlers(), api_factory=api, heartbeat_interval=0
    )
    assert runner.run_once(row.id)
    result = routine.repository.get(row.id).journal["result"]
    resources = {item["resource"]: item for item in result["operation"]["resources"]}
    assert resources["target"]["status"] == "restored"
    assert resources["collection"]["status"] == "failed"
    assert resources["collection"]["affected_count"] == 0


@pytest.mark.parametrize("kind,empty", [("shuffle", True), ("rotate", True), ("rotate", False), ("drip", False)])
def test_proven_noop_steps_are_complete_with_zero_counts_and_no_mutation_log(routine, kind, empty):
    routine.world.playlists["collection"]["track_uris"] = []
    routine.world.playlists["archive"]["track_uris"] = []
    if empty:
        routine.world.playlists["target"]["track_uris"] = []
    row, _ = routine.enqueue(kind, params={"target_size": 3})
    completed = routine.run(row)
    result = completed.journal["result"]
    assert completed.state == "succeeded"
    assert result["result_detail"]["steps"][0]["status"] == "complete"
    assert all(value == 0 for value in result["result_detail"]["steps"][0]["counts"].values())
    assert result["result_detail"]["steps"][0]["counts"]
    assert routine.world.writes == []
    assert ActivityLog.query.count() == 0


def test_saved_schedule_keeps_nested_run_summary_with_the_same_parent_identity(routine):
    row, _ = routine.enqueue("raid_and_drip")
    result = routine.run(row).journal["result"]
    for field in (
        "execution_id",
        "execution_state",
        "started_at",
        "tracks_added",
        "tracks_total",
        "status",
        "error_code",
        "result_detail",
    ):
        assert result["result"][field] == result[field]
    assert all(step["execution_id"] == row.id for step in result["result"]["steps"])


def test_source_resolution_configuration_drift_is_refused_before_first_write(routine, monkeypatch):
    from raccoon.services.operations.executors.raid import SourceResolver

    resolve = SourceResolver.resolve

    def relink(*args, **kwargs):
        result = resolve(*args, **kwargs)
        RaidPlaylistLink.query.one().raid_playlist_id = "relinked"
        db.session.commit()
        return result

    monkeypatch.setattr(SourceResolver, "resolve", relink)
    row, _ = routine.enqueue("raid")
    completed = routine.run(row)
    assert completed.state == "failed"
    assert completed.journal["result"]["error_code"] == "configuration_changed"
    assert routine.world.writes == []
    assert PendingRaidTrack.query.count() == 0
    assert PlaylistSnapshot.query.count() == 0


def test_dependent_step_revalidates_after_collect_acceptance_and_retains_collect(routine, monkeypatch):
    local = routine.repository.local_step

    def change_after_collect(lease, name, callback, **kwargs):
        value = local(lease, name, callback, **kwargs)
        if name == "accept.raid":
            RaidPlaylistLink.query.one().drip_count += 1
            db.session.commit()
        return value

    monkeypatch.setattr(routine.repository, "local_step", change_after_collect)
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    completed = routine.run(row)
    assert completed.state == "failed"
    assert completed.journal["result"]["error_code"] == "configuration_changed"
    assert [step["name"] for step in completed.journal["boundaries"]["accepted"]] == ["raid"]
    assert PendingRaidTrack.query.count() == 2
    assert len(routine.world.writes) == 1
    assert routine.world.playlists["target"]["track_uris"] == [uri(1), uri(2), uri(3)]


@pytest.mark.parametrize("status", ["failed", "failed_rolled_back", "skipped"])
def test_contradictory_producer_status_keeps_verified_collect_and_stops_drip(routine, monkeypatch, status):
    module = importlib.import_module("raccoon.services.operations.commands.routines")
    prepare, execute = module.EXECUTORS["raid"]

    def contradictory(*args, **kwargs):
        result = execute(*args, **kwargs)
        result["result"].update(success=True, status=status, execution_id=999999)
        return result

    monkeypatch.setitem(module.EXECUTORS, "raid", (prepare, contradictory))
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    completed = routine.run(row)
    result = completed.journal["result"]
    assert completed.state == "failed"
    assert result["success"] is False
    assert result["operation"]["aggregate_status"] == "unknown"
    assert result["operation"]["error_code"] == "producer_result_inconsistent"
    assert result["execution_id"] == row.id
    assert result["operation"]["steps"][1]["status"] == "not_started"
    assert len(routine.world.writes) == 1
    assert PendingRaidTrack.query.count() == 2


@pytest.mark.parametrize(
    "helper,receipt", [("auto_snapshots", "routine.raid.snapshots.v1"), ("activity", "routine.finalize.succeeded.v1")]
)
def test_optional_run_receipts_record_failure_once_without_reversing_verified_effects(
    routine,
    monkeypatch,
    helper,
    receipt,
):
    from raccoon.services.operations.bookkeeping import OperationBookkeeping

    calls = []

    def unavailable(*args, **kwargs):
        calls.append(helper)
        raise ValueError("Optional storage unavailable")

    monkeypatch.setattr(OperationBookkeeping, helper, unavailable)
    row, _ = routine.enqueue("raid")
    completed = routine.run(row)
    assert completed.state == "succeeded"
    assert PendingRaidTrack.query.count() == 2
    assert len(routine.world.writes) == 1
    saved = completed.journal["runtime"]["local_steps"][receipt]
    facts = saved if isinstance(saved, list) else [saved["activity"]]
    assert facts and all(item["status"] == "failed" for item in facts)
    assert calls


def test_changed_review_scope_refuses_after_the_access_check_alone_without_run_metadata(routine):
    row, _ = routine.enqueue("raid", reviewed={"reviewed_scope": "0" * 64})
    completed = routine.run(row)
    assert completed.state == "failed"
    assert completed.journal["result"]["error_code"] == "review_changed"
    from raccoon.services.live_review_bindings import REVIEW_CHANGED

    assert completed.journal["result"]["message"] == REVIEW_CHANGED
    assert asked_only_about_access(routine, row)
    assert routine.world.writes == []
    db.session.expire_all()
    assert db.session.get(Schedule, row.schedule_id).last_run_at is None


def _expire(routine, operation_id):
    with routine.repository.engine.begin() as connection:
        connection.execute(
            update(JobExecution)
            .where(JobExecution.id == operation_id)
            .values(
                lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            )
        )


def test_prepared_drip_recovery_promotes_only_frozen_pending_row_ids(routine, monkeypatch):
    from raccoon.services.operations.runtime import OperationRuntime

    monkeypatch.setattr(
        "raccoon.services.operations.executors.drip.random.sample", lambda pool, count: list(pool)[:count]
    )
    prepare = OperationRuntime.prepare
    crashed = []

    def crash_after_preparation(self, name, calculate):
        value = prepare(self, name, calculate)
        if name == "routine.drip.plan.v1" and not crashed:
            crashed.append(True)
            raise Crash()
        return value

    monkeypatch.setattr(OperationRuntime, "prepare", crash_after_preparation)
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    with pytest.raises(Crash):
        routine.run(row)
    frozen_ids = {item.id for item in PendingRaidTrack.query.all()}
    late = PendingRaidTrack(
        workspace_id=routine.workspace.id,
        target_playlist_id="target",
        track_uri=uri(4),
        track_name="Later discovery",
        status="pending",
    )
    db.session.add(late)
    db.session.commit()
    late_id = late.id
    _expire(routine, row.id)
    completed = routine.run(row)
    assert completed.state == "succeeded"
    db.session.expire_all()
    assert db.session.get(PendingRaidTrack, late_id).status == "pending"
    assert PendingRaidTrack.query.filter_by(status="promoted").count() == 0
    assert {item.id for item in PendingRaidTrack.query.filter_by(status="pending")} == frozen_ids | {late_id}
    accepted = next(item for item in completed.journal["boundaries"]["accepted"] if item["name"] == "drip")
    assert accepted["result"]["receipt"]["promoted_ids"] == []
    assert routine.source_reads == ["source"]
    assert len(routine.world.writes) == 3


def test_provider_retry_hint_defers_the_same_operation_without_compensation_or_choice_replay(routine):
    factory, rejected = routine.factory, []

    def api(workspace):
        value = factory(workspace)
        send = value._http._session.request

        def transport(method, url, **kwargs):
            if method == "POST" and "/target/items" in url and not rejected:
                rejected.append(True)
                response = requests.Response()
                response.status_code, response._content = 429, b"{}"
                response.headers["Retry-After"] = "120"
                return response
            return send(method, url, **kwargs)

        value._http._session.request = transport
        return value

    row, _ = routine.enqueue("raid_and_drip", direct=True)
    runner = OperationWorker(
        routine.app, repository=routine.repository, handlers=handlers(), api_factory=api, heartbeat_interval=0
    )
    assert runner.run_once(row.id) is False
    deferred = routine.repository.get(row.id)
    assert deferred.state == "running"
    assert deferred.journal["boundaries"]["accepted"][0]["name"] == "raid"
    assert "failure" not in deferred.journal["runtime"]
    assert len(routine.world.writes) == 1
    assert ActivityLog.query.filter_by(activity_type="schedule_run").count() == 0
    assert runner.run_once(row.id) is False
    assert len(routine.world.writes) == 1
    document = deferred.journal
    for plan in document["plans"]:
        for batch in plan["batches"]:
            if batch.get("next_attempt_at"):
                batch["next_attempt_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with routine.repository.engine.begin() as connection:
        connection.execute(
            update(JobExecution)
            .where(JobExecution.id == row.id)
            .values(
                journal=document,
                lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            )
        )
    assert runner.run_once(row.id) is True
    completed = routine.repository.get(row.id)
    assert completed.state == "succeeded"
    assert JobExecution.query.count() == 1
    assert routine.source_reads == ["source"]
    assert len(routine.world.writes) == 3


def test_lost_lease_from_local_commit_is_not_converted_into_a_cached_child_failure(routine, monkeypatch):
    from raccoon.services.operations.repository import LeaseLost

    def lost(*args, **kwargs):
        raise LeaseLost("Claim changed")

    monkeypatch.setattr("raccoon.services.operations.commands.routines.apply_raid_local", lost)
    row, _ = routine.enqueue("raid", direct=True)
    runner = OperationWorker(
        routine.app,
        repository=routine.repository,
        handlers=handlers(),
        api_factory=routine.factory,
        heartbeat_interval=0,
    )
    assert runner.run_once(row.id) is False
    saved = routine.repository.get(row.id).journal
    assert saved["boundaries"]["accepted"] == []
    assert "failure" not in saved["runtime"]
    assert "routine_db_failure" not in saved["runtime"]
    assert "accept.raid" not in saved["runtime"]["local_steps"]
    assert len(routine.world.writes) == 1
    assert PendingRaidTrack.query.count() == 0


def test_refused_initial_binding_keeps_queue_identity_but_does_not_claim_the_run_started(routine):
    row, _ = routine.enqueue("raid", reviewed={"reviewed_scope": "0" * 64})
    completed = routine.run(row)
    result = completed.journal["result"]
    assert result["execution_id"] == row.id
    assert result["execution_state"] == result["result"]["execution_state"] == "not_started"
    assert result["started_at"] is result["result"]["started_at"] is None
    assert all(step["execution_state"] == "not_started" for step in result["operation"]["steps"])
    assert asked_only_about_access(routine, row)


def test_required_staging_failure_keeps_verified_collection_count_and_needs_review(routine, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ValueError("Inbox storage unavailable")

    monkeypatch.setattr("raccoon.services.operations.executors.collect_storage.stage_pending", unavailable)
    row, _ = routine.enqueue("raid", direct=True)
    completed = routine.run(row)
    result = completed.journal["result"]
    assert completed.state == "needs_attention"
    assert result["tracks_added"] == 2
    collection = next(item for item in result["operation"]["resources"] if item["resource"] == "collection")
    assert collection["status"] == "complete"
    assert collection["current_track_uris"] == routine.world.playlists["collection"]["track_uris"]
    assert PendingRaidTrack.query.count() == 0
    assert len(routine.world.writes) == 1
    assert result["operation"]["bookkeeping"][1]["status"] == "failed"


def test_terminal_database_failure_downgrades_both_summaries_without_compensation(routine, monkeypatch):
    local = routine.repository.local_step

    def unavailable(lease, name, callback, **kwargs):
        if name.startswith("routine.finalize."):
            raise ValueError("Run storage unavailable")
        return local(lease, name, callback, **kwargs)

    monkeypatch.setattr(routine.repository, "local_step", unavailable)
    row, _ = routine.enqueue("raid")
    completed = routine.run(row)
    result = completed.journal["result"]
    assert completed.state == "needs_attention"
    assert result["error_code"] == result["result"]["error_code"] == "terminal_finalization_failed"
    assert result["status"] == result["result"]["status"] == "failed"
    assert result["tracks_added"] == 2
    assert result["operation"]["resources"][0]["status"] == "complete"
    assert len(routine.world.writes) == 1
    assert PendingRaidTrack.query.count() == 2


def test_explicit_drip_forces_a_closed_saved_gate_and_preserves_duplicate_occurrences(routine):
    RaidPlaylistLink.query.one().drip_enabled = False
    db.session.commit()
    row, _ = routine.enqueue("drip", direct=True)
    completed = routine.run(row)
    result = completed.journal["result"]
    assert completed.state == "succeeded"
    assert result["tracks_added"] == 2
    assert routine.world.playlists["target"]["track_uris"] == [uri(4), uri(4), uri(1), uri(2), uri(3)]
    assert routine.world.playlists["collection"]["track_uris"] == []
    assert result["result_detail"]["steps"][0]["counts"] == {
        "tracks_moved_to_target": 2,
        "tracks_removed_from_collection": 2,
    }


@pytest.mark.parametrize("empty,expected", [(True, "succeeded"), (False, "failed")])
def test_empty_rotate_checks_empty_before_cap(routine, empty, expected):
    if empty:
        routine.world.playlists["target"]["track_uris"] = []
    row, _ = routine.enqueue("rotate", params={})
    completed = routine.run(row)
    assert completed.state == expected
    assert routine.world.writes == []
    assert completed.journal["result"]["tracks_added"] == 0


def test_accepted_collect_receipt_exactly_identifies_staged_rows_and_source_tracking(routine):
    row, _ = routine.enqueue("raid", direct=True)
    completed = routine.run(row)
    accepted = completed.journal["boundaries"]["accepted"][0]
    receipt = accepted["result"]["receipt"]
    rows = PendingRaidTrack.query.all()
    assert receipt["staged_ids"] == receipt["pending_stage"]["ids"] == [value.id for value in rows]
    assert receipt["pending_stage"]["affected_count"] == len(rows) == 2
    source = UpstreamSource.query.one()
    db.session.refresh(source)
    assert source.last_track_count == 2
    assert source.last_resolved_at is not None
    assert source.last_resolve_status == "success"
    assert source.last_resolve_pathway == "direct_api"


def test_collect_resolves_the_owners_saved_sources_for_its_target_then_each_unsaved_extra_once(routine, monkeypatch):
    from raccoon.services.operations.executors import raid

    other = new_workspace(spotify_id="other-owner")
    db.session.add(other)
    db.session.commit()
    db.session.add_all([
        UpstreamSource(workspace_id=routine.workspace.id, target_playlist_id="target", source_type="search_query",
                       search_query="ambient", source_name="Ambient", raid_count=3),
        UpstreamSource(workspace_id=routine.workspace.id, target_playlist_id="elsewhere", source_type="own",
                       source_playlist_id="neighbour", source_name="Neighbour"),
        UpstreamSource(workspace_id=routine.workspace.id, target_playlist_id="elsewhere", source_type="search_query",
                       search_query="rock", source_name="Rock"),
        UpstreamSource(workspace_id=other.id, target_playlist_id="target", source_type="own",
                       source_playlist_id="foreign", source_name="Foreign"),
    ])
    db.session.commit()
    resolved = []

    class Resolver:
        def __init__(self, **kwargs):
            pass

        def resolve(self, source, api):
            resolved.append((source.source_type, source.source_playlist_id, source.search_query, source.raid_count))
            return ResolveResult([], "fixture", True)

    monkeypatch.setattr(raid, "SourceResolver", Resolver)
    row, _ = routine.enqueue("raid", source_ids=["source", "extra", "extra"])
    assert routine.run(row).state == "succeeded"
    expected = [("own", "source", None, 2), ("search_query", None, "ambient", 3), ("external", "extra", None, 5)]
    assert resolved == expected
    # The setup tests assert what a run would use through this oracle, so it must agree with the worker.
    oracle = collect_sources(db.session.get(Schedule, row.schedule_id))
    assert [(s.source_type, s.source_playlist_id, s.search_query, s.raid_count) for s in oracle] == expected


@pytest.mark.parametrize(
    "kind,destinations",
    [
        ("raid", {"target", "collection"}),
        ("drip", {"target", "collection"}),
        ("rotate", {"target"}),
        ("shuffle", {"target"}),
    ],
)
def test_automatic_snapshot_destinations_match_the_step_not_readonly_inputs(routine, kind, destinations):
    row, _ = routine.enqueue(kind, params={"target_size": 3, "rotation_count": 1} if kind == "rotate" else {})
    assert routine.run(row).state == "succeeded"
    snapshots = PlaylistSnapshot.query.all()
    assert {item.playlist_id for item in snapshots} == destinations
    assert len(snapshots) == len(destinations)


@pytest.mark.parametrize("origin", ["manual", "scheduler"])
@pytest.mark.parametrize(
    "kind,label",
    [
        ("raid", SnapshotType.AUTO_PRE_RAID),
        ("drip", SnapshotType.AUTO_PRE_DRIP),
        ("rotate", SnapshotType.AUTO_PRE_ROTATE),
        ("shuffle", SnapshotType.AUTO_PRE_SHUFFLE),
    ],
)
def test_automatic_snapshots_are_labelled_by_their_step_whoever_started_the_run(routine, kind, label, origin):
    params = {"target_size": 3, "rotation_count": 1} if kind == "rotate" else {}
    row, _ = routine.enqueue(kind, origin=origin, params=params)
    assert routine.run(row).state == "succeeded"
    snapshots = PlaylistSnapshot.query.all()
    assert snapshots
    assert {item.snapshot_type for item in snapshots} == {label}


def test_each_step_of_a_composite_snapshots_under_its_own_label(routine):
    row, _ = routine.enqueue("raid_and_shuffle")
    assert routine.run(row).state == "succeeded"
    assert {(item.playlist_id, item.snapshot_type) for item in PlaylistSnapshot.query.all()} == {
        ("target", SnapshotType.AUTO_PRE_RAID),
        ("collection", SnapshotType.AUTO_PRE_RAID),
        ("target", SnapshotType.AUTO_PRE_SHUFFLE),
    }


def test_a_run_whose_spotify_app_is_refused_fails_with_spotify_app_rejected(routine, monkeypatch):
    """The worker's client refreshes the stored token before its first call, and Spotify refuses the app."""
    from raccoon.services.executors.base_executor import JobExecutorService
    from raccoon.services.token_service import TokenService

    routine.workspace.spotify_connection.encrypted_refresh_token = TokenService.encrypt_token("stored-refresh")
    db.session.commit()
    refused = requests.Response()
    refused.status_code = 400
    refused._content = json.dumps({"error": "invalid_client", "error_description": "Invalid client"}).encode()
    monkeypatch.setattr("raccoon.spotify.auth.request_with_deadline", lambda *args, **kwargs: refused)
    row, _ = routine.enqueue("shuffle")
    runner = OperationWorker(
        routine.app,
        repository=routine.repository,
        handlers=handlers(),
        api_factory=JobExecutorService._get_spotify_api,
        heartbeat_interval=0,
    )
    assert runner.run_once(row.id) is True
    completed = routine.repository.get(row.id)
    assert completed.state == "failed"
    result = completed.journal["result"]
    assert result["operation"]["error_code"] == "spotify_app_rejected"
    assert result["operation"]["retryable"] is False
    assert routine.world.writes == []


@pytest.mark.parametrize(
    "message, code",
    [("Forbidden", "write_rejected"), ("User not registered in the Developer Dashboard", "spotify_user_not_allowed")],
)
def test_a_refused_write_names_a_user_not_on_the_apps_list_and_stays_as_retryable(routine, message, code):
    factory = routine.factory

    def api(workspace):
        value = factory(workspace)
        send = value._http._session.request

        def transport(method, url, **kwargs):
            if method == "GET":
                return send(method, url, **kwargs)
            response = requests.Response()
            response.status_code = 403
            response._content = json.dumps({"error": {"status": 403, "message": message}}).encode()
            return response

        value._http._session.request = transport
        return value

    row, _ = routine.enqueue("shuffle")
    runner = OperationWorker(
        routine.app, repository=routine.repository, handlers=handlers(), api_factory=api, heartbeat_interval=0
    )
    assert runner.run_once(row.id) is True
    operation = routine.repository.get(row.id).journal["result"]["operation"]
    assert operation["error_code"] == code
    assert operation["retryable"] is True
    assert routine.world.playlists["target"]["track_uris"] == [uri(1), uri(2), uri(3)]


def test_each_step_exposes_its_own_outcome_code_and_preserves_known_bookkeeping_failure(routine, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ValueError("Storage unavailable")

    monkeypatch.setattr("raccoon.services.operations.commands.routines.apply_drip_local", unavailable)
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    result = routine.run(row).journal["result"]
    assert result["operation"]["aggregate_status"] == "partial"
    assert [step["aggregate_status"] for step in result["operation"]["steps"]] == ["complete", "partial"]
    assert [step["error_code"] for step in result["operation"]["steps"]] == [None, "required_bookkeeping_failed"]
    assert result["result_detail"]["steps"][1]["status"] == "partial"


@pytest.mark.parametrize(
    "point,expected", [("_initial_binding", "coordination_failed"), ("_step_inputs", "execution_failed")]
)
def test_internal_comparison_errors_use_authored_phase_codes_without_exception_details(
    routine,
    monkeypatch,
    point,
    expected,
):
    def broken(*args, **kwargs):
        raise ValueError("private implementation detail")

    monkeypatch.setattr("raccoon.services.operations.commands.routines." + point, broken)
    row, _ = routine.enqueue("shuffle")
    result = routine.run(row).journal["result"]
    assert result["operation"]["error_code"] == expected
    assert "private" not in json.dumps(result)
    assert routine.world.writes == []


def test_database_comparison_outage_is_authored_retryable_and_does_not_leak_driver_code(routine, monkeypatch):
    from sqlalchemy.exc import OperationalError

    def unavailable(*args, **kwargs):
        raise OperationalError("SELECT private_column", {}, Exception("private database details"))

    monkeypatch.setattr("raccoon.services.operations.commands.routines.recapture", unavailable)
    row, _ = routine.enqueue("shuffle")
    result = routine.run(row).journal["result"]
    assert (result["error_code"], result["operation"]["retryable"]) == ("database_read_failed", True)
    assert result["retryable"] is True
    assert result["execution_state"] == "not_started"
    assert "private" not in json.dumps(result)
    assert "e3q8" not in json.dumps(result)
    assert asked_only_about_access(routine, row)


def test_detached_schedule_binding_retains_accepted_identity_and_not_started_summary(routine):
    row, _ = routine.enqueue("shuffle")
    with routine.repository.engine.begin() as connection:
        connection.execute(update(JobExecution).where(JobExecution.id == row.id).values(schedule_id=None))
    completed = routine.run(row)
    result = completed.journal["result"]
    assert completed.state == "failed"
    assert result["execution_id"] == result["result"]["execution_id"] == row.id
    assert result["execution_state"] == result["result"]["execution_state"] == "not_started"
    assert result["error_code"] == "configuration_changed"
    assert asked_only_about_access(routine, row)


def test_postwrite_verification_outage_does_not_republish_stale_acknowledged_current_claims(routine):
    factory = routine.factory

    def api(workspace):
        value = factory(workspace)
        send, metadata = value._http._session.request, value.get_playlist
        unavailable = []

        def transport(method, url, **kwargs):
            response = send(method, url, **kwargs)
            if method == "DELETE" and "/collection/items" in url:
                unavailable.append(True)
            return response

        def read(resource, **kwargs):
            if resource == "collection" and unavailable:
                raise RuntimeError("private read failure")
            return metadata(resource, **kwargs)

        value._http._session.request = transport
        value.get_playlist = value.get_playlist_summary = read
        return value

    row, _ = routine.enqueue("drip", direct=True)
    runner = OperationWorker(
        routine.app, repository=routine.repository, handlers=handlers(), api_factory=api, heartbeat_interval=0
    )
    assert runner.run_once(row.id)
    result = routine.repository.get(row.id).journal["result"]
    assert result["operation"]["aggregate_status"] == "unknown"
    assert result["tracks_total"] is None
    assert all(
        item["status"] == "unknown" and "current_track_uris" not in item for item in result["operation"]["resources"]
    )


def test_nonfinite_config_after_initial_binding_is_authored_configuration_change(routine, monkeypatch):
    from raccoon.services.operations.commands import routines

    bind = routines._initial_binding

    def change(runtime, command):
        captured = bind(runtime, command)
        schedule = db.session.get(Schedule, command.definition.schedule_id)
        schedule.algorithm_params = {"keep_first": float("nan")}
        db.session.commit()
        return captured

    monkeypatch.setattr(routines, "_initial_binding", change)
    row, _ = routine.enqueue("shuffle")
    result = routine.run(row).journal["result"]
    assert result["error_code"] == "configuration_changed"
    assert asked_only_about_access(routine, row)


def test_failed_compensation_cannot_republish_forward_current_state_or_erase_accepted_prefix(routine):
    factory = routine.factory

    def api(workspace):
        value = factory(workspace)
        send = value._http._session.request

        def transport(method, url, **kwargs):
            if method == "DELETE" and "/collection/items" in url or method == "PUT" and "/target/items" in url:
                response = requests.Response()
                response.status_code = 400 if method == "DELETE" else 500
                response._content = b"{}"
                return response
            return send(method, url, **kwargs)

        value._http._session.request = transport
        return value

    row, _ = routine.enqueue("raid_and_drip", direct=True)
    runner = OperationWorker(
        routine.app, repository=routine.repository, handlers=handlers(), api_factory=api, heartbeat_interval=0
    )
    assert runner.run_once(row.id)
    completed = routine.repository.get(row.id)
    result = completed.journal["result"]
    assert completed.state == "needs_attention"
    assert completed.journal["phase"] == "compensating"
    assert [item["name"] for item in completed.journal["boundaries"]["accepted"]] == ["raid"]
    assert result["operation"]["aggregate_status"] == "unknown"
    assert result["operation"]["steps"][0]["status"] == "complete"
    assert result["operation"]["steps"][0]["aggregate_status"] == "complete"
    assert result["operation"]["steps"][1]["aggregate_status"] == "unknown"
    assert result["tracks_raided"] == 2
    assert PendingRaidTrack.query.count() == 2
    assert all(
        item["status"] == "unknown" and "current_track_uris" not in item
        for item in result["operation"]["resources"]
        if item["dispatched"]
    )


def test_saved_closed_drip_gate_precedes_invalid_count_conversion(routine):
    RaidPlaylistLink.query.one().drip_enabled = False
    db.session.commit()
    row, _ = routine.enqueue("drip", params={"drip_count": "bad"})
    completed = routine.run(row)
    result = completed.journal["result"]
    assert completed.state == "failed"
    assert completed.status == result["status"] == "skipped"
    assert result["skipped_reason"] == "drip_disabled"
    assert result["result_detail"]["steps"][0]["status"] == "not_started"
    assert routine.world.writes == []


def test_a_saved_drip_count_above_its_range_runs_at_that_count_and_warns(routine, raccoon_logs):
    low, high = DRIP_COUNT_RANGE
    count = high + 10
    routine.world.playlists["collection"]["track_uris"] = [uri(index) for index in range(100, 100 + count + 5)]
    row, command = routine.enqueue("drip", params={"drip_count": count})
    completed = routine.run(row)
    assert completed.state == "succeeded"
    assert completed.journal["result"]["result_detail"]["steps"][0]["counts"] == {
        "tracks_moved_to_target": count,
        "tracks_removed_from_collection": count,
    }
    assert routine.world.playlists["target"]["track_uris"][count:] == [uri(1), uri(2), uri(3)]
    assert len(routine.world.playlists["collection"]["track_uris"]) == 5
    assert [
        (record.levelname, record.getMessage())
        for record in raccoon_logs.records
        if record.name == "raccoon.services.operations.commands.routines"
    ] == [("WARNING", f"Drip count outside {low} to {high}: {count} (schedule_id={command.definition.schedule_id})")]


@pytest.mark.parametrize("kind,expected", [("drip", True), ("raid_and_drip", False)])
def test_closed_saved_gate_is_retryable_only_when_no_prior_child_effects_exist(routine, kind, expected):
    RaidPlaylistLink.query.one().drip_enabled = False
    db.session.commit()
    row, _ = routine.enqueue(kind)
    completed = routine.run(row)
    result = completed.journal["result"]
    assert completed.state == "failed"
    assert result["skipped_reason"] == "drip_disabled"
    assert result["retryable"] is result["operation"]["retryable"] is expected


@pytest.mark.parametrize("kind,expected", [("drip", None), ("raid_and_drip", "routine_partial")])
def test_scheduled_closed_drip_projects_only_the_earlier_committed_effects(routine, kind, expected):
    from raccoon.models.activity_feed import WorkspaceFeedEvent
    from raccoon.services.routine_incidents import drain_routine_incidents
    from raccoon.services.routine_slot_evidence import classify

    RaidPlaylistLink.query.one().drip_enabled = False
    db.session.commit()
    row, _ = routine.enqueue(kind, origin="scheduler")
    completed = routine.run(row)
    final = completed.journal["result"]
    assert final["skipped_reason"] == "drip_disabled"
    assert bool(routine.world.writes) == bool(expected)
    assert (PendingRaidTrack.query.count() > 0) == bool(expected)
    assert drain_routine_incidents() == 1
    opened = WorkspaceFeedEvent.query.filter_by(execution_id=row.id, transition="opened").all()
    assert [event.type for event in opened] == ([expected] if expected else [])
    if expected:
        # Losing verification after the Collect would outrank its earlier
        # positive count even when the final Drip step reported its closed gate.
        completed.journal = {**completed.journal, "result": OperationWorker._attention(final)}
        assert classify(completed) == ("unverified", None)
