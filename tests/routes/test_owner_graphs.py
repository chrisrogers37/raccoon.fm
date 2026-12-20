"""An approved dependency graph and its scheduled slots are distinct from manual runs."""

import json
from datetime import timedelta

import jsonschema
from sqlalchemy import select

from raccoon.models.db import JobExecution, db
from raccoon.models.routine_graph import RoutineGraphNodeRun, RoutineGraphRun
from raccoon.services import agent_read
from tests.routes.test_agent_routine_run import worker as worker
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import _token
from tests.routes.test_owner_routines import browser as browser
from tests.routes.test_owner_routines import cli as cli
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued
from tests.services.test_routine_graph_activation import NOW, accept, diamond


def test_graph_is_one_approved_revision_with_workspace_scoped_members(agent, browser, cli, worker):
    app, ws, token = agent.queued.app, agent.queued.workspace, _token(agent)
    args, bindings, rows = diamond(ws)
    graph = accept(ws, args, bindings)
    db.session.commit()
    by_child = {"routine_ref": agent_read.make_ref("routine", ws.id, rows[4].id)}
    detail = call(app, token, "get_graph", by_child)["data"]
    assert detail == cli("graph", "get", "--routine-ref", by_child["routine_ref"])
    assert detail == browser.post("/api/owner/web/v1/graphs/get", json=by_child).json["data"]
    jsonschema.validate(detail, agent_read._DATA["get_graph"])
    assert detail["revision"] == graph.digest and detail["manual_scope"] == "anchor_only"
    assert [m["node_id"] for m in detail["members"] if m["anchor"]] == [1]
    assert detail["members"][-1]["depends_on"] == [2, 3]
    assert detail["blocked_reason"] is None
    by_graph = {"graph_ref": detail["graph_ref"]}
    assert call(app, token, "get_graph", {**by_graph, **by_child})["error"]["code"] == "invalid_input"
    other = agent_read.make_ref("graph", ws.id + 1, graph.id)
    for op in ("get_graph", "list_graph_history"):
        assert call(app, token, op, {"graph_ref": other})["error"]["code"] == "not_found"
    rows[2].is_enabled = False
    db.session.commit()
    blocked = call(app, token, "get_graph", by_graph)["data"]
    assert blocked["blocked_reason"] in ("member_ineligible", "member_modified")
    assert not db.session.scalar(select(JobExecution.id))


def test_browser_proof_must_still_match_when_graph_history_begins(agent, browser, monkeypatch):
    from raccoon.routes import owner

    ws = agent.queued.workspace
    args, bindings, _ = diamond(ws)
    graph = accept(ws, args, bindings)
    db.session.commit()
    body = {"graph_ref": agent_read.make_ref("graph", ws.id, graph.id)}
    path = "/api/owner/web/v1/graphs/history"
    scope = browser.get("/api/session").json["setup"]["spotify_grant_scope"]
    headers = {"X-Spotify-Grant-Scope": scope}
    assert scope and browser.post(path, json=body, headers=headers).status_code == 200
    original = owner._arguments

    def rotate():
        arguments = original()
        ws.spotify_connection.credential_generation += 1
        db.session.commit()
        return arguments

    monkeypatch.setattr(owner, "_arguments", rotate)
    reply = browser.post(path, json=body, headers=headers)
    assert reply.status_code == 409 and reply.json["error_code"] == "session_changed"
    assert "data" not in reply.json


def test_graph_history_pages_only_this_graph_with_safe_reasons(agent, browser, cli, worker):
    app, ws, token = agent.queued.app, agent.queued.workspace, _token(agent)
    args, bindings, _ = diamond(ws)
    graph = accept(ws, args, bindings)
    ref = agent_read.make_ref("graph", ws.id, graph.id)
    for slot in (1, 2):
        run = RoutineGraphRun(graph_id=graph.id, scheduled_for=NOW + timedelta(days=slot), state="blocked")
        db.session.add(run)
        db.session.flush()
        for i in range(1, 5):
            db.session.add(RoutineGraphNodeRun(run_id=run.id, node_id=i, state="blocked", operation_id=None,
                                              reason="PRIVATE" if i == 1 else "upstream_failed"))
    db.session.commit()
    full = call(app, token, "list_graph_history", {"graph_ref": ref})["data"]
    assert full == cli("graph", "history", "--graph-ref", ref)
    assert full == browser.post("/api/owner/web/v1/graphs/history", json={"graph_ref": ref}).json["data"]
    assert "PRIVATE" not in json.dumps(full)
    assert full["items"][0]["nodes"][1]["reason"] == "upstream_failed"
    page = cli("graph", "history", "--graph-ref", ref, "--limit", "1")
    cursor = page["next_cursor"]
    follow = cli("graph", "history", "--graph-ref", ref, "--cursor", cursor)
    assert page["items"] + follow["items"] == full["items"]
    wrong = call(app, token, "list_graph_history", {"graph_ref": ref, "cursor": cursor})
    assert wrong["error"]["code"] == "invalid_cursor"
    stale = browser.post("/api/owner/web/v1/graphs/history", json={"graph_ref": ref},
                         headers={"X-Spotify-Grant-Scope": "a" * 64})
    assert stale.status_code == 409 and stale.json["error_code"] == "session_changed"
