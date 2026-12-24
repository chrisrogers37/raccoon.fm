"""A run checks its account's access to its playlists before it takes their locks and its turn."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock

import pytest
import requests

from raccoon.models.db import db
from raccoon.services.executors.base_executor import JobExecutorService
from raccoon.services.operations import first_check
from raccoon.services.operations.commands.registry import COMMAND_HANDLERS
from raccoon.services.operations.first_check import FIRST_READS
from raccoon.services.operations.journal import READ_DEFERRAL_LIMIT
from raccoon.services.token_service import TokenService
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy
from raccoon.spotify.exceptions import (
    SpotifyForbiddenError,
    SpotifyNotFoundError,
    SpotifyReadTransientError,
    SpotifyUserNotAllowed,
)
from raccoon.worker import OperationWorker
from tests.services.operations.test_crash_recovery import expire_lease, uri
from tests.services.operations.test_cross_account_admission import accounts as accounts
from tests.services.operations.test_cross_account_admission import make_worker
from tests.services.operations.test_direct_worker_integration import accept
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.operations.test_repository import repository as repository
from tests.services.operations.test_routine_commands import routine as routine

READS = ("get_playlist", "get_playlist_summary", "get_playlist_items_raw", "get_playlist_tracks")
ALICE, BOB = 1, 2


def queue_shuffle(repo, workspace_id):
    return repo.enqueue(kind="shuffle", workspace_id=workspace_id, targets=["target"], payload={})


def on_access_read(runner, answer):
    """Call ``answer(workspace_id)`` for the first read of every client the worker makes."""
    make, clients = runner.api_factory, []

    def factory(workspace):
        api, workspace_id = make(workspace), workspace.id
        read, closed = api.get_playlist_summary, []

        def first_read(*args, **kwargs):
            api.get_playlist_summary = read
            answer(workspace_id)
            return read(*args, **kwargs)

        api.get_playlist_summary, api.close = first_read, lambda: closed.append(True)
        clients.append((workspace_id, closed))
        return api

    runner.api_factory = factory
    return clients


def test_every_run_kind_that_reads_its_playlist_has_a_first_check():
    assert set(FIRST_READS) == set(COMMAND_HANDLERS) - {"pending_dismiss"}


def test_an_editors_run_goes_through_while_another_accounts_check_waits(accounts):
    app, repo = accounts
    waiting, editors = queue_shuffle(repo, ALICE), queue_shuffle(repo, BOB)
    asked, release = Event(), Event()
    runner, world = make_worker(app, repo, lambda *_: 201)

    def answer(workspace_id):
        if workspace_id == ALICE:
            asked.set()
            assert release.wait(20)
            raise SpotifyForbiddenError("Playlist items are restricted to editors")

    on_access_read(runner, answer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        active = pool.submit(runner.run_once, waiting.id)
        try:
            assert asked.wait(10)
            assert not repo.get(waiting.id).journal
            assert pool.submit(runner.run_once, editors.id).result(timeout=10) is True
            assert repo.get(editors.id).state == "succeeded"
        finally:
            release.set()
        active.result(timeout=10)
    assert world.playlists["target"]["track_uris"][0] == uri(BOB)


def test_a_check_that_spotify_cannot_answer_goes_back_to_the_queue_without_a_turn(accounts, caplog):
    app, repo = accounts
    caplog.set_level(logging.INFO, logger="raccoon.services.operations.diagnostics")
    unlucky, editors = queue_shuffle(repo, ALICE), queue_shuffle(repo, BOB)
    runner, world = make_worker(app, repo, lambda *_: 201)
    outage = [True]

    def answer(workspace_id):
        if workspace_id == ALICE and outage:
            raise SpotifyReadTransientError("Spotify is unavailable")

    clients = on_access_read(runner, answer)
    assert runner.run_once(unlucky.id) is False
    row = repo.get(unlucky.id)
    assert (row.state, row.journal, row.lease_owner) == ("queued", {}, None)
    wait = (row.lease_expires_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds()
    assert 0 < wait <= 5
    assert clients == [(ALICE, [True])]
    check, attempt = [record.getMessage() for record in caplog.records if record.name.endswith("diagnostics")]
    assert "stage=access_check cause=transient_read" in check
    assert "attempt=initial outcome=deferred" in attempt
    # The playlist is free meanwhile, and the run completes once Spotify answers.
    assert runner.run_once(editors.id) is True
    outage.clear()
    expire_lease(repo, unlucky.id)
    assert runner.run_once(unlucky.id) is True
    assert [repo.get(row.id).state for row in (unlucky, editors)] == ["succeeded", "succeeded"]
    assert sorted(world.playlists["target"]["track_uris"]) == [uri(ALICE), uri(BOB)]


@pytest.mark.parametrize("kind,targets,outage", [
    ("shuffle", ["target"], "client"), ("shuffle", ["target"], "read"), ("unarchive", ["archive", "target"], "read"),
])
@pytest.mark.parametrize("spent", ["attempts", "time"])
def test_a_run_whose_access_spotify_never_confirms_ends_as_exhausted(accounts, spent, kind, targets, outage):
    app, repo = accounts
    row = repo.enqueue(kind=kind, workspace_id=ALICE, targets=targets, payload={})
    runner, world = make_worker(app, repo, lambda *_: 201)
    make = runner.api_factory

    def unavailable(*_args, **_kwargs):
        raise SpotifyReadTransientError("Spotify is unavailable")

    def factory(workspace):
        if outage == "client":
            unavailable()
        api = make(workspace)
        api.get_playlist_summary = unavailable
        return api

    def handler(runtime):
        runtime.api.get_playlist(targets[-1], skip_cache=True)

    runner.api_factory, runner.handlers = factory, {kind: handler}
    if spent == "time":
        assert runner.run_once(row.id) is False
        attempts, _since = runner._access_waits._waits[row.id]
        runner._access_waits._waits[row.id] = attempts, datetime.now(timezone.utc) - timedelta(minutes=16)
    else:
        for _attempt in range(READ_DEFERRAL_LIMIT - 1):
            assert runner.run_once(row.id) is False
            assert repo.get(row.id).state == "queued"
            expire_lease(repo, row.id)
    expire_lease(repo, row.id)
    assert runner.run_once(row.id) is True
    ended = repo.get(row.id)
    assert (ended.state, ended.journal["result"]["error_code"]) == ("failed", "read_retry_exhausted")
    assert not world.writes and not runner._access_waits._waits


def test_a_busy_workspace_delays_a_check_and_never_uses_up_its_attempts(accounts):
    app, repo = accounts
    row = queue_shuffle(repo, ALICE)
    runner, _world = make_worker(app, repo, lambda *_: 201)

    def busy(_workspace_id):
        raise SpotifyDispatchBusy(retry_after=1)

    on_access_read(runner, busy)
    for _attempt in range(READ_DEFERRAL_LIMIT + 1):
        assert runner.run_once(row.id) is False
        expire_lease(repo, row.id)
    assert (repo.get(row.id).state, repo.get(row.id).journal) == ("queued", {})


def test_a_run_whose_spotify_access_ends_during_the_check_is_cancelled(accounts):
    app, repo = accounts
    row = queue_shuffle(repo, ALICE)
    runner, world = make_worker(app, repo, lambda *_: 201)

    def revoked(_workspace_id):
        raise SpotifyDispatchBlocked

    clients = on_access_read(runner, revoked)
    runner.run_once(row.id)
    assert repo.get(row.id).completed_at is not None
    assert not world.writes and clients == [(ALICE, [True])]


def test_a_run_that_waits_for_a_turn_or_recovers_makes_no_first_check(accounts):
    app, repo = accounts
    started, waiting = queue_shuffle(repo, ALICE), queue_shuffle(repo, BOB)
    lease = repo.claim(operation_id=started.id)
    with repo.target_locks(lease.targets) as acquired:
        assert acquired and repo.begin_execution(lease, started) is None
    runner, _world = make_worker(app, repo, lambda *_: 201)
    checked, check = [], runner._first_check

    def first_check_of(lease, row, stack):
        checked.append(row.workspace_id)
        return check(lease, row, stack)

    runner._first_check = first_check_of
    clients = on_access_read(runner, lambda _workspace_id: None)
    assert runner.run_once(waiting.id) is False
    assert clients == []
    expire_lease(repo, started.id)
    assert runner.run_once(started.id) is True
    assert checked == []
    expire_lease(repo, waiting.id)
    assert runner.run_once(waiting.id) is True
    assert checked == [BOB]


def refuse(api, how, refused):
    """Make Spotify refuse the account at one playlist, as it does for each reason."""
    details, items = api.get_playlist, api.get_playlist_items_raw

    def read_details(playlist_id, **kwargs):
        if playlist_id != refused:
            return details(playlist_id, **kwargs)
        if how in ("missing", "forbidden"):
            raise {"missing": SpotifyNotFoundError, "forbidden": SpotifyForbiddenError}[how]("Refused")
        return {**details(playlist_id, **kwargs), "owner": {"id": "someone"}, "collaborative": how == "reader"}

    def read_items(playlist_id, **kwargs):
        if playlist_id == refused:
            raise SpotifyForbiddenError("Playlist items are restricted to editors")
        return items(playlist_id, **kwargs)

    api.get_playlist = api.get_playlist_summary = read_details
    api.get_playlist_items_raw = api.get_playlist_tracks = read_items


REFUSALS = ("missing", "forbidden", "not_editable", "reader")


@pytest.mark.parametrize("kind,refused,how", [
    *((kind, refused, how) for kind in ("raid", "drip") for refused in ("target", "collection") for how in REFUSALS),
    *(("shuffle", "target", how) for how in REFUSALS),
    # Visibility never reads the items, so only the details can refuse it.
    *(("visibility", "target", how) for how in REFUSALS if how != "reader"),
])
def test_a_refused_run_gets_the_same_answer_and_asks_spotify_nothing_more_in_its_turn(
    routine, monkeypatch, kind, how, refused,
):
    def enqueue():
        if kind == "visibility":
            return accept(routine.repository, routine.workspace.id, kind, {"public": True})
        return routine.enqueue(kind)[0]

    def run():
        row, in_turn = enqueue(), []

        def factory(workspace):
            api = routine.factory(workspace)
            refuse(api, how, refused)
            for name in READS:
                def read(playlist_id, *args, _read=getattr(api, name), **kwargs):
                    if playlist_id == refused and routine.repository.get(row.id).journal:
                        in_turn.append(playlist_id)
                    return _read(playlist_id, *args, **kwargs)

                setattr(api, name, read)
            return api

        OperationWorker(
            routine.app, repository=routine.repository, handlers=COMMAND_HANDLERS, api_factory=factory,
            heartbeat_interval=0,
        ).run_once(row.id)
        db.session.expire_all()
        ended = routine.repository.get(row.id)
        result = ended.journal["result"]
        return (ended.state, *(result.get(key) for key in (
            "success", "error_code", "category", "message", "error", "http_status", "retryable",
        ))), in_turn

    with monkeypatch.context() as patch:
        patch.setattr("raccoon.worker.FIRST_READS", {})
        before, asked_before = run()
    after, asked = run()
    assert after == before
    assert asked_before and asked == []
    assert routine.world.writes == []


@pytest.mark.parametrize("kind", ["raid", "shuffle"])
def test_a_refused_account_is_named_however_many_playlists_the_run_has(routine, monkeypatch, kind):
    """The first refusal marks the connection broken, after which nothing more may be sent to Spotify."""
    def answer(status, body):
        response = requests.Response()
        response.status_code, response._content = status, json.dumps(body).encode()
        return lambda *_args, **_kwargs: response

    routine.workspace.spotify_connection.encrypted_refresh_token = TokenService.encrypt_token("stored-refresh")
    db.session.commit()
    monkeypatch.setattr("raccoon.spotify.auth.request_with_deadline", answer(
        200, {"access_token": "token", "token_type": "Bearer", "expires_in": 3600, "scope": ""},
    ))
    monkeypatch.setattr(requests.Session, "request", answer(
        403, {"error": {"status": 403, "message": "User not registered in the Developer Dashboard"}},
    ))
    row, _ = routine.enqueue(kind)
    runner = OperationWorker(routine.app, repository=routine.repository, handlers=COMMAND_HANDLERS,
                             api_factory=JobExecutorService._get_spotify_api, heartbeat_interval=0)
    assert runner.run_once(row.id) is True
    ended = routine.repository.get(row.id)
    assert (ended.state, ended.journal["result"]["operation"]["error_code"]) == ("failed", "spotify_user_not_allowed")


def test_the_checked_client_passes_everything_else_to_spotify():
    class Api:
        def get_playlist(self, playlist_id, **kwargs):
            return playlist_id, kwargs

        def playlist_add_items(self, playlist_id, uris):
            return playlist_id, uris

    refusal = SpotifyForbiddenError("Refused")
    api = first_check.CheckedSpotify(Api(), {"refused": (None, refusal)})
    assert api.get_playlist("other", skip_cache=True) == ("other", {"skip_cache": True})
    assert api.playlist_add_items("refused", []) == ("refused", [])
    with pytest.raises(SpotifyForbiddenError):
        api.get_playlist("refused")


def test_the_client_of_a_refused_account_repeats_that_refusal_and_can_still_be_closed():
    refusal, api = SpotifyUserNotAllowed("User not registered"), Mock()
    api.get_playlist_summary.side_effect = refusal
    checked = first_check.check_access(api, "owner", "shuffle", ["first", "second"], pytest.fail)
    assert len(api.mock_calls) == 1
    for call in (checked.me, checked.get_playlist_tracks, checked.playlist_add_items):
        with pytest.raises(SpotifyUserNotAllowed) as raised:
            call("anything")
        assert raised.value is refusal
    checked.close()
    api.close.assert_called_once_with()
