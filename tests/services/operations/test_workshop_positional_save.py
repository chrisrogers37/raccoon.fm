"""A duplicate-URI reorder is saved with positional moves that keep every row's added_at."""

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import wraps
from types import SimpleNamespace

import pytest
from requests import Response

from raccoon.models.db import TrackLock, WorkspaceSettings, db
from raccoon.services.operations.commands.registry import COMMAND_HANDLERS
from raccoon.services.operations.history import HistoryStore, get_history_scope
from raccoon.services.operations.journal import (
    READ_DEFERRAL_LIMIT,
    DurableJournal,
    OperationAborted,
    OperationDeferred,
)
from raccoon.services.operations.planner import advance, plan
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.operations.runtime import OperationRuntime
from raccoon.services.workshop_commit_service import WorkshopCommitService
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.exceptions import SpotifyReadTransientError
from raccoon.spotify.http_client import SpotifyHTTPClient
from raccoon.worker import OperationWorker
from tests.services.test_workshop_commit_service import PlaylistAPI
from tests.workspaces import new_workspace

K, X, H, FOURTH = ("spotify:track:" + c * 22 for c in "kxhi")
STAMPS = {"K": "2026-01-01T00:00:00Z", "O": "2026-01-02T00:00:00Z", "H": "2026-01-03T00:00:00Z",
          "I": "2026-01-04T00:00:00Z", "N": "2026-01-05T00:00:00Z"}


class LostMoveResponse(BaseException):
    pass


class World(PlaylistAPI):
    """Spotify's own semantics: a move carries the row (and its added_at); a replace re-stamps every row."""

    def __init__(self, rows):
        super().__init__([uri for uri, _ in rows])
        self.stamps = [stamp for _, stamp in rows]
        self.requests = []
        self.fail_after = None
        self.lose_response = False
        self.apply_moves = True
        self.page_transform = self._stamped

    def _stamped(self, page):
        for index, entry in enumerate(page["items"]):
            entry["added_at"] = self.stamps[page["offset"] + index]
        return page

    def rows(self):
        return list(zip(self.uris, self.stamps))


@pytest.fixture
def queued(db_app):
    workspace = new_workspace(spotify_id="alice")
    db.session.add(workspace)
    db.session.flush()
    db.session.add(WorkspaceSettings(workspace_id=workspace.id, auto_snapshot_enabled=True))
    db.session.commit()
    world = World([(K, STAMPS["K"]), (X, STAMPS["O"]), (H, STAMPS["H"]), (FOURTH, STAMPS["I"]), (X, STAMPS["N"])])
    api = object.__new__(SpotifyAPI)
    api._cache, api._user_id = None, None
    api._ensure_valid_token = lambda: None
    api.get_playlist, api.get_playlist_summary = world.get_playlist, world.get_playlist_summary
    api.get_playlist_items_raw = world.get_playlist_items_raw
    api._http = SpotifyHTTPClient("fictional-access-token")

    def transport(method, url, **kwargs):
        body = deepcopy(kwargs["json"])
        world.requests.append((method, body))
        response = Response()
        if world.fail_after is not None and len(world.requests) > world.fail_after:
            response.status_code = 400
            response._content = b'{"error":{"message":"Bad request"}}'
            return response
        assert url.endswith("/playlists/playlist/items")
        if method == "POST":
            position = body.get("position", len(world.uris))
            world.uris[position:position] = list(body["uris"])
            world.stamps[position:position] = ["ADDED"] * len(body["uris"])
        elif method == "DELETE":
            kept = [(uri, date) for uri, date in world.rows() if uri not in {item["uri"] for item in body["items"]}]
            world.uris = [uri for uri, _ in kept]
            world.stamps = [stamp for _, stamp in kept]
        elif "range_start" in body:
            if world.apply_moves:
                start, before = body["range_start"], body["insert_before"]
                length = body["range_length"]
                assert 0 < length <= 100 and 0 <= start <= len(world.uris) - length
                assert 0 <= before <= len(world.uris) and not start <= before <= start + length
                for rows in (world.uris, world.stamps):
                    moved = rows[start:start + length]
                    del rows[start:start + length]
                    position = before - length if before > start else before
                    rows[position:position] = moved
        else:
            world.uris = list(body["uris"])
            world.stamps = ["REPLACED"] * len(world.uris)
        world.revision += 1
        if world.lose_response:
            raise LostMoveResponse
        response.status_code = 200
        response._content = json.dumps({"snapshot_id": str(world.revision)}).encode()
        return response

    api._http._session.request = transport
    repository, store, scope = OperationRepository(), HistoryStore(), get_history_scope({})

    def accept(desired, sources, baseline=None, added_at=None, *, claim=True, reviewed_pins=None, **review):
        command = {"playlist_id": "playlist", "baseline_track_uris": list(world.uris if baseline is None else baseline),
                   "track_uris": desired, "sources": sources, **review}
        if added_at is not None:
            command["baseline_added_at"] = added_at
        if reviewed_pins is not None:
            command.update(triggered_by="agent", agent_reorder_pin_revision=reviewed_pins)
        operation = repository.enqueue(
            kind="workshop_commit", workspace_id=workspace.id, targets=["playlist"],
            payload={"version": 1, "command": command, "history": store.capture(workspace.id, scope, ["playlist"])},
        )
        return operation, repository.claim(operation_id=operation.id) if claim else None

    yield SimpleNamespace(
        world=world, workspace=workspace, accept=accept, app=db_app, repository=repository, api=api,
        runtime=lambda lease: OperationRuntime(repository, lease, api_factory=lambda _user: api),
    )
    api.close()


def run(runtime):
    from raccoon.services.operations.commands.workshop import workshop_commit

    with runtime.journal.observe():
        return workshop_commit(runtime)


def test_fresh_journal_reads_are_independent_until_checkpoint(queued):
    operation, lease = queued.accept(list(queued.world.uris), list(range(len(queued.world.uris))))
    runtime = queued.runtime(lease)
    initial = {"runtime": {"prepared": {"positions": [1, 2]}}}
    saved = runtime.checkpoint(initial)
    saved["runtime"]["prepared"]["positions"].clear()
    assert initial["runtime"]["prepared"]["positions"] == [1, 2]
    assert runtime.get_journal() == initial
    first = runtime.get_journal()
    first["runtime"]["prepared"]["positions"].reverse()
    assert runtime.get_journal() == initial
    detached = queued.repository.get(operation.id)
    detached.payload["command"]["sources"].clear()
    detached.targets.clear()
    assert queued.repository.get(operation.id).payload == operation.payload
    assert queued.repository.get(operation.id).targets == operation.targets
    runtime.checkpoint(first)
    first["runtime"]["prepared"]["positions"].clear()
    assert runtime.get_journal()["runtime"]["prepared"]["positions"] == [2, 1]


def test_two_positional_writes_reorder_duplicates_and_keep_every_added_at(queued):
    # [K,O,H,I,N] -> [N,O,K,H,I]; O and N share a URI.
    _operation, lease = queued.accept([X, X, K, H, FOURTH], [4, 1, 0, 2, 3])
    result = run(queued.runtime(lease))
    assert result.state == "succeeded"
    assert result.result["target_status"] == "saved"
    assert "moved in place" in result.result["message"]
    assert result.result["confirmed_batches"] == result.result["total_batches"] == 2
    assert [body for _, body in queued.world.requests] == [
        {"range_start": 4, "insert_before": 0, "range_length": 1, "snapshot_id": "1"},
        {"range_start": 2, "insert_before": 1, "range_length": 1, "snapshot_id": "2"},
    ]
    assert all(method == "PUT" for method, _ in queued.world.requests)
    assert queued.world.rows() == [(X, STAMPS["N"]), (X, STAMPS["O"]), (K, STAMPS["K"]),
                                   (H, STAMPS["H"]), (FOURTH, STAMPS["I"])]


def test_same_uri_only_swap_is_written_not_treated_as_a_no_op(queued):
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [STAMPS["O"], STAMPS["N"]]
    _operation, lease = queued.accept([X, X], [1, 0])
    result = run(queued.runtime(lease))
    assert result.result["target_status"] == "saved"
    assert queued.world.requests == [
        ("PUT", {"range_start": 1, "insert_before": 0, "range_length": 1, "snapshot_id": "1"})]
    assert queued.world.rows() == [(X, STAMPS["N"]), (X, STAMPS["O"])]


def _large_duplicate_playlist(world, size=3_000):
    world.uris[:] = [X, X, *(f"spotify:track:{index:022d}" for index in range(size - 2))]
    world.stamps[:] = [STAMPS["O"], STAMPS["N"], *([STAMPS["K"]] * (size - 2))]
    return world.rows()


@pytest.fixture
def fixed_lease_clock(queued, monkeypatch):
    # Heartbeats are off in these request-count tests. Measure the provider
    # budget independently of how long the thousands of fake rows take on CI.
    instant = datetime.now(timezone.utc)
    monkeypatch.setattr(queued.repository, "_now", lambda session: instant)


@pytest.fixture
def request_trace(queued, monkeypatch):
    """Record calls at the fake boundary under their actual service or journal stage."""
    trace = []
    stage = "outside save"
    attempt = 0
    dispatched = False

    def tag(owner, name, label):
        original = getattr(owner, name)

        @wraps(original)
        def tagged(*args, **kwargs):
            nonlocal stage
            previous = stage
            stage = label() if callable(label) else label
            try:
                return original(*args, **kwargs)
            finally:
                stage = previous

        monkeypatch.setattr(owner, name, tagged)

    tag(OperationWorker, "_first_check", "access check")
    tag(WorkshopCommitService, "prepare_commit", "prepare")
    tag(DurableJournal, "ensure_move", "freeze")
    tag(WorkshopCommitService, "_write_and_verify", "Workshop readback")
    tag(DurableJournal, "resume", "resume")
    tag(DurableJournal, "_reconcile", lambda: (
        ("close dispatch" if dispatched else "open dispatch") if stage == "resume" else stage
    ))
    tag(DurableJournal, "_before_batch", "before move")
    tag(DurableJournal, "verify_step", "accept step")
    tag(DurableJournal, "verify_terminal", "terminal verification")

    claim = queued.repository.claim
    get_playlist = queued.api.get_playlist
    get_items = queued.api.get_playlist_items_raw
    send = queued.api._http._session.request

    def claim_attempt(*args, **kwargs):
        nonlocal attempt
        lease = claim(*args, **kwargs)
        if lease is not None:
            attempt += 1
        return lease

    def metadata(playlist_id, skip_cache=False):
        trace.append((attempt, stage, "metadata", playlist_id))
        return get_playlist(playlist_id, skip_cache=skip_cache)

    def items(playlist_id, limit=100, offset=0, fields=None):
        trace.append((attempt, stage, "items", offset))
        return get_items(playlist_id, limit=limit, offset=offset)

    def dispatch(method, url, **kwargs):
        nonlocal dispatched
        dispatched = True
        trace.append((attempt, "dispatch", method, deepcopy(kwargs["json"])))
        return send(method, url, **kwargs)

    monkeypatch.setattr(queued.repository, "claim", claim_attempt)
    monkeypatch.setattr(queued.api, "get_playlist", metadata)
    monkeypatch.setattr(queued.api, "get_playlist_summary", lambda target, **kwargs: metadata(target, skip_cache=True))
    monkeypatch.setattr(queued.api, "get_playlist_items_raw", items)
    monkeypatch.setattr(queued.api._http._session, "request", dispatch)
    return trace


def _expected_scan(stage, size):
    metadata = (1, stage, "metadata", "playlist")
    return [metadata, *((1, stage, "items", offset) for offset in range(0, size, 50)), metadata]


def _expected_pair(stage):
    scan = _expected_scan(stage, 2_550)
    return [*scan, *scan, (1, stage, "metadata", "playlist")]


@pytest.mark.usefixtures("fixed_lease_clock")
@pytest.mark.parametrize("size,amount", [(1_000, 50), (1_000, 120)])
def test_registered_worker_moves_contiguous_blocks_with_snapshot_and_dated_duplicates(queued, size, amount):
    before = _large_duplicate_playlist(queued.world, size=size)
    sources = [*range(amount, size), *range(amount)]
    desired = [before[source] for source in sources]
    operation, _ = queued.accept([uri for uri, _ in desired], sources, added_at=list(queued.world.stamps), claim=False)
    worker = OperationWorker(
        queued.app, repository=queued.repository, handlers=COMMAND_HANDLERS,
        api_factory=lambda _: queued.api, heartbeat_interval=0,
    )
    assert worker.run_once(operation.id)
    assert queued.repository.get(operation.id).state == "succeeded"
    assert queued.world.rows() == desired
    assert queued.world.requests == [
        ("PUT", {"range_start": 0, "insert_before": size, "range_length": min(amount - index, 100),
                 "snapshot_id": str(index // 100 + 1)}) for index in range(0, amount, 100)
    ]
    # Each scan has 20 item pages and 2 metadata reads. Include the access check, the
    # paired snapshot checks and the actual write, independent of the planner's estimate.
    assert len(queued.world.reads) + len(queued.world.requests) == (249 if amount == 50 else 272)


@pytest.mark.usefixtures("fixed_lease_clock")
@pytest.mark.parametrize("review", [
    pytest.param({}, id="unreviewed"),
    pytest.param({"reviewed_mode": "move", "baseline_snapshot_id": "1"}, id="reviewed"),
])
def test_registered_worker_verifies_one_move_within_the_request_budget(queued, request_trace, review):
    before = _large_duplicate_playlist(queued.world, size=2_550)
    sources = [*range(1, len(before)), 0]
    desired = [before[source] for source in sources]
    operation, _ = queued.accept(
        [uri for uri, _ in desired], sources, added_at=list(queued.world.stamps), claim=False, **review,
    )
    worker = OperationWorker(
        queued.app, repository=queued.repository, handlers=COMMAND_HANDLERS,
        api_factory=lambda _: queued.api, heartbeat_interval=0,
    )
    assert worker.run_once(operation.id)
    assert queued.repository.get(operation.id).state == "succeeded"
    expected_write = {"range_start": 0, "insert_before": 2_550, "range_length": 1, "snapshot_id": "1"}
    assert queued.world.requests == [
        ("PUT", expected_write),
    ]
    assert queued.world.rows() == desired
    assert len(queued.world.reads) + len(queued.world.requests) == 590
    assert request_trace == [
        (1, "access check", "metadata", "playlist"),
        *_expected_scan("prepare", 2_550),
        *_expected_scan("freeze", 2_550),
        (1, "freeze", "metadata", "playlist"),
        *_expected_scan("open dispatch", 2_550),
        (1, "open dispatch", "metadata", "playlist"),
        *_expected_scan("before move", 2_550),
        (1, "dispatch", "PUT", expected_write),
        *_expected_pair("close dispatch"),
        *_expected_scan("Workshop readback", 2_550),
        *_expected_pair("accept step"),
        *_expected_pair("terminal verification"),
    ]


@pytest.fixture
def worker_clock(queued, monkeypatch):
    class Clock(datetime):
        instant = datetime.now(timezone.utc)

        @classmethod
        def now(cls, tz):
            return cls.instant

    monkeypatch.setattr("raccoon.worker.datetime", Clock)
    monkeypatch.setattr("raccoon.services.operations.journal.datetime", Clock)
    monkeypatch.setattr(queued.repository, "_now", lambda session: Clock.instant)
    return Clock


@pytest.mark.parametrize("stage", ["freeze", "open dispatch"])
def test_prewrite_copy_disagreement_defers_and_the_next_attempt_scans_twice(queued, request_trace, worker_clock, stage):
    # The same URI and revision can hide a different copy. Change just the
    # dates in one read, and let the next attempt see the original order.
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [STAMPS["O"], STAMPS["N"]]
    operation, _ = queued.accept([X, X], [1, 0], added_at=list(queued.world.stamps), claim=False)
    stamped = queued.world.page_transform

    def stale_page(page):
        page = stamped(page)
        if request_trace[-1][:2] == (1, stage):
            page["items"].reverse()
        return page

    queued.world.page_transform = stale_page
    worker = OperationWorker(
        queued.app, repository=queued.repository, handlers=COMMAND_HANDLERS,
        api_factory=lambda _: queued.api, heartbeat_interval=0,
    )
    assert not worker.run_once(operation.id)
    assert queued.world.requests == []
    deferred = queued.repository.get(operation.id)
    assert deferred.lease_owner is None
    worker_clock.instant = deferred.lease_expires_at
    assert worker.run_once(operation.id)
    assert queued.repository.get(operation.id).state == "succeeded"
    assert request_trace.count((2, stage, "items", 0)) == 2
    assert queued.world.requests == [
        ("PUT", {"range_start": 1, "insert_before": 0, "range_length": 1, "snapshot_id": "1"}),
    ]
    assert queued.world.stamps == [STAMPS["N"], STAMPS["O"]]


@pytest.mark.parametrize("lag_at", ["journal", "workshop"])
@pytest.mark.parametrize("mode", ["previous", "mixed", "missing"])
def test_worker_waits_for_final_revision_without_resending_either_move(queued, monkeypatch, worker_clock, lag_at, mode):
    # Spotify serves the new rows immediately. Only one of the verification
    # reads lags, even as the worker reclaims and reconciles the same save.
    visible_at = worker_clock.instant + timedelta(seconds=130)
    read_resource = OperationRuntime.read_resource
    reading_journal = False
    metadata_reads = 0

    def journal_read(runtime, playlist_id):
        nonlocal reading_journal
        reading_journal = True
        try:
            return read_resource(runtime, playlist_id)
        finally:
            reading_journal = False

    monkeypatch.setattr(OperationRuntime, "read_resource", journal_read)

    def delayed_revision(metadata):
        nonlocal metadata_reads
        if (len(queued.world.requests) == 2 and worker_clock.instant < visible_at
                and reading_journal == (lag_at == "journal")):
            metadata_reads += 1
            if mode == "missing":
                del metadata["snapshot_id"]
            elif mode == "previous" or metadata_reads % 2:
                metadata["snapshot_id"] = "2"
        return metadata

    queued.world.metadata_transform = delayed_revision
    operation, _ = queued.accept([X, X, K, H, FOURTH], [4, 1, 0, 2, 3],
                                 added_at=list(queued.world.stamps), claim=False)
    worker = OperationWorker(
        queued.app, repository=queued.repository, handlers=COMMAND_HANDLERS,
        api_factory=lambda _: queued.api, heartbeat_interval=0,
    )
    for _ in range(READ_DEFERRAL_LIMIT):
        if worker.run_once(operation.id):
            break
        row = queued.repository.get(operation.id)
        assert row.lease_owner is None
        assert row.lease_expires_at > worker_clock.instant
        assert len(queued.world.requests) == 2
        worker_clock.instant = row.lease_expires_at

    row = queued.repository.get(operation.id)
    assert row.state == "succeeded"
    assert worker_clock.instant >= visible_at
    result = row.journal["result"]
    assert result["target_status"] == "saved"
    assert result["confirmed_batches"] == result["total_batches"] == 2
    assert result["bookkeeping"]["history"] == "confirmed"
    assert [body["snapshot_id"] for _, body in queued.world.requests] == ["1", "2"]
    assert queued.world.stamps == [STAMPS[name] for name in "NOKHI"]


@pytest.mark.usefixtures("fixed_lease_clock")
def test_short_pages_recheck_the_budget_before_the_first_move(queued):
    before = _large_duplicate_playlist(queued.world, size=2_750)
    sources = [*range(1, len(before)), 0]
    desired = [before[source][0] for source in sources]
    queued.api.get_playlist_items_raw = lambda target, fields, limit, offset: queued.world.get_playlist_items_raw(
        target, limit=min(limit, 49), offset=offset,
    )
    _, lease = queued.accept(desired, sources, added_at=list(queued.world.stamps))
    runtime = queued.runtime(lease)
    with pytest.raises(OperationAborted) as stopped:
        run(runtime)
    assert stopped.value.result["error_code"] == "positional_save_too_large"
    assert stopped.value.result["target_status"] == "not_written"
    assert not runtime.journal.doc["plans"]
    assert not queued.world.requests
    assert queued.world.rows() == before


@pytest.mark.usefixtures("fixed_lease_clock")
def test_large_positional_save_over_budget_aborts_before_freezing_or_writing(queued, request_trace):
    before = _large_duplicate_playlist(queued.world)
    sources = list(reversed(range(len(before))))
    desired = [before[source][0] for source in sources]
    _, lease = queued.accept(desired, sources, added_at=list(queued.world.stamps))
    runtime = queued.runtime(lease)
    with pytest.raises(OperationAborted) as stopped:
        run(runtime)
    assert stopped.value.result["error_code"] == "positional_save_too_large"
    assert stopped.value.result["target_status"] == "not_written"
    assert stopped.value.result["retryable"] is False
    expected = _expected_scan("prepare", 3_000)
    assert request_trace == expected
    assert runtime.journal.doc["plans"] == []
    assert queued.world.requests == []
    assert queued.world.rows() == before
    assert runtime.journal.compensate()["state"] == "failed"
    assert request_trace == expected
    assert runtime.journal.doc["plans"] == []
    assert queued.world.requests == []
    assert queued.world.rows() == before


def test_paired_runtime_reads_reject_a_same_uri_swap_under_the_same_snapshot(queued, monkeypatch):
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [STAMPS["O"], STAMPS["N"]]
    _operation, lease = queued.accept([X, X], [1, 0])
    original = WorkshopCommitService.read_complete
    calls = 0

    def change_occurrences_after_first_read(service, *args, **kwargs):
        nonlocal calls
        observed = original(service, *args, **kwargs)
        calls += 1
        if calls == 1:
            queued.world.stamps.reverse()
        return observed

    monkeypatch.setattr(WorkshopCommitService, "read_complete", change_occurrences_after_first_read)
    runtime = queued.runtime(lease)
    with pytest.raises(SpotifyReadTransientError):
        runtime.read_resource("playlist")
    assert calls == 2
    observed = runtime.read_resource("playlist")
    assert observed["track_uris"] == [X, X]
    assert observed["track_added_at"] == [STAMPS["N"], STAMPS["O"]]
    assert observed["snapshot_id"] == "1"
    assert queued.world.requests == []


def test_recovery_of_a_lost_http_response_leaves_the_same_uri_swap_unverified(queued):
    queued.world.uris[:] = [X, X, K, H]
    queued.world.stamps[:] = [STAMPS[name] for name in "ONKH"]
    _operation, lease = queued.accept([X, X, H, K], [1, 0, 3, 2])
    queued.world.lose_response = True
    with pytest.raises(LostMoveResponse):
        run(queued.runtime(lease))

    queued.world.lose_response = False
    with queued.runtime(lease).journal.observe() as journal:
        outcome = journal.resume()
    assert outcome["state"] == "needs_attention"
    assert outcome["recovery"]["reason"] == "snapshot_ambiguous"
    assert outcome["progress"]["batches_done"] == 0
    assert [item["state"] for item in journal.doc["plans"][0]["batches"]] == ["dispatched", "prepared"]
    assert len(queued.world.requests) == 1
    assert queued.world.rows() == [(X, STAMPS["N"]), (X, STAMPS["O"]), (K, STAMPS["K"]), (H, STAMPS["H"])]


@pytest.mark.parametrize("stamp", [STAMPS["O"], None])
def test_swap_of_indistinguishable_copies_is_refused(queued, stamp):
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [stamp, stamp]
    _operation, lease = queued.accept([X, X], [1, 0], added_at=[stamp, stamp],
                                     reviewed_mode="move", baseline_snapshot_id="1")
    with pytest.raises(OperationAborted) as raised:
        run(queued.runtime(lease))
    assert raised.value.result["target_status"] == "not_written"
    assert raised.value.result["error_code"] == "indistinguishable_occurrences"
    assert queued.world.requests == []


def test_versioned_copy_choice_refuses_an_intervening_indistinguishable_swap(queued):
    queued.world.uris[:] = [X, K, X]
    stamps = queued.world.stamps[:] = [STAMPS["O"], STAMPS["K"], STAMPS["O"]]
    queued.world.revision += 1  # Spotify shows the same rows after exchanging the equal copies.
    _operation, lease = queued.accept([X, X, K], [0, 2, 1], added_at=stamps,
                                     reviewed_mode="move", baseline_snapshot_id="1")
    with pytest.raises(OperationAborted) as raised:
        run(queued.runtime(lease))
    assert raised.value.result["error_code"] == "stale_draft"
    assert queued.world.requests == []


@pytest.mark.parametrize(("mode", "sources", "desired", "method", "expected_dates"), [
    ("move", [2, 0, 1], [FOURTH, K, H], "PUT", ["I", "K", "H"]),
    ("add", [0, None, 1, 2], [K, X, H, FOURTH], "POST", ["K", None, "H", "I"]),
    ("remove", [0, 2], [K, FOURTH], "DELETE", ["K", "I"]),
])
def test_reviewed_writes_keep_existing_dates(queued, mode, sources, desired, method, expected_dates):
    stamps = queued.world.stamps[:] = [STAMPS[key] for key in ("K", "H", "I")]
    queued.world.uris[:] = [K, H, FOURTH]
    _, lease = queued.accept(desired, sources, added_at=stamps, reviewed_mode=mode, baseline_snapshot_id="1")
    result = run(queued.runtime(lease))
    assert result.result["target_status"] == "saved"
    assert [sent for sent, _ in queued.world.requests] == [method]
    assert queued.world.rows() == list(zip(desired, [STAMPS[key] if key else "ADDED" for key in expected_dates]))


def test_reviewed_replacement_recreates_the_selected_survivors(queued):
    queued.world.uris[:] = [X, H, X]
    stamps = queued.world.stamps[:] = [STAMPS["O"], STAMPS["H"], STAMPS["N"]]
    _, lease = queued.accept([H, X], [1, 2], added_at=stamps,
                             reviewed_mode="replace", baseline_snapshot_id="1")
    result = run(queued.runtime(lease))
    assert result.result["target_status"] == "saved"
    assert queued.world.requests == [("PUT", {"uris": [H, X]})]
    assert queued.world.rows() == [(H, "REPLACED"), (X, "REPLACED")]


def test_a_move_spotify_acknowledges_but_did_not_apply_is_not_a_verified_save(queued):
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [STAMPS["O"], STAMPS["N"]]
    queued.world.apply_moves = False
    _operation, lease = queued.accept([X, X], [1, 0])
    with pytest.raises(OperationDeferred):
        run(queued.runtime(lease))
    document = queued.runtime(lease).journal.doc
    assert document["plans"][0]["batches"][0]["state"] == "acknowledged"
    assert "direct.apply.v1" not in document["runtime"].get("steps", {})
    assert document["boundaries"]["accepted"] == []
    assert len(queued.world.requests) == 1
    assert all("uris" not in body for _, body in queued.world.requests)
    assert queued.world.rows() == [(X, STAMPS["O"]), (X, STAMPS["N"])]


def test_workshop_checks_dated_rows_even_if_one_read_has_a_stale_description(queued):
    _, lease = queued.accept([X, X, K, H, FOURTH], [4, 1, 0, 2, 3])
    runtime = queued.runtime(lease)

    def stale_description(metadata):
        if runtime.journal.doc["status"] == "succeeded":
            metadata["description"] = "Old description"
            queued.world.metadata_transform = lambda data: data
        return metadata

    queued.world.metadata_transform = stale_description
    result = run(runtime)
    assert result.result["target_status"] == "saved"
    assert len(queued.world.requests) == 2


def test_saved_readback_rejects_a_new_external_revision_with_the_same_rows(queued, monkeypatch):
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [STAMPS["O"], STAMPS["N"]]
    _operation, lease = queued.accept([X, X], [1, 0])
    runtime = queued.runtime(lease)
    original = WorkshopCommitService._read_current

    def edit_after_journal_readback(service, *args, **kwargs):
        if runtime.journal.doc["status"] == "succeeded":
            queued.world.revision += 1
        return original(service, *args, **kwargs)

    monkeypatch.setattr(WorkshopCommitService, "_read_current", edit_after_journal_readback)
    with pytest.raises(OperationAborted) as raised:
        run(runtime)
    assert raised.value.result["target_status"] == "unknown"
    assert raised.value.result["error_code"] == "write_unverified"
    assert runtime.journal.doc["boundaries"]["accepted"] == []
    assert queued.world.rows() == [(X, STAMPS["N"]), (X, STAMPS["O"])]
    assert len(queued.world.requests) == 1


def test_failure_after_one_move_reports_partial_and_compensation_never_replaces(queued):
    queued.world.fail_after = 1
    operation, lease = queued.accept([X, X, K, H, FOURTH], [4, 1, 0, 2, 3])
    with pytest.raises(OperationAborted) as raised:
        run(queued.runtime(lease))
    assert raised.value.result["target_status"] == "partial"
    assert raised.value.result["confirmed_batches"] == 1 and raised.value.result["total_batches"] == 2
    queued.world.fail_after = None
    outcome = queued.runtime(lease).journal.compensate()
    assert outcome["state"] == "needs_attention"
    assert outcome["recovery"]["reason"] == "move_compensation_unsupported"
    assert all("uris" not in body for _, body in queued.world.requests)
    assert all(stamp != "REPLACED" for stamp in queued.world.stamps)


def test_worker_preserves_dates_for_reviewed_reorders_even_with_unique_uris(queued):
    from raccoon.services.live_review_bindings import fingerprint

    queued.world.uris[:] = [K, H, FOURTH]
    queued.world.stamps[:] = [STAMPS["K"], STAMPS["H"], STAMPS["I"]]
    before = queued.world.rows()
    _, lease = queued.accept([FOURTH, K, H], [2, 0, 1], added_at=list(queued.world.stamps),
                             reviewed_pins=fingerprint([]))
    result = run(queued.runtime(lease))
    assert result.result["target_status"] == "saved"
    assert queued.world.rows() == [before[2], before[0], before[1]]
    move, = queued.world.requests
    assert move[0] == "PUT" and "range_start" in move[1]


def test_unique_uri_reorder_and_legacy_commands_keep_the_replace_write(queued):
    queued.world.uris[:] = [K, H, FOURTH]
    queued.world.stamps[:] = [STAMPS["K"], STAMPS["H"], STAMPS["I"]]
    _operation, lease = queued.accept([FOURTH, K, H], [2, 0, 1])
    result = run(queued.runtime(lease))
    assert result.result["target_status"] == "saved"
    assert [list(body) for _, body in queued.world.requests] == [["uris"]]


@pytest.mark.parametrize(("dated", "before_slot", "after_slot", "stamp"), [
    (True, 4, 0, "N"), (False, 1, 1, "O"),
])
def test_pins_follow_their_own_row_through_positional_moves(queued, dated, before_slot, after_slot, stamp):
    # The dated pin selects N. The legacy pin was made when O was the only X.
    expected_date = datetime.fromisoformat(STAMPS[stamp])
    pin = TrackLock(
        workspace_id=queued.workspace.id, spotify_playlist_id="playlist", track_uri=X, position=before_slot,
        occurrence_added_at=expected_date if dated else None,
        created_at=datetime.fromisoformat(STAMPS["N" if dated else "H"]),
    )
    db.session.add(pin)
    db.session.commit()
    _operation, lease = queued.accept([X, X, K, H, FOURTH], [4, 1, 0, 2, 3])
    result = run(queued.runtime(lease))
    assert result.result["target_status"] == "saved"
    assert result.result["bookkeeping"]["locks"] == "completed"
    saved_pin = TrackLock.query.filter_by(workspace_id=queued.workspace.id).one()
    assert (saved_pin.id, saved_pin.position, saved_pin.occurrence_added_at) == (pin.id, after_slot, expected_date)


def test_planner_advance_matches_the_frozen_moves():
    before = {
        "track_uris": [K, X, H, FOURTH, X], "metadata": {},
        "track_added_at": [STAMPS[name] for name in "KOHIN"],
    }
    desired, batches = plan("move", "playlist", before, uris=[X, X, K, H, FOURTH], sources=[4, 1, 0, 2, 3])
    assert desired["track_uris"] == [X, X, K, H, FOURTH]
    assert desired["track_added_at"] == [STAMPS[name] for name in "NOKHI"]
    assert len(batches) == 2
    state = before
    for item in batches:
        state = advance(state, item)
    assert state == desired
    with pytest.raises(ValueError):
        plan("move", "playlist", before, uris=[X, X, K, H, FOURTH], sources=[0, 1, 2, 3, 4])
    with pytest.raises(ValueError):
        plan("move", "playlist", before, uris=[X, X, K, H, FOURTH], sources=None)


def test_each_positional_put_carries_the_snapshot_its_preflight_verified(queued):
    _operation, lease = queued.accept([X, X, K, H, FOURTH], [4, 1, 0, 2, 3], added_at=[
        STAMPS[name] for name in "KOHIN"])
    assert run(queued.runtime(lease)).state == "succeeded"
    snapshots = [body["snapshot_id"] for _, body in queued.world.requests]
    # The second write names the version the first one produced, not the version before both.
    assert len(snapshots) == 2 and snapshots[0] != snapshots[1]
    assert snapshots[1] == str(int(snapshots[0]) + 1)
    assert [{k: v for k, v in body.items() if k != "snapshot_id"} for _, body in queued.world.requests] == [
        {"range_start": 4, "insert_before": 0, "range_length": 1},
        {"range_start": 2, "insert_before": 1, "range_length": 1},
    ]


@pytest.mark.parametrize("lag", ["revision", "rows"])
def test_a_lagging_look_before_the_second_move_is_followed_by_a_complete_read(queued, request_trace, lag):
    before, stamped = queued.world.rows(), queued.world.page_transform
    _operation, lease = queued.accept([X, X, K, H, FOURTH], [4, 1, 0, 2, 3], added_at=list(queued.world.stamps))

    def looks():
        return [entry for entry in request_trace if entry[1] == "before move"]

    def at(request):
        # One look is three requests: the revision, the rows, the revision. The second look begins with the fourth.
        return len(looks()) == request and request_trace[-1][1] == "before move"

    def old_revision(metadata):
        if lag == "revision" and at(6):
            metadata["snapshot_id"] = "1"
        return metadata

    def old_rows(page):
        page = stamped(page)
        if lag == "rows" and at(5):
            for entry, (track, stamp) in zip(page["items"], before):
                entry["item"]["uri"], entry["added_at"] = track, stamp
        return page

    queued.world.metadata_transform, queued.world.page_transform = old_revision, old_rows
    assert run(queued.runtime(lease)).result["target_status"] == "saved"
    assert queued.world.stamps == [STAMPS[name] for name in "NOKHI"]
    assert [body["snapshot_id"] for _, body in queued.world.requests] == ["1", "2"]
    assert len(looks()) == 3 + 3 + 7


def test_a_copy_swap_between_preview_and_save_is_refused_without_writes(queued):
    queued.world.uris[:] = [K, X, X]
    queued.world.stamps[:] = [STAMPS["K"], STAMPS["N"], STAMPS["O"]]  # copies swapped since the draft loaded [K, O, N]
    _operation, lease = queued.accept([X, X, K], [1, 2, 0], added_at=[STAMPS["K"], STAMPS["O"], STAMPS["N"]])
    with pytest.raises(OperationAborted) as raised:
        run(queued.runtime(lease))
    assert raised.value.result["error_code"] == "stale_draft"
    assert raised.value.result["target_status"] == "not_written"
    assert queued.world.requests == []


def test_an_exact_independent_application_is_already_applied(queued):
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [STAMPS["N"], STAMPS["O"]]
    _operation, lease = queued.accept([X, X], [1, 0], added_at=[STAMPS["N"], STAMPS["O"]][::-1])
    result = run(queued.runtime(lease))
    assert result.result["target_status"] == "already_applied"
    assert queued.world.requests == []
    journal = queued.runtime(lease).journal
    assert journal.doc["resources"]["playlist"]["baseline"]["track_added_at"] == [STAMPS["N"], STAMPS["O"]]
    queued.world.stamps.reverse()
    queued.world.revision += 1
    assert journal.verify_terminal()["state"] == "needs_attention"


def test_already_applied_copy_swap_during_readback_is_not_published(queued, monkeypatch):
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [STAMPS["N"], STAMPS["O"]]
    _operation, lease = queued.accept([X, X], [1, 0], added_at=[STAMPS["O"], STAMPS["N"]])
    original = WorkshopCommitService.apply_prepared

    def swap_before_readback(service, prepared, *args, **kwargs):
        assert prepared["initial_outcome"] == "already_applied"
        assert prepared["desired_added_at"] == [STAMPS["N"], STAMPS["O"]]
        queued.world.stamps.reverse()
        queued.world.revision += 1
        return original(service, prepared, *args, **kwargs)

    monkeypatch.setattr(WorkshopCommitService, "apply_prepared", swap_before_readback)
    with pytest.raises(OperationAborted) as raised:
        run(queued.runtime(lease))
    assert raised.value.result["target_status"] == "unknown"
    assert raised.value.result["error_code"] == "write_unverified"
    assert not queued.runtime(lease).journal.doc["resources"]
    assert queued.world.requests == []


def test_legacy_draft_with_only_desired_uris_visible_cannot_prove_occurrences(queued):
    queued.world.uris[:] = [X, X, K]
    queued.world.stamps[:] = [STAMPS["N"], STAMPS["O"], STAMPS["K"]]
    _operation, lease = queued.accept([X, X, K], [1, 2, 0], baseline=[K, X, X])
    with pytest.raises(OperationAborted) as raised:
        run(queued.runtime(lease))
    assert raised.value.result["error_code"] == "stale_draft"
    assert queued.world.requests == []


def test_unknown_metadata_must_still_match(queued):
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [STAMPS["O"], STAMPS["N"]]
    _operation, lease = queued.accept([X, X], [1, 0], added_at=[None, None])
    with pytest.raises(OperationAborted) as raised:
        run(queued.runtime(lease))
    assert raised.value.result["error_code"] == "stale_draft"
    assert queued.world.requests == []


def test_readding_a_removed_copy_with_identical_uris_cannot_be_reported_already_applied(queued):
    _, lease = queued.accept(list(queued.world.uris), [0, 1, 2, 3, None], added_at=list(queued.world.stamps))
    with pytest.raises(OperationAborted) as stopped:
        run(queued.runtime(lease))
    assert stopped.value.result["error_code"] == "same_uri_replacement"
    assert not queued.world.requests


def test_removing_a_duplicate_rejects_source_indices_from_before_a_spotify_swap(queued):
    baseline_dates = list(queued.world.stamps)
    queued.world.stamps[1], queued.world.stamps[4] = queued.world.stamps[4], queued.world.stamps[1]
    pin = TrackLock(workspace_id=queued.workspace.id, spotify_playlist_id="playlist", track_uri=X,
                    position=1, occurrence_added_at=datetime.fromisoformat(STAMPS["O"]))
    db.session.add(pin)
    db.session.commit()
    _, lease = queued.accept([K, X, H, FOURTH], [0, 1, 2, 3], added_at=baseline_dates)
    with pytest.raises(OperationAborted) as stopped:
        run(queued.runtime(lease))
    assert stopped.value.result["error_code"] == "stale_draft"
    assert not queued.world.requests
    assert TrackLock.query.one().id == pin.id


def test_legacy_commands_without_baseline_added_at_keep_working(queued):
    queued.world.uris[:] = [X, X]
    queued.world.stamps[:] = [STAMPS["O"], STAMPS["N"]]
    _operation, lease = queued.accept([X, X], [1, 0])  # no baseline_added_at: queued before this existed
    assert run(queued.runtime(lease)).result["target_status"] == "saved"
    assert len(queued.world.requests) == 1


def test_a_queued_save_runs_with_the_dates_it_carries(queued):
    dates = ["2026-01-01", "2026-01-02"]
    queued.world.uris[:], queued.world.stamps[:] = [X, X], dates
    _operation, lease = queued.accept([X, X], [1, 0], added_at=dates)
    assert run(queued.runtime(lease)).result["target_status"] == "saved"
    assert queued.world.stamps == ["2026-01-02", "2026-01-01"]


def test_baseline_added_at_must_match_the_baseline_length():
    from raccoon.schemas.requests import WorkshopCommitRequest

    with pytest.raises(ValueError, match="one date per baseline row"):
        WorkshopCommitRequest(baseline_track_uris=[X, X], track_uris=[X, X], baseline_added_at=[STAMPS["O"]])


def test_a_positional_save_does_not_advertise_restore(queued):
    from raccoon.services.operations.restoration import RestoreUnavailable, capture_restore

    queued.world.fail_after = 1
    operation, lease = queued.accept([X, X, K, H, FOURTH], [4, 1, 0, 2, 3])
    with pytest.raises(OperationAborted):
        run(queued.runtime(lease))
    outcome = queued.runtime(lease).journal.compensate()
    assert outcome["recovery"] == {"available": False, "action": None, "reason": "move_compensation_unsupported"}
    row = OperationRepository().get(operation.id)
    with pytest.raises(RestoreUnavailable):
        capture_restore(row, queued.workspace.id)
