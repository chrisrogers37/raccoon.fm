"""Acknowledge an incident, release one hold and restore only a reviewed parent."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from raccoon.models.db import JobExecution
from tests.e2e.owner_clients import SURFACES
from tests.e2e.test_activity_incident_journey import LONG, MIX, create_daily, verified_partial_hold, writes
from tests.e2e.test_activity_incident_journey import database as database
from tests.e2e.test_queued_direct_operations import complete
from tests.e2e.test_queued_routine_operations import _executions
from tests.e2e.test_reviewed_operation_restore import interrupted_save


@SURFACES
def test_review_and_release(alice, fake, owner, surface, database, record_property):
    due = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
    sid = create_daily(alice, LONG, due)
    operation, entry = verified_partial_hold(alice, database, sid, due)
    path = f"/playlist/{LONG}/operation-review"
    assert alice.ok("get", path)["review"]
    # A second independent hold must survive acknowledgement, release and replay.
    other = create_daily(alice, MIX, due)
    unrelated, _ = verified_partial_hold(alice, database, other, due)
    other_path = f"/playlist/{MIX}/operation-review"
    target = owner.cli("playlist resolve", url=f"https://open.spotify.com/playlist/{MIX}")["playlist_ref"]
    untouched = owner.cli("hold get", playlist_ref=target)
    assert untouched["held"] and untouched["revision"] and alice.ok("get", other_path)["review"]
    held = fake.playlist(LONG)
    previous = writes(fake)
    web = surface == "web"

    def journal(row=operation):
        with database.connect() as conn:
            return conn.scalar(select(JobExecution.journal).where(JobExecution.id == row["id"]))

    original, preserved = journal(), journal(unrelated)
    assert original and preserved
    if web:
        scope = alice.ok("get", "/activity/feed")["workspace_id"]
        alice.ok("post", f"/activity/feed/{entry['id']}/review", json={"workspace_id": scope})
    else:
        issues = owner("activity list", state="open", type="routine_partial")["items"]
        assert len(issues) == 2
        issue, = [item for item in issues
                  if alice.ok("get", f"/activity/runs/{item['run_ref']}")["operation"]["id"] == operation["id"]]
        assert issue["reviewable"]
        review = owner("activity review", entry_ref=issue["entry_ref"], expected_revision=issue["revision"])
        assert not review["releases_hold"]
        owner.apply(review)
        assert not owner("activity get", entry_ref=issue["entry_ref"])["reviewable"]
    current = alice.ok("get", f"/activity/feed/run/{operation['id']}")["entry"]
    assert current["state"] == "reviewed" and journal() == original
    assert alice.ok("get", path)["review"] and writes(fake) == previous
    record_property("owner.A06", "verified_result")
    if web:
        proof = alice.ok("get", path)["review"]
        alice.ok("post", path, json={"review": proof})
        assert alice.post("/api" + path, json={"review": proof}).status_code == 409
    else:
        args = {"playlist_ref": owner.playlist(LONG)}
        hold = owner("hold get", **args)
        assert hold["held"] and hold["track_count"] == len(held["uris"]) and hold["order_only"]
        preview = owner("hold keep", **args, expected_revision=hold["revision"])
        assert preview["releases_one_hold"] and not preview["changes_spotify"]
        assert owner.apply(preview)["released_holds"] == 1
        assert not owner("hold get", **args)["held"]
    assert not alice.ok("get", path)["review"]
    released = journal()
    acknowledgements = released["runtime"].pop("acknowledgements")
    assert acknowledgements == {LONG: {"workspace_id": alice.ok("get", "/activity/feed")["workspace_id"],
                                    "snapshot_id": held["snapshot_id"]}}
    assert released == original
    assert alice.ok("get", other_path)["review"]
    assert owner.cli("hold get", playlist_ref=target) == untouched and journal(unrelated) == preserved
    assert fake.playlist(LONG) == held and writes(fake) == previous
    record_property("owner.A08", "verified_result")
    record_property("owner.A09", "verified_result")


@SURFACES
def test_restore(alice, fake, owner, surface, record_property):
    parent, before = interrupted_save(alice, fake)
    path = f"/operations/{parent['id']}"
    prior = _executions()
    if surface == "web":
        context = alice.ok("get", path + "/restore-context")["context"]
        resource, = context["resources"]
        assert resource["current_count"] == 100 and resource["desired_count"] == len(before)
        complete(alice, "/api" + path + "/restore", key="restore", json={"reviewed": context["reviewed"]})
    else:
        item, = owner("activity list", type="workshop_commit")["items"]
        args = {"run_ref": item["run_ref"]}
        assert owner("operation get", exit_code=7, **args)["restore_candidate"]
        preview = owner("operation restore", **args)
        resource, = preview["resources"]
        assert resource["current_count"] == 100 and resource["desired_count"] == len(before)
        assert fake.uris(LONG) == before[::-1][-100:]
        owner.execute(alice, preview)
        status = owner("operation get", exit_code=7, **args)
        assert status["attention_resolution"] == "restored" and not status["restore_candidate"]
    child, = _executions().keys() - prior.keys()
    resolved = alice.ok("get", path)["operation"]
    assert resolved["recovery"]["resolved_operation_id"] == child and fake.uris(LONG) == before
    record_property("owner.A07", "verified_effect")
