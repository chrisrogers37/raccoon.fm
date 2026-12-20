"""Private staged sources, a verified target and separately confirmed cleanup."""

from datetime import timedelta

import pytest

from raccoon.models.db import JobExecution, RaidPlaylistLink, db
from raccoon.services.operations.retention import cleanup_page
from tests.routes.test_agent_routine_run import _dispatch
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_draft_commit import COMMIT, _confirm, _stage
from tests.routes.test_owner_drafts import _which
from tests.routes.test_owner_inbox import _pending
from tests.routes.test_owner_routines import browser as browser
from tests.services.test_agent_reorder import PLAYLIST
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued


def _data(app, token, name, args):
    response = call(app, token, name, args)
    assert response["ok"], (name, response)
    return response["data"]


def test_pending_collection_cannot_change_from_listing_through_save(agent, worker):
    app, token, ref, args = _stage(agent, [])
    workspace = agent.queued.workspace.id
    pending = _pending(workspace, 95, PLAYLIST)
    db.session.add(pending)
    db.session.commit()
    original = _data(app, token, "get_inbox", {"playlist_ref": ref})
    staged = _data(app, token, "stage_pending", {**args, "inbox_revision": original["revision"], "all": True})
    db.session.add(RaidPlaylistLink(workspace_id=workspace, target_playlist_id=PLAYLIST, raid_playlist_id="other"))
    db.session.commit()
    fresh = _data(app, token, "get_inbox", {"playlist_ref": ref})
    assert fresh["revision"] != original["revision"]
    newer = _which(staged)
    stale = call(app, token, "stage_pending", {**newer, "inbox_revision": original["revision"], "all": True})
    assert stale["error"]["code"] == "review_changed"
    assert call(app, token, COMMIT, newer)["error"]["code"] == "review_changed"
    assert not JobExecution.query.count() and not agent.queued.world.requests


@pytest.mark.parametrize("unknown_date", [False, True])
def test_pending_song_already_in_draft_retains_its_task_without_another_copy(agent, worker, unknown_date):
    worker.update(workshop_review_version=1, cleanup_review_version=1)
    if unknown_date:
        agent.queued.world.stamps[0] = None
    app, token, ref, args = _stage(agent, [])
    world = agent.queued.world
    before = world.rows()
    pending = _pending(agent.queued.workspace.id, 95, PLAYLIST)
    pending.track_uri = world.uris[0]
    db.session.add(pending)
    db.session.commit()
    inbox = _data(app, token, "get_inbox", {"playlist_ref": ref})
    draft = _data(app, token, "stage_pending", {**args, "inbox_revision": inbox["revision"], "all": True})
    assert draft["pending_count"] == 1 and draft["track_count"] == len(before)
    assert all(row["source"] == "live" for row in draft["items"])
    review, approval = _confirm(app, token, _which(draft))
    assert review["order_method"] == "unchanged" and not review["changes_spotify"]
    assert review["source_tasks"][0]["selected_count"] == 1
    receipt = _data(app, token, "apply_preview", approval)
    assert _dispatch(agent, JobExecution.query.one().id).state == "succeeded"
    assert world.rows() == before and not world.requests and pending.status == "pending"
    task, = _data(app, token, "list_cleanup", {"run_ref": receipt["run_ref"]})["items"]
    inspect = _data(app, token, "inspect_cleanup", {"task_ref": task["task_ref"]})
    assert inspect["kind"] == "promote" and inspect["retry_allowed"]


def test_pending_overlap_follows_the_song_until_its_last_copy_is_removed(agent, worker):
    app, token, ref, args = _stage(agent, [])
    world = agent.queued.world
    saved = _pending(agent.queued.workspace.id, 95, PLAYLIST)
    saved.track_uri = world.uris[1]
    missing = _pending(agent.queued.workspace.id, 96, PLAYLIST)
    db.session.add_all([saved, missing])
    db.session.commit()
    inbox = _data(app, token, "get_inbox", {"playlist_ref": ref})
    draft = _data(app, token, "stage_pending", {**args, "inbox_revision": inbox["revision"], "all": True})
    assert draft["pending_count"] == 2 and draft["track_count"] == len(world.uris) + 1
    indexes = [i for i, uri in enumerate(world.uris, 1) if uri == saved.track_uri]
    assert len(indexes) > 1
    for i, index in enumerate(reversed(indexes), 1):
        draft = _data(app, token, "stage_draft", {
            **_which(draft), "playlist_ref": ref, "edits": [{"op": "remove", "position": index}],
        })
        assert draft["pending_count"] == (2 if i < len(indexes) else 1)
    assert saved.status == missing.status == "pending" and not world.requests


def _source(agent, worker):
    worker.update(workshop_review_version=1, cleanup_review_version=1)
    app, token, ref, args = _stage(agent, [])
    pending = _pending(agent.queued.workspace.id, 95, PLAYLIST)
    db.session.add(pending)
    db.session.commit()
    inbox = _data(app, token, "get_inbox", {"playlist_ref": ref})
    request = {**args, "inbox_revision": inbox["revision"]}
    for invalid in (False, 1, None):
        assert not call(app, token, "stage_pending", {**request, "all": invalid})["ok"]
    staged = _data(app, token, "stage_pending", {**request, "all": True})
    assert staged["pending_count"] == 1
    review, approval = _confirm(app, token, _which(staged))
    assert review["order_method"] == "add" and not review["resets_add_dates"]
    assert review["source_tasks"] == [{
        "kind": "promote", "selected_count": 1, "matching_source_count": 0, "affects_all_matching_copies": False,
    }]
    assert pending.status == "pending" and not agent.queued.world.requests
    return app, token, pending, approval


def test_changed_pending_identity_cannot_be_promoted_by_earlier_review(agent, worker):
    app, token, pending, approval = _source(agent, worker)
    pending.track_uri = agent.queued.world.uris[0]
    db.session.commit()
    assert call(app, token, "apply_preview", approval)["error"]["code"] == "review_changed"
    assert not JobExecution.query.count() and not agent.queued.world.requests


def test_source_retry_requires_verified_target_never_repeats_target_and_survives_lost_reply(agent, worker):
    agent.pin(1)
    app, token, pending, approval = _source(agent, worker)
    receipt = _data(app, token, "apply_preview", approval)
    target = {"run_ref": receipt["run_ref"]}
    assert not call(app, token, "list_cleanup", target)["ok"]
    assert _dispatch(agent, JobExecution.query.one().id).state == "succeeded"
    assert pending.status == "pending"
    world = agent.queued.world
    world.stamps = ["2026-01-01T00:00:00Z"] * len(world.uris)
    requests = list(world.requests)
    assert requests and world.uris[-1] == pending.track_uri
    task, = _data(app, token, "list_cleanup", target)["items"]
    lookup = {"task_ref": task["task_ref"]}
    initial = _data(app, token, "inspect_cleanup", lookup)
    assert initial["status"] == "ready" and initial["retry_allowed"]
    args = {**lookup, "expected_revision": initial["revision"]}
    preview = _data(app, token, "preview_cleanup_retry", args)
    assert not preview["changes_spotify"] and not preview["target_write"]
    confirm = {"preview_ref": preview["preview_ref"], "confirmed": True}
    accepted = _data(app, token, "apply_preview", confirm)
    assert _data(app, token, "apply_preview", confirm) == accepted
    child = JobExecution.query.filter_by(kind="workshop_finalize_raids").one()
    assert _data(app, token, "inspect_cleanup", lookup)["status"] == "pending"
    assert _dispatch(agent, child.id).state == "succeeded"
    status = _data(app, token, "get_run", {"run_ref": accepted["run_ref"]})
    assert status["effect"] == "target_verified", status
    db.session.refresh(pending)
    assert pending.status == "promoted"
    final = _data(app, token, "inspect_cleanup", lookup)
    assert final["status"] == "complete" and not final["retry_allowed"]
    assert not call(app, token, "preview_cleanup_retry", args)["ok"]
    assert world.requests == requests and JobExecution.query.count() == 2

    now = child.completed_at + timedelta(days=91)
    db.session.commit()
    assert cleanup_page(db.engine, now=now)["compacted"] >= 1
    db.session.expire_all()
    assert "runtime" not in child.journal and "boundaries" not in child.journal
    assert _data(app, token, "get_run", {"run_ref": accepted["run_ref"]})["effect"] == "target_verified"
    assert _data(app, token, "list_cleanup", target)["items"][0]["task_ref"] == lookup["task_ref"]
    assert _data(app, token, "inspect_cleanup", lookup)["status"] == "complete"
    assert world.requests == requests and JobExecution.query.count() == 2
    # A copied marker cannot prove a different retained result.
    child.journal = {**child.journal, "result": {**child.journal["result"], "success": False}}
    db.session.commit()
    assert _data(app, token, "get_run", {"run_ref": accepted["run_ref"]})["effect"] == "unknown"
    assert _data(app, token, "inspect_cleanup", lookup)["status"] == "unknown"


def test_live_source_alone_does_not_resolve_uncertain_publication():
    from types import SimpleNamespace

    from raccoon.services.owner.cleanup import _status

    task = SimpleNamespace(target_track_uris=["kept"], track_uris=["removed"])
    failed = SimpleNamespace(state="needs_attention", journal={"result": {"aggregate_status": "partial"}})
    assert _status(task, failed, [], ["kept"]) == "unknown"
    uncertain = SimpleNamespace(state="failed", journal={"result": {"status": "unknown"}})
    assert _status(task, uncertain, [], ["kept"]) == "unknown"


def test_activity_can_continue_a_connector_save_without_any_browser_grant_token(agent, browser, worker, monkeypatch):
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: agent.queued.api)
    app, token, pending, approval = _source(agent, worker)
    receipt = _data(app, token, "apply_preview", approval)
    operation_id = JobExecution.query.one().id
    assert _dispatch(agent, operation_id).state == "succeeded"
    world = agent.queued.world
    world.stamps = ["2026-01-01T00:00:00Z"] * len(world.uris)
    writes = list(world.requests)
    root = f"/api/operations/{operation_id}/cleanup"
    page = browser.get(root)
    assert page.status_code == 200, page.get_json()
    item, = page.get_json()["items"]
    assert item == _data(app, token, "list_cleanup", {"run_ref": receipt["run_ref"]})["items"][0]
    request = {"task_ref": item["task_ref"]}
    wrong = f"/api/operations/{operation_id + 1}/cleanup/review"
    assert browser.post(wrong, json=request).status_code == 409
    assert browser.post(root + "/review", json={"task_ref": []}).status_code == 409
    view = browser.post(root + "/review", json=request)
    assert view.status_code == 200, view.get_json()
    review = view.get_json()["review"]
    assert review["retry_allowed"] and not review["target_write"]
    headers = {"Idempotency-Key": review["request_key"]}
    decision = {"preview_ref": review["preview_ref"], "confirmed": True}
    assert browser.post(root + "/confirm", json={**decision, "confirmed": 1}, headers=headers).status_code == 409
    assert browser.post(root + "/confirm", json=decision).status_code == 409
    from raccoon.services.workspace_control import set_workspace_paused

    set_workspace_paused(db.session, agent.workspace_id, True)
    set_workspace_paused(db.session, agent.workspace_id, False)
    db.session.commit()
    assert browser.post(root + "/confirm", json=decision, headers=headers).status_code == 409
    assert JobExecution.query.count() == 1 and world.requests == writes
    refreshed = browser.post(root + "/review", json=request).get_json()["review"]
    headers = {"Idempotency-Key": refreshed["request_key"]}
    decision = {"preview_ref": refreshed["preview_ref"], "confirmed": True}
    accepted = browser.post(root + "/confirm", json=decision, headers=headers)
    assert accepted.status_code == 202, accepted.get_json()
    child = accepted.get_json()["operation_id"]
    assert browser.post(root + "/confirm", json=decision, headers=headers).get_json()["operation_id"] == child
    with browser.session_transaction() as session:
        del session["workshop_source_reviews"]
    wrong_ref = {**decision, "preview_ref": "0" * 64}
    assert browser.post(root + "/confirm", json=wrong_ref, headers=headers).status_code == 409
    assert browser.post(wrong, json=decision, headers=headers).status_code == 409
    assert browser.post(root + "/confirm", json=decision, headers=headers).get_json()["operation_id"] == child
    assert JobExecution.query.count() == 2
    assert _dispatch(agent, child).state == "succeeded"
    assert _data(app, token, "inspect_cleanup", request)["status"] == "complete"
    assert world.requests == writes
    feed = browser.get("/api/activity/feed")
    assert feed.status_code == 200
    assert b'"source_tasks":true' in feed.data.replace(b" ", b"")


def test_pause_after_acceptance_leaves_only_unstarted_task_eligible_for_fresh_review(agent, worker):
    from raccoon.services.workspace_control import set_workspace_paused

    app, token, pending, approval = _source(agent, worker)
    receipt = _data(app, token, "apply_preview", approval)
    assert _dispatch(agent, JobExecution.query.one().id).state == "succeeded"
    world = agent.queued.world
    world.stamps = ["2026-01-01T00:00:00Z"] * len(world.uris)
    item, = _data(app, token, "list_cleanup", {"run_ref": receipt["run_ref"]})["items"]
    lookup = {"task_ref": item["task_ref"]}
    initial = _data(app, token, "inspect_cleanup", lookup)
    request = {**lookup, "expected_revision": initial["revision"]}
    preview = _data(app, token, "preview_cleanup_retry", request)
    _data(app, token, "apply_preview", {"preview_ref": preview["preview_ref"], "confirmed": True})
    set_workspace_paused(db.session, agent.workspace_id, True)
    set_workspace_paused(db.session, agent.workspace_id, False)
    db.session.commit()
    current = _data(app, token, "inspect_cleanup", lookup)
    assert current["retry_allowed"] and current["revision"] != initial["revision"]
    assert not call(app, token, "preview_cleanup_retry", request)["ok"]
    assert pending.status == "pending" and len(world.requests) == 1
