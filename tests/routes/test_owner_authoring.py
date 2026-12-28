"""The same draft, graph and approval on the browser, owner command and MCP."""

import json
import sys
from datetime import timedelta
from unittest.mock import patch

import pytest

from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import JobExecution, Schedule, UpstreamSource, Workspace, db
from raccoon.models.routine_graph import RoutineGraph
from raccoon.services import routine_policy
from tests.playlist_setup_fixtures import TARGET, SetupSpotify, add_link, add_source
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_mcp_playlist_targets import connected, observed, provider, ref_of
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_routine_draft import DIAMOND, FRIDAY
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_routines import Terminal, cli_for

BASE = f"/api/playlist/{TARGET}/routines/graph/"
GRAPH = {"trigger": FRIDAY["trigger"], "nodes": [
    {"id": 1, "depends_on": [], "steps": [{"action": "collect"}]},
    {"id": 2, "depends_on": [1], "steps": [{"action": "add", "count": 4}]},
    {"id": 3, "depends_on": [2], "steps": [{"action": "shuffle", "method": "newest_first"}]},
]}


@pytest.fixture
def author(db_app):
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    client, wid, token, grant = connected(db_app)
    set_write(client, grant, True)
    workspace = db.session.get(Workspace, wid)
    api = SetupSpotify(owner="owner-a")
    read = observed(("spotify:track:x", "2026-01-01T00:00:00Z"))
    with (provider(api), patch("raccoon.routes.require_auth", return_value=api),
          patch("raccoon.services.workshop_commit_service.WorkshopCommitService.read_complete", return_value=read)):
        yield client, workspace, token, api


def test_web_review_is_scoped_replayable_and_does_not_run(author, worker):
    client, workspace, _, api = author
    add_source(workspace, "src1")
    add_link(workspace, enabled=True)
    proposal = {"routine": GRAPH}
    reply = client.post(BASE + "review", json=proposal)
    assert reply.status_code == 200 and "approval" in reply.json, reply.json
    assert not Schedule.query.count()
    lookup = {"proposal": proposal, "approval": reply.json["approval"]}
    decision = {**lookup, "confirmed": True}
    assert client.post(BASE + "receipt", json=lookup).json["status"] == "unresolved"
    assert client.post(BASE + "activate", json=lookup).status_code == 400
    assert client.post(BASE + "activate", json={**decision, "confirmed": 1}).status_code == 400
    altered = {**decision, "proposal": {"routine": DIAMOND}}
    assert client.post(BASE + "activate", json=altered).status_code == 409
    worker["scheduler_running"] = False
    assert client.post(BASE + "activate", json=decision).status_code == 503
    assert not Schedule.query.count()
    worker["scheduler_running"] = True
    receipt = client.post(BASE + "activate", json=decision)
    assert receipt.status_code == 200 and receipt.json["routines"] == 3, receipt.json
    reads = len(api.calls)
    assert client.post(BASE + "activate", json=decision).json == receipt.json
    assert client.post(BASE + "receipt", json=lookup).json == receipt.json
    assert len(api.calls) == reads
    assert Schedule.query.count() == 3 and db.session.query(RoutineGraph).count() == 1
    assert not JobExecution.query.count() and not api.writes
    graph = db.session.query(RoutineGraph).one()
    graph.accepted_at -= timedelta(days=8)
    db.session.commit()
    assert client.post(BASE + "receipt", json=lookup).json["status"] == "unresolved"


LIMITS = [
    ("MAX_PER_WORKSPACE", "routine_user_limit", "You can save up to 2 routines. Delete a routine to free a slot."),
    ("MAX_PER_TARGET", "routine_target_limit", "This playlist can have up to 2 routines across all users."),
]


@pytest.mark.parametrize("limit, code, sentence", LIMITS)
def test_the_web_editor_names_a_reached_limit_at_the_review_and_at_the_activation(
    author, worker, monkeypatch, limit, code, sentence,
):
    client, workspace, _, _ = author
    add_source(workspace, "src1")
    add_link(workspace, enabled=True)
    proposal = {"routine": GRAPH}
    approval = client.post(BASE + "review", json=proposal).json["approval"]
    monkeypatch.setattr(routine_policy, limit, 2)
    refused = client.post(BASE + "activate", json={"proposal": proposal, "approval": approval, "confirmed": True})
    assert (refused.status_code, refused.json["error_code"], refused.json["message"]) == (409, code, sentence)
    review = client.post(BASE + "review", json=proposal)
    assert review.status_code == 200 and "approval" not in review.json and "preview" not in review.json
    assert (review.json["blocked_reason"], review.json["blocked_message"]) == (code, sentence)
    assert not Schedule.query.count() and not RoutineGraph.query.count()


@pytest.mark.parametrize("graph", [True, False])
@pytest.mark.parametrize("limit, code, sentence", LIMITS)
def test_an_agent_reads_a_reached_limit_at_the_preview_and_at_the_confirmation(
    author, db_app, monkeypatch, limit, code, sentence, graph,
):
    _, workspace, token, _ = author
    add_source(workspace, "src1")
    add_link(workspace, enabled=True)
    simple = {"trigger": FRIDAY["trigger"], "steps": [{"action": "shuffle"}]}
    proposal = {"playlist_ref": ref_of(db_app, token), "routine": GRAPH if graph else simple}
    reviewed = call(db_app, token, "preview_playlist_setup", proposal)["data"]["preview_ref"]
    monkeypatch.setattr(routine_policy, limit, 2 if graph else 0)
    sentence = sentence if graph else sentence.replace("up to 2", "up to 0")
    for tool, args in (("apply_preview", {"preview_ref": reviewed, "confirmed": True}),
                       ("preview_playlist_setup", proposal)):
        error = call(db_app, token, tool, args)["error"]
        assert (error["code"], error["next_action"]) == ("setup_prerequisites", sentence), tool
    assert not Schedule.query.count()


@pytest.mark.parametrize("draft, command, tool, field", [
    (FRIDAY, "routine", "draft_routine", "steps"),
    (DIAMOND, "graph", "draft_routine_graph", "nodes"),
])
def test_untargeted_drafts_have_identical_meaning(author, db_app, monkeypatch, capsys, draft, command, tool, field):
    browser, _, token, api = author
    cli = cli_for(db_app, browser, monkeypatch, capsys)
    web = browser.post("/api/routines/draft", json=draft)
    assert web.status_code == 200 and "no-store" in web.headers["Cache-Control"], web.json
    assert web.json["routine"] == call(db_app, token, tool, draft)["data"]
    result = cli(command, "draft", "--trigger", json.dumps(draft["trigger"]), "--" + field, json.dumps(draft[field]))
    assert result == web.json["routine"]
    assert not api.calls and not Schedule.query.count() and not AgentPreview.query.count()


def test_compare_is_draft_only_even_when_proposed_setup_fills_the_gaps(author, db_app):
    browser, _, token, api = author
    proposal = {"routine": GRAPH, "changes": [{"op": "add_search_source", "query": "sleepy pianos"}],
                "pin": {"position": 1, "action": "pin"}}
    review = browser.post(BASE + "review", json=proposal)
    assert review.status_code == 200 and "approval" not in review.json, review.json
    result = call(db_app, token, "draft_playlist_setup", {"playlist_ref": ref_of(db_app, token), **proposal})
    assert result["ok"], result
    for field in ("routine", "changes", "proposed", "missing", "pin"):
        assert review.json["comparison"][field] == result["data"][field]
    assert not Schedule.query.count() and not UpstreamSource.query.count() and not api.writes


@pytest.mark.parametrize("graph", [True, False])
def test_receipt_outlives_preview_and_stays_with_its_connection(author, db_app, graph):
    browser, workspace, token, api = author
    add_source(workspace, "src1")
    add_link(workspace, enabled=True)
    simple = {"trigger": FRIDAY["trigger"], "steps": [{"action": "shuffle"}]}
    proposal = {"playlist_ref": ref_of(db_app, token), "routine": GRAPH if graph else simple}
    review = call(db_app, token, "preview_playlist_setup", proposal)
    assert review["ok"], review
    lookup = {"preview_ref": review["data"]["preview_ref"]}
    receipt = call(db_app, token, "apply_preview", {**lookup, "confirmed": True})
    assert receipt["ok"], receipt
    AgentPreview.query.delete()
    db.session.commit()
    reads = len(api.calls)
    result = call(db_app, token, "get_activation_receipt", lookup)
    assert result["ok"], result
    assert result["data"]["status"] == ("accepted_graph" if graph else "accepted_current")
    assert not JobExecution.query.count() and not api.writes and reads == len(api.calls)
    if not graph:
        db.session.delete(Schedule.query.one())
        db.session.commit()
        deleted = call(db_app, token, "get_activation_receipt", lookup)["data"]
        assert deleted["status"] == "accepted_deleted" and "routine_ref" not in deleted


def test_cli_graph_review_and_receipt_share_approval_and_scope(author, db_app, monkeypatch, capsys):
    browser, workspace, token, api = author
    add_source(workspace, "src1")
    add_link(workspace, enabled=True)
    cli = cli_for(db_app, browser, monkeypatch, capsys)
    target = cli("playlist", "resolve", "--name", "Morning Mix")["playlist_ref"]
    preview = cli("playlist", "configure", "--playlist-ref", target, "--routine", json.dumps(GRAPH))
    web = browser.post(BASE + "review", json={"routine": GRAPH}).json
    assert web["preview"]["routine"] == preview["routine"]
    assert web["preview"]["consequences"] == preview["consequences"]
    assert not Schedule.query.count()
    reference = preview["preview_ref"]
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli("preview", "apply", "--preview-ref", reference)
    assert receipt["status"] == "activated"
    assert cli("routine", "receipt", "--preview-ref", reference)["graph_ref"] == receipt["graph_ref"]
    other = call(db_app, token, "get_activation_receipt", {"preview_ref": reference})
    assert other["data"] == {"status": "unresolved"}
    assert Schedule.query.count() == 3 and not JobExecution.query.count() and not api.writes


@pytest.mark.parametrize("case", ["cycle", "expired", "changed", "wrong_grant"])
def test_unsafe_graph_cannot_activate(author, case, monkeypatch):
    browser, workspace, _, api = author
    add_source(workspace, "src1")
    add_link(workspace, enabled=True)
    if case == "cycle":
        cycle = {**GRAPH, "nodes": [{**GRAPH["nodes"][0], "depends_on": [3]}, *GRAPH["nodes"][1:]]}
        assert browser.post("/api/routines/draft", json=cycle).status_code == 400
        assert browser.post(BASE + "review", json={"routine": cycle}).status_code == 400
    else:
        proposal = {"routine": GRAPH}
        reply = browser.post(BASE + "review", json=proposal)
        approval = reply.json["approval"]
        headers = {}
        if case == "expired":
            monkeypatch.setattr("raccoon.services.signed_digest._now",
                                lambda now: approval["signature"]["issued_at"] + 601)
        elif case == "changed":
            add_source(workspace, "src2")
        else:
            headers["X-Spotify-Grant-Scope"] = "8" * 64
        decision = {"proposal": proposal, "approval": approval, "confirmed": True}
        result = browser.post(BASE + "activate", json=decision, headers=headers)
        assert result.status_code == 409, result.json
    assert not Schedule.query.count() and not db.session.query(RoutineGraph).count()
    assert not JobExecution.query.count() and not api.writes


def test_setup_alone_compares_source_limits_and_explicit_false_without_a_save(author, db_app):
    browser, workspace, token, api = author
    saved = add_source(workspace, "src1")
    link = add_link(workspace, enabled=True)
    before = saved.raid_count
    target = ref_of(db_app, token)
    mcp = call(db_app, token, "draft_playlist_setup", {"playlist_ref": target})["data"]
    web = browser.post(BASE + "review", json={}).json["comparison"]

    def compare(inputs):
        return {"changes": [
            {"op": "set_source_count", "source_ref": inputs["saved_sources"][0]["source_ref"], "count": 7},
            {"op": "set_automatic_add", "enabled": False, "count": 4},
        ]}

    result = browser.post(BASE + "review", json=compare(web))
    assert result.status_code == 200 and "approval" not in result.json, result.json
    agent = call(db_app, token, "draft_playlist_setup", {"playlist_ref": target, **compare(mcp)})
    assert agent["ok"], agent
    for key in ("proposed", "changes", "missing"):
        assert result.json["comparison"][key] == agent["data"][key]
    assert result.json["comparison"]["saved_sources"][0]["proposed_count"] == 7
    assert result.json["comparison"]["proposed"]["automatic_add"] is False
    db.session.expire_all()
    assert link.drip_enabled and saved.raid_count == before
    assert not Schedule.query.count() and not api.writes


@pytest.mark.parametrize("field", ["source", "collection", "pin"])
def test_cannot_sign_a_different_setup_than_the_displayed_comparison(author, monkeypatch, field):
    from raccoon.models.db import TrackLock
    from raccoon.services import agent_playlist_targets

    browser, workspace, _, api = author
    source = add_source(workspace, "src1")
    link = add_link(workspace, enabled=True)
    original = agent_playlist_targets.inspect_bound_setup

    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        if field == "source":
            source.raid_count += 1
        elif field == "collection":
            link.raid_playlist_id = "col2"
        else:
            db.session.add(TrackLock(workspace_id=workspace.id, spotify_playlist_id=TARGET,
                                     track_uri="spotify:track:x", position=0))
        db.session.commit()
        return result

    monkeypatch.setattr(agent_playlist_targets, "inspect_bound_setup", changed)
    response = browser.post(BASE + "review", json={"routine": GRAPH})
    assert response.status_code == 409 and response.json["error_code"] == "review_changed", response.json
    assert "approval" not in response.json and not api.writes and not Schedule.query.count()


def test_signed_in_draft_is_independent_of_a_spotify_connection(db_app):
    from tests.routes.test_agent_connections import sign_in

    browser, _, _ = sign_in(db_app, None)
    with patch("raccoon.routes.require_auth", side_effect=AssertionError("No provider for drafts")):
        reply = browser.post("/api/routines/draft", json=DIAMOND)
        assert reply.status_code == 200 and reply.json["routine"]["status"] == "draft", reply.json
    assert db_app.test_client().post("/api/routines/draft", json=DIAMOND).status_code == 401
    assert browser.post(BASE + "review", json={"routine": DIAMOND}).status_code >= 400
    assert not Schedule.query.count() and not db.session.query(RoutineGraph).count()
