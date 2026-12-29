"""Texts from Spotify that PostgreSQL refuses: a run still verifies its write and saves a record that can be opened."""

import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from raccoon.models.db import JobExecution, db
from raccoon.services.activity_feed import list_entries
from raccoon.services.operations.commands.asset_capture import capture_asset
from raccoon.services.operations.commands.registry import COMMAND_HANDLERS
from raccoon.services.operations.history import HistoryStore
from raccoon.services.operations.repository import OperationRepository
from raccoon.shuffle_algorithms.basic import BasicShuffle
from raccoon.worker import OperationWorker
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import add_workspace
from tests.services.test_credential_refresher import fake_spotify as fake_spotify
from tests.services.test_credential_refresher import fake_spotify_server as fake_spotify_server
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.services.test_credential_refresher import postgres_app as postgres_app

pytestmark = pytest.mark.integration
TEXTS = {"description": ("Party \ud83d", "Party "), "name": ("Friday\0 Mix", "Friday Mix"),
         "title": ("Night \ud83dDrive\0 \U0001f99d", "Night Drive \U0001f99d")}


@pytest.fixture
def mine(postgres_app, fake_spotify, monkeypatch):
    """A playlist of a connected account, and a way to run one operation on it."""
    postgres_app.config.update(WORKER_CONTROL_URL="")
    monkeypatch.setattr(BasicShuffle, "shuffle", lambda self, tracks, **_: [track["uri"] for track in reversed(tracks)])
    owner, store = add_workspace(), fake_spotify.config["STORE"]
    playlist = next(row for row in store.playlists.values() if row.name == "Morning Mix")
    repository = OperationRepository(db.engine)

    def run(kind, command, targets=(playlist.id,), history=None):
        accepted = repository.enqueue(kind=kind, workspace_id=owner.workspace, targets=list(targets), payload={
            "version": 1, "command": command, **({"history": history} if history else {})})
        worker = OperationWorker(postgres_app, repository=repository, handlers=COMMAND_HANDLERS, heartbeat_interval=0)
        assert worker.run_once(accepted.id)
        return repository.get(accepted.id)

    return owner.workspace, store, playlist, run


def opened(workspace_id, run):
    """PostgreSQL looks into the record, and Activity shows the run."""
    assert db.session.scalar(select(JobExecution.journal["result"]["success"].as_boolean()).where(
        JobExecution.id == run.id)) is True
    entry, = [row for row in list_entries(db.session, workspace_id, show_spotify=True)["entries"]
              if row.get("operation_id") == run.id]
    assert entry["description"].endswith("Completed.")
    return json.dumps(run.journal, ensure_ascii=False)


@pytest.mark.parametrize("kind, where", [
    ("shuffle", "description"), ("shuffle", "name"), ("shuffle", "title"), ("visibility", "description"),
    ("visibility", "name"),
])
def test_a_run_verifies_its_write_and_saves_a_record_that_can_be_opened(mine, kind, where):
    workspace_id, store, playlist, run = mine
    raw, kept = TEXTS[where]
    if where == "title":
        store.tracks[playlist.uris[0]].name = raw
    else:
        setattr(playlist, where, raw)
    before, public = playlist.uris, playlist.public
    history = HistoryStore(db.engine).capture(workspace_id, "0" * 64, [playlist.id])
    done = run(kind, {"playlist_id": playlist.id, **(
        {"algorithm": "BasicShuffle", "params": {}} if kind == "shuffle" else {"public": not public})}, history=history)
    assert done.state == "succeeded", done.journal["result"]
    assert playlist.uris == before[::-1] if kind == "shuffle" else playlist.public is not public
    record = opened(workspace_id, done)
    assert kept in record and raw not in record
    # Spotify goes on answering with the old text, before the write and after it.
    assert raw == (store.tracks[before[0]].name if where == "title" else getattr(playlist, where))


@pytest.mark.parametrize("field, raw, kept", [("name", "Chosen\0", "Chosen"), ("description", "Kept \ud83d", "Kept ")])
def test_a_new_playlist_is_recognised_when_spotify_answers_with_another_text_than_it_was_sent(
    mine, monkeypatch, field, raw, kept,
):
    workspace_id, store, playlist, run = mine
    create = store.create_playlist
    monkeypatch.setattr(store, "create_playlist", lambda **values: create(**{**values, field: raw}))
    with Session(db.engine) as storage:
        command = capture_asset(storage, workspace_id, playlist.id, kind="setup_playlist_create", name="Chosen",
                                purpose="collection")
    done = run(command.kind, command.model_dump(mode="json"), command.reserved_targets)
    assert done.state == "succeeded", done.journal["result"]
    assert done.journal["plans"][0]["result"][field] == kept
    assert raw not in opened(workspace_id, done)
