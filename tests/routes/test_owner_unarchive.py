"""Direct return reuses the two-resource executor, including every-copy removal and separate histories."""

import json
import sys
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from raccoon.models.db import JobExecution, PlaylistPair, db
from raccoon.services import agent_grants, agent_writes
from raccoon.services.agent_read import parse_ref
from raccoon.services.agent_reorder import history_scope
from raccoon.services.operations.history import HistoryStore
from raccoon.services.owner import unarchive
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_mcp_playlist_targets import URL, provider, ref_of
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_owner_routines import Terminal, cli_for
from tests.services.operations.test_crash_recovery import uri
from tests.services.operations.test_routine_commands import routine as routine
from tests.services.operations.test_unarchive_command import move as move
from tests.workspaces import session_values


@pytest.fixture
def archive(move, monkeypatch):
    case = move
    app, workspace = case.app, case.workspace
    monkeypatch.setitem(app.config, "PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setitem(app.extensions, "interactive_queue_limit", MagicMock())
    worker = {"leader": True, "scheduler_running": True, "agent_command_version": 1, "unarchive_review_version": 1}
    monkeypatch.setattr(agent_writes.WorkerControlClient, "registrations", lambda self, ids: worker)
    agent_grants.set_enabled(db.session, workspace.user_id, workspace.id, True)
    grant, token = agent_grants.create_grant(db.session, workspace.user_id, workspace.id)
    agent_grants.set_write_enabled(db.session, workspace.user_id, workspace.id, grant.ref, True)
    db.session.commit()
    web = app.test_client()
    with web.session_transaction() as state:
        state.update(session_values(workspace, access_token=None))
    api = case.factory(workspace)
    api.get_playlist_summary = api.get_playlist
    items = api.get_playlist_items_raw

    def page(*args, **kwargs):
        result = items(*args, **kwargs)
        for row in result["items"]:
            row["track"].update(artists=[{"name": "Private artist"}], id=row["track"]["uri"][-22:])
        return result

    api.get_playlist_items_raw = page
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: api)

    def send(tool, **args):
        return call(app, token, tool, args)

    def ok(tool, **args):
        result = send(tool, **args)
        assert result["ok"], result.get("error")
        return result["data"]

    def run(receipt):
        row = case.repository.get(parse_ref("run", workspace.id, receipt["run_ref"]))
        return case.run_move(row)

    with provider(api):
        ref = ref_of(app, token, url=URL)
        scope = history_scope(SimpleNamespace(workspace_id=workspace.id, grant_id=grant.id))
        yield SimpleNamespace(send=send, ok=ok, run=run, ref=ref, worker=worker, world=case.world, web=web,
                              app=app, scope=scope, workspace=workspace,
                              run_web=lambda ident: case.run_move(case.repository.get(ident)))


def _args(case):
    page = case.ok("list_archived_tracks", playlist_ref=case.ref)
    return {"playlist_ref": case.ref, "expected_revision": page["revision"],
            "occurrence_refs": [page["items"][-1]["occurrence_ref"], page["items"][-3]["occurrence_ref"]]}


def _decision(view):
    return {"preview_ref": view["preview_ref"], "confirmed": True}


def test_direct_unarchive_discloses_all_copies_and_proves_both_playlists(archive):
    case = archive
    before = case.world.playlists
    before["archive"]["track_uris"] = [uri(1), *[uri(n) for n in range(10, 38)], uri(6), uri(1), uri(1)]
    review = case.ok("preview_unarchive", **_args(case))
    assert review["append_positions"] == [32, 30]
    assert review["tracks_added"] == 2 and review["removed_count"] == 4
    assert review["additional_copies_removed"] == 2 and not review["changes_draft"]
    assert "Private artist" not in json.dumps(review) and "spotify:track" not in json.dumps(review)
    assert not case.world.writes and not JobExecution.query.count()
    receipt = case.ok("apply_preview", **_decision(review))
    assert receipt["status"] == "accepted"
    assert case.ok("get_run", run_ref=receipt["run_ref"])["effect"] == "unknown"
    row = case.run(receipt)
    assert row.state == "succeeded", row.journal["result"]
    assert case.ok("apply_preview", **_decision(review)) == receipt
    assert JobExecution.query.count() == 1 and len(case.world.writes) == 2
    assert case.world.playlists["target"]["track_uris"] == [uri(n) for n in (1, 2, 3, 1, 6)]
    assert case.world.playlists["archive"]["track_uris"] == [uri(n) for n in range(10, 38)]
    for resource in ("archive", "target"):
        history, revision = HistoryStore().load(case.workspace.id, case.scope, resource)
        assert history["states"][-1] == case.world.playlists[resource]["track_uris"] and revision == row.id
    assert case.ok("get_run", run_ref=receipt["run_ref"])["effect"] == "target_verified"
    for key in ("archive", "target"):
        broken = deepcopy(row.journal)
        broken["boundaries"]["accepted"][0]["result"]["after"][key]["track_uris"] = []
        assert unarchive.effect(row.state, broken, row.targets) == "unknown"


@pytest.mark.parametrize("change", ["relink", "archive", "target", "worker"])
def test_direct_return_stales_before_any_provider_effect(archive, change):
    case = archive
    review = case.ok("preview_unarchive", **_args(case))
    if change == "relink":
        PlaylistPair.query.one().archive_playlist_id = "collection"
        db.session.commit()
    if change == "worker":
        case.worker.pop("unarchive_review_version")
        assert case.send("apply_preview", **_decision(review))["error"]["code"] == "unavailable"
    elif change == "relink":
        assert case.send("apply_preview", **_decision(review))["error"]["code"] == "review_changed"
    else:
        receipt = case.ok("apply_preview", **_decision(review))
        case.world.playlists[change]["track_uris"].append(uri(99))
        row = case.run(receipt)
        assert row.state == "failed" and row.journal["result"]["error_code"] == "review_changed"
        assert case.ok("get_run", run_ref=receipt["run_ref"])["effect"] == "unknown"
    assert not case.world.writes


def test_archive_selector_is_exact_and_distinct(archive):
    case = archive
    args = _args(case)
    args["occurrence_refs"] = [args["occurrence_refs"][0]] * 2
    assert case.send("preview_unarchive", **args)["error"]["code"] == "invalid_input"
    args["occurrence_refs"] = [case.ok("get_workshop", playlist_ref=case.ref)["items"][0]["occurrence_ref"]]
    assert case.send("preview_unarchive", **args)["error"]["code"] == "not_found"
    assert not case.world.writes and not JobExecution.query.count()


def test_browser_confirmation_binds_key_scope_and_matches_mcp_review(archive):
    case = archive
    path = "/api/playlist/target/pair/unarchive/"
    args = {"archive_playlist_id": "archive", "expected_total": 3, "positions": [3, 1],
            "track_uris": [uri(1), uri(6)]}
    view = case.ok("preview_unarchive", **_args(case))
    preview = case.web.post(path + "preview", json=args)
    assert preview.status_code == 200, preview.json
    review = preview.json["review"]
    for key in ("tracks_added", "removed_count", "archive_pins_affected", "append_positions", "consequence"):
        assert review[key] == view[key]
    assert "spotify:track" not in json.dumps(review)
    headers = {"Idempotency-Key": review["request_key"]}
    decision = _decision(review)
    for unsupported in (True, 1.0, None):
        case.worker["unarchive_review_version"] = unsupported
        assert case.web.post(path + "confirm", json=decision, headers=headers).status_code == 503
        assert case.send("apply_preview", **_decision(view))["error"]["code"] == "unavailable"
    case.worker["unarchive_review_version"] = 1
    for invalid in ({"confirmed": False}, {"confirmed": 1}, {"track_uris": [uri(97)]}):
        assert case.web.post(path + "confirm", json={**decision, **invalid}, headers=headers).status_code >= 400
    assert case.web.post(path + "confirm", json=decision).status_code == 409
    assert not JobExecution.query.count() and not case.world.writes
    response = case.web.post(path + "confirm", json=decision, headers=headers)
    assert response.status_code == 202, response.json
    row = case.run_web(response.json["operation_id"])
    assert row.state == "succeeded" and unarchive.effect(row.state, row.journal, row.targets) == "target_verified"
    with case.web.session_transaction() as session:
        session.pop("archive_return_reviews")
    assert case.web.post(path + "confirm", json=decision, headers=headers).json["operation_id"] == row.id
    assert case.web.post(path + "confirm", json=decision, headers={"Idempotency-Key": "another"}).status_code == 409
    result = case.web.get(response.headers["Location"]).json["operation"]["result"]
    assert result["playlist_id"] == "target" and result["archive_playlist_id"] == "archive"
    assert result["tracks_added"] == 2 and result["removed_count"] == 3 and result["tracks_total"] == 5
    assert result["status"] == "complete"
    assert JobExecution.query.count() == 1 and len(case.world.writes) == 2
    assert case.web.post(path + "preview", json=args).status_code == 409


@pytest.mark.parametrize("resource", ["target", "archive"])
@pytest.mark.parametrize(("state", "code", "message"), [
    ("queued", "playlist_busy", "An operation is using one of these playlists. Try again shortly."),
    ("needs_attention", "check_playlist",
     "One of these playlists needs a review. In Workshop, open it, then open Tools and select Review playlist hold."),
])
def test_the_browser_review_says_which_refusal_can_be_acted_on(archive, resource, state, code, message):
    case = archive
    db.session.add(JobExecution(workspace_id=case.workspace.id, kind="shuffle", targets=[resource], state=state,
                                status=state, started_at=datetime.now(timezone.utc)))
    db.session.commit()
    answer = case.web.post("/api/playlist/target/pair/unarchive/preview", json={
        "archive_playlist_id": "archive", "expected_total": 3, "positions": [1], "track_uris": [uri(6)],
    })
    assert (answer.status_code, answer.json["error_code"], answer.json["message"]) == (409, code, message)
    assert answer.json["retryable"] is (code == "playlist_busy")


def test_any_other_refused_browser_review_asks_to_refresh_both_playlists(archive):
    answer = archive.web.post("/api/playlist/target/pair/unarchive/preview", json={
        "archive_playlist_id": "archive", "expected_total": 4, "positions": [1], "track_uris": [uri(6)],
    })
    assert (answer.status_code, answer.json["error_code"]) == (409, "conflict")
    assert answer.json["message"] == "Cannot verify this archive selection. Refresh both playlists and try again."


def test_cli_archive_list_selection_and_confirmed_return(archive, monkeypatch, capsys):
    case = archive
    cli = cli_for(case.app, case.web, monkeypatch, capsys)
    target = cli("playlist", "resolve", "--url", URL)["playlist_ref"]
    page = cli("archive", "list", "--playlist-ref", target)
    refs = [page["items"][-1]["occurrence_ref"], page["items"][0]["occurrence_ref"]]
    review = cli("archive", "unarchive", "--playlist-ref", target, "--occurrence-refs", json.dumps(refs),
                 "--expected-revision", page["revision"])
    assert review["append_positions"] == [3, 1] and review["additional_copies_removed"] == 1
    decision = ("preview", "apply", "--preview-ref", review["preview_ref"])
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli(*decision, expected=6)
    assert receipt == cli(*decision, expected=6)
    assert case.run(receipt).state == "succeeded"
    assert cli("operation", "get", "--run-ref", receipt["run_ref"])["effect"] == "target_verified"
    assert case.world.playlists["target"]["track_uris"] == [uri(n) for n in (1, 2, 3, 1, 6)]
    assert case.world.playlists["archive"]["track_uris"] == []
