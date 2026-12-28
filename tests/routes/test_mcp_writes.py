"""Exercise confirmation through /mcp and the real Workshop queue with offline Spotify data."""

import gzip
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from raccoon.models.agent_grant import AgentHistory
from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import JobExecution, Schedule, UpstreamSource, Workspace, db
from raccoon.services import agent_grants, agent_playlist_targets, agent_writes
from raccoon.services.agent_read import parse_ref
from raccoon.services.operations.commands.registry import COMMAND_HANDLERS
from raccoon.services.routine_graph_activation import validate_members
from raccoon.worker import OperationWorker
from tests.playlist_setup_fixtures import TARGET, SetupSpotify, add_link
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_agent_connections import create, sign_in
from tests.routes.test_agent_oauth import ORIGIN, connect
from tests.routes.test_mcp_playlist_targets import connected, provider, ref_of
from tests.routes.test_mcp_read_tools import ALL_TOOLS, call, rpc
from tests.routes.test_mcp_routine_draft import FRIDAY
from tests.services.test_agent_reorder import PLAYLIST, STAMPS, X
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.services.test_routine_graph_closing import next_run


@pytest.fixture(autouse=True)
def worker(monkeypatch):
    observed = {"leader": True, "scheduler_running": True, "agent_command_version": 1}
    monkeypatch.setattr(agent_writes.WorkerControlClient, "registrations", lambda self, ids: observed)
    return observed


def tools(app, token):
    return {row["name"]: row for row in rpc(app, token, "tools/list").json["result"]["tools"]}


def test_compressed_catalog_tracks_current_permission_per_connection(db_app):
    client, *_ = sign_in(db_app)
    grant, token = create(client)
    _, other = create(client)

    def listed(credential):
        response = rpc(db_app, credential, "tools/list", headers={"Accept-Encoding": "gzip"})
        assert response.headers["Content-Encoding"] == "gzip"
        return json.loads(gzip.decompress(response.data))["result"]["tools"]

    initial = listed(token)
    set_write(client, grant["ref"], True)
    assert listed(token) == rpc(db_app, token, "tools/list").json["result"]["tools"]
    assert listed(token) == initial + agent_writes.definitions()
    assert listed(other) == initial
    set_write(client, grant["ref"], False)
    assert listed(token) == initial


@pytest.mark.parametrize("oauth", [False, True])
def test_only_the_chosen_connection_gains_change_tools(db_app, oauth):
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    client, *_ = sign_in(db_app)
    if oauth:
        token = connect(db_app, client)["access_token"]
        grant = client.get("/api/agent-connections").json["grants"][0]
    else:
        grant, token = create(client)
    _, other = create(client)
    assert list(tools(db_app, token)) == ALL_TOOLS
    initial = rpc(db_app, token, "initialize", {}).json["result"]["instructions"]
    assert "preview_ref" not in initial
    set_write(client, grant["ref"], True)
    # An already-open client can refresh tools without repeating initialize.
    offered = tools(db_app, token)
    assert "preview_ref" in offered["get_preview"]["description"]
    assert "get_preview" in offered["apply_preview"]["description"]
    assert "list_activity" in offered["apply_preview"]["description"]
    guidance = rpc(db_app, token, "initialize", {}).json["result"]["instructions"]
    read_only = rpc(db_app, other, "initialize", {}).json["result"]["instructions"]
    for term in ("preview_ref", "get_preview", "cancel_preview"):
        assert term in guidance and term not in read_only
    assert list(offered) == [*ALL_TOOLS, *agent_writes.TOOLS]
    assert all("outputSchema" in entry for entry in offered.values())
    apply_success, error = offered["apply_preview"]["outputSchema"]["oneOf"]
    variants = apply_success["properties"]["data"]["anyOf"]
    queued = next(v for v in variants if v["properties"]["status"].get("const") == "accepted")
    assert set(queued["required"]) == {"status", "run_ref"}
    assert error == offered["get_run"]["outputSchema"]["oneOf"][1]
    assert offered["apply_preview"]["annotations"]["destructiveHint"]
    assert not offered["preview_reorder"]["annotations"]["readOnlyHint"]
    assert list(tools(db_app, other)) == ALL_TOOLS
    set_write(client, grant["ref"], False)
    assert list(tools(db_app, token)) == ALL_TOOLS
    denied = rpc(db_app, token, "tools/call", {"name": "apply_preview"}).json["result"]
    assert denied["isError"] and denied["structuredContent"]["error"]["code"] == "scope_denied"


def _token(agent):
    grant, token = agent_grants.create_grant(db.session, agent.owner, agent.workspace_id)
    agent_grants.set_write_enabled(db.session, agent.owner, agent.workspace_id, grant.ref, True)
    db.session.commit()
    return token


def _preview(agent, token):
    ctx = agent_grants.authenticate(db.session, f"Bearer {token}")
    _, _, binding = agent_playlist_targets.current_binding(ctx)
    ref = agent_playlist_targets.seal_reference(ctx, binding, PLAYLIST)
    db.session.commit()
    result = call(agent.queued.app, token, "preview_reorder", {"playlist_ref": ref})
    assert result["ok"], result
    assert "spotify:" not in json.dumps(result)
    return result["data"]


def test_exact_preview_one_receipt_worker_verification_and_revocation_after_admission(agent, monkeypatch):
    from unittest.mock import MagicMock

    budget = MagicMock()
    monkeypatch.setitem(agent.queued.app.extensions, "interactive_queue_limit", budget)
    app, token = agent.queued.app, _token(agent)
    agent.pin(1)
    preview = _preview(agent, token)
    assert preview["position_mapping"] == [5, 2, 4, 3, 1] and preview["pinned_positions"] == [2]
    row = db.session.scalar(select(AgentPreview))
    assert row.plan and PLAYLIST.encode() not in row.plan and row.receipt is None
    args = {"preview_ref": preview["preview_ref"]}
    for extra in ({}, {"confirmed": 1}, {"confirmed": False}, {"confirmed": True, "playlist_ref": "other"}):
        assert call(app, token, "apply_preview", {**args, **extra})["error"]["code"] == "invalid_input"
    assert not agent.queued.world.requests and not db.session.scalar(select(JobExecution.id))
    args["confirmed"] = True
    assert call(app, _token(agent), "apply_preview", args)["error"]["code"] == "not_found"
    receipt = call(app, token, "apply_preview", args)
    assert receipt["ok"] and receipt["data"]["status"] == "accepted", receipt
    assert call(app, token, "apply_preview", args) == receipt
    budget.__enter__.assert_called_once()
    assert call(app, token, "cancel_preview", {"preview_ref": args["preview_ref"]})["error"]["code"] == "review_changed"
    run_ref = receipt["data"]["run_ref"]
    operation = parse_ref("run", agent.workspace_id, run_ref)
    assert db.session.scalars(select(JobExecution.id)).all() == [operation]
    db.session.refresh(row)
    assert row.plan is None and row.receipt == receipt["data"]
    assert row.expires_at > agent_grants.utcnow() + timedelta(hours=23)
    assert db.session.scalar(select(AgentHistory.id).where(AgentHistory.run_ref == run_ref))
    ctx = agent_grants.authenticate(db.session, f"Bearer {token}")
    agent_grants.revoke_grant(db.session, agent.owner, agent.workspace_id, ctx.grant_ref)
    db.session.commit()
    assert rpc(app, token, "tools/list").status_code == 401
    worker = OperationWorker(app, repository=agent.queued.repository, handlers=COMMAND_HANDLERS,
                             api_factory=lambda _: agent.queued.api, heartbeat_interval=0)
    assert worker.run_once(operation)
    assert agent.queued.world.rows()[:2] == [(X, STAMPS["N"]), (X, STAMPS["O"])]
    status = call(app, _token(agent), "get_operation_status", {"run_ref": run_ref})["data"]
    assert (status["state"], status["effect"]) == ("succeeded", "target_verified")


@pytest.mark.parametrize("change", ["cancel", "expire", "permission", "pin"])
def test_invalidated_previews_never_queue_work(agent, change):
    app, token = agent.queued.app, _token(agent)
    ref = _preview(agent, token)["preview_ref"]
    if change == "cancel":
        for _ in range(2):
            assert call(app, token, "cancel_preview", {"preview_ref": ref})["data"]["status"] == "cancelled"
    elif change == "expire":
        db.session.scalar(select(AgentPreview)).expires_at = agent_grants.utcnow() - timedelta(seconds=1)
        db.session.commit()
    elif change == "permission":
        ctx = agent_grants.authenticate(db.session, f"Bearer {token}")
        for enabled in (False, True):
            agent_grants.set_write_enabled(db.session, agent.owner, agent.workspace_id, ctx.grant_ref, enabled)
            db.session.commit()
    else:
        agent.pin(1)
    result = call(app, token, "apply_preview", {"preview_ref": ref, "confirmed": True})
    assert result["error"]["code"] == {"expire": "review_expired", "permission": "not_found"}.get(change,
                                                                                                    "review_changed")
    assert not db.session.scalar(select(JobExecution.id)) and not agent.queued.world.requests
    if change == "expire":
        agent_grants.prune(db.session, 10)
        assert not db.session.scalar(select(AgentPreview.digest))


def test_preview_and_save_weekly_routine_keeps_running_when_its_connection_is_revoked(db_app):
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    client, workspace_id, token, grant_ref = connected(db_app)
    set_write(client, grant_ref, True)
    with provider(SetupSpotify(owner="owner-a")):
        target = ref_of(db_app, token)
        args = {"playlist_ref": target, "routine": {
            "trigger": {**FRIDAY["trigger"], "time": "18:00"},
            "steps": [{"action": "shuffle", "method": "newest_first"}],
        }}
        preview = call(db_app, token, "preview_playlist_setup", args)
        assert preview["ok"], preview
        assert preview["data"]["routine"]["trigger"]["time"] == "18:00"
        assert not db.session.scalar(select(Schedule.id))
        decision = {"preview_ref": preview["data"]["preview_ref"], "confirmed": True}
        receipt = call(db_app, token, "apply_preview", decision)
        assert receipt["ok"] and receipt["data"]["status"] == "activated", receipt
        assert call(db_app, token, "apply_preview", decision) == receipt
    assert client.post(f"/api/agent-connections/grants/{grant_ref}/revoke", json={}).status_code == 200
    routine = db.session.scalars(select(Schedule).where(Schedule.workspace_id == workspace_id)).one()
    assert routine.is_enabled and routine.algorithm_name == "NewestFirstShuffle"


def test_save_setup_and_dependent_routine_on_same_playlist(db_app, worker):
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    client, _, token, grant_ref = connected(db_app)
    set_write(client, grant_ref, True)
    with provider(SetupSpotify(owner="owner-a")):
        target = ref_of(db_app, token)
        collection = ref_of(db_app, token, name="Collection One")
        args = {"playlist_ref": target, "changes": [
            {"op": "add_search_source", "query": "example search"},
            {"op": "link_collection", "playlist_ref": collection},
            {"op": "set_automatic_add", "enabled": True},
        ]}
        preview = call(db_app, token, "preview_playlist_setup", args)
        assert preview["ok"] and "example search" not in json.dumps(preview), preview
        assert not db.session.scalar(select(UpstreamSource.id))
        decision = {"preview_ref": preview["data"]["preview_ref"], "confirmed": True}
        saved = call(db_app, token, "apply_preview", decision)
        assert saved["ok"] and saved["data"]["status"] == "applied", saved
        assert call(db_app, token, "apply_preview", decision) == saved
        assert db.session.scalars(select(UpstreamSource.search_query)).all() == ["example search"]
        graph = {"trigger": FRIDAY["trigger"], "nodes": [
            {"id": 1, "depends_on": [], "steps": [{"action": "collect"}]},
            {"id": 2, "depends_on": [1], "steps": [{"action": "add", "count": 4}]},
            {"id": 3, "depends_on": [2], "steps": [{"action": "shuffle", "method": "newest_first"}]},
        ]}
        preview = call(db_app, token, "preview_playlist_setup", {"playlist_ref": target, "routine": graph})
        assert preview["ok"], preview
        assert not db.session.scalar(select(Schedule.id))
        decision = {"preview_ref": preview["data"]["preview_ref"], "confirmed": True}
        worker.pop("agent_command_version")
        failure = call(db_app, token, "apply_preview", decision)
        assert failure["error"] == {"code": "unavailable", "retryable": True}
        assert not db.session.scalar(select(Schedule.id))
        worker["agent_command_version"] = 1
        saved = call(db_app, token, "apply_preview", decision)
        assert saved["ok"] and saved["data"]["routines"] == 3, saved
        assert len(db.session.scalars(select(Schedule)).all()) == 3


@pytest.mark.parametrize("linked", [False, True])
def test_confirmed_setup_changes_drip_count_and_linked_routines_go_on(db_app, linked):
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    client, workspace_id, token, grant_ref = connected(db_app)
    set_write(client, grant_ref, True)
    workspace = db.session.get(Workspace, workspace_id)
    link = add_link(workspace, enabled=True)
    child = saved(workspace, TARGET, "drip", params={"drip_count": 3})
    if linked:
        anchor = saved(workspace, "mine1")
        graph = accept(workspace, graph_args((1, [], None), (2, [1], [{"action": "add", "count": 3}])),
                       {1: anchor.id, 2: child.id})
        db.session.commit()

    with provider(SetupSpotify(owner="owner-a")):
        preview = call(db_app, token, "preview_playlist_setup", {
            "playlist_ref": ref_of(db_app, token),
            "changes": [{"op": "set_automatic_add", "enabled": True, "count": 4}],
        })
        assert preview["ok"], preview
        assert [line for line in preview["data"]["consequences"] if "linked" in line] == [
            "2 linked routines use this too. They keep their own number of tracks per run."] * linked
        result = call(db_app, token, "apply_preview", {
            "preview_ref": preview["data"]["preview_ref"], "confirmed": True,
        })

    assert result["ok"] and result["data"]["status"] == "applied", result
    db.session.refresh(link)
    assert link.drip_count == 4
    if linked:
        assert set(validate_members(db.session, graph)) == {1, 2}
        assert next_run() == [anchor.id, child.id]
        run = JobExecution.query.filter_by(schedule_id=child.id).one()
        assert run.payload["command"]["definition"]["algorithm_params"] == {"drip_count": 3}


def test_withdrawal_between_reorder_read_and_storage_cannot_recreate_preview(agent, monkeypatch):
    from raccoon.services import agent_reorder, workspace_control

    token = _token(agent)
    context = agent_grants.authenticate(db.session, f"Bearer {token}")
    _, _, binding = agent_playlist_targets.current_binding(context)
    ref = agent_playlist_targets.seal_reference(context, binding, PLAYLIST)
    db.session.commit()
    prepare = agent_reorder.prepare

    def disconnect_before_storage(*args):
        review = prepare(*args)
        workspace_control.withdraw_workspace(db.session, agent.workspace_id)
        db.session.commit()
        return review

    monkeypatch.setattr(agent_reorder, "prepare", disconnect_before_storage)
    result = call(agent.queued.app, token, "preview_reorder", {"playlist_ref": ref})
    assert result["error"]["code"] == "review_changed", result
    assert db.session.scalar(select(AgentPreview.digest)) is None


def test_spotify_withdrawal_erases_previews_even_though_the_agent_grant_survives(agent):
    from raccoon.services import account_closure, workspace_control

    token = _token(agent)
    args = {"preview_ref": _preview(agent, token)["preview_ref"]}
    cancelled = call(agent.queued.app, token, "cancel_preview", args)
    assert cancelled["data"]["status"] == "cancelled"
    _preview(agent, token)
    assert db.session.scalar(select(AgentPreview.digest).where(AgentPreview.plan.is_not(None)))
    workspace_control.withdraw_workspace(db.session, agent.workspace_id)
    db.session.commit()
    account_closure.maintain_page(db.session, limit=25)
    db.session.commit()
    receipt, = db.session.scalars(select(AgentPreview)).all()
    assert receipt.plan is None and receipt.receipt == cancelled["data"]
    assert call(agent.queued.app, token, "cancel_preview", args) == cancelled
    assert agent_grants.authenticate(db.session, f"Bearer {token}").workspace_id == agent.workspace_id
