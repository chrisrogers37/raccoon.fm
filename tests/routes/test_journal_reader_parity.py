"""The same saved routine remains observable across a mixed storage rollout."""

import json
from copy import deepcopy
from unittest.mock import MagicMock

from shuffify.models.db import JobExecution, db
from shuffify.models.journal_storage import ARRAY_REF, ARRAY_TABLE
from shuffify.services.agent_read import make_ref
from tests.routes.test_agent_routine_run import _admit, _args, _dispatch, _friday
from tests.routes.test_agent_routine_run import worker as worker
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import _token
from tests.routes.test_owner_routines import browser as browser
from tests.routes.test_owner_routines import cli as cli
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued


def test_encoded_run_keeps_the_same_verified_effect_history_activity_and_replay(agent, browser, cli, monkeypatch):
    app = agent.queued.app
    monkeypatch.setitem(app.extensions, "interactive_queue_limit", MagicMock())
    token, row = _token(agent), _friday(agent)
    routine_ref = _args(row)["routine_ref"]
    agent.pin(1)
    preview, operation_id = _admit(agent, token, row)
    original = _dispatch(agent, operation_id)
    run = make_ref("run", agent.workspace_id, operation_id)
    assert original.state == "succeeded"
    _, second = _admit(agent, token, row)
    assert _dispatch(agent, second).state == "succeeded"
    writes = list(agent.queued.world.requests)

    def projections():
        status = cli("operation", "get", "--run-ref", run)
        assert status["effect"] == "target_verified"
        assert status == call(app, token, "get_run", {"run_ref": run})["data"]
        assert status == browser.post("/api/owner/web/v1/operations/get", json={"run_ref": run}).json["data"]
        activity = cli("activity", "get", "--run-ref", run)
        assert activity["origin"] == "manual"
        history = cli("routine", "history", "--routine-ref", routine_ref)
        assert history == call(app, token, "list_routine_history", {"routine_ref": routine_ref})["data"]
        assert len(history["items"]) == 2
        feed = browser.get("/api/activity/feed?origin=manual&limit=1").json
        assert feed["next_cursor"]
        older = browser.get("/api/activity/feed", query_string={
            "origin": "manual", "limit": 1, "cursor": feed["next_cursor"],
        }).json
        return status, activity, history, feed["entries"], older["entries"]

    expected = projections()
    stored = deepcopy(original.journal)
    assert stored["version"] == 1 and ARRAY_TABLE not in stored
    plan = stored["plans"][0]
    baseline = stored["resources"][plan["resource"]]["baseline"]
    assert baseline["track_uris"] == plan["baseline"]["track_uris"]
    stored["version"] = 2
    stored[ARRAY_TABLE] = [baseline["track_uris"]]
    for target in (baseline, plan["baseline"]):
        target["track_uris"] = {ARRAY_REF: 0}
    db.session.get(JobExecution, operation_id).journal = stored
    db.session.commit()
    assert agent.queued.repository.get(operation_id).journal == original.journal
    assert projections() == expected
    assert ARRAY_REF not in json.dumps(expected)
    replay = call(app, token, "apply_preview", {"preview_ref": preview["preview_ref"], "confirmed": True})
    assert replay["data"]["run_ref"] == run and agent.queued.world.requests == writes
