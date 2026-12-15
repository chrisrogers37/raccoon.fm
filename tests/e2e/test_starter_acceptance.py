"""The loopback harness follows the first scheduled shuffle to its proof."""

import time
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from config import HarnessConfig
from shuffify.models.db import JobExecution, PlaylistSnapshot, RoutineStarterVisit
from shuffify.services.operations.retention import RETENTION_DAYS, cleanup_page
from shuffify.services.routine_starter_report import starter_cohort_report
from tests.e2e.conftest import APP, App, pid
from tests.e2e.test_pages import Visit
from tests.e2e.test_pages import browser as browser

pytestmark = pytest.mark.starter_acceptance
LONG_HAUL = pid("alice-long-haul")
OFFER = "Schedule your first shuffle"
PLAYLIST_WRITES = {
    "PUT /playlists/{playlist_id}/items", "POST /playlists/{playlist_id}/items",
    "DELETE /playlists/{playlist_id}/items",
}


def _writes(fake):
    return [call["operation"] for call in fake.calls() if call["operation"] in PLAYLIST_WRITES]


def _open_verified_activity(browser, cookies, schedule_id, execution_id):
    returned = Visit(browser, "desktop")
    try:
        returned.context.add_cookies(cookies)
        page = returned.page
        page.goto(f"{APP}/routines?routine_id={schedule_id}")
        link = page.locator(f"#routine-{schedule_id}").locator(f'a[href="/activity?execution_id={execution_id}"]')
        with page.expect_response(lambda reply: f"/api/activity?execution_id={execution_id}" in reply.url) as detail:
            link.click()
        expect(page).to_have_url(f"{APP}/activity?execution_id={execution_id}")
        execution = detail.value.json()["execution"]
        assert execution["id"] == execution_id
        assert execution["starter_outcome"] == "verified"
        expect(page.locator(f"#selected-run-{execution_id}")).to_contain_text("Scheduled run")
        assert returned.problems == []
    finally:
        returned.close()


def test_verified_due_shuffle_survives_browser_exit_and_matches_the_cohort(browser, fake):
    before = fake.uris(LONG_HAUL)
    visit = Visit(browser, "desktop")
    try:
        visit.log_in()
        page = visit.page
        page.get_by_role("link", name=OFFER, exact=True).click()
        expect(page).to_have_url(f"{APP}/routines/starter?from=library")
        expect(page.get_by_role("heading", name="Set up a shuffle routine")).to_be_visible()
        page.get_by_role("link", name="Back to Routines").click()
        page.get_by_role("link", name=OFFER, exact=True).click()
        expect(page).to_have_url(f"{APP}/routines/starter?from=routines")

        session = page.request.get(f"{APP}/api/session").json()
        pinned = page.request.post(
            f"{APP}/api/workshop/{LONG_HAUL}/locks/toggle",
            data={"track_uri": before[0], "position": 0},
            headers={"X-CSRFToken": session["csrf_token"]},
        )
        assert pinned.ok, pinned.text()
        page.get_by_role("region", name="Choose a playlist").get_by_label("Playlist").select_option(LONG_HAUL)
        expect(page.get_by_role("heading", name="Shuffle example for Long Haul")).to_be_visible()
        expect(page.get_by_text("Pinned", exact=True)).to_have_count(2)
        page.get_by_role("button", name="Edit schedule").click()
        page.get_by_label("Frequency").select_option("daily")
        next_minute = datetime.now(timezone.utc) + timedelta(seconds=115)
        page.get_by_label("Time", exact=True).fill(next_minute.strftime("%H:%M"))
        page.get_by_label("Time zone", exact=True).fill("UTC")
        page.get_by_role("button", name="Review", exact=True).click()
        reviewed_at = page.get_by_role("region", name="Review your routine").locator("time").get_attribute("datetime")
        first_due = datetime.fromisoformat(reviewed_at)
        with page.expect_response(lambda response: response.url.endswith("/routines/activate")) as accepted:
            page.get_by_role("button", name="Activate", exact=True).click()
        response = accepted.value
        assert response.ok, response.text()
        schedule_id = response.json()["schedule_id"]
        expect(page.get_by_role("heading", name=f"Routine #{schedule_id} saved")).to_be_visible()
        cookies = visit.context.cookies()
        assert datetime.now(timezone.utc) < first_due
        assert _writes(fake) == [] and fake.uris(LONG_HAUL) == before
        assert visit.problems == []
    finally:
        visit.close()

    alice = App("alice", fake.display_name("alice"))
    deadline = first_due + timedelta(seconds=60)
    while (remaining := (first_due - datetime.now(timezone.utc)).total_seconds()) > 0:
        time.sleep(min(remaining, 20))
    card = None
    while datetime.now(timezone.utc) < deadline:
        routines = alice.ok("GET", "/routines")["routines"]
        card = next(row for row in routines if row["schedule_id"] == schedule_id)
        proof = card["starter_progress"]
        if proof["state"] == "verified":
            break
        if proof["state"] == "unavailable":
            # The progress read hides execution details while the worker holds the workspace lock.
            assert proof == {"state": "unavailable", "execution_id": None, "changed_positions": None}
        else:
            assert proof["state"] in {"pending", "waiting", "delayed", "running"}, proof
        time.sleep(2)
    else:
        pytest.fail(f"The first scheduled shuffle did not verify by {deadline.isoformat()}: {card}")

    execution_id = proof["execution_id"]
    after = fake.uris(LONG_HAUL)
    assert after[0] == before[0] and sorted(after) == sorted(before) and after != before
    assert proof["changed_positions"] == sum(left != right for left, right in zip(before, after, strict=True))
    assert _writes(fake) == [
        "PUT /playlists/{playlist_id}/items",
        "POST /playlists/{playlist_id}/items",
        "POST /playlists/{playlist_id}/items",
    ]

    _open_verified_activity(browser, cookies, schedule_id, execution_id)
    assert len(_writes(fake)) == 3

    bob = App("bob", fake.display_name("bob"))
    assert bob.ok("GET", f"/activity?execution_id={execution_id}")["execution"] is None
    eligible = bob.ok("GET", "/routines/starter/eligibility?surface=library")
    bob.ok("POST", "/routines/starter/visit", json={"surface": "library", "assertion": eligible["assertion"]})

    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI, poolclass=NullPool)
    try:
        with Session(engine) as storage, storage.begin():
            run = storage.get(JobExecution, execution_id)
            alice_visit = storage.scalar(
                select(RoutineStarterVisit).where(RoutineStarterVisit.workspace_id == run.workspace_id)
            )
            latest_visit = storage.scalar(
                select(RoutineStarterVisit.eligible_at).order_by(RoutineStarterVisit.eligible_at.desc()).limit(1)
            )
            as_of = latest_visit + timedelta(days=14)
            report = starter_cohort_report(engine, as_of=as_of)
            assert run.scheduled_for == first_due
            assert report["eligible_workspaces"] == 2
            assert report["verified_workspaces"] == 1
            assert report["mean_elapsed_seconds"] == pytest.approx(
                (run.completed_at - alice_visit.eligible_at).total_seconds()
            )
            assert "runtime" in run.journal
            compact_at = run.completed_at + timedelta(days=RETENTION_DAYS, seconds=1)
            snapshot_ids = storage.scalars(
                select(PlaylistSnapshot.id).where(PlaylistSnapshot.job_execution_id == execution_id)
            ).all()
            assert snapshot_ids
            for offset in range(2, 23):
                later = run.completed_at + timedelta(seconds=offset)
                storage.add(JobExecution(
                    workspace_id=run.workspace_id, schedule_id=schedule_id, started_at=later,
                    completed_at=later, status="success", result_json={"metadata": {"triggered_by": "manual"}},
                ))
        recent = alice.ok("GET", "/activity")["executions"]
        assert len(recent) == 20 and execution_id not in {row["id"] for row in recent}
        # The normal sweep preserves a journal while a saved snapshot still references it.
        assert cleanup_page(engine, after_id=execution_id - 1, now=compact_at)["compacted"] == 0
        for snapshot_id in snapshot_ids:
            alice.ok("DELETE", f"/snapshots/{snapshot_id}")
        sweep = cleanup_page(engine, after_id=execution_id - 1, now=compact_at)
        assert sweep["compacted"] == 1
        with Session(engine) as storage:
            compacted = storage.get(JobExecution, execution_id)
            assert "runtime" not in compacted.journal and compacted.starter_outcome == "verified"
        _open_verified_activity(browser, cookies, schedule_id, execution_id)

        alice.delete_routine(schedule_id)
        detached = alice.ok("GET", f"/activity?execution_id={execution_id}")["execution"]
        assert detached["id"] == execution_id and detached["schedule_id"] is None
        assert detached["schedule_name"] == "Long Haul" and detached["starter_outcome"] == "verified"
        assert starter_cohort_report(engine, as_of=as_of) == report
        assert len(_writes(fake)) == 3
    finally:
        engine.dispose()
