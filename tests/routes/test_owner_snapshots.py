"""Owner snapshot timeline, confirmed local changes and journaled restore using only fixture Spotify."""

import json
from contextlib import contextmanager

import pytest

from raccoon.enums import SnapshotType
from raccoon.models.db import JobExecution, PlaylistSnapshot, db
from raccoon.services import agent_read, agent_writes
from raccoon.services.operations.history import HistoryStore
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.playlist_snapshot_service import PlaylistSnapshotService
from raccoon.services.user_settings_service import UserSettingsService
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_agent_connections import create, sign_in
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_mcp_playlist_targets import URL, provider, ref_of
from tests.routes.test_mcp_read_tools import call, rpc
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_settings import device, device_call, reviewed
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_crash_recovery import World, uri
from tests.services.operations.test_direct_worker_integration import worker_for
from tests.services.operations.test_queued_direct_services import api_for
from tests.services.operations.test_repository import postgres_repository as postgres_repository

CURRENT = [uri(1), uri(2), uri(1)]
DESIRED = [uri(2), uri(1), uri(1)]
PLAYLIST = "Secret playlist"
DESCRIPTION = "Personal note"


@contextmanager
def connected(app):
    app.config["PUBLIC_ORIGIN"] = ORIGIN
    owner, workspace, _ = sign_in(app, "owner")
    grant, token = create(owner)
    set_write(owner, grant["ref"], True)
    world = World(CURRENT)
    api = api_for(world)
    api.get_playlist_summary = api.get_playlist
    with app.app_context(), provider(api):
        yield owner, workspace, token, world, ref_of(app, token, url=URL)


def save(workspace, tracks=DESIRED, playlist="target"):
    return PlaylistSnapshotService.create_snapshot(
        workspace, playlist, PLAYLIST, tracks, SnapshotType.MANUAL, trigger_description=DESCRIPTION,
    ).id


def selected(app, token, playlist):
    row = call(app, token, "list_snapshots", {"playlist_ref": playlist})["data"]["items"][0]
    return {"snapshot_ref": row["snapshot_ref"], "expected_revision": row["revision"]}


def private(data):
    encoded = json.dumps(data)
    for forbidden in (PLAYLIST, DESCRIPTION, "spotify:track:", "track_uris", "playlist_id", "snapshot_id"):
        assert forbidden not in encoded


def test_timeline_is_owned_grant_bound_and_stable(db_app):
    with connected(db_app) as (owner, workspace, token, world, playlist):
        save(workspace)
        save(workspace, [uri(2)])
        save(workspace, CURRENT, "other")
        _, foreign, _ = sign_in(db_app, "foreign")
        save(foreign, [uri(6)])
        _, other_token = create(owner)
        cli = device(db_app, owner)
        args = {"playlist_ref": playlist, "limit": 1}
        first = call(db_app, token, "list_snapshots", args)["data"]
        private(first)
        row, = first["items"]
        assert row["track_count"] == 1 and row["snapshot_type"] == "manual"
        selector = {"snapshot_ref": row["snapshot_ref"]}
        assert call(db_app, token, "get_snapshot", selector)["data"] == row
        assert call(db_app, other_token, "get_snapshot", selector)["error"]["code"] == "not_found"
        assert device_call(db_app, cli, "/snapshots/get", selector)["error"]["code"] == "not_found"
        assert call(db_app, token, "get_snapshot", {"snapshot_ref": playlist})["error"]["code"] == "not_found"
        wrong_role = call(db_app, token, "list_snapshots", {"playlist_ref": row["snapshot_ref"]})
        assert wrong_role["error"]["code"] == "not_found"
        next_args = {**args, "cursor": first["next_cursor"]}
        second = call(db_app, token, "list_snapshots", next_args)["data"]
        assert second["next_cursor"] is None and second["items"][0]["track_count"] == 3
        save(workspace, [uri(4)])
        assert call(db_app, token, "list_snapshots", next_args)["error"]["code"] == "invalid_cursor"
        assert not world.writes


def test_confirmed_delete_preserves_other_rows_and_rolls_back_when_receipt_fails(db_app, monkeypatch):
    with connected(db_app) as (_, workspace, token, world, playlist):
        keep = save(workspace)
        remove = save(workspace, CURRENT)
        args = selected(db_app, token, playlist)
        stale = {**args, "expected_revision": "0" * 64}
        assert call(db_app, token, "preview_snapshot_delete", stale)["error"]["code"] == "review_changed"
        change = reviewed(db_app, token, "preview_snapshot_delete", args)
        assert PlaylistSnapshot.query.count() == 2

        def expire(*args):
            raise agent_read.ToolError("review_expired")

        with monkeypatch.context() as patch:
            patch.setattr(agent_writes, "_finish", expire)
            assert call(db_app, token, "apply_preview", change)["error"]["code"] == "review_expired"
        assert PlaylistSnapshot.query.count() == 2
        receipt = call(db_app, token, "apply_preview", change)["data"]
        assert receipt["status"] == "applied" and receipt["deleted_count"] == 1
        assert call(db_app, token, "apply_preview", change)["data"] == receipt
        assert PlaylistSnapshot.query.one().id == keep
        assert db.session.get(PlaylistSnapshot, remove) is None and not world.writes
        private(receipt)


def test_create_binds_the_current_order_and_rotation_on_cli(db_app):
    with connected(db_app) as (owner, workspace, _, world, _):
        cli = device(db_app, owner)
        UserSettingsService.update(workspace, max_snapshots_per_playlist=1)
        original = save(workspace)
        playlist = device_call(db_app, cli, "/playlists/resolve", {"url": URL})["data"]["playlist_ref"]
        args = {"playlist_ref": playlist}
        preview = device_call(db_app, cli, "/snapshots/create/preview", args)["data"]
        assert preview["deleted_count"] == 1 and preview["retention_limit"] == 1
        assert preview["source"] == "current_playlist" and not preview["changes_spotify"]
        private(preview)
        change = {"preview_ref": preview["preview_ref"], "confirmed": True}
        world.playlists["target"]["track_uris"] = DESIRED
        assert device_call(db_app, cli, "/previews/apply", change)["error"]["code"] == "review_changed"
        assert PlaylistSnapshot.query.one().id == original
        world.playlists["target"]["track_uris"] = CURRENT
        receipt = device_call(db_app, cli, "/previews/apply", change)["data"]
        assert receipt["status"] == "applied" and receipt["track_count"] == len(CURRENT)
        assert device_call(db_app, cli, "/previews/apply", change)["data"] == receipt
        assert PlaylistSnapshot.query.one().track_uris == CURRENT and not world.writes
        private(receipt)


def test_web_cannot_read_collaborative_restore_order_after_membership_loss(db_app, monkeypatch):
    from raccoon.spotify.api import SpotifyAPI

    with connected(db_app) as (owner, workspace, _, world, _):
        snapshot = save(workspace)
        target = world.playlists["target"]
        target["metadata"].update(owner={"id": "someone-else"}, collaborative=True)
        api = api_for(world)
        visible = [{"id": "target", **target["metadata"]}]
        monkeypatch.setattr(SpotifyAPI, "get_current_user_playlists", lambda api: visible)
        path = f"/api/snapshots/{snapshot}/restore-context"
        from tests.routes.live_review_helpers import serving
        with serving(api):
            assert owner.get(path).status_code == 200
            visible.clear()
            api.get_playlist_items_raw = lambda *args, **kwargs: pytest.fail("read after membership loss")
            response = owner.get(path)
            assert response.status_code in (403, 404) and "context" not in response.json
        assert not world.writes


@pytest.mark.parametrize("withdrawn", ["active", "before_worker", "after_prepare", "after_write", "between_batches"])
def test_collaborative_restore_worker_rechecks_library_before_any_effect(db_app, worker, monkeypatch, withdrawn):
    from raccoon.services.operations.runtime import OperationRuntime
    from raccoon.spotify.api import SpotifyAPI
    from tests.services.operations.test_crash_recovery import Crash
    from tests.services.operations.test_direct_worker_integration import expire

    with connected(db_app) as (_, workspace, token, world, _):
        desired = [uri(i) for i in range(1, 102)] if withdrawn == "between_batches" else DESIRED
        save(workspace, desired)
        target = world.playlists["target"]
        target["metadata"].update(owner={"id": "someone-else"}, collaborative=True)
        visible = [{"id": "target", **target["metadata"]}]
        monkeypatch.setattr(SpotifyAPI, "get_current_user_playlists", lambda api: visible)
        playlist = call(db_app, token, "list_playlists")["data"]["items"][0]["playlist_ref"]
        selection = selected(db_app, token, playlist)
        preview = call(db_app, token, "preview_snapshot_restore", selection)["data"]
        change = {"preview_ref": preview["preview_ref"], "confirmed": True}
        receipt = call(db_app, token, "apply_preview", change)["data"]
        assert receipt["status"] == "accepted" and not world.writes
        job_id = JobExecution.query.one().id
        db.session.rollback()
        repository = OperationRepository()
        runner = worker_for(db_app, repository, world)
        if withdrawn in ("after_prepare", "after_write"):
            hook, step = (("prepare", "direct.action.v1") if withdrawn == "after_prepare"
                          else ("step", "direct.target.v1"))
            original = getattr(OperationRuntime, hook)

            def interrupt(runtime, name, callback):
                result = original(runtime, name, callback)
                if name == step:
                    raise Crash()
                return result

            with monkeypatch.context() as patch:
                patch.setattr(OperationRuntime, hook, interrupt)
                with pytest.raises(Crash):
                    runner.run_once(job_id)
            assert len(world.writes) == int(withdrawn == "after_write")
            expire(job_id)
        if withdrawn == "between_batches":
            from raccoon.services.operations.journal import DurableJournal

            ack = DurableJournal._ack

            def crash_after_first(journal, *args, **kwargs):
                ack(journal, *args, **kwargs)
                raise Crash()

            with monkeypatch.context() as patch:
                patch.setattr(DurableJournal, "_ack", crash_after_first)
                with pytest.raises(Crash):
                    runner.run_once(job_id)
            assert len(world.writes) == 1 and target["track_uris"] == desired[-100:]
            expire(job_id)
        if withdrawn == "before_worker":
            def forbid_orders(*args, fields=None, **kwargs):
                if fields == "total":  # The access check before the run's turn reads no tracks.
                    return {"total": len(CURRENT)}
                pytest.fail("worker paged after membership loss")

            def guarded_api(world):
                api = api_for(world)
                api.get_playlist_items_raw = forbid_orders
                return api

            monkeypatch.setattr("tests.services.operations.test_direct_worker_integration.api_for", guarded_api)
        if withdrawn != "active":
            visible.clear()  # The playlist still has readable collaborative metadata.
        assert runner.run_once(job_id)
        if withdrawn == "between_batches":
            assert len(world.writes) == 1 and target["track_uris"] == desired[-100:]
            assert repository.get(job_id).state == "needs_attention"
        elif withdrawn in ("before_worker", "after_prepare"):
            assert not world.writes and target["track_uris"] == CURRENT
            assert repository.get(job_id).state == "failed"
            assert PlaylistSnapshot.query.count() == 1
        else:
            assert len(world.writes) == 1 and world.playlists["target"]["track_uris"] == DESIRED
            assert repository.get(job_id).state == "succeeded"


@pytest.mark.parametrize("fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_restore_is_accepted_then_verified_by_the_direct_worker(request, fixture, worker):
    app = request.getfixturevalue(fixture)
    with connected(app) as (_, workspace, token, world, playlist):
        save(workspace)
        selection = selected(app, token, playlist)
        preview = call(app, token, "preview_snapshot_restore", selection)["data"]
        private(preview)
        assert preview["order_changed"] and not preview["added_count"] and not preview["removed_count"]
        assert not JobExecution.query.count()
        change = {"preview_ref": preview["preview_ref"], "confirmed": True}
        receipt = call(app, token, "apply_preview", change)["data"]
        assert receipt["status"] == "accepted" and receipt["action"] == "snapshot.restore"
        assert call(app, token, "apply_preview", change)["data"] == receipt
        run = {"run_ref": receipt["run_ref"]}
        status = call(app, token, "get_run", run)["data"]
        assert status["state"] == "queued" and status["effect"] != "target_verified"
        assert world.writes == []
        job = JobExecution.query.one()
        assert job.kind == "snapshot_restore" and job.payload["command"]["reviewed"]["reviewed_before_order"]
        scope, job_id = job.payload["history"]["scope"], job.id
        db.session.rollback()
        repository = OperationRepository()
        assert worker_for(app, repository, world).run_once(job_id)
        assert repository.get(job_id).state == "succeeded"
        assert world.playlists["target"]["track_uris"] == DESIRED and len(world.writes) == 1
        entry, history_id = HistoryStore(repository.engine).load(workspace, scope, "target")
        assert history_id == job_id and entry["states"][entry["current_index"]] == DESIRED
        result = repository.get(job_id).journal["result"]
        evidence, = result["operation"]["resources"]
        assert evidence["step"] == "snapshot_restore" and evidence["verification"] == "ordered"
        assert evidence["desired_track_uris"] == evidence["current_track_uris"] == DESIRED
        for field, value in (("step", "shuffle"), ("resource", "elsewhere"), ("current_track_uris", CURRENT),
                             ("verification", "count"), ("status", "pending"), ("error_code", "unknown")):
            invalid = {**result, "operation": {**result["operation"], "resources": [{**evidence, field: value}]}}
            assert agent_read._effect("succeeded", invalid, kind="snapshot_restore", targets=["target"]) == "unknown"
        status = call(app, token, "get_run", run)["data"]
        assert status["state"] == "succeeded" and status["effect"] == "target_verified"
        assert call(app, token, "apply_preview", change)["data"] == receipt
        assert JobExecution.query.count() == 1
        private(receipt)
        unchanged = call(app, token, "preview_snapshot_restore", selection)["data"]
        assert unchanged["status"] == "no_changes" and "preview_ref" not in unchanged


@pytest.mark.parametrize("tool", ["preview_snapshot_restore", "preview_snapshot_delete"])
def test_reviewed_snapshot_replacement_does_not_get_an_approval(db_app, worker, tool):
    with connected(db_app) as (_, workspace, token, world, playlist):
        key = save(workspace)
        selection = selected(db_app, token, playlist)
        approval = reviewed(db_app, token, tool, selection)
        row = db.session.get(PlaylistSnapshot, key)
        row.track_uris = CURRENT
        db.session.commit()
        assert call(db_app, token, "apply_preview", approval)["error"]["code"] == "review_changed"
        assert call(db_app, token, "get_snapshot", {
            "snapshot_ref": selection["snapshot_ref"],
        })["error"]["code"] == "not_found"
        assert PlaylistSnapshot.query.one().track_uris == CURRENT
        assert not JobExecution.query.count() and not world.writes


def test_restore_order_is_checked_before_and_after_queue_admission(db_app, worker):
    with connected(db_app) as (_, workspace, token, world, playlist):
        save(workspace)
        approval = reviewed(db_app, token, "preview_snapshot_restore", selected(db_app, token, playlist))
        changed = [uri(1), uri(1), uri(2)]
        world.playlists["target"]["track_uris"] = changed
        assert call(db_app, token, "apply_preview", approval)["error"]["code"] == "review_changed"
        assert not JobExecution.query.count()
        world.playlists["target"]["track_uris"] = CURRENT
        receipt = call(db_app, token, "apply_preview", approval)["data"]
        assert receipt["status"] == "accepted"
        job_id = JobExecution.query.one().id
        world.playlists["target"]["track_uris"] = changed
        db.session.rollback()
        repository = OperationRepository()
        assert worker_for(db_app, repository, world).run_once(job_id)
        assert repository.get(job_id).state == "failed"
        assert not world.writes and world.playlists["target"]["track_uris"] == changed
        status = call(db_app, token, "get_run", {"run_ref": receipt["run_ref"]})["data"]
        assert status["effect"] != "target_verified"
        assert call(db_app, token, "apply_preview", approval)["data"] == receipt


def test_create_rechecks_retention_and_permission(db_app):
    with connected(db_app) as (owner, workspace, token, world, playlist):
        save(workspace)
        args = {"playlist_ref": playlist}
        assert call(db_app, token, "preview_snapshot_create", {
            **args, "track_uris": CURRENT,
        })["error"]["code"] == "invalid_input"
        approval = reviewed(db_app, token, "preview_snapshot_create", args)
        UserSettingsService.update(workspace, max_snapshots_per_playlist=1)
        assert call(db_app, token, "apply_preview", approval)["error"]["code"] == "review_changed"
        grant = owner.get("/api/agent-connections").json["grants"][0]
        set_write(owner, grant["ref"], False)
        response = rpc(db_app, token, "tools/call", {"name": "apply_preview", "arguments": approval})
        assert response.json["result"]["structuredContent"]["error"]["code"] == "scope_denied"
        assert PlaylistSnapshot.query.one().track_uris == DESIRED and not world.writes


def test_local_snapshot_storage_does_not_reveal_foreign_writes_or_attention(db_app):
    from tests.routes.live_review_helpers import serving

    with connected(db_app) as (owner, workspace, token, world, playlist):
        cli = device(db_app, owner)
        cli_ref = device_call(db_app, cli, "/playlists/resolve", {"url": URL})["data"]["playlist_ref"]
        _, foreign, _ = sign_in(db_app, "foreign")
        repo = OperationRepository()
        job = repo.enqueue(kind="shuffle", workspace_id=foreign, targets=["target"], payload={})
        lease = repo.claim(operation_id=job.id)
        repo.checkpoint(lease, {"plans": [{"resource": "target", "batches": [{"last_http_status": 204}]}]})
        with serving(api_for(world)):
            for reason in ("playlist_busy", "check_playlist"):
                assert repo.playlist_blocked_reason(db.session, workspace, "target") == reason
                created = owner.post("/api/playlist/target/snapshots", json={
                    "playlist_name": PLAYLIST, "track_uris": CURRENT,
                })
                assert created.status_code == 200
                snapshot_id = created.json["snapshot"]["id"]
                assert owner.delete(f"/api/snapshots/{snapshot_id}").status_code == 200
                approval = reviewed(db_app, token, "preview_snapshot_create", {"playlist_ref": playlist})
                assert call(db_app, token, "apply_preview", approval)["data"]["status"] == "applied"
                assert PlaylistSnapshot.query.one().track_uris == CURRENT
                removal = reviewed(db_app, token, "preview_snapshot_delete", selected(db_app, token, playlist))
                assert call(db_app, token, "apply_preview", removal)["data"]["deleted_count"] == 1
                assert not PlaylistSnapshot.query.count()
                plan = device_call(db_app, cli, "/snapshots/create/preview", {"playlist_ref": cli_ref})["data"]
                change = {"preview_ref": plan["preview_ref"], "confirmed": True}
                assert device_call(db_app, cli, "/previews/apply", change)["data"]["status"] == "applied"
                assert owner.delete(f"/api/snapshots/{PlaylistSnapshot.query.one().id}").status_code == 200
                if reason == "playlist_busy":
                    repo.finish(lease, "needs_attention")
        assert not world.writes


def test_empty_snapshot_has_a_specific_restore_error_on_both_owner_transports(db_app):
    with connected(db_app) as (owner, workspace, token, world, playlist):
        save(workspace, [])
        choice = selected(db_app, token, playlist)
        rejected = call(db_app, token, "preview_snapshot_restore", choice)
        assert rejected["error"]["code"] == "empty_snapshot"
        cli = device(db_app, owner)
        target = device_call(db_app, cli, "/playlists/resolve", {"url": URL})["data"]
        rows = device_call(db_app, cli, "/snapshots/list", {"playlist_ref": target["playlist_ref"]})
        row, = rows["data"]["items"]
        choice = {"snapshot_ref": row["snapshot_ref"], "expected_revision": row["revision"]}
        rejected = device_call(db_app, cli, "/snapshots/restore/preview", choice)
        assert rejected["error"]["code"] == "empty_snapshot"
        assert not JobExecution.query.count() and not world.writes


@pytest.mark.integration
@pytest.mark.parametrize("claimed_first", [False, True])
def test_web_delete_serializes_the_queued_source_exception_with_claim(postgres_app, monkeypatch, claimed_first):
    from sqlalchemy.orm import Session

    from raccoon.services.workspace_control import lock_claim_control
    from tests.routes.live_review_helpers import serving

    with connected(postgres_app) as (owner, workspace, token, world, playlist):
        source = save(workspace)
        choice = selected(postgres_app, token, playlist)
        restore = reviewed(postgres_app, token, "preview_snapshot_restore", choice)
        assert call(postgres_app, token, "apply_preview", restore)["data"]["status"] == "accepted"
        operation = JobExecution.query.one().id
        db.session.rollback()
        repo = OperationRepository()
        if claimed_first:
            assert repo.claim(operation_id=operation).operation_id == operation
        original = OperationRepository.snapshot_blocked_reason
        blocked = []

        def check(self, *args, **kwargs):
            result = original(self, *args, **kwargs)
            # Try the worker's actual SHARE lock between the eligibility check and delete.
            with Session(db.engine) as claimant:
                blocked.append(lock_claim_control(claimant, workspace, nowait=True) is None)
            return result

        monkeypatch.setattr(OperationRepository, "snapshot_blocked_reason", check)
        with serving(api_for(world)):
            response = owner.delete(f"/api/snapshots/{source}")
        assert blocked == [True]
        assert response.status_code == (409 if claimed_first else 200)
        assert PlaylistSnapshot.query.count() == int(claimed_first) and not world.writes
        if not claimed_first:
            assert repo.claim(operation_id=operation).operation_id == operation


def test_only_the_snapshot_captured_by_a_queued_restore_can_be_deleted(db_app):
    with connected(db_app) as (_, workspace, token, world, playlist):
        keep = save(workspace, CURRENT)
        other = selected(db_app, token, playlist)
        save(workspace)
        choice = selected(db_app, token, playlist)
        restore = reviewed(db_app, token, "preview_snapshot_restore", choice)
        receipt = call(db_app, token, "apply_preview", restore)["data"]
        assert receipt["status"] == "accepted"
        assert call(db_app, token, "preview_snapshot_delete", other)["error"]["code"] == "playlist_busy"
        delete = reviewed(db_app, token, "preview_snapshot_delete", choice)
        assert call(db_app, token, "apply_preview", delete)["data"]["deleted_count"] == 1
        assert PlaylistSnapshot.query.one().id == keep and not world.writes
        job_id = JobExecution.query.one().id
        db.session.rollback()
        assert worker_for(db_app, OperationRepository(), world).run_once(job_id)
        assert world.playlists["target"]["track_uris"] == DESIRED and len(world.writes) == 1
        assert call(db_app, token, "apply_preview", restore)["data"] == receipt
        assert JobExecution.query.count() == 1 and len(world.writes) == 1


def test_holds_and_busy_operations_do_not_allow_snapshot_changes(db_app):
    from tests.routes.live_review_helpers import serving

    with connected(db_app) as (owner, workspace, token, world, playlist):
        snapshot_id = save(workspace)
        choice = selected(db_app, token, playlist)
        repository = OperationRepository()
        accepted = repository.enqueue(kind="shuffle", workspace_id=workspace, targets=["target"], payload={})
        for state, expected in (("queued", "playlist_busy"), ("needs_attention", "check_playlist")):
            row = db.session.get(JobExecution, accepted.id)
            row.state = state
            db.session.commit()
            for tool, args in (("preview_snapshot_delete", choice), ("preview_snapshot_restore", choice),
                               ("preview_snapshot_create", {"playlist_ref": playlist})):
                assert call(db_app, token, tool, args)["error"]["code"] == expected
            with serving(api_for(world)):
                create_response = owner.post("/api/playlist/target/snapshots", json={
                    "playlist_name": PLAYLIST, "track_uris": CURRENT,
                })
                delete_response = owner.delete(f"/api/snapshots/{snapshot_id}")
            for response in (create_response, delete_response):
                assert response.status_code == 409 and response.json["error_code"] == expected
        assert PlaylistSnapshot.query.one().track_uris == DESIRED and not world.writes
