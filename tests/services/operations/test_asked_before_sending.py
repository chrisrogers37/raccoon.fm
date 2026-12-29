"""What ends a run's access between its last answer and its next request stops that request at the lock."""

from collections import Counter
from contextlib import contextmanager
from itertools import product

import pytest
import requests
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from harness.fake_spotify import spotify_id
from raccoon.models.db import JobExecution, SpotifyConnection, Workspace, db
from raccoon.services import account_closure, workspace_control
from raccoon.services.operations.repository import OperationRepository
from raccoon.spotify import dispatch_guard
from raccoon.spotify.observation import current_observer
from raccoon.spotify.transport import request_with_deadline
from raccoon.worker import OperationWorker
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import add_workspace
from tests.services.test_credential_refresher import fake_spotify as fake_spotify
from tests.services.test_credential_refresher import fake_spotify_server as fake_spotify_server
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.services.test_credential_refresher import postgres_app as postgres_app

pytestmark = pytest.mark.integration
PLAYLIST = spotify_id("playlist", "alice-morning-mix")


def withdrawn(storage, workspace_id, _operation_id):
    workspace_control.withdraw_workspace(storage, workspace_id)


def closed(storage, workspace_id, _operation_id):
    user_id = storage.get(Workspace, workspace_id).user_id
    epoch = account_closure.epoch_of(account_closure.lifecycle_for(storage, user_id))
    account_closure.request_close(storage, user_id, epoch)


def reconnected(storage, workspace_id, _operation_id):
    storage.execute(update(SpotifyConnection).where(SpotifyConnection.workspace_id == workspace_id).values(
        credential_generation=SpotifyConnection.credential_generation + 1))


def turn_lost(storage, _workspace_id, operation_id):
    storage.execute(update(JobExecution).where(JobExecution.id == operation_id).values(lease_owner="another worker"))


READ, WRITE, SIGN_IN = f"GET /v1/playlists/{PLAYLIST}", f"PUT /v1/playlists/{PLAYLIST}/items", "POST /api/token"
# Every way a worker's request can leave: which lock it takes, and what left right before it.
WAYS = {
    "a read": ("read", 1, []),
    "a second try of a read": ("read", 2, [READ]),
    "a read after the refresh": ("read", 2, [SIGN_IN]),
    "the refresh of the sign-in": ("refresh", 1, [READ]),
    "a write": ("write", 1, [READ]),  # The run looks at the playlist first.
    "a second try of a write": ("write", 2, [SIGN_IN]),  # After a 429 the run is set aside and claimed again.
    "a public page": ("read", 1, []),
}


@pytest.fixture
def run(postgres_app, fake_spotify, monkeypatch):
    """Run one request in a worker's run and let ``change`` happen right before that request takes its lock."""
    owner, config = add_workspace(), fake_spotify.config
    repository, engine = OperationRepository(db.engine), db.engine
    # ``log`` has every request that reached Spotify, every question and the change itself, in their order.
    playlist, log, plan, locks = config["STORE"].playlists[PLAYLIST], [], {}, Counter()
    before, serve, locked = playlist.uris, fake_spotify.wsgi_app, workspace_control._locked_dispatch
    check, guard = OperationRepository.check_dispatch, dispatch_guard.guard_spotify_wire

    def served(environ, start):
        if plan:
            log.append(f"{environ['REQUEST_METHOD']} {environ['PATH_INFO']}")
            if log.count(plan["refused"]) == 1 and log[-1] == plan["refused"]:
                environ["HTTP_AUTHORIZATION"] = "Bearer no longer valid"
        return serve(environ, start)

    def take(lock):
        if plan:
            locks[lock] += 1
            if plan["change"] is not None and (lock, locks[lock]) == plan["at"]:
                with Session(engine) as storage, storage.begin():
                    plan["change"](storage, owner.workspace, plan["operation"])
                log.append("THE CHANGE")

    @contextmanager
    def at_the_lock(on_engine, workspace_id):
        observer = current_observer()
        take("read" if observer is None or observer.active_batch is None else "write")
        with locked(on_engine, workspace_id) as reservation:
            yield reservation

    def at_the_refresh_lock(reserve):
        @contextmanager
        def reserved():
            take("refresh")
            with reserve():
                yield

        return guard(reserved)

    def counted(self, lease, operation, *, storage=None):
        if plan:
            log.append("asked beside the lock" if storage is None else "asked under the lock")
        return check(self, lease, operation, storage=storage)

    monkeypatch.setattr(fake_spotify, "wsgi_app", served)
    monkeypatch.setattr(workspace_control, "_locked_dispatch", at_the_lock)
    monkeypatch.setattr(dispatch_guard, "guard_spotify_wire", at_the_refresh_lock)
    monkeypatch.setattr(OperationRepository, "check_dispatch", counted)

    def go(way, change=None):
        if way == "a second try of a read":
            armed = fake_spotify.test_client().post("/_fake/faults", json={
                "operation": "GET /playlists/{playlist_id}", "kind": "rate_limit", "retry_after": 0, "skip": 1})
            assert armed.status_code == 201, armed.get_json()

        def handler(runtime):
            api = runtime.api
            assert api.get_playlist(PLAYLIST, skip_cache=True)["id"] == PLAYLIST  # Signs in and warms up.
            refused = {"a second try of a write": WRITE}.get(way, READ if "refresh" in way else None)
            plan.update(at=WAYS[way][:2], change=change, operation=accepted.id, refused=refused)
            if way == "a public page":
                return {"success": request_with_deadline(requests.get, "GET", config["ORIGIN"], timeout=10).ok}
            if "write" in way:
                return {"success": api.update_playlist_tracks(PLAYLIST, before[::-1])}
            return {"success": bool(api.get_playlist(PLAYLIST, skip_cache=True))}

        accepted = repository.enqueue(kind="example", workspace_id=owner.workspace, targets=[PLAYLIST], payload={})
        OperationWorker(
            postgres_app, repository=repository, handlers={"example": handler}, heartbeat_interval=0,
        ).run_once(accepted.id)
        return repository.get(accepted.id), log, playlist.uris == before

    return go


def requests_in(log):
    return [line for line in log if line.startswith(("GET ", "PUT ", "POST "))]


@pytest.mark.parametrize("way, change", [
    *product(("a read", "a write"), (withdrawn, closed, reconnected, turn_lost)),
    # One change that only the question about the permission sees, one that only the question about the turn sees.
    *product(("a second try of a read", "a second try of a write"), (reconnected, turn_lost)),
    *product(("a read after the refresh",), (reconnected, turn_lost)),
    # The refresh compares the connection itself, and a public page carries no permission.
    *product(("the refresh of the sign-in", "a public page"), (withdrawn, turn_lost)),
])
def test_nothing_leaves_after_the_access_has_ended(run, way, change):
    row, log, unchanged = run(way, change)
    ended = log.index("THE CHANGE")
    assert requests_in(log[:ended])[-1:] == WAYS[way][2]
    assert requests_in(log[ended:]) == [] and unchanged
    if change is turn_lost:
        assert (row.state, row.lease_owner) == ("running", "another worker")
        return
    assert row.state == "failed"
    batches = [(batch["state"], batch["attempts"]) for plan in (row.journal or {}).get("plans", [])
               for batch in plan["batches"]]
    assert batches == {"a write": [("prepared", 0)], "a second try of a write": [("rejected", 1)]}.get(way, [])


def test_a_read_is_asked_about_under_the_lock_only(run):
    row, log, _unchanged = run("a read")
    assert row.state == "succeeded"
    # The question after the lock follows the answer.
    assert log[:3] == ["asked under the lock", READ, "asked beside the lock"]


def test_a_write_is_asked_about_once_before_the_journal_notes_it(run):
    row, log, unchanged = run("a write")
    assert row.state == "succeeded" and not unchanged
    sent = log.index(WRITE)
    look = max(n for n, line in enumerate(log[:sent]) if line == READ)
    # After the answer to the last look, when the run hands the write over, before the attempt is noted.
    assert log[look + 1:sent] == ["asked beside the lock"] * 3 + ["asked under the lock"]


def test_the_question_about_the_turn_is_one_statement(postgres_app):
    owner = add_workspace()
    repository = OperationRepository(db.engine)
    accepted = repository.enqueue(kind="example", workspace_id=owner.workspace, targets=["a"], payload={})
    lease, sent = repository.claim(operation_id=accepted.id), []
    row = repository.get(accepted.id)
    event.listen(db.engine, "before_cursor_execute", lambda *args: sent.append(args[2]))
    repository.check_dispatch(lease, row)
    assert len(sent) == 1, sent
    assert db.session.scalar(select(JobExecution.lease_owner).where(JobExecution.id == accepted.id)) == lease.owner
