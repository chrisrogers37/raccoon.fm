"""Authoring, durable activation lookup and registration across the owner surfaces."""

from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from tests.e2e.owner_clients import SURFACES
from tests.e2e.test_agent_writes import TARGET
from tests.e2e.test_live_operation_outcomes import _registration
from tests.e2e.test_queued_routine_operations import _executions
from tests.routine_flow import set_routine_enabled

BASE = f"/playlist/{TARGET}/routines"


def weekly():
    zone = "America/New_York"
    hour = (datetime.now(ZoneInfo(zone)).hour + 6) % 24
    return {"kind": "weekly", "weekday": "fri", "time": f"{hour:02}:00", "timezone": zone}


def activate(alice, definition, **choices):
    key = str(uuid4())
    body = {"request_key": key, "definition": definition, **choices}
    review = alice.ok("post", BASE + "/review", json=body)
    if definition.get("algorithm_name") == "NewestFirstShuffle":
        exact = definition["algorithm_params"]["jitter"] == 1
        assert any("Date Added" in warning and "100 tracks" in warning for warning in review["warnings"]) == exact
    accepted = alice.ok("post", BASE + "/activate", json={
        **body, "definition": review["definition"], "intent": review["intent"],
        "dependency_revision": review["dependency_revision"],
    })
    return accepted["schedule"]["id"], key


def selected(owner, sid):
    row = owner("routine get", schedule_id=sid)
    return {"routine_ref": row["routine_ref"], "expected_revision": row["revision"]}


@SURFACES
def test_schedule_lifecycle(alice, fake, owner, surface, record_property):
    before = fake.uris(TARGET)
    timing = weekly()
    draft = {"trigger": timing, "steps": [{"action": "shuffle", "method": "newest_first"}]}
    web = surface == "web"
    plan = (alice.ok("post", "/routines/draft", json=draft)["routine"] if web
            else owner("routine draft", **draft))
    assert plan["safety"]["draft_only"] and not plan["safety"]["activated"]
    assert plan["execution"]["job_type"] == "shuffle" and not alice.ok("get", "/routines")["routines"]
    record_property("owner.R09", "verified_result")

    definition = {"timing": timing, "job_type": "shuffle", "algorithm_name": "NewestFirstShuffle",
                  "algorithm_params": {"jitter": 1}}
    if web:
        sid, key = activate(alice, definition, create_another=True, desired_enabled=True)

        def receipt():
            return alice.ok("get", BASE + "/activation-receipt?request_key=" + key)
    else:
        review = owner("routine create", playlist_ref=owner.playlist(TARGET), **definition)
        assert review["desired_enabled"] and not review["runs_now"]
        assert "Date Added" in review["date_warning"] and "100 tracks" in review["date_warning"]
        accepted = owner.apply(review)
        sid = accepted["schedule_id"]
        assert owner("preview get", preview_ref=review["preview_ref"]) == accepted

        def receipt():
            return owner("routine receipt", preview_ref=review["preview_ref"])

    assert receipt()["status"] == "accepted_current"
    row, = alice.ok("get", "/routines")["routines"]
    assert row["schedule_id"] == sid and row["schedule"]["is_enabled"] and _registration(sid)
    assert row["definition"]["algorithm_params"] == {"jitter": 1}
    record_property("owner.R10", "verified_result")
    if web:
        edited, _ = activate(alice, {**definition, "algorithm_params": {"jitter": 2}},
                             schedule_id=sid, expected_revision=row["schedule_revision"], desired_enabled=True)
        assert edited == sid
    else:
        changes = owner("routine edit", **selected(owner, sid), algorithm_params={"jitter": 2})
        assert "date_warning" not in changes
        owner.apply(changes)
    edited, = alice.ok("get", "/routines")["routines"]
    assert edited["schedule_revision"] != row["schedule_revision"]
    assert edited["definition"] == {**row["definition"], "algorithm_params": {"jitter": 2}}
    record_property("owner.R11", "verified_result")
    for enabled in (False, True):
        if web:
            set_routine_enabled(alice, sid, enabled)
        else:
            owner.apply(owner("routine set-state", **selected(owner, sid), desired_enabled=enabled))
        assert (_registration(sid) is not None) is enabled
        assert alice.ok("get", "/routines")["routines"][0]["schedule"]["is_enabled"] is enabled
    record_property("owner.R13", "verified_result")
    if web:
        alice.delete_routine(sid)
    else:
        owner.apply(owner("routine delete", **selected(owner, sid)))
    assert not alice.ok("get", "/routines")["routines"] and _registration(sid) is None
    assert receipt()["status"] == "accepted_deleted"
    assert fake.uris(TARGET) == before and not _executions()
    record_property("owner.R14", "verified_result")
    record_property("owner.R15", "verified_result")


@SURFACES
def test_starter(alice, fake, owner, surface, record_property):
    from datetime import timedelta, timezone

    web = surface == "web"
    before = fake.uris(TARGET)
    if web:
        offer = alice.ok("get", "/routines/starter/eligibility?surface=library")
        assert offer["status"] == "eligible"
        assert alice.ok("get", BASE + "/starter-preview")["example"]["after"]
        visit = alice.ok("post", "/routines/starter/visit",
                         json={"surface": "library", "assertion": offer["assertion"]})
    else:
        ref = owner.playlist(TARGET)
        offer = owner("starter get", surface="library")
        assert offer["status"] == "eligible"
        example = owner("starter get", surface="library", playlist_ref=ref)["example"]
        assert example["can_create"] and example["sampled_source_positions"]
        args = {"surface": "library", "visit_ref": offer["visit_ref"]}
        visit = owner("starter visit", **args)
        assert owner("starter visit", **args) == visit
    assert visit["eligible_at"] and not alice.ok("get", "/routines")["routines"]
    record_property("owner.R21", "verified_result")
    due = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
    timing = {"kind": "daily", "time": due.strftime("%H:%M"), "timezone": "UTC"}
    if web:
        sid, key = activate(alice, {"job_type": "shuffle", "algorithm_name": "BasicShuffle",
                                    "timing": timing}, starter_policy_version=1)
        assert alice.ok("get", BASE + "/activation-receipt?request_key=" + key)["schedule_id"] == sid
    else:
        preview = owner("starter create", playlist_ref=ref, policy_version=offer["policy_version"], timing=timing)
        assert datetime.fromisoformat(preview["first_due_at"]) == due
        receipt = owner.apply(preview)
        sid = receipt["schedule_id"]
    assert datetime.fromisoformat(_registration(sid)["next_run_at"]) == due
    card, = alice.ok("get", "/routines")["routines"]
    assert card["schedule_id"] == sid and card["starter_progress"]["state"] == "waiting"
    if not web:
        progress = owner("starter get", surface="routines", routine_ref=receipt["routine_ref"])["progress"]
        assert progress["state"] == "waiting" and progress["run_ref"] is None
        assert datetime.fromisoformat(progress["first_due_at"]) == due
    assert not _executions() and fake.uris(TARGET) == before
    record_property("owner.R20", "verified_result")
    record_property("owner.R22", "verified_result")
