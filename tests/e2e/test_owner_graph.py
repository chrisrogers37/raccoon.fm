"""Activate a shared graph, inject one timer slot and observe each node through the live worker."""

from datetime import datetime, timedelta, timezone

from tests.e2e.owner_clients import SURFACES
from tests.e2e.test_activity_incident_journey import database as database
from tests.e2e.test_activity_incident_journey import eventually, run
from tests.e2e.test_agent_writes import TARGET
from tests.e2e.test_live_operation_outcomes import _collection, _registration
from tests.e2e.test_owner_schedules import BASE
from tests.e2e.test_queued_routine_operations import _executions
from tests.routes.test_owner_authoring import GRAPH


@SURFACES
def test_graph(alice, fake, owner, surface, database, record_property):
    _collection(alice)
    alice.ok("put", f"/playlist/{TARGET}/raid-link", json={"drip_enabled": True, "drip_count": 4})
    before, existing = fake.uris(TARGET), _executions()
    web = surface == "web"
    due = (datetime.now(timezone.utc) + timedelta(hours=3)).replace(second=0, microsecond=0)
    trigger = {"kind": "daily", "time": due.strftime("%H:%M"), "timezone": "UTC"}
    graph = {**GRAPH, "trigger": trigger}
    plan = (alice.ok("post", "/routines/draft", json=graph)["routine"] if web
            else owner("graph draft", **graph))
    assert plan["safety"]["draft_only"] and plan["execution"]["support"] == "supported"
    assert not alice.ok("get", "/routines")["routines"]
    record_property("owner.R16", "verified_result")
    if web:
        proposal = {"routine": graph}
        review = alice.ok("post", BASE + "/graph/review", json=proposal)
        assert any("Date Added" in msg for msg in review["preview"]["consequences"])
        decision = {"proposal": proposal, "approval": review["approval"], "confirmed": True}
        assert not alice.ok("get", "/routines")["routines"]
        receipt = alice.ok("post", BASE + "/graph/activate", json=decision)
        assert alice.ok("post", BASE + "/graph/activate", json=decision) == receipt
    else:
        preview = owner("playlist configure", playlist_ref=owner.playlist(TARGET), routine=graph)
        assert not preview["spotify_write_now"] and not alice.ok("get", "/routines")["routines"]
        assert any("Date Added" in msg for msg in preview["consequences"])
        receipt = owner.apply(preview)
    assert receipt["routines"] == 3 and receipt["status"] == "activated"
    assert _executions() == existing and fake.uris(TARGET) == before
    record_property("owner.R17", "verified_result")

    def read(action):
        args = {"graph_ref": receipt["graph_ref"]}
        if web:
            return alice.ok("post", "/owner/web/v1/graphs/" + action, json=args)["data"]
        return owner("graph " + action, **args)

    detail = read("get")
    assert detail["manual_scope"] == "anchor_only" and detail["blocked_reason"] is None
    assert [(m["node_id"], m["depends_on"], m["anchor"]) for m in detail["members"]] == [
        (1, [], True), (2, [1], False), (3, [2], False),
    ]
    rows = alice.ok("get", "/routines")["routines"]
    anchor, = [r["schedule_id"] for r in rows if r["schedule"]["job_type"] == "raid"]
    assert len(rows) == 3 and _registration(anchor)
    assert read("history")["items"] == []
    record_property("owner.R18", "verified_result")

    assert run(alice, database, anchor, due)["state"] == "succeeded"

    def settled():
        items = read("history")["items"]
        return items if items and items[0]["state"] != "running" else None

    slot, = eventually(settled)
    assert slot["state"] == "succeeded", slot
    assert datetime.fromisoformat(slot["scheduled_for"]) == due
    assert [n["state"] for n in slot["nodes"]] == ["succeeded"] * 3
    assert len({n["run_ref"] for n in slot["nodes"] if n["run_ref"]}) == 3
    assert len(_executions().keys() - existing.keys()) == 3 and len(fake.uris(TARGET)) == len(before) + 4
    record_property("owner.R19", "verified_result")
