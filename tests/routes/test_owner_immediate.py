"""One reviewed direct operation, offline through the hosted API, admission and worker."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import JobExecution, PendingRaidTrack, RaidPlaylistLink, Schedule, UpstreamSource, Workspace, db
from raccoon.services import agent_grants, agent_writes
from raccoon.services.agent_read import parse_ref
from raccoon.services.owner import immediate
from raccoon.services.playlist_setup_service import configuration_revision, read_state
from raccoon.services.source_resolver.base import ResolveResult
from tests.playlist_setup_fixtures import SetupSpotify, add_link, add_source
from tests.routes.live_review_helpers import post_context, serving
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_mcp_playlist_targets import connected, provider
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_owner_routines import Terminal, cli_for
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_crash_recovery import uri
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.operations.test_routine_commands import routine as routine
from tests.services.test_routine_graph_activation import saved
from tests.workspaces import session_values


@pytest.fixture
def owner(routine, monkeypatch):
    app, workspace = routine.app, routine.workspace
    monkeypatch.setattr(
        "raccoon.services.source_resolver.public_scraper_pathway.request_with_deadline",
        lambda *a, **kw: pytest.fail("The fixture should resolve every requested source offline"),
    )
    monkeypatch.setitem(app.config, "PUBLIC_ORIGIN", ORIGIN)
    observed = {"leader": True, "scheduler_running": True, "agent_command_version": 1}
    monkeypatch.setattr(agent_writes.WorkerControlClient, "registrations", lambda self, ids: observed)
    agent_grants.set_enabled(db.session, workspace.user_id, workspace.id, True)
    grant, token = agent_grants.create_grant(db.session, workspace.user_id, workspace.id)
    agent_grants.set_write_enabled(db.session, workspace.user_id, workspace.id, grant.ref, True)
    RaidPlaylistLink.query.one().drip_enabled = False
    db.session.commit()
    api = SetupSpotify(owner="owner", playlists={
        name: {"name": f"Private {name}"} for name in (*routine.world.playlists, "extra")
    })

    def send(tool, args):
        return call(app, token, tool, args)

    with provider(api):
        yield SimpleNamespace(
            send=send, api=api, world=routine.world, workspace=workspace, grant=grant, token=token, app=app,
            run=routine.run, worker=observed,
        )


def _ref(owner, name="target"):
    return owner.send("resolve_playlist", {"name": f"Private {name}"})["data"]["playlist_ref"]


def _args(owner, action, **kwargs):
    ref = _ref(owner)
    view = owner.send("get_setup", {"playlist_ref": ref})["data"]
    return {"action": action, "playlist_ref": ref, "expected_revision": view["revision"], **kwargs}


def _review(owner, action, **kwargs):
    answer = owner.send("preview_collection_run", _args(owner, action, **kwargs))
    assert answer["ok"], answer
    return answer["data"]


def _confirm(owner, preview):
    return owner.send("apply_preview", {"preview_ref": preview["preview_ref"], "confirmed": True})


def _run(owner, action):
    review = _review(owner, action)
    answer = _confirm(owner, review)
    assert answer["ok"], answer
    row = JobExecution.query.one()
    completed = owner.run(row)
    result = owner.send("get_run", {"run_ref": answer["data"]["run_ref"]})
    assert result["ok"], result
    return completed, result["data"]


@pytest.mark.parametrize(("action", "kind", "steps"), [
    ("collect", "raid_now", ["raid"]), ("add", "drip_now", ["drip"]),
    ("collect_and_add", "raid_and_drip", ["raid", "drip"]),
])
def test_direct_action_has_one_receipt_no_schedule_and_distinct_verified_effects(owner, action, kind, steps):
    row = saved(owner.workspace, "target", "drip", enabled=False)
    previous = (row.id, row.is_enabled, row.last_run_at, row.schedule_value, row.algorithm_params)
    browser = owner.app.test_client()
    with browser.session_transaction() as state:
        state.update(session_values(owner.workspace, access_token=None))
    with serving(owner.api):
        web = post_context(browser, "target", {"kind": kind.removesuffix("_now")}).json["context"]
    preview = _review(owner, action)
    assert preview["steps"] == web["steps"]
    assert preview["resources"] == [
        {key: item[key] for key in ("role", "access", "mutation_type")} for item in web["resources"]
    ]
    assert preview["requires_confirmation"] is True and preview["changes_schedule"] is False
    assert preview["steps"] == steps
    assert preview["action"] == f"collection.{action}"
    if "drip" in steps:
        assert preview["add"] == {
            "count": 2, "gate": "forced", "saved_enabled": False, "changes_saved_setting": False,
            "selection": "at_execution", "placement": "prepend", "collection_removal": "all_matching_copies",
        }
    if "raid" in steps:
        assert preview["collect"]["saved_source_limits"] == [2]
        assert preview["collect"]["linked_collection"]
    if len(steps) == 2:
        assert preview["collect_retained_if_add_fails"]
    ref = {"preview_ref": preview["preview_ref"]}
    assert owner.send("get_preview", ref)["data"] == preview
    assert not JobExecution.query.count() and not owner.world.writes
    reads = list(owner.api.calls)
    accepted = _confirm(owner, preview)
    assert accepted["ok"], accepted
    receipt = accepted["data"]
    assert receipt["status"] == "accepted" and receipt["action"] == f"collection.{action}"
    assert _confirm(owner, preview) == owner.send("get_preview", ref) == accepted
    assert not owner.world.writes and owner.api.calls == reads
    job = JobExecution.query.one()
    assert job.id == parse_ref("run", owner.workspace.id, receipt["run_ref"])
    assert job.kind == kind and job.schedule_id is None and job.scheduled_for is None
    command = job.payload["command"]
    assert command["definition"]["algorithm_params"] == ({"force": True} if "drip" in steps else None)
    assert command["definition"]["schedule_id"] is None
    assert command["reviewed"]["reviewed_scope"] == web["review_binding"]["scope"]
    run = {"run_ref": receipt["run_ref"]}
    assert owner.send("get_run", run)["data"]["effect"] == "unknown"
    completed = owner.run(job)
    status = owner.send("get_run", run)["data"]
    assert completed.state == status["state"] == "succeeded"
    assert status["routine_ref"] is None and status["trigger"] == "manual"
    assert status["effect"] == "target_verified", status
    assert [s["step"] for s in status["routine_detail"]["steps"]] == steps
    target = owner.world.playlists["target"]["track_uris"]
    collection = owner.world.playlists["collection"]["track_uris"]
    if "drip" in steps:
        assert len(target) == 5 and target[2:] == [uri(1), uri(2), uri(3)]
        assert not set(target[:2]) & set(collection)
    else:
        assert target == [uri(1), uri(2), uri(3)]
    if "raid" in steps:
        assert set(target + collection) == {uri(i) for i in (1, 2, 3, 4, 5, 7)}
    else:
        assert target[:2] == [uri(4), uri(4)] and not collection
    assert _confirm(owner, preview) == accepted and JobExecution.query.count() == 1
    db.session.expire_all()
    assert Schedule.query.one().id == row.id
    assert previous == (row.id, row.is_enabled, row.last_run_at, row.schedule_value, row.algorithm_params)
    assert RaidPlaylistLink.query.one().drip_enabled is False
    text = json.dumps([preview, receipt, status])
    for secret in ("Private ", "spotify:", "playlist_id", "source_name", "reviewed_scope", "source_url", "command"):
        assert secret not in text


def _page_and_status(owner, run_ref):
    """What the run page and get_operation_status say about one run: its effect and what to do next."""
    browser = owner.app.test_client()
    with browser.session_transaction() as state:
        state.update(session_values(owner.workspace, access_token=None))
    page = browser.get(f"/api/activity/runs/{run_ref}").json
    status = owner.send("get_operation_status", {"run_ref": run_ref})["data"]
    return [(view["effect"], view["next_action"]) for view in (page, status)]


@pytest.mark.parametrize("action", ["collect", "add", "collect_and_add"])
def test_noop(owner, action):
    owner.world.playlists["source"]["track_uris"] = [uri(1)]
    owner.world.playlists["collection"]["track_uris"] = []
    completed, result = _run(owner, action)
    assert result["effect"] == "unchanged_verified"
    assert _page_and_status(owner, result["run_ref"]) == [("unchanged_verified", "none")] * 2
    assert not owner.world.writes and not PendingRaidTrack.query.count()
    journal = deepcopy(completed.journal)
    journal["boundaries"]["accepted"].pop()
    assert immediate.evidence(completed.id, completed.state, journal, completed.kind)[0] == "unknown"


def test_inbox_collect(owner):
    db.session.delete(RaidPlaylistLink.query.one())
    db.session.commit()
    completed, result = _run(owner, "collect")
    assert result["effect"] == "inbox_verified"
    assert _page_and_status(owner, result["run_ref"]) == [("inbox_verified", "none")] * 2
    assert PendingRaidTrack.query.count() == 2 and not owner.world.writes
    step, = result["routine_detail"]["steps"]
    assert step["bookkeeping"] == [{"kind": "pending_stage", "status": "complete", "affected_count": 2}]
    assert not step["resources"]
    journal = deepcopy(completed.journal)
    journal["boundaries"]["accepted"][0]["result"]["receipt"]["staged_ids"] = [9]
    assert immediate.evidence(completed.id, completed.state, journal, completed.kind)[0] == "unknown"


def test_extra_sources_are_read_once_and_never_become_saved_sources(owner, monkeypatch, capsys):
    db.session.delete(UpstreamSource.query.one())
    db.session.commit()
    client = owner.app.test_client()
    with client.session_transaction() as state:
        state.update(session_values(owner.workspace, access_token=None))
    cli = cli_for(owner.app, client, monkeypatch, capsys)
    target = cli("playlist", "resolve", "--name", "Private target")["playlist_ref"]
    source = cli("playlist", "resolve", "--name", "Private source")["playlist_ref"]
    revision = cli("setup", "get", "--playlist-ref", target)["revision"]
    preview = cli("collection", "run", "--action", "collect", "--playlist-ref", target,
                  "--source-playlist-refs", json.dumps([source]), "--expected-revision", revision)
    mcp = _review(owner, "collect", source_playlist_refs=[_ref(owner, "source")])
    assert preview["collect"]["source_playlist_refs"] == [source]
    assert preview["collect"]["additional_source_count"] == 1 and not preview["collect"]["saved_source_count"]
    assert all(preview[key] == mcp[key] for key in ("action", "resources", "steps", "revision"))
    assert _confirm(owner, preview)["error"]["code"] == "not_found"
    assert not Schedule.query.count() and not JobExecution.query.count()
    confirm = ["preview", "apply", "--preview-ref", preview["preview_ref"]]
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("yes\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli(*confirm, expected=6)
    assert receipt["channel"] == "cli" and receipt == cli(*confirm, expected=6)
    job = JobExecution.query.one()
    assert job.payload["command"]["definition"]["source_playlist_ids"] == ["source"]
    assert owner.run(job).state == "succeeded"
    status = cli("operation", "get", "--run-ref", receipt["run_ref"])
    assert status["effect"] == "target_verified"
    assert not Schedule.query.count() and not UpstreamSource.query.count()


def test_source_scope_and_confirmation_are_strict_and_grant_bound(owner):
    args = _args(owner, "collect")
    source = _ref(owner, "source")
    changes = [
        {"source_playlist_refs": None}, {"source_playlist_refs": []}, {"source_playlist_refs": [source] * 11},
        {"source_playlist_refs": [source], "action": "add"}, {"action": "raid"}, {"force": False},
        {"confirmed": True}, {"source_playlist_ids": ["source"]}, {"schedule_id": 1}, {"expected_revision": 0},
    ]
    for change in changes:
        result = owner.send("preview_collection_run", {**args, **change})
        assert result["error"]["code"] == "invalid_input", result
    for change in ({"source_playlist_refs": ["source"]}, {"playlist_ref": "foreign"}):
        assert owner.send("preview_collection_run", {**args, **change})["error"]["code"] == "not_found"
    assert not AgentPreview.query.count()
    review = _review(owner, "collect", source_playlist_refs=[source, _ref(owner, "source")])
    assert review["collect"]["additional_source_count"] == 0 and review["collect"]["saved_source_count"] == 1
    ref = {"preview_ref": review["preview_ref"]}
    for change in ({}, {"confirmed": False}, {"confirmed": 1}, {"confirmed": True, "action": "add"}):
        assert owner.send("apply_preview", {**ref, **change})["error"]["code"] == "invalid_input"
    assert owner.send("cancel_preview", ref)["data"]["status"] == "cancelled"
    assert _confirm(owner, review)["error"]["code"] == "review_changed"
    assert not JobExecution.query.count() and not owner.world.writes


@pytest.mark.parametrize("stage", ["source", "gate", "timing", "generation", "expiry", "withdrawal", "lock", "worker"])
def test_stale_or_unavailable_review_cannot_queue(owner, stage, monkeypatch):
    row = saved(owner.workspace, "target", "drip")
    args = _args(owner, "collect_and_add")
    response = owner.send("preview_collection_run", args)
    assert response["ok"], response
    error = "review_changed"
    if stage == "source":
        UpstreamSource.query.one().raid_count += 1
    elif stage == "gate":
        RaidPlaylistLink.query.one().drip_enabled = True
    elif stage == "timing":
        row.is_enabled = not row.is_enabled
    elif stage == "generation":
        owner.workspace.spotify_connection.credential_generation += 1
    elif stage == "expiry":
        AgentPreview.query.one().expires_at = agent_grants.utcnow() - timedelta(seconds=1)
        error = "review_expired"
    elif stage == "withdrawal":
        for enabled in (False, True):
            agent_grants.set_write_enabled(
                db.session, owner.workspace.user_id, owner.workspace.id, owner.grant.ref, enabled,
            )
        error = "not_found"
    elif stage == "lock":
        monkeypatch.setattr(immediate, "lock_configuration_targets", lambda *a, **kw: False)
        error = "playlist_busy"
    else:
        owner.worker["leader"] = False
        error = "unavailable"
    db.session.commit()
    assert _confirm(owner, response["data"])["error"]["code"] == error
    assert not JobExecution.query.count() and not owner.world.writes and Schedule.query.count() == 1
    if stage in ("source", "gate", "timing"):
        assert owner.send("preview_collection_run", args)["error"]["code"] == "review_changed"


def test_missing_dependencies_and_ownership_are_checked_before_review(owner):
    args = _args(owner, "collect")
    owner.api.playlists["target"].update(owner="other", collaborative=True)
    assert owner.send("preview_collection_run", args)["error"]["code"] == "not_found"
    owner.api.playlists["target"]["owner"] = "owner"
    db.session.delete(RaidPlaylistLink.query.one())
    db.session.commit()
    for action in ("add", "collect_and_add"):
        assert owner.send("preview_collection_run", _args(owner, action))["error"]["code"] == "setup_prerequisites"
    db.session.delete(UpstreamSource.query.one())
    db.session.commit()
    assert owner.send("preview_collection_run", _args(owner, "collect"))["error"]["code"] == "setup_prerequisites"
    assert not AgentPreview.query.count() and not JobExecution.query.count()


def test_busy_reservation_and_drift_after_acceptance(owner):
    first = _review(owner, "collect")
    second = _review(owner, "add")
    accepted = _confirm(owner, first)
    assert _confirm(owner, second)["error"]["code"] == "playlist_busy"
    assert owner.send("preview_collection_run", _args(owner, "add"))["error"]["code"] == "playlist_busy"
    UpstreamSource.query.one().raid_count += 1
    db.session.commit()
    completed = owner.run(JobExecution.query.one())
    assert completed.state == "failed"
    assert not owner.world.writes and not PendingRaidTrack.query.count()
    assert _confirm(owner, first) == accepted and not Schedule.query.count()


def test_partial_source_resolution_retains_collect_and_does_not_start_add(owner, monkeypatch):
    monkeypatch.setattr(
        "raccoon.services.operations.executors.raid.SourceResolver.resolve",
        lambda *a, **kw: ResolveResult([uri(5)], "fixture", False, partial=True),
    )
    completed, result = _run(owner, "collect_and_add")
    assert completed.state == "failed" and result["effect"] == "partial_known", result
    assert [s["status"] for s in result["routine_detail"]["steps"]] == ["partial", "not_started"]
    assert PendingRaidTrack.query.one().track_uri == uri(5)
    assert owner.world.playlists["target"]["track_uris"] == [uri(1), uri(2), uri(3)]


def test_unsettled_dispatch_and_missing_proof_cannot_verify_a_saved_summary(owner):
    completed, result = _run(owner, "collect_and_add")
    assert result["effect"] == "target_verified"
    for mutation in ("delay", "wrong_run", "stale", "missing", "receipt", "saved_only", "operation_kind"):
        journal = deepcopy(completed.journal)
        kind = completed.kind
        if mutation == "delay":
            journal["plans"][0]["batches"][0]["state"] = "dispatched"
        elif mutation == "wrong_run":
            journal["result"]["execution_id"] += 1
        elif mutation == "stale":
            journal["boundaries"]["accepted"].pop()
        elif mutation == "missing":
            del journal["plans"]
        elif mutation == "receipt":
            del journal["boundaries"]["accepted"][0]["result"]["receipt"]
        elif mutation == "saved_only":
            journal["result"] = {"success": True, "target_status": "saved"}
        else:
            kind = "drip_now"
        assert immediate.evidence(completed.id, completed.state, journal, kind)[0] == "unknown"


def test_queue_session_reads_same_revision_and_sees_its_own_pending_change(owner):
    workspace_id = owner.workspace.id
    saved(owner.workspace, "target", "raid_and_drip")
    before = configuration_revision(read_state(workspace_id, "target"))
    with Session(db.engine) as storage:
        state = read_state(workspace_id, "target", storage=storage)
        assert configuration_revision(state) == before
        state.link.drip_enabled = True
        storage.flush()
        assert configuration_revision(read_state(workspace_id, "target", storage=storage)) != before
        storage.rollback()
    assert configuration_revision(read_state(workspace_id, "target")) == before


@pytest.mark.integration
def test_concurrent_confirmations_share_one_direct_command_and_receipt(postgres_app, monkeypatch):
    app = postgres_app
    monkeypatch.setitem(app.config, "PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setattr(agent_writes.WorkerControlClient, "registrations", lambda self, ids: {
        "leader": True, "scheduler_running": True, "agent_command_version": 1,
    })
    client, wid, token, grant = connected(app)
    set_write(client, grant, True)
    with app.app_context(), provider(SetupSpotify(owner="owner-a", playlists={
        "target": {"name": "Private target"}, "col1": {"name": "Private collection"},
    })):
        workspace = db.session.get(Workspace, wid)
        add_link(workspace, target="target")
        add_source(workspace, "source", target="target")
        owner = SimpleNamespace(send=lambda tool, args: call(app, token, tool, args))
        preview = _review(owner, "collect_and_add")
    apply = immediate.apply
    sync = Barrier(2, timeout=15)

    def together(*args, **kwargs):
        sync.wait()
        return apply(*args, **kwargs)

    monkeypatch.setattr(immediate, "apply", together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = [pool.submit(_confirm, owner, preview) for _ in range(2)]
        first, second = [reply.result(timeout=25) for reply in replies]
    assert first == second and first["data"]["status"] == "accepted", (first, second)
    with app.app_context():
        assert not Schedule.query.count() and AgentPreview.query.one().receipt == first["data"]
        assert JobExecution.query.one().kind == "raid_and_drip"
