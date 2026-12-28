"""Asset creation, selection and linking operate on one confirmed, scoped identity."""

import json
import sys
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from raccoon.models.db import JobExecution, PlaylistPair, RaidPlaylistLink, Schedule, UpstreamSource, db
from raccoon.services import agent_grants, agent_writes
from raccoon.services.agent_read import parse_ref
from raccoon.services.owner import creation
from raccoon.services.routine_graph_activation import validate_members
from tests.playlist_setup_fixtures import SetupSpotify, add_source
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_mcp_playlist_targets import provider
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_owner_routines import Terminal, cli_for
from tests.services.operations.test_asset_commands import asset_operation as asset_operation
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.workspaces import session_values


@pytest.fixture
def assets(asset_operation, db_app, monkeypatch):
    case = asset_operation
    workspace = case.workspace
    monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setitem(db_app.extensions, "interactive_queue_limit", MagicMock())
    worker = {"leader": True, "scheduler_running": True, "agent_command_version": 1, "asset_review_version": 1}
    monkeypatch.setattr(agent_writes.WorkerControlClient, "registrations", lambda self, ids: worker)
    agent_grants.set_enabled(db.session, workspace.user_id, workspace.id, True)
    grant, token = agent_grants.create_grant(db.session, workspace.user_id, workspace.id)
    agent_grants.set_write_enabled(db.session, workspace.user_id, workspace.id, grant.ref, True)
    db.session.commit()
    api = SetupSpotify(owner="owner")
    web = db_app.test_client()
    with web.session_transaction() as state:
        state.update(session_values(workspace, access_token=None))

    # This fake normally returns hyphenated executor-only IDs. Public selectors require Spotify-shaped IDs.
    dispatch = case.world.dispatch

    def record(method, path, body):
        result = dispatch(method, path, body)
        if path == "/me/playlists":
            ident = result["id"].replace("-", "")
            case.world.playlists[ident] = case.world.playlists.pop(result["id"])
            api.playlists[ident] = {"name": result["name"]}
            result = {**result, "id": ident}
        return result

    monkeypatch.setattr(case.world, "dispatch", record)
    case.world.playlists["target"]["metadata"]["name"] = "Morning Mix"
    case.world.playlists["col1"] = deepcopy(case.world.playlists["target"])
    case.world.playlists["col1"]["metadata"]["name"] = "Collection One"

    def send(tool, **args):
        return call(db_app, token, tool, args)

    def ok(tool, **args):
        answer = send(tool, **args)
        assert answer["ok"], answer.get("error")
        return answer["data"]

    def resolve(name):
        return ok("resolve_playlist", name=name)["playlist_ref"]

    def run(receipt):
        row = case.repository.get(parse_ref("run", workspace.id, receipt["run_ref"]))
        return case.run(row)

    with provider(api):
        playlist = resolve("Morning Mix")
        view = ok("get_setup", playlist_ref=playlist)
        yield SimpleNamespace(
            send=send, ok=ok, resolve=resolve, run=run, world=case.world, api=api, web=web, app=db_app,
            workspace=workspace, target=playlist, revision=view["revision"], worker=worker,
            run_web=lambda ident: case.run(case.repository.get(ident)),
        )


def _args(assets, tool):
    if tool == "preview_asset_create":
        return {"playlist_ref": assets.target, "purpose": "archive", "name": "Private selection"}
    return {"playlist_ref": assets.target, "create_new": True, "expected_revision": assets.revision}


def _decision(preview):
    return {"preview_ref": preview["preview_ref"], "confirmed": True}


@pytest.mark.parametrize("tool,kind", [("preview_asset_create", "setup_playlist_create"),
                                        ("preview_collection_link", "raid_link_create"),
                                        ("preview_archive_link", "pair_create")])
def test_approval_creates_one_private_playlist_and_only_the_requested_link(assets, tool, kind):
    args = _args(assets, tool)
    if tool == "preview_collection_link":
        args.update(drip_enabled=False, drip_count=7)
    if tool == "preview_archive_link":
        args.update(name="Private selection")
    preview = assets.ok(tool, **args)
    assert preview["creates_playlist"] and preview["requests_private"] and not preview["changes_timers"]
    assert preview["links_playlist"] == (tool != "preview_asset_create")
    assert "Morning Mix" not in json.dumps(preview) and "Private selection" not in json.dumps(preview)
    assert assets.ok("get_preview", preview_ref=preview["preview_ref"]) == preview
    assert not JobExecution.query.count() and not assets.world.writes
    decision = _decision(preview)
    receipt = assets.ok("apply_preview", **decision)
    assert receipt["status"] == "accepted"
    ref = receipt["run_ref"]
    assert assets.ok("get_asset_result", run_ref=ref)["next_action"] == "wait"
    assert not assets.world.writes and not Schedule.query.count()
    row = assets.run(receipt)
    assert row.kind == kind and row.state == "succeeded", row.journal.get("result")
    assert assets.ok("apply_preview", **decision) == receipt
    assert JobExecution.query.count() == 1 and len(assets.world.writes) == 2
    assert assets.world.playlists["created1"]["metadata"]["public"] is False
    result = assets.ok("get_asset_result", run_ref=ref)
    assert result["effect"] == "target_verified" and result["privacy_confirmed"] is True
    assert result["linked"] == preview["links_playlist"]
    assert result["asset_ref"] and "created1" not in json.dumps(result)
    assert assets.ok("get_run", run_ref=ref)["effect"] == "target_verified"
    assert RaidPlaylistLink.query.count() == int(kind == "raid_link_create")
    assert PlaylistPair.query.count() == int(kind == "pair_create")
    if kind == "raid_link_create":
        assert (RaidPlaylistLink.query.one().drip_enabled, RaidPlaylistLink.query.one().drip_count) == (False, 7)
    else:
        assert assets.world.playlists["created1"]["metadata"]["name"] == "Private selection"
    if kind == "setup_playlist_create":
        # The asset ref can only be linked using another reviewed decision.
        second = assets.ok("preview_setup", playlist_ref=assets.target, expected_revision=assets.revision,
                           changes=[{"op": "pair_archive", "asset_ref": result["asset_ref"]}])
        assert not PlaylistPair.query.count()
        assert assets.ok("apply_preview", **_decision(second))["status"] == "applied"
        assert PlaylistPair.query.one().archive_playlist_id == "created1"
        assert len(assets.world.writes) == 2
    for mutate in ("privacy", "receipt", "result", "target"):
        bad = deepcopy(row.journal)
        if mutate == "privacy":
            bad["boundaries"]["accepted"][0]["result"]["after"]["created1"]["metadata"]["public"] = True
        elif mutate == "receipt":
            del bad["runtime"]["local_steps"]["accept.asset"]
        elif mutate == "result":
            bad["result"]["playlist"]["id"] = "another"
        assert creation.effect(kind, row.state, bad, [] if mutate == "target" else row.targets) == "unknown"


@pytest.mark.parametrize("tool", ["preview_collection_link", "preview_archive_link"])
def test_link_existing_does_not_create_or_reset_privacy(assets, tool):
    args = {**_args(assets, tool), "asset_ref": assets.resolve("Collection One"), "create_new": False}
    preview = assets.ok(tool, **args)
    assert not preview["creates_playlist"] and not preview["requests_private"]
    receipt = assets.ok("apply_preview", **_decision(preview))
    row = assets.run(receipt)
    assert row.state == "succeeded" and not assets.world.writes
    result = assets.ok("get_asset_result", run_ref=receipt["run_ref"])
    assert result["effect"] == "target_verified" and result["privacy_confirmed"] is None
    assert result["outcome"] == "existing" and result["linked"]
    assert assets.send(tool, **args)["error"]["code"] == "review_changed"


@pytest.mark.parametrize("tool", ["preview_collection_link", "preview_archive_link"])
def test_linked_routines_go_on_with_a_new_collection_or_archive(assets, tool):
    add_source(assets.workspace, "src1", target="target")
    collect, shuffle = saved(assets.workspace, "target", "raid"), saved(assets.workspace, "target")
    graph = accept(assets.workspace, graph_args((1, [], [{"action": "collect"}]), (2, [1], None)),
                   {1: collect.id, 2: shuffle.id})
    db.session.commit()
    args = {**_args(assets, tool), "expected_revision": assets.ok("get_setup", playlist_ref=assets.target)["revision"]}
    preview = assets.ok(tool, **args)
    assert preview["linked_note"] == "2 linked routines use this too. They go on with the change."
    row = assets.run(assets.ok("apply_preview", **_decision(preview)))
    db.session.expire_all()
    assert row.state == "succeeded" and RaidPlaylistLink.query.count() + PlaylistPair.query.count() == 1
    assert set(validate_members(db.session, graph)) == {1, 2}


@pytest.mark.parametrize("point", ["preview", "apply", "worker"])
def test_setup_revision_rechecked_through_dispatch(assets, point):
    tool = "preview_collection_link"
    args = _args(assets, tool)
    if point != "preview":
        decision = _decision(assets.ok(tool, **args))
    if point == "worker":
        receipt = assets.ok("apply_preview", **decision)
    add_source(assets.workspace, "ext1")
    if point == "worker":
        assert assets.run(receipt).state == "failed"
    elif point == "apply":
        assert assets.send("apply_preview", **decision)["error"]["code"] == "review_changed"
    else:
        assert assets.send(tool, **args)["error"]["code"] == "review_changed"
    assert not assets.world.writes and not RaidPlaylistLink.query.count()


def test_worker_compatibility_and_name_drift_stop_admission(assets):
    tool = "preview_archive_link"
    decision = _decision(assets.ok(tool, **_args(assets, tool)))
    assets.worker.pop("asset_review_version")
    assert assets.send("apply_preview", **decision)["error"]["code"] == "unavailable"
    assets.worker["asset_review_version"] = 1
    assets.api.playlists["target"]["name"] = "Changed"
    assert assets.send("apply_preview", **decision)["error"]["code"] == "review_changed"
    assert not JobExecution.query.count() and not assets.world.writes


def test_asset_selectors_refuse_ambiguous_foreign_or_invalid_values(assets):
    tool = "preview_collection_link"
    args = _args(assets, tool)
    for invalid in ({"asset_ref": assets.target}, {"create_new": False}, {"drip_count": 0}, {"drip_enabled": 0},
                    {"create_new": False, "asset_ref": assets.target}, {"expected_revision": None}):
        assert assets.send(tool, **{**args, **invalid})["error"]["code"] == "invalid_input"
    ref = assets.resolve("Collection One")
    assets.api.playlists["col1"]["owner"] = "different"
    result = assets.send(tool, **{**args, "asset_ref": ref, "create_new": False})
    assert result["error"]["code"] == "not_found"
    assert not JobExecution.query.count() and not assets.world.writes


def test_lost_creation_response_cannot_be_promoted_or_replayed(assets, monkeypatch):
    dispatch = assets.world.dispatch

    def lost(method, path, body):
        result = dispatch(method, path, body)
        if method == "POST":
            raise requests.ConnectionError("private provider response lost")
        return result

    monkeypatch.setattr(assets.world, "dispatch", lost)
    tool = "preview_archive_link"
    decision = _decision(assets.ok(tool, **_args(assets, tool)))
    receipt = assets.ok("apply_preview", **decision)
    assert assets.run(receipt).state == "needs_attention"
    assert assets.ok("apply_preview", **decision) == receipt
    result = assets.ok("get_asset_result", run_ref=receipt["run_ref"])
    assert result["effect"] == "unknown" and result["outcome"] == "unknown"
    assert result["next_action"] == "review_activity" and result["asset_ref"] is None
    assert "private provider" not in json.dumps(result)
    assert assets.ok("get_run", run_ref=receipt["run_ref"])["effect"] == "unknown"
    assert JobExecution.query.count() == 1 and len(assets.world.writes) == 1
    assert not PlaylistPair.query.count()


def test_cli_creation_uses_exact_same_preview_and_worker_as_hosted_connector(assets, monkeypatch, capsys):
    cli = cli_for(assets.app, assets.web, monkeypatch, capsys)
    ref = cli("playlist", "resolve", "--name", "Morning Mix")["playlist_ref"]
    view = cli("asset", "create", "--playlist-ref", ref, "--purpose", "archive", "--name", "Private selection")
    other = assets.ok("preview_asset_create", **_args(assets, "preview_asset_create"))
    for key in ("action", "revision", "purpose", "naming", "creates_playlist", "links_playlist", "requests_private"):
        assert view[key] == other[key]
    assert not JobExecution.query.count() and not assets.world.writes
    command = ("preview", "apply", "--preview-ref", view["preview_ref"])
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli(*command, expected=6)
    assert receipt == cli(*command, expected=6)
    assert receipt["channel"] == "cli" and receipt["status"] == "accepted"
    row = assets.run(receipt)
    assert row.state == "succeeded"
    result = cli("asset", "result", "--run-ref", receipt["run_ref"])
    assert result["effect"] == "target_verified" and result["asset_ref"]
    assert result["next_action"] == "review_selection" and not result["linked"]
    assert not PlaylistPair.query.count() and JobExecution.query.count() == 1

    body = {"purpose": "archive", "name": "Private selection"}
    path = "/api/playlist/target/setup/spotify-playlists"
    headers = {"Idempotency-Key": "web-asset"}
    response = assets.web.post(path, headers=headers, json=body)
    assert response.status_code == 202
    ident = response.json["operation_id"]
    web_row = assets.run_web(ident)
    assert assets.web.post(path, headers=headers, json=body).json["operation_id"] == ident
    assert web_row.state == "succeeded" and JobExecution.query.count() == 2
    assert creation.effect(web_row.kind, web_row.state, web_row.journal, web_row.targets) == result["effect"]
    accepted = deepcopy(row.journal["runtime"]["prepared"]["asset.binding.v1"]["command"])
    assert accepted.pop("reviewed_revision") == assets.revision
    assert accepted == web_row.journal["runtime"]["prepared"]["asset.binding.v1"]["command"]


def test_cli_watch_add_and_confirm_same_input_as_mcp(assets, monkeypatch, capsys):
    cli = cli_for(assets.app, assets.web, monkeypatch, capsys)
    ident = "0123456789abcdefghijkl"
    assets.api.playlists[ident] = {"name": "Private input", "owner": "external"}
    ref = cli("playlist", "resolve", "--name", "Morning Mix")["playlist_ref"]
    view = cli("source", "watch", "--playlist-ref", ref, "--url", "spotify:playlist:" + ident,
               "--auto-schedule", "false", "--expected-revision", assets.revision)
    other = assets.ok("preview_source_watch", playlist_ref=assets.target, url=ident, expected_revision=assets.revision)
    for key in ("action", "revision", "auto_schedule", "changes", "changes_timers", "after"):
        assert view[key] == other[key]
    assert not UpstreamSource.query.count() and not Schedule.query.count()
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli("preview", "apply", "--preview-ref", view["preview_ref"])
    assert receipt["action"] == "source.watch" and receipt["status"] == "applied"
    assert UpstreamSource.query.one().source_playlist_id == ident
    assert not Schedule.query.count() and not JobExecution.query.count() and not assets.world.writes
    assert assets.send("apply_preview", **_decision(other))["error"]["code"] == "review_changed"


def test_link_generation_refuses_provider_title_change_after_admission(assets):
    tool = "preview_archive_link"
    decision = _decision(assets.ok(tool, **_args(assets, tool)))
    receipt = assets.ok("apply_preview", **decision)
    assets.world.playlists["target"]["metadata"]["name"] = "A different target title"
    assert assets.run(receipt).state == "failed"
    assert not assets.world.writes and not PlaylistPair.query.count()
    assert assets.ok("get_asset_result", run_ref=receipt["run_ref"])["asset_ref"] is None


@pytest.mark.parametrize("role", ["collection", "archive"])
def test_cli_link_shares_an_explicit_choice_and_exact_approval(assets, monkeypatch, capsys, role):
    cli = cli_for(assets.app, assets.web, monkeypatch, capsys)
    ref = cli("playlist", "resolve", "--name", "Morning Mix")["playlist_ref"]
    revision = cli("setup", "get", "--playlist-ref", ref)["revision"]
    if role == "collection":
        asset = cli("playlist", "resolve", "--name", "Collection One")["playlist_ref"]
        choice = ("--asset-ref", asset, "--create-new", "false", "--drip-enabled", "false", "--drip-count", "5")
    else:
        choice = ("--create-new", "true", "--name", "Chosen archive")
    review = cli(role, "link", "--playlist-ref", ref, "--expected-revision", revision, *choice)
    assert review["creates_playlist"] == (role == "archive") and review["links_playlist"]
    assert not JobExecution.query.count() and not assets.world.writes
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli("preview", "apply", "--preview-ref", review["preview_ref"], expected=6)
    assert assets.run(receipt).state == "succeeded"
    result = cli("asset", "result", "--run-ref", receipt["run_ref"])
    assert result["effect"] == "target_verified" and result["linked"]
    if role == "collection":
        link = RaidPlaylistLink.query.one()
        assert link.raid_playlist_id == "col1" and link.drip_count == 5 and not link.drip_enabled
        assert not assets.world.writes
    else:
        assert PlaylistPair.query.one().archive_playlist_id == "created1"
        assert assets.world.playlists["created1"]["metadata"]["name"] == "Chosen archive"
