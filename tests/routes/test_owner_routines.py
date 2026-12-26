"""The same owner selects one saved routine via the browser, installed command parser and MCP."""

import io
import json
import sys
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import jsonschema
import pytest
from sqlalchemy import select

from raccoon.models.db import JobExecution, db
from raccoon.services import agent_grants, agent_read, agent_writes
from raccoon.services.owner.bindings import BINDINGS, manifest
from raccoon.services.owner.routines import routine_evidence
from raccoon.services.routine_activation_service import routine_days
from raccoon.services.schedule_utils import NAMED_WEEKDAYS
from tests.routes.live_review_helpers import serving
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_agent_routine_run import _args, _dispatch, _friday
from tests.routes.test_agent_routine_run import worker as worker
from tests.routes.test_cli_oauth import issue, renew
from tests.routes.test_mcp_read_tools import call, rpc
from tests.routes.test_mcp_writes import _token
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_agent_reorder import PLAYLIST, STAMPS, X
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.workspaces import session_values

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def browser(agent, monkeypatch):
    app = agent.queued.app
    monkeypatch.setitem(app.config, "PUBLIC_ORIGIN", ORIGIN)
    owner = app.test_client()
    with owner.session_transaction() as state:
        state.update(session_values(agent.queued.workspace, access_token=None))
    return owner


@pytest.fixture
def cli(agent, browser, monkeypatch, capsys):
    return cli_for(agent.queued.app, browser, monkeypatch, capsys)


def cli_for(app, browser, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(ROOT / "cli/src"))
    from raccoon_cli import main

    auth = issue(app, browser)
    url = "/api/cli-sessions/grants/" + auth["grant_ref"] + "/write-access"
    assert browser.post(url, json={"write_enabled": True}).status_code == 200

    def post(path, body, *, token=None, timeout=30):
        response = app.test_client().post(
            path, data=main.client.encode_arguments(body), content_type="application/json",
            headers={"Authorization": f"Bearer {token}"},
        )
        return response.status_code, response.json

    def select_session(*args, **kwargs):
        return "home", {"grant_ref": auth["grant_ref"], "workspace_ref": auth["workspace_ref"]}, auth["access_token"]

    monkeypatch.setattr(main.client, "post", post)
    monkeypatch.setattr(main.profiles, "select", select_session)

    def invoke(*args, expected=0):
        code = main.main([*args, "--json"])
        output = capsys.readouterr()
        assert code == expected, output
        assert output.out.count("\n") == 1
        result = json.loads(output.out)
        return result["data"] if result["ok"] else result["error"]

    return invoke


def test_generated_artifacts_and_closed_requests_match_the_server():
    assert len({entry.command for entry in BINDINGS}) == len({entry.path for entry in BINDINGS}) == len(BINDINGS)
    assert json.loads((ROOT / "cli/src/raccoon_cli/operations.json").read_text()) == manifest()
    context = SimpleNamespace(scopes=agent_grants.SCOPES, write_enabled=True)
    exposed = {tool["name"]: tool for tool in agent_read.tool_definitions(context)}
    assert set(exposed) == {entry.tool for entry in BINDINGS} | {"get_operation_status"}
    commands = manifest()
    private_fields = {"workspace_id", "grant_id", "history", "journal", "command", "reserved_targets",
                      "token", "track_uris", "write_enabled", "force", "yes", "skip_confirmation"}
    for binding in BINDINGS:
        tool = exposed[binding.tool]
        schema = tool["inputSchema"]
        jsonschema.Draft202012Validator.check_schema(schema)
        assert "$ref" not in json.dumps(schema)
        assert agent_grants._TOOL.fullmatch(binding.tool)
        assert schema.get("additionalProperties") is False
        assert not private_fields.intersection(schema["properties"])
        assert ("confirmed" in schema["properties"]) == (binding.tool == agent_writes.APPLY)
        assert binding.path == commands[binding.command]["path"]
        assert schema == commands[binding.command]["input"]
        if "outputSchema" in tool:
            jsonschema.Draft202012Validator.check_schema(tool["outputSchema"])
    assert all(len(code) <= 20 for code in agent_grants.RESULT_CLASSES)
    context.write_enabled = False
    assert set(agent_read.available_tools(context)).isdisjoint(agent_writes.TOOLS)
    contract = json.loads((ROOT / "tests/contracts/owner/routine.json").read_text())
    assert contract == {name: {"request": agent_read._INPUT[name], "result": agent_read._DATA[name]}
                        for name in agent_read.OWNER_READS}
    for spec in contract.values():
        jsonschema.Draft202012Validator.check_schema(spec["request"])
        jsonschema.Draft202012Validator.check_schema(spec["result"])
        assert not spec["request"]["additionalProperties"]


@pytest.mark.integration
@pytest.mark.parametrize("surface, resource, at_lock", [
    (surface, resource, at_lock)
    for surface in ("web", "cli", "mcp")
    for resource in ("history", "latest", "activity", "recent", "run", "status", "graph")
    if (surface, resource) != ("cli", "status")  # The CLI only exposes the expanded run projection.
    for at_lock in ([False] if surface == "web" else [False, True])
])
def test_withdrawal_committed_during_history_read(postgres_app, surface, resource, at_lock, monkeypatch):
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from raccoon.models.db import ActivityLog, Workspace
    from raccoon.services.workspace_control import disconnect_workspace
    from tests.playlist_setup_fixtures import TARGET, SetupSpotify
    from tests.routes.test_mcp_playlist_targets import connected
    from tests.routes.test_mcp_read_tools import add_run
    from tests.services.test_routine_graph_activation import saved

    browser, wid, token, _ = connected(postgres_app)
    monkeypatch.setitem(postgres_app.config, "PUBLIC_ORIGIN", ORIGIN)
    if surface == "cli":
        auth = issue(postgres_app, browser)
    receipt = resource in ("run", "status")
    with postgres_app.app_context():
        engine = db.engine
        routine = saved(db.session.get(Workspace, wid), TARGET)
        sid, ref = routine.id, _args(routine)["routine_ref"]
        if resource == "graph":
            from raccoon.models.routine_graph import RoutineGraphNodeRun, RoutineGraphRun
            from tests.services.test_routine_graph_activation import NOW, accept, diamond

            ws = db.session.get(Workspace, wid)
            plan, bindings, _ = diamond(ws)
            graph = accept(ws, plan, bindings)
            args = {"graph_ref": agent_read.make_ref("graph", wid, graph.id)}
            slot = RoutineGraphRun(graph_id=graph.id, scheduled_for=NOW, state="blocked")
            db.session.add(slot)
            db.session.flush()
            marker = "upstream_failed"
            db.session.add(RoutineGraphNodeRun(run_id=slot.id, node_id=2, state="blocked", reason=marker))
            db.session.commit()
        elif receipt:
            operation_id = add_run(wid, kind="schedule_run", schedule_id=sid, origin="manual")
            run_ref = agent_read.make_ref("run", wid, operation_id)
            marker = "SENTINELID" if surface == "web" else run_ref
            web_path = f"activity/runs/{run_ref}" if resource == "run" else f"operations/{operation_id}"
            args = {"run_ref": run_ref}
        else:
            result = {"metadata": {"triggered_by": "scheduler"}}
            if resource != "recent":
                result["schedule_skip_code"] = "misfire"
            run = JobExecution(workspace_id=wid, schedule_id=sid, result_json=result,
                               status="failed_rolled_back" if resource == "recent" else "skipped")
            db.session.add(run)
            db.session.flush()
            db.session.add(ActivityLog(workspace_id=wid, activity_type="schedule_run", description="Routine",
                                       metadata_json={"execution_id": run.id, "triggered_by": "scheduler"}))
            db.session.commit()
            marker = "rolled_back" if resource == "recent" else "scheduled_skip"
            web_path = {"latest": "schedules/latest-results", "history": f"schedules/{sid}/history",
                        "activity": "activity/feed", "recent": "activity"}[resource]
            args = {"routine_ref": ref} if resource == "history" else {}

    def read():
        if surface == "web":
            if resource == "graph":
                return browser.post("/api/owner/web/v1/graphs/history", json=args).json
            with serving(SetupSpotify(owner="owner-a")):
                return browser.get(f"/api/{web_path}").json
        if surface == "cli":
            path = {"activity": "activity/list", "recent": "activity/recent",
                    "run": "operations/get", "graph": "graphs/history"}.get(resource, f"routines/{resource}")
            return postgres_app.test_client().post(
                f"/api/owner/v1/{path}", json=args,
                headers={"Authorization": f"Bearer {auth['access_token']}"},
            ).json
        names = {"activity": "list_activity", "recent": "list_recent_activity", "run": "get_run",
                 "status": "get_operation_status", "graph": "list_graph_history"}
        name = names.get(resource, f"list_routine_{resource}")
        return call(postgres_app, token, name, args)

    assert marker in json.dumps(read())
    withdrawn = False

    def withdraw():
        nonlocal withdrawn
        if not withdrawn:
            with Session(engine) as other, other.begin():
                other.connection().exec_driver_sql("SET LOCAL lock_timeout = '3s'")
                disconnect_workspace(other, wid)
            withdrawn = True

    def before_query(conn, cursor, statement, *args):
        column = "journal" if receipt else "result_json"
        target = ("routine_graph_node_runs" in statement if resource == "graph"
                  else "job_executions" in statement and column in statement)
        if statement.lstrip().startswith("SELECT") and target:
            withdraw()

    if at_lock:
        # The query has returned, but the first lock that serializes with disconnect has yet to be taken.
        lock = agent_grants.lock_current_grant

        def disconnect_first(*args, **kwargs):
            withdraw()
            return lock(*args, **kwargs)

        monkeypatch.setattr(agent_grants, "lock_current_grant", disconnect_first)
        result = read()
    else:
        event.listen(engine, "before_cursor_execute", before_query)
        try:
            result = read()
        finally:
            event.remove(engine, "before_cursor_execute", before_query)
    assert withdrawn and marker not in json.dumps(result)
    if surface == "web" and resource != "graph":
        assert result["error_code"] == "session_changed"
    else:
        assert result["error"] == {"code": "unavailable", "retryable": True}


def test_late_skip_preserves_due_order_and_safe_reason_across_clients(agent, browser, cli):
    from raccoon.services.execution_result_service import SCHEDULE_SKIP_REASONS

    token = _token(agent)
    routine = _friday(agent)
    ref = _args(routine)["routine_ref"]
    due = datetime(2026, 1, 2, 23, tzinfo=timezone.utc)

    def skip(at, code):
        row = JobExecution(workspace_id=routine.workspace_id, schedule_id=routine.id, status="skipped",
                           started_at=at, completed_at=due + timedelta(hours=1), error_message="PRIVATE",
                           result_json={"schedule_skip_code": code, "metadata": {"triggered_by": "scheduler"}})
        db.session.add(row)
        db.session.commit()
        return row

    first = skip(due, "busy")
    newest = skip(due, "misfire")
    old = skip(due - timedelta(days=7), "PRIVATE")
    with serving(agent.queued.api):
        web = browser.get(f"/api/schedules/{routine.id}/history").json["history"]
        latest = browser.get("/api/schedules/latest-results").json["results"]
    assert [item["id"] for item in web] == [newest.id, first.id, old.id]
    assert all(not item["operation_available"] and item["triggered_by"] == "scheduler" for item in web)
    assert latest[str(routine.id)] == web[0]
    args = ("routine", "history", "--routine-ref", ref)
    history = cli(*args)
    assert history == call(agent.queued.app, token, "list_routine_history", {"routine_ref": ref})["data"]
    assert "PRIVATE" not in json.dumps(history)
    items = history["items"]
    assert [item["trigger"] for item in items] == ["scheduler"] * 3
    assert [item["scheduled_skip"]["reason"] for item in items[:2]] == [
        SCHEDULE_SKIP_REASONS["misfire"], SCHEDULE_SKIP_REASONS["busy"],
    ]
    assert items[0]["scheduled_skip"]["scheduled_for"] == agent_read.utc_text(due)
    assert items[2].get("scheduled_skip") is None
    assert cli("routine", "latest")["items"][0]["latest"] == items[0]
    page = cli(*args, "--limit", "1")
    assert page["items"] == items[:1]
    skip(due - timedelta(days=1), "busy")
    # Retention may prune the boundary skip between pages.
    db.session.delete(newest)
    db.session.commit()
    assert cli(*args, "--cursor", page["next_cursor"]) == {"items": items[1:], "next_cursor": None}


@pytest.mark.parametrize("state,status,outcome", [
    ("failed", "failed", "failed"), ("needs_attention", "failed", "needs_attention"),
    ("rolled_back", "failed_rolled_back", "rolled_back"), ("failed", "skipped", "skipped"),
])
def test_queue_state_and_routine_outcome_are_distinct(agent, browser, cli, state, status, outcome):
    from raccoon.models.db import ActivityLog
    from tests.routes.test_mcp_read_tools import add_run

    token = _token(agent)
    routine = _friday(agent)
    ref = _args(routine)["routine_ref"]
    wid = routine.workspace_id
    rid = add_run(wid, kind="schedule_run", state=state, origin="manual", schedule_id=routine.id)
    row = db.session.get(JobExecution, rid)
    row.status = status
    db.session.add(ActivityLog(workspace_id=wid, activity_type="schedule_run", description="Routine",
                               metadata_json={"execution_id": rid, "triggered_by": "manual"}))
    db.session.commit()
    with serving(agent.queued.api):
        item, = browser.get(f"/api/schedules/{routine.id}/history").json["history"]
        latest = browser.get("/api/schedules/latest-results").json["results"][str(routine.id)]
        activity = browser.get(f"/api/activity/feed/run/{rid}").json["entry"]["run"]
    assert item["outcome"] == latest["outcome"] == activity["outcome"] == outcome
    local, = cli("routine", "history", "--routine-ref", ref)["items"]
    remote, = call(agent.queued.app, token, "list_routine_history", {"routine_ref": ref})["data"]["items"]
    assert local == remote == cli("routine", "latest")["items"][0]["latest"]
    assert local["state"] == state and local["outcome"] == outcome
    event = call(agent.queued.app, token, "get_activity", {"run_ref": remote["run_ref"]})["data"]
    assert event["run_state"] == state and event["outcome"] == outcome
    receipt = call(agent.queued.app, token, "get_run", {"run_ref": remote["run_ref"]})["data"]
    assert receipt["state"] == state and receipt["outcome"] == outcome


def test_pre_upgrade_history_cursor_finishes_in_original_id_order(agent):
    from raccoon.schemas.owner.routines import RoutineHistory
    from raccoon.services.owner.routines import _next_cursor, _page_key
    from raccoon.services.workspace_control import read_control

    token = _token(agent)
    routine = _friday(agent)
    args = {"routine_ref": _args(routine)["routine_ref"], "limit": 1}
    ctx = agent_grants.authenticate(db.session, f"Bearer {token}")
    key = _page_key(ctx, RoutineHistory(**args), read_control(db.session, routine.workspace_id))
    due = datetime(2026, 1, 2, 23, tzinfo=timezone.utc)
    rows = [JobExecution(workspace_id=routine.workspace_id, schedule_id=routine.id, status="skipped",
                         started_at=due - timedelta(days=i)) for i in range(4)]
    db.session.add_all(rows)
    db.session.commit()
    cursor = _next_cursor(key, rows[2].id, rows[2].id)
    db.session.delete(rows[2])
    db.session.commit()
    app = agent.queued.app
    other = _friday(agent)
    wrong = {**args, "cursor": cursor, "routine_ref": _args(other)["routine_ref"]}
    assert call(app, token, "list_routine_history", wrong)["error"]["code"] == "invalid_cursor"
    wrong_grant = call(app, _token(agent), "list_routine_history", {**args, "cursor": cursor})
    assert wrong_grant["error"]["code"] == "invalid_cursor"
    for row in (rows[1], rows[0]):
        page = call(app, token, "list_routine_history", {**args, "cursor": cursor})["data"]
        item, = page["items"]
        assert item["accepted_at"] == agent_read.utc_text(row.started_at)
        cursor = page["next_cursor"]
    assert cursor is None
    fresh = call(app, token, "list_routine_history", args)["data"]
    assert fresh["items"][0]["accepted_at"] == agent_read.utc_text(rows[0].started_at)


@pytest.mark.parametrize("skipped,count", [(True, 160), (False, 130)])
def test_latest_retains_original_budget_for_grandfathered_routines(agent, cli, monkeypatch, skipped, count):
    token = _token(agent)
    due = datetime(2026, 1, 2, 23, tzinfo=timezone.utc)
    for _ in range(count):
        routine = _friday(agent)
        receipt = ({"status": "skipped", "result_json": {
            "schedule_skip_code": "misfire", "metadata": {"triggered_by": "scheduler"},
        }} if skipped else {
            "kind": "schedule_run", "status": "success", "state": "succeeded",
            "admitted_at": due, "payload": {"command": {"triggered_by": "manual"}},
        })
        db.session.add(JobExecution(
            workspace_id=routine.workspace_id, schedule_id=routine.id, started_at=due, completed_at=due, **receipt,
        ))
    db.session.commit()
    listing = call(agent.queued.app, token, "list_routine_latest", {})["data"]
    assert listing == cli("routine", "latest") and len(listing["items"]) == count
    if skipped:
        assert all(row["latest"]["scheduled_skip"]["reason"] for row in listing["items"])
    else:
        assert all(row["latest"]["run_ref"] and row["latest"]["outcome"] == "succeeded" for row in listing["items"])
    # The pre-upgrade projection must still fit its original budget, down to the last byte.
    original = deepcopy(listing)
    for row in original["items"]:
        if skipped:
            assert row["latest"]["trigger"] == "scheduler"
            row["latest"]["trigger"] = "unknown"  # History-only skips originally had no recognized origin.
        del row["latest"]["scheduled_skip"]
        del row["latest"]["outcome"]
    encoded = json.dumps({"ok": True, "data": original}, separators=(",", ":"))
    assert len(encoded) <= agent_read.MAX_RESPONSE_BYTES
    monkeypatch.setattr(agent_read, "MAX_RESPONSE_BYTES", len(encoded))
    assert call(agent.queued.app, token, "list_routine_latest", {})["data"] == listing
    monkeypatch.setattr(agent_read, "MAX_RESPONSE_BYTES", len(encoded) - 1)
    assert call(agent.queued.app, token, "list_routine_latest", {})["error"]["code"] == "unavailable"


def test_latest_mixed_legacy_projection_at_the_original_limit(agent, cli, monkeypatch):
    token = _token(agent)
    due = datetime(2026, 1, 2, 23, tzinfo=timezone.utc)
    for kind in ["manual"] * 135 + ["skip"] * 3 + ["none"] * 3 + ["rollback"]:
        routine = _friday(agent)
        if kind == "none":
            continue
        facts = {
            "manual": {"kind": "schedule_run", "state": "succeeded", "status": "success",
                       "admitted_at": due, "payload": {"command": {"triggered_by": "manual"}}},
            "skip": {"status": "skipped", "result_json": {"metadata": {"triggered_by": "scheduler"}}},
            "rollback": {"status": "failed_rolled_back"},
        }[kind]
        db.session.add(JobExecution(
            workspace_id=routine.workspace_id, schedule_id=routine.id, started_at=due, completed_at=due, **facts,
        ))
    db.session.commit()
    listing = call(agent.queued.app, token, "list_routine_latest", {})["data"]
    assert listing == cli("routine", "latest") and len(listing["items"]) == 142
    assert listing["items"][-1]["latest"]["state"] == "rolled_back"
    original = deepcopy(listing)
    for row in original["items"]:
        if not (item := row["latest"]):
            continue
        del item["scheduled_skip"], item["outcome"]
        if not item["run_ref"]:
            item["trigger"] = "unknown"
            if item["state"] == "rolled_back":
                item["state"] = "unknown"
    size = len(json.dumps({"ok": True, "data": original}, separators=(",", ":")))
    assert size <= agent_read.MAX_RESPONSE_BYTES
    monkeypatch.setattr(agent_read, "MAX_RESPONSE_BYTES", size)
    assert call(agent.queued.app, token, "list_routine_latest", {})["data"] == listing
    monkeypatch.setattr(agent_read, "MAX_RESPONSE_BYTES", size - 1)
    assert call(agent.queued.app, token, "list_routine_latest", {})["error"]["code"] == "unavailable"


def test_claiming_an_older_manual_run_does_not_change_history_or_its_cursor(agent, browser, cli):
    _token(agent)
    routine = _friday(agent)
    ref = _args(routine)["routine_ref"]
    due = datetime(2026, 1, 2, 23, tzinfo=timezone.utc)
    manual = JobExecution(workspace_id=routine.workspace_id, schedule_id=routine.id, status="running",
                          kind="schedule_run", state="queued", admitted_at=due, started_at=due,
                          payload={"command": {"triggered_by": "manual"}},
                          result_json={"schedule_skip_code": "busy", "metadata": {"triggered_by": "scheduler"}})
    late = JobExecution(workspace_id=routine.workspace_id, schedule_id=routine.id, status="skipped",
                        started_at=due + timedelta(minutes=1), result_json={"metadata": ["PRIVATE"]})
    db.session.add_all([manual, late])
    db.session.commit()
    args = ("routine", "history", "--routine-ref", ref)
    page = cli(*args, "--limit", "1")
    assert page["items"][0]["trigger"] == "unknown"
    manual.started_at = due + timedelta(minutes=2)
    manual.state = "running"
    db.session.commit()
    with serving(agent.queued.api):
        web = browser.get(f"/api/schedules/{routine.id}/history").json["history"]
        latest = browser.get("/api/schedules/latest-results").json["results"]
    assert [item["id"] for item in web] == [late.id, manual.id]
    assert latest[str(routine.id)] == web[0]
    assert cli("routine", "latest")["items"][0]["latest"] == page["items"][0]
    second = cli(*args, "--cursor", page["next_cursor"])
    item, = second["items"]
    assert item["state"] == "running" and item["trigger"] == "manual"
    assert item["accepted_at"] == agent_read.utc_text(due) and item.get("scheduled_skip") is None
    assert not second["next_cursor"] and "PRIVATE" not in json.dumps(page)


def test_friday_selection_is_identical_and_never_picks_a_first_match(agent, browser, cli):
    token = _token(agent)
    first, second, advanced = (_friday(agent) for _ in range(3))
    advanced.advanced_cron = True
    first.target_playlist_name = "DO NOT DISCLOSE"
    db.session.commit()
    args = {"weekday": "fri"}
    page = cli("routine", "list", "--weekday", "fri")
    assert page == browser.post("/api/owner/web/v1/routines/list", json=args).json["data"]
    assert page == call(agent.queued.app, token, "list_routines", args)["data"]
    jsonschema.validate(page, agent_read._DATA["list_routines"])
    assert [entry["schedule_id"] for entry in page["items"]] == [first.id, second.id, advanced.id]
    assert cli("routine", "list", "--weekday", "fri", "--job-type", "shuffle") == page
    other = {"weekday": "fri", "job_type": "raid"}
    empty = cli("routine", "list", "--weekday", "fri", "--job-type", "raid")
    assert empty == browser.post("/api/owner/web/v1/routines/list", json=other).json["data"]
    assert empty == call(agent.queued.app, token, "list_routines", other)["data"]
    assert empty["items"] == [] and empty["advanced_count"] == 0
    assert page["advanced_count"] == 1 and "DO NOT DISCLOSE" not in json.dumps(page)
    assert not agent.queued.world.requests and not db.session.scalar(select(JobExecution.id))
    ref = _args(second)["routine_ref"]
    detail = cli("routine", "get", "--routine-ref", ref)
    assert detail == call(agent.queued.app, token, "get_routine", {"schedule_id": second.id})["data"]
    assert detail["timing"] == {"kind": "weekly", "time": "18:00", "weekday": "fri", "timezone": "America/New_York"}
    assert detail["revision"] == _args(second)["expected_revision"]
    cursor = cli("routine", "list", "--limit", "1")["next_cursor"]
    assert cli("routine", "list", "--limit", "1", "--cursor", cursor)["items"] == [detail]
    assert cli("routine", "list", "--weekday", "mon", "--cursor", cursor, expected=2)["code"] == "invalid_cursor"
    assert call(agent.queued.app, token, "list_routines", {"cursor": cursor})["error"]["code"] == "invalid_cursor"


def test_a_weekday_selects_every_routine_that_runs_on_it(agent, browser, cli):
    token = _token(agent)
    names = {saved(agent.queued.workspace, PLAYLIST, kind=kind, value=value, enabled=name != "off").id: name
             for name, kind, value in (
        ("friday", "cron", "0 18 * * fri"), ("monday", "cron", "0 18 * * mon"), ("every day", "cron", "0 7 * * *"),
        ("off", "cron", "0 7 * * *"), ("6 hours", "interval", "every_6h"), ("weekdays", "cron", "0 7 * * mon-fri"),
        ("weekend", "cron", "0 7 * * sat,sun"), ("3 days", "interval", "every_3d"), ("the first", "cron", "0 7 1 * *"),
    )}
    fits = {"every day", "off", "6 hours"}
    for day, runs in (("fri", fits | {"friday", "weekdays"}), ("sat", fits | {"weekend"})):
        page = cli("routine", "list", "--weekday", day)
        assert page == browser.post("/api/owner/web/v1/routines/list", json={"weekday": day}).json["data"]
        assert page == call(agent.queued.app, token, "list_routines", {"weekday": day})["data"]
        jsonschema.validate(page, agent_read._DATA["list_routines"])
        unclear = {names[key] for key in page["weekday_unclear"]}
        assert unclear == {"3 days", "the first"}
        assert {names[item["schedule_id"]] for item in page["items"]} == runs | unclear
        assert {names[item["schedule_id"]] for item in page["items"] if not item["enabled"]} == {"off"}
    assert "weekday_unclear" not in cli("routine", "list")


def test_a_linked_routine_runs_on_the_day_of_its_first_one(agent, cli):
    first, second = (saved(agent.queued.workspace, PLAYLIST, kind="cron", value=f"0 18 * * {day}")
                     for day in ("fri", "mon"))
    trigger = {"kind": "weekly", "weekday": "fri", "time": "18:00", "timezone": "UTC"}
    accept(agent.queued.workspace, {**graph_args((1, [], None), (2, [1], None)), "trigger": trigger},
           {1: first.id, 2: second.id})
    db.session.commit()
    friday, monday = (cli("routine", "list", "--weekday", day)["items"] for day in ("fri", "mon"))
    assert [item["schedule_id"] for item in friday] == [first.id, second.id] and monday == []
    alone = {"schedule_id": second.id, "graph": {"role": "linked", "anchor_id": first.id}}
    assert routine_days([alone]) == {second.id: (list(NAMED_WEEKDAYS), False)}


@pytest.mark.parametrize("tool,path,args", [
    ("list_routines", "list", {"weekday": "Friday"}), ("list_routines", "list", {"workspace_id": 1}),
    ("list_routines", "list", {"limit": True}), ("list_routines", "list", {"limit": 51}),
    ("list_routines", "list", {"state": None}), ("get_routine", "get", {"schedule_id": 0}),
    ("get_routine", "get", {"schedule_id": True}), ("get_routine", "get", {}),
    ("get_routine", "get", {"schedule_id": 1, "routine_ref": "a" * 32}),
])
def test_invalid_selectors_share_refusal(agent, browser, tool, path, args):
    token = _token(agent)
    error = call(agent.queued.app, token, tool, args)["error"]
    response = browser.post("/api/owner/web/v1/routines/" + path, json=args)
    assert response.status_code == 400 and response.json["error"] == error
    assert error == {"code": "invalid_input", "retryable": False}


def test_cli_refresh_recovers_only_settled_receipts_with_unchanged_permission(agent, browser):
    app = agent.queued.app
    session = issue(app, browser)
    toggle = "/api/cli-sessions/grants/" + session["grant_ref"] + "/write-access"
    args = _args(_friday(agent))

    def post(path, data):
        return app.test_client().post("/api/owner/v1/" + path, json=data,
                                      headers={"Authorization": "Bearer " + session["access_token"]})

    denied = post("routines/run/preview", args)
    _, read_token = agent_grants.create_grant(db.session, agent.owner, agent.workspace_id)
    db.session.commit()
    mcp = rpc(app, read_token, "tools/call", {"name": "preview_routine_run", "arguments": args})
    assert denied.status_code == 403 and denied.json["error"]["code"] == "scope_denied"
    assert mcp.json["result"]["structuredContent"]["error"] == denied.json["error"]
    assert not agent.queued.world.requests and not JobExecution.query.count()

    assert browser.post(toggle, json={"write_enabled": True}).status_code == 200
    refs = [{"preview_ref": post("routines/run/preview", args).json["data"]["preview_ref"]} for _ in range(2)]
    confirm = {**refs[0], "confirmed": True}
    receipt = post("previews/apply", confirm)
    assert receipt.status_code == 202
    renewed = renew(app, session)
    assert renewed.status_code == 200 and renewed.json["grant_ref"] == session["grant_ref"]
    session = renewed.json
    assert post("previews/get", refs[0]).json == receipt.json
    assert post("previews/apply", confirm).json == receipt.json
    assert post("previews/get", refs[1]).status_code == 404
    assert post("previews/apply", {**refs[1], "confirmed": True}).status_code == 404
    for enabled in (False, True):
        assert browser.post(toggle, json={"write_enabled": enabled}).status_code == 200
    assert post("previews/get", refs[0]).status_code == 404
    assert JobExecution.query.count() == 1 and not agent.queued.world.requests


def test_saved_friday_run_accepts_collaborators_and_rechecks_edit_access(agent, browser, cli):
    app = agent.queued.app
    world = agent.queued.world
    world.owner, world.collaborative = "another-user", True
    token = _token(agent)
    row = _friday(agent)
    args = _args(row)
    with serving(agent.queued.api):
        web = browser.get(f"/api/schedules/{row.id}/run-context")
    assert web.status_code == 200
    preview = call(app, token, "preview_routine_run", args)["data"]
    local = cli("routine", "run", "--routine-ref", args["routine_ref"],
                "--expected-revision", args["expected_revision"])
    assert local["position_mapping"] == preview["position_mapping"]
    assert local["position_mapping"] == web.json["context"]["run_once"]["position_mapping"]
    world.collaborative = False
    decision = {"preview_ref": preview["preview_ref"], "confirmed": True}
    assert not call(app, token, "preview_routine_run", args)["ok"]
    # Confirming an existing review admits locally. The worker checks fresh access before writing.
    assert call(app, token, "apply_preview", decision)["ok"]
    assert _dispatch(agent, JobExecution.query.one().id).state != "succeeded"
    assert not world.requests


def test_only_current_workspace_references_are_usable(agent, browser):
    row = _friday(agent)
    token = _token(agent)
    for kind, wid in [("run", agent.workspace_id), ("routine", agent.workspace_id + 1)]:
        ref = agent_read.make_ref(kind, wid, row.id)
        response = call(agent.queued.app, token, "get_routine", {"routine_ref": ref})
        assert response == call(agent.queued.app, token, "get_routine", {"schedule_id": row.id + 1})
        assert response["error"]["code"] == "not_found"
    for path in ("/api/owner/web/v1/routines/list", "/api/owner/v1/routines/list"):
        assert browser.post(path, json={}, headers={"Authorization": f"Bearer {token}"}).status_code == 401


class Terminal(io.StringIO):
    def isatty(self):
        return True


def test_command_to_worker_and_cross_surface_receipt(agent, browser, cli, monkeypatch):
    app = agent.queued.app
    monkeypatch.setitem(app.extensions, "interactive_queue_limit", MagicMock())
    token = _token(agent)
    row = _friday(agent)
    initial = _args(row)
    world = agent.queued.world
    dates = [STAMPS[k] for k in ("K", "O", "N")]
    world.uris, world.stamps = [X] * 3, list(dates)
    agent.pin(1)
    ref = initial["routine_ref"]
    for change, expected in [(2, "target_verified"), (0, "unchanged_verified")]:
        review = cli("routine", "run", "--routine-ref", ref, "--expected-revision", initial["expected_revision"])
        assert review["occurrence_only"] is bool(change)
        assert bool(review["recovery_warning"]) is bool(change)
        cmd = ("preview", "apply", "--preview-ref", review["preview_ref"])
        with monkeypatch.context() as streams:
            streams.setattr(sys, "stdin", io.StringIO("yes\n"))
            assert cli(*cmd, expected=4)["code"] == "confirmation_required"
            streams.setattr(sys, "stdin", Terminal("y\n"))
            streams.setattr(sys, "stderr", Terminal())
            receipt = cli(*cmd, expected=6)
        assert receipt == cli(*cmd, expected=6)
        run = receipt["run_ref"]
        assert receipt["channel"] == "cli" and receipt["trigger"] == "manual"
        queued = cli("operation", "get", "--run-ref", run, expected=6)
        assert queued["effect"] == "unknown" and queued["routine_detail"] is None
        operation_id = agent_read.parse_ref("run", row.workspace_id, run)
        finished = _dispatch(agent, operation_id)
        assert finished.state == "succeeded"
        _assert_incomplete_proof_is_never_verified(finished, change)
        status = cli("operation", "get", "--run-ref", run)
        assert (status["effect"], status["changed_positions"]) == (expected, change)
        detail = status["routine_detail"]
        assert detail["execution_record"] == "complete"
        (step,) = detail["steps"]
        assert step["step"] == "shuffle" and step["status"] == "complete"
        assert step["resources"][0]["affected_count"] == change
        assert "resource" not in step["resources"][0] and X not in json.dumps(detail)
        assert "routine_detail" not in call(app, token, "get_operation_status", {"run_ref": run})["data"]
        assert status == call(app, token, "get_run", {"run_ref": run})["data"]
        assert status == browser.post("/api/owner/web/v1/operations/get", json={"run_ref": run}).json["data"]
        history = cli("routine", "history", "--routine-ref", ref)
        assert history["items"][0]["run_ref"] == run and history["items"][0]["trigger"] == "manual"
        assert history == call(app, token, "list_routine_history", {"routine_ref": ref})["data"]
        assert cli("routine", "latest")["items"] == [{"routine_ref": ref, "latest": history["items"][0]}]
        activity = cli("activity", "get", "--run-ref", run)
        assert activity["run_ref"] == run and activity["origin"] == "manual"
        assert world.stamps == list(reversed(dates))
        db.session.refresh(row)
        assert _args(row) == initial
    assert len(history["items"]) == 2


def _assert_incomplete_proof_is_never_verified(finished, changed):
    journal = finished.journal

    def check_unproven(altered):
        effect, count, detail = routine_evidence(finished.id, "succeeded", altered)
        assert (effect, count) == ("unknown", None)
        if detail is not None:
            for step in detail.steps:
                assert step.status == "unknown" and not step.counts
                assert all(fact.status == "unknown" and fact.affected_count is None for fact in step.resources)

    for state in ("queued", "running", "compensating"):
        stale = deepcopy(journal)
        stale["result"]["result_detail"]["outcome"] = "partial"
        assert routine_evidence(finished.id, state, stale) == ("unknown", None, None)
    altered = deepcopy(journal)
    altered.pop("boundaries")
    check_unproven(altered)
    if changed:
        for state in ("prepared", "rejected", "dispatched"):
            altered = deepcopy(journal)
            altered["plans"][0]["batches"][0]["state"] = state
            check_unproven(altered)
        for key, value in (("resource", "other"), ("batches", [])):
            altered = deepcopy(journal)
            altered["plans"][0][key] = value
            check_unproven(altered)
    else:
        for key, value in (("track_uris", None), ("track_added_at", []), ("track_added_at", ["?"] * 3)):
            altered = deepcopy(journal)
            result = altered["boundaries"]["accepted"][0]["result"]
            for side in ("before", "after"):
                for view in result[side].values():
                    view[key] = value
            check_unproven(altered)


def test_partial_step_history_is_scoped_to_the_execution_and_redacted():
    raw = {
        "version": 1, "operation": "raid_and_shuffle", "outcome": "partial", "run_state": "finished",
        "execution_id": 16, "execution_record": "unknown", "resource_ids": {"target": "private-id"},
        "steps": [
            {"step": "raid", "status": "complete", "counts": {"tracks_collected": 4, "private": 42},
             "resources": [{"resource": "private-id", "kind": "target", "status": "complete",
                            "affected_count": 4, "dispatched": True, "track_uris": ["private-track"]}],
             "bookkeeping": [{"kind": "pending_stage", "status": "complete", "resource": "private-id",
                              "affected_count": 4}]},
            {"step": "shuffle", "status": "failed", "error": "private message"},
        ],
    }
    journal = {"result": {"result_detail": raw}}
    effect, count, detail = routine_evidence(16, "needs_attention", journal)
    assert (effect, count) == ("partial_known", None)
    assert [(s.step, s.status) for s in detail.steps] == [("raid", "complete"), ("shuffle", "failed")]
    assert detail.steps[0].bookkeeping[0].affected_count == 4
    assert "private" not in detail.model_dump_json()
    assert routine_evidence(17, "needs_attention", journal) == ("unknown", None, None)
    assert routine_evidence(16, "succeeded", {}) == ("unknown", None, None)
    journal["plans"] = [{"resource": "private-id", "batches": [{"state": "dispatched"}]}]
    effect, count, detail = routine_evidence(16, "needs_attention", journal)
    assert (effect, count) == ("unknown", None)
    assert detail.steps[0].status == "unknown" and detail.steps[0].counts == []
    assert detail.steps[0].resources[0].affected_count is None
    assert detail.steps[0].bookkeeping[0].affected_count is None
    raw["run_state"] = "running"
    assert routine_evidence(16, "succeeded", journal) == ("unknown", None, None)


def test_long_playlist_range_is_one_reviewed_write_across_all_surfaces(agent, browser, cli, monkeypatch):
    """A small sorted tail can move in one request even when the playlist has a thousand tracks."""
    from tests.routes.test_agent_routine_run import _browser

    app = agent.queued.app
    monkeypatch.setitem(app.extensions, "interactive_queue_limit", MagicMock())
    row = _friday(agent)
    before = _args(row)
    token = _token(agent)
    world = agent.queued.world
    world.uris[:] = [f"spotify:track:{index:022d}" for index in range(1_000)]
    world.uris[950] = world.uris[0]  # A differently dated copy crosses its original.
    world.stamps[:] = [STAMPS["O"]] * 950 + [STAMPS["N"]] * 50
    baseline = world.rows()
    command = cli("routine", "run", "--routine-ref", before["routine_ref"],
                  "--expected-revision", before["expected_revision"])
    preview = call(app, token, "preview_routine_run", before)["data"]
    web = _browser(agent)
    with serving(agent.queued.api):
        review = web.get(f"/api/schedules/{row.id}/run-context").json["context"]
    assert command["move_count"] == 1
    for field in ("move_count", "position_mapping", "track_count", "revision", "changes_schedule"):
        assert command[field] == preview[field] == review["run_once"][field]
    assert command["position_mapping"] == [*range(951, 1_001), *range(1, 951)]
    assert not world.requests
    receipt = call(app, token, "apply_preview", {"preview_ref": preview["preview_ref"], "confirmed": True})["data"]
    run = receipt["run_ref"]
    assert cli("operation", "get", "--run-ref", run, expected=6)["state"] == "queued"
    done = _dispatch(agent, agent_read.parse_ref("run", row.workspace_id, run))
    assert done.state == "succeeded"
    assert world.requests == [("PUT", {"range_start": 950, "insert_before": 0, "range_length": 50,
                                       "snapshot_id": "1"})]
    assert world.rows() == baseline[950:] + baseline[:950]
    result = cli("operation", "get", "--run-ref", run)
    assert result == call(app, token, "get_run", {"run_ref": run})["data"]
    assert result == browser.post("/api/owner/web/v1/operations/get", json={"run_ref": run}).json["data"]
    assert (result["effect"], result["changed_positions"]) == ("target_verified", 1_000)
    db.session.refresh(row)
    assert _args(row) == before
