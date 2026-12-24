"""Offline coverage of a confirmed agent reorder through durable Workshop admission."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from requests import Response
from sqlalchemy import func, select

from raccoon.models.db import JobExecution, TrackLock, db
from raccoon.services import agent_grants, agent_reorder
from raccoon.services.agent_read import MAX_RESPONSE_BYTES, ToolError, operation_status, parse_ref
from raccoon.services.agent_reorder_preview import ReorderRejected
from raccoon.services.operations.commands.registry import COMMAND_HANDLERS
from raccoon.services.owner import dispatch
from raccoon.services.track_lock_service import mutate_pins
from raccoon.services.workspace_control import set_workspace_paused
from raccoon.spotify.api import PLAYLIST_REVISION_FIELDS
from raccoon.worker import OperationWorker
from tests.services.operations.test_workshop_positional_save import FOURTH, STAMPS, H, K, X
from tests.services.operations.test_workshop_positional_save import queued as queued

PLAYLIST = "playlist"


@pytest.fixture
def agent(queued, monkeypatch):
    queued.app.config["PUBLIC_ORIGIN"] = "https://raccoon.example.test"
    workspace = queued.workspace
    owner, workspace_id = workspace.user_id, workspace.id
    agent_grants.set_enabled(db.session, owner, workspace_id, True)
    grant, token = agent_grants.create_grant(db.session, owner, workspace_id)
    ref = grant.ref

    def context():
        return agent_grants.authenticate(db.session, f"Bearer {token}")

    def write(enabled, *, storage=db.session):
        agent_grants.set_write_enabled(storage, owner, workspace_id, ref, enabled)
        storage.commit()

    write(True)
    transport = queued.api._http._session.request

    def request(method, url, **kwargs):
        if method != "GET":
            return transport(method, url, **kwargs)
        assert kwargs["params"] == {"fields": PLAYLIST_REVISION_FIELDS}
        response = Response()
        response.status_code = 200
        metadata = queued.world.get_playlist(PLAYLIST, skip_cache=True)
        response._content = json.dumps({"id": PLAYLIST, **metadata}).encode()
        return response

    monkeypatch.setattr(queued.api._http._session, "request", request)
    monkeypatch.delattr(queued.api, "get_playlist_summary")  # The real one, so that request sees its fields.
    monkeypatch.setattr(agent_reorder.JobExecutorService, "_get_spotify_api", lambda _: queued.api)

    def pin(slot, *, expiry=None):
        row = TrackLock(
            workspace_id=workspace_id, spotify_playlist_id=PLAYLIST, position=slot,
            track_uri=queued.world.uris[slot], expires_at=expiry,
            occurrence_added_at=datetime.fromisoformat(queued.world.stamps[slot]),
        )
        db.session.add(row)
        db.session.commit()
        return row

    return SimpleNamespace(
        queued=queued, context=context, write=write, pin=pin, workspace_id=workspace_id, owner=owner, ref=ref,
    )


@pytest.mark.parametrize("unique", [False, True], ids=["duplicates", "unique"])
def test_confirm_replays_one_workshop_receipt_and_preserves_dates(agent, unique):
    newest = f"spotify:track:{'n' * 22}" if unique else X
    agent.queued.world.uris[4] = newest
    agent.pin(1)
    ctx = agent.context()
    private, public = agent_reorder.prepare(ctx, PLAYLIST)
    assert len(private["review_digest"]) == 64
    assert all(value not in json.dumps(private) for value in (K, X, "Fictional mix", "Artist", STAMPS["N"]))
    assert public == {
        "status": "preview", "algorithm": "NewestFirstShuffle", "requires_confirmation": True,
        "track_count": 5, "pinned_count": 1, "move_count": 3, "expires_at": private["expires_at"],
        "position_mapping": [5, 2, 4, 3, 1], "pinned_positions": [2],
    }
    assert not agent.queued.world.requests
    assert db.session.scalar(select(func.count(JobExecution.id))) == 0
    private = json.loads(json.dumps(private))
    receipt = agent_reorder.apply(ctx, private, "approval-1")
    assert set(receipt) == {"status", "run_ref"}
    assert receipt["status"] == "accepted"
    operation_id = parse_ref("run", agent.workspace_id, receipt["run_ref"])
    accepted = agent.queued.repository.get(operation_id)
    assert accepted.kind == "workshop_commit"
    assert accepted.targets == [PLAYLIST]
    assert accepted.payload["command"]["sources"] == [4, 1, 3, 2, 0]
    assert accepted.payload["command"]["baseline_added_at"] == list(agent.queued.world.stamps)
    assert accepted.payload["command"]["triggered_by"] == "agent"
    # Complete the read and its audit transaction before the worker claims the receipt.
    event, = dispatch.execute(ctx, "list_recent_activity", {"limit": 10})["data"]["items"]
    assert (event["run_ref"], event["action"], event["origin"]) == (receipt["run_ref"], "reorder", "agent")
    assert not agent.queued.world.requests

    worker = OperationWorker(
        agent.queued.app, repository=agent.queued.repository, handlers=COMMAND_HANDLERS,
        api_factory=lambda _: agent.queued.api, heartbeat_interval=0,
    )
    assert worker.run_once(operation_id)
    status = dispatch.execute(ctx, "get_operation_status", {"run_ref": receipt["run_ref"]})["data"]
    assert (status["state"], status["effect"]) == ("succeeded", "target_verified")
    assert agent.queued.world.rows() == [
        (newest, STAMPS["N"]), (X, STAMPS["O"]), (FOURTH, STAMPS["I"]), (H, STAMPS["H"]), (K, STAMPS["K"]),
    ]
    writes = agent.queued.world.requests
    assert len(writes) == public["move_count"]
    assert all(method == "PUT" and "range_start" in body for method, body in writes)
    reads_before_replay = list(agent.queued.world.reads)
    assert agent_reorder.apply(ctx, private, "approval-1") == receipt
    assert agent.queued.world.reads == reads_before_replay
    assert db.session.scalar(select(func.count(JobExecution.id))) == 1
    safe = json.dumps([public, receipt, status])
    assert all(value not in safe for value in (K, X, newest, "Fictional mix", "Artist", STAMPS["N"]))


def test_queued_reorder_refuses_a_new_pin_before_writing(agent):
    ctx = agent.context()
    private, public = agent_reorder.prepare(ctx, PLAYLIST)
    assert public["position_mapping"][0] != 1
    receipt = agent_reorder.apply(ctx, private, "approval-1")
    operation_id = parse_ref("run", agent.workspace_id, receipt["run_ref"])
    before = agent.queued.world.rows()
    mutate_pins(PLAYLIST, lambda _: agent.pin(0), workspace_id=agent.workspace_id)

    worker = OperationWorker(
        agent.queued.app, repository=agent.queued.repository, handlers=COMMAND_HANDLERS,
        api_factory=lambda _: agent.queued.api, heartbeat_interval=0,
    )
    assert worker.run_once(operation_id)
    status = operation_status(ctx, receipt["run_ref"])
    assert (status["state"], status["effect"]) == ("failed", "none_verified")
    assert agent.queued.repository.get(operation_id).journal["result"]["error_code"] == "review_changed"
    assert not agent.queued.world.requests
    assert agent.queued.world.rows() == before


def test_same_key_cannot_accept_a_different_review(agent):
    ctx = agent.context()
    first, _ = agent_reorder.prepare(ctx, PLAYLIST)
    second, _ = agent_reorder.prepare(ctx, PLAYLIST)
    agent_reorder.apply(ctx, first, "key")
    with pytest.raises(ReorderRejected, match="^request_key_conflict$"):
        agent_reorder.apply(ctx, second, "key")
    assert db.session.scalar(select(func.count(JobExecution.id))) == 1


@pytest.mark.parametrize("change", ["same_rows_new_snapshot", "pins", "labels"])
def test_drift_requires_a_new_review(agent, change):
    ctx = agent.context()
    private, _ = agent_reorder.prepare(ctx, PLAYLIST)
    if change == "same_rows_new_snapshot":
        agent.queued.world.revision += 1
    elif change == "pins":
        agent.pin(4)
    else:
        agent.queued.world.metadata_transform = lambda meta: {**meta, "name": "Changed title"}
    with pytest.raises(ReorderRejected, match="^review_changed$"):
        agent_reorder.apply(ctx, private, "key")
    assert not agent.queued.world.requests
    assert db.session.scalar(select(func.count(JobExecution.id))) == 0


@pytest.mark.parametrize("change", ["disable", "disable_reenable", "revoke", "pause_resume"])
def test_owner_change_during_provider_read_cannot_queue(agent, change):
    ctx = agent.context()
    private, _ = agent_reorder.prepare(ctx, PLAYLIST)
    read = agent.queued.world.page_transform

    def change_permission(page):
        agent.queued.world.page_transform = read
        if change == "revoke":
            agent_grants.revoke_grant(db.session, agent.owner, agent.workspace_id, agent.ref)
            db.session.commit()
        elif change == "pause_resume":
            set_workspace_paused(db.session, agent.workspace_id, True)
            set_workspace_paused(db.session, agent.workspace_id, False)
            db.session.commit()
        else:
            agent.write(False)
            if change == "disable_reenable":
                agent.write(True)
        return read(page)

    agent.queued.world.page_transform = change_permission
    with pytest.raises((agent_grants.AgentAuthError, ReorderRejected), match="^(scope|invalid|review_changed)$"):
        agent_reorder.apply(ctx, private, "key")
    assert not agent.queued.world.requests
    assert db.session.scalar(select(func.count(JobExecution.id))) == 0


def test_owner_only_even_on_a_collaborative_playlist(agent):
    agent.queued.world.owner = "someone-else"
    agent.queued.world.collaborative = True
    with pytest.raises(ReorderRejected, match="^not_found$"):
        agent_reorder.prepare(agent.context(), PLAYLIST)
    assert not any(kind == "items" for kind, _ in agent.queued.world.reads)


@pytest.mark.parametrize("stamp", [None, "2026-01-02T00:00:00", STAMPS["O"]])
def test_missing_dates_and_indistinguishable_duplicates_fail_closed(agent, stamp):
    agent.queued.world.stamps[-1] = stamp
    error = "indistinguishable_copies" if stamp == STAMPS["O"] else "missing_date"
    with pytest.raises(ReorderRejected, match=f"^{error}$"):
        agent_reorder.prepare(agent.context(), PLAYLIST)


def test_pinned_duplicate_cannot_be_replaced_by_its_sibling(agent):
    agent.pin(1)
    world = agent.queued.world
    world.stamps[1], world.stamps[4] = world.stamps[4], world.stamps[1]
    with pytest.raises(ReorderRejected, match="^pin_unresolved$"):
        agent_reorder.prepare(agent.context(), PLAYLIST)


def test_review_expires_at_pin_expiry(agent, monkeypatch):
    expires = agent_grants.utcnow() + timedelta(minutes=1)
    agent.pin(1, expiry=expires)
    ctx = agent.context()
    private, public = agent_reorder.prepare(ctx, PLAYLIST)
    assert datetime.fromisoformat(public["expires_at"]) == expires
    monkeypatch.setattr(agent_grants, "utcnow", lambda: expires)
    with pytest.raises(ReorderRejected, match="^review_expired$"):
        agent_reorder.apply(ctx, private, "key")
    assert db.session.scalar(select(func.count(JobExecution.id))) == 0


def test_apply_cannot_take_a_modified_plan_or_a_preview_with_writes_off(agent):
    ctx = agent.context()
    private, _ = agent_reorder.prepare(ctx, PLAYLIST)
    private["move_count"] = 1
    with pytest.raises(ReorderRejected, match="^review_invalid$"):
        agent_reorder.apply(ctx, private, "key")
    agent.write(False)
    with pytest.raises(agent_grants.AgentAuthError, match="^scope$"):
        agent_reorder.prepare(agent.context(), PLAYLIST)
    assert not agent.queued.world.requests


def test_sorted_playlist_has_no_confirmable_write(agent):
    world = agent.queued.world
    world.uris.reverse()
    world.stamps.reverse()
    ctx = agent.context()
    private, public = agent_reorder.prepare(ctx, PLAYLIST)
    assert public["status"] == "no_changes"
    assert public["requires_confirmation"] is False
    assert agent_reorder.apply(ctx, private, "key") == {"status": "no_changes"}
    assert db.session.scalar(select(func.count(JobExecution.id))) == 0


def test_callback_is_atomic_and_only_runs_for_new_admission(agent):
    ctx = agent.context()
    private, _ = agent_reorder.prepare(ctx, PLAYLIST)
    captured = []

    def remember(storage, receipt):
        operation_id = parse_ref("run", ctx.workspace_id, receipt["run_ref"])
        assert storage.get(JobExecution, operation_id).state == "queued"
        captured.append(receipt)

    def canceled(storage, receipt):
        remember(storage, receipt)
        raise ToolError("invalid_input")

    with pytest.raises(ToolError, match="^invalid_input$"):
        agent_reorder.apply(ctx, private, "key", on_admit=canceled)
    assert db.session.scalar(select(func.count(JobExecution.id))) == 0

    accepted = agent_reorder.apply(ctx, private, "key", on_admit=remember)
    assert len(captured) == 2 and captured[-1] == accepted
    assert agent_reorder.apply(ctx, private, "key", on_admit=canceled) == accepted
    assert len(captured) == 2


@pytest.mark.parametrize("duplicate", [True, False], ids=["duplicates", "unique"])
def test_large_positional_preview_fits_the_mcp_response_budget(agent, duplicate):
    size = 2_550
    world = agent.queued.world
    world.uris[:] = [X, X, *(f"spotify:track:{index:022d}" for index in range(size - 2))]
    if not duplicate:
        world.uris[1] = K
    world.stamps[:] = [STAMPS["O"], STAMPS["N"], *([STAMPS["K"]] * (size - 2))]
    agent.pin(3)
    private, public = agent_reorder.prepare(agent.context(), PLAYLIST)
    assert public["position_mapping"] == [2, 1, *range(3, size + 1)]
    assert public["pinned_positions"] == [4]
    assert public["move_count"] == 1
    assert len(json.dumps(public)) < MAX_RESPONSE_BYTES
    assert len(json.dumps(private)) < 1_024


@pytest.mark.parametrize("size,page_size", [(2_751, 50), (2_750, 49)])
def test_unique_track_preview_rejects_an_over_budget_positional_save(agent, size, page_size):
    world = agent.queued.world
    agent.queued.api.get_playlist_items_raw = lambda target, limit, offset: world.get_playlist_items_raw(
        target, limit=min(limit, page_size), offset=offset,
    )
    world.uris[:] = [f"spotify:track:{index:022d}" for index in range(size)]
    world.stamps[:] = [STAMPS["O"], STAMPS["N"], *([STAMPS["K"]] * (size - 2))]
    with pytest.raises(ReorderRejected, match="^too_many_moves$"):
        agent_reorder.prepare(agent.context(), PLAYLIST)
    assert not world.requests


def test_read_bracket_detects_a_snapshot_change_during_paging(agent):
    world = agent.queued.world
    transform = world.page_transform

    def change_snapshot(page):
        world.revision += 1
        return transform(page)

    world.page_transform = change_snapshot
    with pytest.raises(ReorderRejected, match="^review_changed$"):
        agent_reorder.prepare(agent.context(), PLAYLIST)
    assert not world.requests
