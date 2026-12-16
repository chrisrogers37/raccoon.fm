"""Keep current and restore original are separate explicit actions on a partially settled run."""

from copy import deepcopy

import pytest

from shuffify.models.db import JobExecution, db
from shuffify.services import agent_read, agent_writes
from shuffify.services.operations.commands.restore import operation_restore
from shuffify.services.operations.repository import OperationRepository
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_settings import reviewed
from tests.routes.test_owner_snapshots import CURRENT, connected, private
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_crash_recovery import uri
from tests.services.operations.test_direct_worker_integration import HANDLERS, worker_for
from tests.services.operations.test_repository import postgres_repository as postgres_repository


def held(workspace, world):
    journal = world.journal()
    journal.begin_step("original")
    journal.freeze_replace("target", [uri(9), uri(9)])
    journal.resume()
    journal._attention("external_edit")
    parent = JobExecution(
        workspace_id=workspace, kind="shuffle", targets=["target"], state="needs_attention",
        status="failed", journal=deepcopy(journal.doc),
    )
    db.session.add(parent)
    db.session.commit()
    world.writes.clear()
    return {"run_ref": agent_read.make_ref("run", workspace, parent.id)}


def test_keep_current_stale_and_failed_decisions_do_not_release_the_hold(db_app, monkeypatch):
    with connected(db_app) as (_, wid, token, world, ref):
        args = {"playlist_ref": ref}
        assert not call(db_app, token, "get_playlist_hold", args)["data"]["held"]
        held(wid, world)
        hold = call(db_app, token, "get_playlist_hold", args)["data"]
        private(hold)
        assert hold["held"] and hold["track_count"] == 2
        review = reviewed(db_app, token, "preview_hold_keep", {**args, "expected_revision": hold["revision"]})
        with monkeypatch.context() as patch:
            def expire(*args):
                raise agent_read.ToolError("review_expired")

            patch.setattr(agent_writes, "_finish", expire)
            assert call(db_app, token, "apply_preview", review)["error"]["code"] == "review_expired"
        assert call(db_app, token, "get_playlist_hold", args)["data"] == hold
        world.playlists["target"]["snapshot_id"] = "new"
        assert call(db_app, token, "apply_preview", review)["error"]["code"] == "review_changed"
        assert call(db_app, token, "get_playlist_hold", args)["data"]["held"]
        assert not world.writes


@pytest.mark.parametrize("fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_keep_one_then_restore_the_original_once(request, fixture, worker, monkeypatch):
    app = request.getfixturevalue(fixture)
    with connected(app) as (_, wid, token, world, ref):
        parent = held(wid, world)
        args = {"playlist_ref": ref}
        hold = call(app, token, "get_playlist_hold", args)["data"]
        review = reviewed(app, token, "preview_hold_keep", {**args, "expected_revision": hold["revision"]})
        receipt = call(app, token, "apply_preview", review)["data"]
        assert receipt["released_holds"] == 1 and not world.writes
        assert call(app, token, "apply_preview", review)["data"] == receipt
        assert not call(app, token, "get_playlist_hold", args)["data"]["held"]
        status = call(app, token, "get_run", parent)["data"]
        assert status["attention_resolution"] == "accepted_current_order" and status["restore_candidate"]
        preview = call(app, token, "preview_operation_restore", parent)["data"]
        private(preview)
        assert preview["resources"][0]["desired_count"] == len(CURRENT)
        assert preview["resources"][0]["changed_positions"] == len(CURRENT)
        change = {"preview_ref": preview["preview_ref"], "confirmed": True}
        receipt = call(app, token, "apply_preview", change)["data"]
        assert receipt["status"] == "accepted" and not world.writes
        assert call(app, token, "apply_preview", change)["data"] == receipt
        assert call(app, token, "preview_operation_restore", parent)["error"]["code"] == "review_changed"
        child = {"run_ref": receipt["run_ref"]}
        assert call(app, token, "get_run", child)["data"]["effect"] == "unknown"
        op = JobExecution.query.filter_by(kind="operation_restore").one().id
        db.session.rollback()
        monkeypatch.setitem(HANDLERS, "operation_restore", operation_restore)
        assert worker_for(app, OperationRepository(), world).run_once(op)
        assert world.playlists["target"]["track_uris"] == CURRENT
        assert call(app, token, "get_run", child)["data"]["effect"] == "target_verified"
        resolved = call(app, token, "get_run", parent)["data"]
        assert resolved["attention_resolution"] == "restored" and not resolved["restore_candidate"]
        assert call(app, token, "apply_preview", change)["data"] == receipt
        assert len(world.writes) == 1


def test_restore_requires_same_version_and_rejects_foreign_run(db_app, worker):
    with connected(db_app) as (_, wid, token, world, _):
        parent = held(wid, world)
        foreign = {"run_ref": agent_read.make_ref("run", wid + 1, 1)}
        assert call(db_app, token, "preview_operation_restore", foreign)["error"]["code"] == "not_found"
        change = reviewed(db_app, token, "preview_operation_restore", parent)
        world.playlists["target"]["snapshot_id"] = "changed"
        assert call(db_app, token, "apply_preview", change)["error"]["code"] == "review_changed"
        assert JobExecution.query.count() == 1 and not world.writes


def test_order_only_confirmation_cannot_acknowledge_a_metadata_change(db_app):
    with connected(db_app) as (_, wid, token, world, ref):
        held(wid, world)
        args = {"playlist_ref": ref}
        hold = call(db_app, token, "get_playlist_hold", args)["data"]
        review = reviewed(db_app, token, "preview_hold_keep", {**args, "expected_revision": hold["revision"]})
        row = JobExecution.query.one()
        journal = deepcopy(row.journal)
        journal["plans"][0]["kind"] = "details"
        row.journal = journal
        db.session.commit()
        assert call(db_app, token, "apply_preview", review)["error"]["code"] == "review_changed"
        current = call(db_app, token, "get_playlist_hold", args)["data"]
        assert current["held"] and not current["order_only"] and current["revision"] != hold["revision"]
        assert current["requires_owner_review"] and current["revision"]
        handoff = call(db_app, token, "preview_hold_keep", {**args, "expected_revision": current["revision"]})
        assert handoff["data"]["status"] == "owner_review_required" and "preview_ref" not in handoff["data"]
        assert not world.writes


def test_restore_preflight_loser_recovers_exact_receipt(db_app, worker, monkeypatch):
    from shuffify.services.owner import recovery

    with connected(db_app) as (_, wid, token, world, _):
        parent = held(wid, world)
        decision = reviewed(db_app, token, "preview_operation_restore", parent)
        original = recovery.apply
        committed = {}

        def lost_reply(*args, **kwargs):
            committed.update(original(*args, **kwargs))
            raise agent_read.ToolError("review_changed")

        monkeypatch.setattr(recovery, "apply", lost_reply)
        reply = call(db_app, token, "apply_preview", decision)["data"]
        assert reply == committed and reply["status"] == "accepted"
        assert JobExecution.query.filter_by(kind="operation_restore").count() == 1
        assert not world.writes


@pytest.mark.parametrize("kind", ["undo", "snapshot_restore"])
def test_restore_without_readback_cannot_claim_a_verified_effect(kind):
    assert agent_read._effect("succeeded", {"target_status": "saved"}, kind=kind, targets=["x"]) == "unknown"
