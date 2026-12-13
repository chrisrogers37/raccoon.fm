"""The optional draft-only ``draft_routine`` and ``draft_routine_graph`` MCP tools.

One availability policy lists and runs both; neither writes, and history is owner-only.
"""

import json
import runpy
from unittest.mock import patch

import jsonschema
import pytest

from shuffify.models.agent_grant import AgentHistory
from shuffify.models.db import ActivityLog, JobExecution, RoutineActivationReceipt, Schedule
from shuffify.services import agent_read, routine_draft, routine_graph
from shuffify.spotify.exceptions import SpotifyForbiddenError
from tests.paths import api_path
from tests.playlist_setup_fixtures import SetupSpotify, add_link, add_source
from tests.routes.test_agent_connections import BASE as CONNECTIONS
from tests.routes.test_agent_connections import create
from tests.routes.test_mcp_read_tools import (
    call,
    owner_token,
    rpc,
)
from tests.workspaces import workspace_of

ORIGIN = "https://raccoon.example.test"
BASE = "/playlist/target/routines"
READ_TOOLS = ["get_setup_status", "list_recent_activity", "get_operation_status"]
DRAFT_TOOLS = ["draft_routine", "draft_routine_graph"]
SHUFFLE = {"action": "shuffle"}
FRIDAY = {
    "trigger": {"kind": "weekly", "weekday": "fri", "time": "08:00", "timezone": "America/New_York"},
    "steps": [{"action": "collect"}, {"action": "add", "count": 3}, {"action": "shuffle"}],
}


DIAMOND = {"trigger": FRIDAY["trigger"], "nodes": [
    {"id": 1, "depends_on": [], "steps": [{"action": "collect"}, {"action": "add", "count": 3}]},
    {"id": 2, "depends_on": [1], "steps": [SHUFFLE]},
    {"id": 3, "depends_on": [1], "steps": [{"action": "add", "count": 2}]},
    {"id": 4, "depends_on": [2, 3], "steps": [SHUFFLE]},
]}


@pytest.fixture
def mcp_app(db_app):
    db_app.config["AGENT_ACCESS_ENABLED"] = True
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    return db_app


@pytest.fixture
def drafts_app(mcp_app):
    mcp_app.config["AGENT_ROUTINE_DRAFTS_ENABLED"] = True
    return mcp_app


def tool_names(app, token):
    return [tool["name"] for tool in rpc(app, token, "tools/list").json["result"]["tools"]]


def write_counts():
    return tuple(model.query.count() for model in (Schedule, ActivityLog, JobExecution, RoutineActivationReceipt))


def test_default_is_off_and_listing_instructions_and_calls_are_unchanged(mcp_app):
    assert mcp_app.config["AGENT_ROUTINE_DRAFTS_ENABLED"] is False
    _, _, token = owner_token(mcp_app)
    assert tool_names(mcp_app, token) == READ_TOOLS
    initialized = rpc(mcp_app, token, "initialize", {"protocolVersion": "2025-06-18"}).json["result"]
    assert initialized["instructions"] == "Read-only access to one Raccoon workspace's setup and recent activity."
    for name, arguments in (("draft_routine", FRIDAY), ("draft_routine_graph", DIAMOND)):
        refused = rpc(mcp_app, token, "tools/call", {"name": name, "arguments": arguments})
        assert refused.status_code == 200
        assert refused.json["error"] == {"code": -32602, "message": "Unknown tool or invalid params."}
    with mcp_app.app_context():
        assert AgentHistory.query.filter_by(kind="call").count() == 0


@pytest.mark.parametrize("value", ["true ", "True", "1", "yes", "TRUE"])
def test_only_exact_env_true_turns_it_on(monkeypatch, value):
    def configured():  # a fresh module namespace; the shared imported config is left alone
        return runpy.run_module("config")["Config"].AGENT_ROUTINE_DRAFTS_ENABLED

    monkeypatch.setenv("AGENT_ROUTINE_DRAFTS_ENABLED", value)
    assert configured() is False
    monkeypatch.setenv("AGENT_ROUTINE_DRAFTS_ENABLED", "true")
    assert configured() is True
    monkeypatch.delenv("AGENT_ROUTINE_DRAFTS_ENABLED")
    assert configured() is False


def test_a_proposal_alone_is_not_a_verified_workspace_read(drafts_app):
    client, _, token = owner_token(drafts_app)
    for name, arguments in (("draft_routine", FRIDAY), ("draft_routine_graph", DIAMOND)):
        assert call(drafts_app, token, name, arguments)["data"]["status"] == "draft"
        assert client.get("/api/agent-connections").json["grants"][0]["verified_read_at"] is None
    assert call(drafts_app, token, "get_setup_status")["ok"]
    assert client.get("/api/agent-connections").json["grants"][0]["verified_read_at"]


@pytest.mark.parametrize("name,arguments", [("draft_routine", FRIDAY), ("draft_routine_graph", DIAMOND)])
@pytest.mark.parametrize("action", ["rotate", "revoke"])
def test_draft_rechecks_access_before_returning_or_recording(drafts_app, name, arguments, action):
    client, _, token = owner_token(drafts_app)
    ref = client.get(CONNECTIONS).json["grants"][0]["ref"]
    run_tool = agent_read.run_tool

    def retire_after_drafting(*args):
        result = run_tool(*args)
        assert client.post(f"{CONNECTIONS}/grants/{ref}/{action}", json={}).status_code == 200
        return result

    with patch.object(agent_read, "run_tool", side_effect=retire_after_drafting):
        response = rpc(drafts_app, token, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 401
    assert response.json["error_code"] == "unauthorized"
    with drafts_app.app_context():
        assert not AgentHistory.query.filter_by(kind="call").count()


def test_listing_publishes_the_shared_schemas_and_safe_annotations(drafts_app):
    _, _, token = owner_token(drafts_app)
    tools = rpc(drafts_app, token, "tools/list").json["result"]["tools"]
    assert [tool["name"] for tool in tools] == [*READ_TOOLS, *DRAFT_TOOLS]
    for definition in tools:
        assert definition["inputSchema"]["type"] == definition["outputSchema"]["type"] == "object"
    tool = tools[-2]
    assert tool["inputSchema"] == routine_draft.INPUT_SCHEMA
    assert tool["outputSchema"]["oneOf"][0]["properties"]["data"] == routine_draft.OUTPUT_SCHEMA
    assert tool["outputSchema"]["oneOf"][0]["properties"]["ok"] == {"const": True}
    assert tool["annotations"] == {
        "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False,
    }
    instructions = rpc(drafts_app, token, "initialize", {}).json["result"]["instructions"]
    for phrase in ("exactly", "order", "missing", "unverified", "never say a routine was created"):
        assert phrase in instructions.lower()
    json.dumps(tools)
    graph = tools[-1]
    assert graph["inputSchema"] == routine_graph.INPUT_SCHEMA
    assert graph["outputSchema"]["oneOf"][0]["properties"]["data"] == routine_graph.OUTPUT_SCHEMA
    assert graph["annotations"] == tool["annotations"]
    for published in (graph["inputSchema"], graph["outputSchema"]):
        jsonschema.Draft202012Validator.check_schema(published)
    assert graph["inputSchema"]["additionalProperties"] is False
    for phrase in ("local integer", "not database ids", "same run", "cycle", "explicit schedule", "depends_on",
                   "ordered steps", "invent", "empty depends_on", "maximum", "unsupported", "out of the"):
        assert phrase in instructions.lower() + graph["description"].lower()
    assert "joins on saved routines are unsupported" in instructions.lower()
    assert "older tracks" in instructions and "clocks go back" in instructions
    assert "never invent ids" not in instructions.lower()
    assert "sentinel" not in json.dumps(tools).lower() and "spotify" in graph["description"].lower()


def test_published_schemas_validate_the_diamond_request_and_its_result(drafts_app):
    _, _, token = owner_token(drafts_app)
    graph = rpc(drafts_app, token, "tools/list").json["result"]["tools"][-1]
    jsonschema.validate(DIAMOND, graph["inputSchema"])
    result = call(drafts_app, token, "draft_routine_graph", DIAMOND)
    jsonschema.validate(result, graph["outputSchema"])
    for bad in ({**DIAMOND, "extra": 1}, {"trigger": DIAMOND["trigger"]}):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, graph["inputSchema"])


def test_four_node_diamond_is_drafted_through_mcp_with_all_parents_and_no_writes(drafts_app):
    _, _, token = owner_token(drafts_app)
    before = write_counts()
    with patch("shuffify.routes.require_auth") as spotify:
        result = call(drafts_app, token, "draft_routine_graph", DIAMOND)
    assert not spotify.called and result["ok"] is True
    data = result["data"]
    assert data == routine_graph.draft_routine_graph(DIAMOND)
    assert [(n["id"], n["depends_on"]) for n in data["nodes"]] == [(1, []), (2, [1]), (3, [1]), (4, [2, 3])]
    assert data["nodes"][0]["steps"][0]["runs_after"] == "trigger"
    assert data["nodes"][3]["steps"][0]["runs_after"] == "all_upstream_nodes_verified_success"
    assert data["release_rule"] == "all_upstream_nodes_verified_success_in_same_run"
    assert data["trigger"]["schedule_value"] == "0 8 * * fri"
    assert data["safety"] == {
        "draft_only": True, "activated": False, "writes": False,
        "prerequisites_verified": False, "activation_available": False,
    }
    assert data["execution"] == {
        "support": "requires_additional_execution_support", "reasons": ["graph_needs_execution_support"],
    }
    assert write_counts() == before


def test_a_node_may_have_several_parents_and_a_cycle_is_refused(drafts_app):
    _, _, token = owner_token(drafts_app)
    fan_in = {"trigger": FRIDAY["trigger"], "nodes": [
        {"id": 1, "depends_on": [], "steps": [SHUFFLE]},
        {"id": 2, "depends_on": [], "steps": [SHUFFLE]},
        {"id": 3, "depends_on": [], "steps": [SHUFFLE]},
        {"id": 4, "depends_on": [3, 1, 2], "steps": [SHUFFLE]},
    ]}
    data = call(drafts_app, token, "draft_routine_graph", fan_in)["data"]
    assert data["nodes"][-1]["depends_on"] == [1, 2, 3]
    cycle = {"trigger": FRIDAY["trigger"], "nodes": [
        {"id": 1, "depends_on": [2], "steps": [SHUFFLE]}, {"id": 2, "depends_on": [1], "steps": [SHUFFLE]},
    ]}
    refused = call(drafts_app, token, "draft_routine_graph", cycle)
    assert refused == {"ok": False, "error": {"code": "invalid_input", "retryable": False}}
    malformed = {**cycle, "nodes": [{"id": 1, "depends_on": [[2]], "steps": [SHUFFLE]}, cycle["nodes"][1]]}
    assert call(drafts_app, token, "draft_routine_graph", malformed)["error"]["code"] == "invalid_input"


def test_graph_input_size_is_bounded_and_the_largest_graph_fits(drafts_app):
    _, _, token = owner_token(drafts_app)
    steps = [{"action": "collect"}, {"action": "add", "count": 5}, {"action": "shuffle"}]
    nodes = [{"id": n, "depends_on": list(range(1, n)) if n > 1 else [], "steps": steps} for n in range(1, 13)]
    largest = {"trigger": FRIDAY["trigger"], "nodes": nodes}
    assert len(json.dumps(largest, separators=(",", ":"))) < agent_read.MAX_INPUT_BYTES
    assert call(drafts_app, token, "draft_routine_graph", largest)["ok"] is True
    too_big = {"trigger": FRIDAY["trigger"], "nodes": nodes[:2], "pad": "x" * agent_read.MAX_INPUT_BYTES}
    assert call(drafts_app, token, "draft_routine_graph", too_big)["error"]["code"] == "invalid_input"
    assert call(drafts_app, token, "draft_routine_graph", {**largest, "nodes": nodes + [nodes[0]]})["ok"] is False


def test_friday_three_step_draft_is_exact_unsupported_and_writes_nothing(drafts_app):
    client, workspace_id, token = owner_token(drafts_app)
    before = write_counts()
    with patch("shuffify.routes.require_auth") as spotify:
        result = call(drafts_app, token, "draft_routine", FRIDAY)
    assert not spotify.called
    assert result["ok"] is True
    data = result["data"]
    assert data == routine_draft.draft_routine(FRIDAY)
    assert data["trigger"]["schedule_value"] == "0 8 * * fri"
    assert [(s["action"], s["position"]) for s in data["steps"]] == [("collect", 1), ("add", 2), ("shuffle", 3)]
    assert data["steps"][1]["count"] == 3
    assert data["steps"][1]["effect"]["count_is"] == "maximum"
    assert data["steps"][1]["effect"]["removes_selected_from_collection"] is True
    assert data["steps"][0]["effect"]["adds_to_target"] is False
    assert data["execution"] == {
        "support": "requires_additional_execution_support", "job_type": None,
        "reasons": ["step_combination_needs_execution_support"],
    }
    assert data["safety"] == {
        "draft_only": True, "activated": False, "writes": False,
        "prerequisites_verified": False, "activation_available": False,
    }
    assert write_counts() == before
    with pytest.raises(routine_draft.InvalidRoutineDraft):  # never converted to a partial routine
        routine_draft.routine_definition(FRIDAY)


def test_collect_review_needs_no_link_but_any_linked_collection_must_be_accessible(drafts_app, auth_client):
    _, token = create(auth_client)
    collect = {"trigger": FRIDAY["trigger"], "steps": [{"action": "collect"}]}
    data = call(drafts_app, token, "draft_routine", collect)["data"]
    assert "check_existing_linked_collection" in data["prerequisites"]
    assert "check_linked_collection" not in data["prerequisites"]
    request = {"request_key": "collect", "definition": routine_draft.routine_definition(collect)}
    workspace = workspace_of("user123")
    add_source(workspace, query="late night jazz")
    api = SetupSpotify()
    with patch("shuffify.routes.require_auth", return_value=api):
        assert auth_client.post(api_path(f"{BASE}/review"), json=request).status_code == 200
        add_link(workspace, "col1")
        assert auth_client.post(api_path(f"{BASE}/review"), json=request).status_code == 200
        api.read_failures["col1"] = SpotifyForbiddenError("fixture")
        denied = auth_client.post(api_path(f"{BASE}/review"), json=request)
        assert (denied.status_code, denied.json["message"]) == (422, "The linked collection cannot be edited.")


def test_after_success_is_drafted_but_needs_execution_support(drafts_app):
    _, _, token = owner_token(drafts_app)
    data = call(drafts_app, token, "draft_routine", {
        "trigger": {"kind": "after_success"}, "steps": [{"action": "shuffle"}],
    })["data"]
    assert data["trigger"] == {"kind": "after_success"}
    assert data["steps"][0]["runs_after"] == "prerequisite_routine_success"
    assert "select_prerequisite_routine" in data["prerequisites"]
    assert data["execution"]["support"] == "requires_additional_execution_support"
    assert data["execution"]["reasons"] == ["trigger_needs_execution_support"]


@pytest.mark.parametrize("arguments", [
    {},
    {"trigger": FRIDAY["trigger"]},
    {**FRIDAY, "extra": 1},
    {**FRIDAY, "steps": []},
    {**FRIDAY, "steps": [{"action": "shuffle"}, {"action": "collect"}]},
    {**FRIDAY, "steps": [{"action": "add", "count": 0}]},
    {**FRIDAY, "steps": [{"action": "add", "count": True}]},
    {**FRIDAY, "steps": [{"action": "shuffle", "name": "Sentinel Playlist Name"}]},
    {**FRIDAY, "trigger": {**FRIDAY["trigger"], "timezone": "EST"}},
    {**FRIDAY, "trigger": {**FRIDAY["trigger"], "time": "8:00"}},
    {**FRIDAY, "trigger": {**FRIDAY["trigger"], "weekday": "friday"}},
    {**FRIDAY, "steps": [{"action": "shuffle", "pad": "x" * 5000}]},
])
def test_invalid_arguments_are_invalid_input_with_a_fixed_envelope(drafts_app, arguments):
    _, _, token = owner_token(drafts_app)
    result = call(drafts_app, token, "draft_routine", arguments)
    assert result == {"ok": False, "error": {"code": "invalid_input", "retryable": False}}
    wrong_shape = rpc(drafts_app, token, "tools/call", {"name": "draft_routine", "arguments": []})
    assert wrong_shape.json["error"]["code"] == -32602


def test_history_records_only_the_tool_and_result_class_for_the_owner(drafts_app):
    client, workspace_id, token = owner_token(drafts_app)
    grant_ref = client.get(CONNECTIONS).json["grants"][0]["ref"]
    call(drafts_app, token, "draft_routine", FRIDAY)
    call(drafts_app, token, "draft_routine", {"trigger": {"kind": "weekly", "timezone": "Sentinel Playlist Name"}})
    call(drafts_app, token, "draft_routine_graph", DIAMOND)
    call(drafts_app, token, "draft_routine_graph", {"trigger": DIAMOND["trigger"], "nodes": [
        {"id": 1, "depends_on": [2], "steps": [{"action": "shuffle", "name": "Sentinel Playlist Name"}]}]})
    with drafts_app.app_context():
        rows = AgentHistory.query.filter_by(kind="call").order_by(AgentHistory.id).all()
        assert [(r.tool, r.result_class, r.run_ref) for r in rows] == [
            ("draft_routine", "ok", None), ("draft_routine", "invalid_input", None),
            ("draft_routine_graph", "ok", None), ("draft_routine_graph", "invalid_input", None),
        ]
        # A random grant reference can itself contain text like "fri". Compare it exactly.
        assert all((row.workspace_id, row.grant_ref) == (workspace_id, grant_ref) for row in rows)
    history = client.get("/api/agent-connections/history").json["items"]
    assert [(i["tool"], i["result_class"]) for i in history if i["kind"] == "call"] == [
        ("draft_routine_graph", "invalid_input"), ("draft_routine_graph", "ok"),
        ("draft_routine", "invalid_input"), ("draft_routine", "ok"),
    ]


def test_one_policy_closes_listing_and_calling_with_the_connector_and_pilot_boundaries(drafts_app):
    _, workspace_id, token = owner_token(drafts_app)
    drafts_app.config["AGENT_ACCESS_WORKSPACE_IDS"] = frozenset({workspace_id})
    assert tool_names(drafts_app, token)[-2:] == DRAFT_TOOLS
    drafts_app.config["AGENT_ACCESS_WORKSPACE_IDS"] = frozenset()
    assert rpc(drafts_app, token, "tools/list").status_code == 401
    for name, arguments in (("draft_routine", FRIDAY), ("draft_routine_graph", DIAMOND)):
        assert rpc(drafts_app, token, "tools/call", {"name": name, "arguments": arguments}).status_code == 401
    drafts_app.config["AGENT_ACCESS_WORKSPACE_IDS"] = None
    drafts_app.config["AGENT_ROUTINE_DRAFTS_ENABLED"] = "true"  # not strictly True
    assert tool_names(drafts_app, token) == READ_TOOLS
    drafts_app.config["AGENT_ROUTINE_DRAFTS_ENABLED"] = True
    drafts_app.config["AGENT_ACCESS_ENABLED"] = False
    assert rpc(drafts_app, token, "tools/list").status_code == 404
    with drafts_app.app_context():
        context = type("Context", (), {"workspace_id": workspace_id})()
        assert agent_read.routine_drafts_open(context) is False
        with pytest.raises(agent_read.ToolError) as refused:
            agent_read.run_tool("draft_routine", context, FRIDAY)
        assert refused.value.code == "not_found"
        with pytest.raises(agent_read.ToolError) as refused_graph:
            agent_read.run_tool("draft_routine_graph", context, DIAMOND)
        assert refused_graph.value.code == "not_found"


@pytest.fixture
def api():
    return SetupSpotify()


def test_a_supported_weekly_draft_flows_through_the_shared_definition_into_web_review(drafts_app, auth_client, api):
    _, _, token = owner_token(drafts_app)
    arguments = {
        "trigger": {"kind": "weekly", "weekday": "fri", "time": "08:00", "timezone": "America/New_York"},
        "steps": [{"action": "shuffle"}],
    }
    drafted = call(drafts_app, token, "draft_routine", arguments)["data"]
    assert drafted["execution"] == {"support": "supported", "job_type": "shuffle", "reasons": []}
    definition = routine_draft.routine_definition(arguments)
    before = write_counts()
    with patch("shuffify.routes.require_auth", return_value=api):
        review = auth_client.post(api_path(f"{BASE}/review"), json={
            "request_key": "draft-weekly", "definition": definition,
        })
    assert review.status_code == 200, review.get_json()
    body = review.get_json()
    assert body["definition"]["schedule_value"] == drafted["trigger"]["schedule_value"] == "0 8 * * fri"
    assert Schedule.query.count() == 0 and write_counts() == before
    assert api.writes == []


def test_a_collect_and_add_draft_reviews_with_a_prepared_source_and_collection(drafts_app, auth_client, api):
    _, _, token = owner_token(drafts_app)
    arguments = {
        "trigger": {"kind": "daily", "time": "07:30", "timezone": "UTC"},
        "steps": [{"action": "collect"}, {"action": "add", "count": 2}],
    }
    drafted = call(drafts_app, token, "draft_routine", arguments)["data"]
    assert drafted["execution"]["job_type"] == "raid_and_drip"
    workspace = workspace_of("user123")
    add_source(workspace, "ext1")
    add_link(workspace, enabled=True)
    definition = routine_draft.routine_definition(arguments)
    with patch("shuffify.routes.require_auth", return_value=api):
        review = auth_client.post(api_path(f"{BASE}/review"), json={
            "request_key": "draft-pair", "definition": definition,
        })
    assert review.status_code == 200, review.get_json()
    assert review.get_json()["definition"]["schedule_value"] == "30 7 * * *"
    assert Schedule.query.count() == 0 and api.writes == []
