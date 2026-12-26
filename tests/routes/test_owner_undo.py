"""Only this connection's confirmed receipt can seed a reviewed undo."""

import sys

import pytest

from raccoon.models.db import JobExecution, db
from raccoon.services.operations.history import HistoryStore
from raccoon.services.operations.repository import OperationRepository
from tests.routes.test_mcp_playlist_targets import URL
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_routines import Terminal, cli_for
from tests.routes.test_owner_settings import device, device_call
from tests.routes.test_owner_snapshots import CURRENT, DESIRED, connected, private, save
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_crash_recovery import uri
from tests.services.operations.test_direct_worker_integration import worker_for
from tests.services.operations.test_repository import postgres_repository as postgres_repository


def seed_history(app, owner, workspace, world):
    """First use a CLI snapshot restore to establish a real worker-confirmed history entry."""
    cli = device(app, owner)
    playlist = device_call(app, cli, "/playlists/resolve", {"url": URL})["data"]["playlist_ref"]
    args = {"playlist_ref": playlist}
    history = device_call(app, cli, "/playlists/history/get", args)["data"]
    assert history["blocked_reason"] == "no_history" and history["undo_steps"] == 0
    assert not history["eligible"] and history["scope"] == "connection"
    save(workspace)
    snapshot, = device_call(app, cli, "/snapshots/list", args)["data"]["items"]
    review = device_call(app, cli, "/snapshots/restore/preview", {
        "snapshot_ref": snapshot["snapshot_ref"], "expected_revision": snapshot["revision"],
    })["data"]
    receipt = device_call(app, cli, "/previews/apply", {"preview_ref": review["preview_ref"], "confirmed": True})
    assert receipt["data"]["status"] == "accepted"
    job_id = JobExecution.query.one().id
    db.session.rollback()
    assert worker_for(app, OperationRepository(), world).run_once(job_id)
    assert world.playlists["target"]["track_uris"] == DESIRED and len(world.writes) == 1
    current = device_call(app, cli, "/playlists/history/get", args)["data"]
    assert current["revision"] != history["revision"] and current["eligible"]
    assert current["saved_versions"] == 2 and current["undo_steps"] == 1
    private(current)
    return cli, args, current["revision"]


def review_undo(app, cli, args, revision):
    review = device_call(app, cli, "/playlists/undo/preview", {**args, "expected_revision": revision})["data"]
    assert review["remaining_steps"] == 0 and review["changes_spotify"] and review["order_changed"]
    assert not review["added_count"] and not review["removed_count"]
    assert review["move_count"] and not review["takes_minutes"] and not review["resets_add_dates"]
    private(review)
    return {"preview_ref": review["preview_ref"], "confirmed": True}


@pytest.mark.parametrize("fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_history_undo_and_verified_receipt_are_owned_by_the_originating_grant(request, fixture, worker):
    app = request.getfixturevalue(fixture)
    with connected(app) as (owner, workspace, token, world, playlist):
        cli, args, revision = seed_history(app, owner, workspace, world)
        other = call(app, token, "get_playlist_history", {"playlist_ref": playlist})["data"]
        assert not other["eligible"] and other["blocked_reason"] == "no_history"
        assert call(app, token, "preview_playlist_undo", {
            "playlist_ref": playlist, "expected_revision": revision,
        })["error"]["code"] == "review_changed"
        assert call(app, token, "get_playlist_history", args)["error"]["code"] == "not_found"
        first = review_undo(app, cli, args, revision)
        second = review_undo(app, cli, args, revision)
        refusal = device_call(app, cli, "/previews/apply", {**first, "confirmed": False})
        assert refusal["error"]["code"] == "invalid_input"
        receipt = device_call(app, cli, "/previews/apply", first)["data"]
        assert receipt["status"] == "accepted" and receipt["action"] == "playlist.undo"
        assert device_call(app, cli, "/previews/apply", first)["data"] == receipt
        assert device_call(app, cli, "/playlists/history/get", args)["data"]["blocked_reason"] == "playlist_busy"
        assert len(world.writes) == 1
        job = JobExecution.query.filter_by(kind="undo").one()
        scope, job_id = job.payload["history"]["scope"], job.id
        assert job.payload["history"]["imports"] == {}
        assert set(job.payload["command"]["reviewed"]) == {
            "reviewed_scope", "reviewed_before_order", "reviewed_history",
        }
        db.session.rollback()
        repository = OperationRepository()
        assert worker_for(app, repository, world).run_once(job_id)
        assert repository.get(job_id).state == "succeeded"
        assert world.playlists["target"]["track_uris"] == CURRENT and len(world.writes) == 2
        entry, recorded_id = HistoryStore(repository.engine).load(workspace, scope, "target")
        assert recorded_id == job_id and entry["current_index"] == 0 and entry["states"][0] == CURRENT
        status = device_call(app, cli, "/operations/get", {"run_ref": receipt["run_ref"]})["data"]
        assert status["state"] == "succeeded" and status["effect"] == "target_verified"
        after = device_call(app, cli, "/playlists/history/get", args)["data"]
        assert not after["eligible"] and after["blocked_reason"] == "at_original" and after["revision"] != revision
        assert device_call(app, cli, "/previews/apply", first)["data"] == receipt
        assert device_call(app, cli, "/previews/apply", second)["error"]["code"] == "review_changed"
        assert JobExecution.query.count() == 2
        private(receipt)


def test_a_later_edit_blocks_undo_before_approval_and_at_worker_dispatch(db_app, worker):
    with connected(db_app) as (owner, workspace, _, world, _):
        cli, args, revision = seed_history(db_app, owner, workspace, world)
        change = review_undo(db_app, cli, args, revision)
        external = [uri(1), uri(1), uri(2)]
        world.playlists["target"]["track_uris"] = external
        history = device_call(db_app, cli, "/playlists/history/get", args)["data"]
        assert history["blocked_reason"] == "current_order_changed" and not history["eligible"]
        assert history["next_action"] == "review_snapshots"
        assert device_call(db_app, cli, "/previews/apply", change)["error"]["code"] == "review_changed"
        assert JobExecution.query.count() == 1 and len(world.writes) == 1
        world.playlists["target"]["track_uris"] = DESIRED
        assert device_call(db_app, cli, "/previews/apply", change)["data"]["status"] == "accepted"
        job_id = JobExecution.query.filter_by(kind="undo").one().id
        db.session.rollback()
        world.playlists["target"]["track_uris"] = external
        repository = OperationRepository()
        assert worker_for(db_app, repository, world).run_once(job_id)
        assert repository.get(job_id).state == "failed"
        assert world.playlists["target"]["track_uris"] == external and len(world.writes) == 1


def test_cli_parser_reviews_history_and_replays_an_exact_undo(db_app, worker, monkeypatch, capsys):
    with connected(db_app) as (owner, workspace, _, world, _):
        cli = cli_for(db_app, owner, monkeypatch, capsys)
        save(workspace)
        playlist = cli("playlist", "resolve", "--url", URL)["playlist_ref"]
        row, = cli("snapshot", "list", "--playlist-ref", playlist)["items"]
        assert cli("snapshot", "get", "--snapshot-ref", row["snapshot_ref"]) == row
        restore = cli("snapshot", "restore", "--snapshot-ref", row["snapshot_ref"], "--expected-revision",
                      row["revision"])
        for kind in ("snapshot_restore", "undo"):
            if kind == "undo":
                history = cli("playlist", "history", "--playlist-ref", playlist)
                review = cli("playlist", "undo", "--playlist-ref", playlist, "--expected-revision", history["revision"])
                from raccoon_cli.render import readable
                slow = "This can take a few minutes."
                assert slow not in readable(review) and slow in readable({**review, "takes_minutes": True})
            else:
                review = restore
            private(review)
            command = ("preview", "apply", "--preview-ref", review["preview_ref"])
            with monkeypatch.context() as streams:
                streams.setattr(sys, "stdin", Terminal("yes\n"))
                streams.setattr(sys, "stderr", Terminal())
                receipt = cli(*command, expected=6)
            assert cli(*command, expected=6) == receipt
            job_id = JobExecution.query.filter_by(kind=kind).one().id
            db.session.rollback()
            assert worker_for(db_app, OperationRepository(), world).run_once(job_id)
            assert cli("operation", "get", "--run-ref", receipt["run_ref"])["effect"] == "target_verified"
        assert len(world.writes) == 2 and world.playlists["target"]["track_uris"] == CURRENT
