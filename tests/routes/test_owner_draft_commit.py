"""Exercise Workshop review, admission and execution with an offline playlist."""

import json
import sys

import pytest
from requests import Response

from raccoon.models.db import JobExecution
from tests.routes.test_agent_routine_run import _dispatch
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_direct import target
from tests.routes.test_owner_drafts import _which
from tests.routes.test_owner_routines import Terminal
from tests.routes.test_owner_routines import browser as browser
from tests.routes.test_owner_routines import cli as cli
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued

COMMIT = "preview_workshop_commit"


def _stage(agent, edits):
    app, token, ref = target(agent)
    base = call(app, token, "get_workshop", {"playlist_ref": ref})["data"]
    after = call(app, token, "stage_draft", {
        "playlist_ref": ref, "expected_revision": base["revision"], "edits": edits,
    })
    assert after["ok"], after
    return app, token, ref, _which(after["data"])


def _confirm(app, token, args):
    response = call(app, token, COMMIT, args)
    assert response["ok"], response
    review = response["data"]
    approval = {"preview_ref": review["preview_ref"], "confirmed": True}
    assert call(app, token, "get_preview", {"preview_ref": review["preview_ref"]})["data"] == review
    return review, approval


def test_reviewed_exact_permutation_replays_and_preserves_pinned_occurrences(agent, worker):
    agent.pin(1)
    world = agent.queued.world
    before = world.rows()
    app, token, _, args = _stage(agent, [
        {"op": "move", "position": 5, "to": 1}, {"op": "move", "position": 2, "to": 5},
    ])
    review, approval = _confirm(app, token, args)
    assert review["position_mapping"] == [5, 2, 3, 4, 1] and review["pinned_positions"] == [2]
    assert not review["resets_add_dates"]
    receipt = call(app, token, "apply_preview", approval)
    assert receipt["ok"] and receipt["data"]["status"] == "accepted", receipt
    assert call(app, token, "apply_preview", approval) == receipt
    assert not world.requests
    assert _dispatch(agent, JobExecution.query.one().id).state == "succeeded"
    assert world.rows() == [before[p - 1] for p in review["position_mapping"]]
    result = call(app, token, "get_run", {"run_ref": receipt["data"]["run_ref"]})
    assert result["data"]["effect"] == "target_verified"


def test_newer_edit_invalidates_confirmation_and_no_op_never_queues(agent, worker):
    app, token, ref, args = _stage(agent, [])
    assert call(app, token, COMMIT, args)["data"]["status"] == "no_changes"
    edits = [{"op": "move", "position": 1, "to": 3}]
    new = call(app, token, "stage_draft", {**args, "playlist_ref": ref, "edits": edits})["data"]
    _, approval = _confirm(app, token, _which(new))
    assert call(app, token, "discard_draft", _which(new))["ok"]
    assert not call(app, token, "apply_preview", approval)["ok"]
    assert not agent.queued.world.requests and not JobExecution.query.count()


@pytest.mark.parametrize("pinned", [False, True])
def test_reviewed_unique_removal_preserves_the_remaining_dates(agent, worker, pinned):
    if pinned:
        agent.pin(1)
    worker["workshop_review_version"] = 1
    world = agent.queued.world
    before = world.rows()
    app, token, _, args = _stage(agent, [{"op": "remove", "position": 4}])
    review, approval = _confirm(app, token, args)
    assert review["order_method"] == "remove" and not review["resets_add_dates"]
    assert review["pinned_positions"] == ([2] if pinned else [])
    assert call(app, token, "apply_preview", approval)["ok"]
    assert _dispatch(agent, JobExecution.query.one().id).state == "succeeded"
    assert [method for method, _ in world.requests] == ["DELETE"]
    assert world.rows() == before[:3] + before[4:]


@pytest.mark.parametrize("late_pin", [True, False])
def test_browser_incremental_save_fences_the_same_pinned_copies(agent, browser, worker, late_pin):
    worker["workshop_review_version"] = 1
    agent.pin(1)
    world = agent.queued.world
    before = world.rows()
    sources = [0, 1, 2, 4]
    body = {
        "baseline_track_uris": list(world.uris), "track_uris": [world.uris[i] for i in sources],
        "sources": sources, "baseline_added_at": list(world.stamps), "reviewed_mode": "remove",
    }
    path = "/api/workshop/playlist/commit"
    headers = {"Idempotency-Key": "pinned-removal"}
    assert browser.post(path, json=body, headers=headers).status_code == 202
    if late_pin:
        agent.pin(3)
    assert browser.post(path, json=body, headers=headers).status_code == 202
    done = _dispatch(agent, JobExecution.query.one().id)
    if late_pin:
        assert done.state == "failed" and not world.requests and world.rows() == before
    else:
        assert done.state == "succeeded" and [method for method, _ in world.requests] == ["DELETE"]
        assert world.rows() == [before[i] for i in sources]


def test_membership_changes_require_compatible_worker_and_recheck_late_pins(agent, worker):
    app, token, _, args = _stage(agent, [{"op": "remove", "position": 4}])
    review, approval = _confirm(app, token, args)
    assert review["order_method"] == "remove" and review["removed_count"] == 1
    assert not review["resets_add_dates"] and "warning" not in review
    assert call(app, token, "apply_preview", approval)["error"]["code"] == "unavailable"
    assert not JobExecution.query.count()
    worker["workshop_review_version"] = 1
    response = call(app, token, "apply_preview", approval)
    assert response["ok"], response
    agent.pin(1)
    assert _dispatch(agent, JobExecution.query.one().id).state == "failed"
    assert not agent.queued.world.requests


def test_cli_and_mcp_review_same_edits_and_only_approved_draft_starts_work(agent, cli, worker, monkeypatch):
    world = agent.queued.world
    original = world.rows()
    edits = [{"op": "move", "position": 3, "to": 1}]
    app, token, _, args = _stage(agent, edits)
    mcp, _ = _confirm(app, token, args)
    monkeypatch.setattr(agent.queued.api, "get_playlist_summary", lambda key, **kwargs: {
        "id": key, **world.get_playlist(key, skip_cache=True),
    })
    ref = cli("playlist", "resolve", "--url", "https://open.spotify.com/playlist/playlist")["playlist_ref"]
    base = cli("workshop", "get", "--playlist-ref", ref)
    staged = cli("draft", "stage", "--playlist-ref", ref, "--expected-revision", base["revision"],
                 "--edits", json.dumps(edits))
    review = cli("workshop", "commit", "--draft-ref", staged["draft_ref"], "--expected-revision", staged["revision"])
    assert review["draft_ref"] != mcp["draft_ref"]
    for key in ("position_mapping", "pinned_positions", "action", "resets_add_dates", "removed_count"):
        assert review[key] == mcp[key]
    assert not world.requests and not JobExecution.query.count()
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("yes\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli("preview", "apply", "--preview-ref", review["preview_ref"], expected=6)
    assert _dispatch(agent, JobExecution.query.one().id).state == "succeeded"
    assert world.rows() == [original[i - 1] for i in review["position_mapping"]]
    assert cli("operation", "get", "--run-ref", receipt["run_ref"])["effect"] == "target_verified"


def test_browser_commit_matches_the_reviewed_workshop_positions_on_same_fixture(agent, browser):
    world = agent.queued.world
    original = world.rows()
    app, token, _, args = _stage(agent, [{"op": "move", "position": 3, "to": 1}])
    review, _ = _confirm(app, token, args)
    sources = [i - 1 for i in review["position_mapping"]]
    assert not world.requests and not JobExecution.query.count()
    response = browser.post("/api/workshop/playlist/commit", json={
        "baseline_track_uris": list(world.uris), "track_uris": [world.uris[i] for i in sources],
        "sources": sources, "baseline_added_at": list(world.stamps),
    }, headers={"Idempotency-Key": "web-approved-workshop-comparison-001"})
    assert response.status_code == 202, response.get_json()
    row = JobExecution.query.one()
    assert row.payload["command"]["sources"] == sources
    assert _dispatch(agent, row.id).state == "succeeded"
    assert world.rows() == [original[i] for i in sources]


def test_small_dated_browser_order_waits_for_capable_worker_and_keeps_unique_add_dates(agent, worker, browser):
    world = agent.queued.world
    world.uris, world.stamps = world.uris[:3], world.stamps[:3]
    original = world.rows()
    sources = [2, 0, 1]
    body = {
        "baseline_track_uris": list(world.uris), "track_uris": [world.uris[i] for i in sources],
        "sources": sources, "baseline_added_at": list(world.stamps),
    }
    path = "/api/workshop/playlist/commit"
    headers = {"Idempotency-Key": "small-dated-order"}
    assert browser.post(path, json=body, headers=headers).status_code == 503
    assert not world.requests and not JobExecution.query.count()
    worker["workshop_review_version"] = 1
    assert browser.post(path, json=body, headers=headers).status_code == 202
    assert _dispatch(agent, JobExecution.query.one().id).state == "succeeded"
    assert world.rows() == [original[index] for index in sources]
    assert all("range_start" in payload for _, payload in world.requests)


@pytest.mark.parametrize("surface", ["web", "mcp", "cli"])
def test_large_unique_draft_warns_then_replaces_one_order_in_two_batches(
    agent, worker, browser, cli, monkeypatch, surface,
):
    world = agent.queued.world
    world.uris[:] = [f"spotify:track:{index:022d}" for index in range(101)]
    world.stamps[:] = [world.stamps[0]] * len(world.uris)
    sources = [2, 0, 1, *range(3, 101)]
    desired = [world.uris[i] for i in sources]
    session = agent.queued.api._http._session
    transport = session.request

    def append(method, url, **kwargs):
        if method != "POST":
            return transport(method, url, **kwargs)
        assert url.endswith("/playlists/playlist/items")
        world.requests.append((method, kwargs["json"]))
        position = kwargs["json"].get("position", len(world.uris))
        world.uris[position:position] = kwargs["json"]["uris"]
        world.stamps[position:position] = ["REPLACED"] * len(kwargs["json"]["uris"])
        world.revision += 1
        response = Response()
        response.status_code = 201
        response._content = json.dumps({"snapshot_id": str(world.revision)}).encode()
        return response

    monkeypatch.setattr(session, "request", append)
    edits = [{"op": "move", "position": 3, "to": 1}]
    app, token, _, args = _stage(agent, edits)
    review, approval = _confirm(app, token, args)
    assert review["move_count"] is None and review["resets_add_dates"] and "reset" in review["warning"]
    assert review["added_count"] == review["removed_count"] == 0
    assert call(app, token, "apply_preview", approval)["error"]["code"] == "unavailable"
    assert not JobExecution.query.count()
    worker["workshop_review_version"] = 1
    if surface == "web":
        body = {
            "baseline_track_uris": list(world.uris), "track_uris": desired,
            "sources": sources, "baseline_added_at": list(world.stamps), "reviewed_mode": "replace",
        }
        headers = {"Idempotency-Key": "large-dated-order"}
        assert browser.post("/api/workshop/playlist/commit", json=body, headers=headers).status_code == 202
    elif surface == "mcp":
        accepted = call(app, token, "apply_preview", approval)
        assert accepted["ok"], accepted
    else:
        monkeypatch.setattr(agent.queued.api, "get_playlist_summary", lambda key, **kwargs: {
            "id": key, **world.get_playlist(key, skip_cache=True),
        })
        ref = cli("playlist", "resolve", "--url", "https://open.spotify.com/playlist/playlist")["playlist_ref"]
        base = cli("workshop", "get", "--playlist-ref", ref)
        staged = cli("draft", "stage", "--playlist-ref", ref, "--expected-revision", base["revision"],
                     "--edits", json.dumps(edits))
        preview = cli("workshop", "commit", "--draft-ref", staged["draft_ref"],
                      "--expected-revision", staged["revision"])
        assert preview["warning"] == review["warning"] and preview["resets_add_dates"]
        with monkeypatch.context() as streams:
            streams.setattr(sys, "stdin", Terminal("yes\n"))
            streams.setattr(sys, "stderr", Terminal())
            cli("preview", "apply", "--preview-ref", preview["preview_ref"], expected=6)
    assert not world.requests
    assert _dispatch(agent, JobExecution.query.one().id).state == "succeeded"
    assert world.uris == desired
    assert world.requests == [("PUT", {"uris": desired[1:]}), ("POST", {"uris": desired[:1], "position": 0})]


@pytest.mark.parametrize("late", [False, True])
def test_mixed_replacement_protects_an_exact_duplicate_even_when_its_slot_is_unchanged(agent, worker, browser, late):
    worker["workshop_review_version"] = 1
    world = agent.queued.world
    original = world.rows()
    if not late:
        agent.pin(1)
    # Retain the pinned second row while swapping neighbors and removing the fourth.
    app, token, _, args = _stage(agent, [
        {"op": "move", "position": 3, "to": 1}, {"op": "move", "position": 2, "to": 3},
        {"op": "remove", "position": 4},
    ])
    hosted = call(app, token, COMMIT, args)
    sources = [2, 1, 0, 4]
    body = {
        "baseline_track_uris": list(world.uris), "track_uris": [world.uris[i] for i in sources],
        "sources": sources, "baseline_added_at": list(world.stamps), "reviewed_mode": "replace",
    }
    response = browser.post("/api/workshop/playlist/commit", json=body,
                            headers={"Idempotency-Key": "mixed-replace"})
    if not late:
        assert hosted["error"]["code"] == "pin_unresolved"
        assert response.status_code == 409 and not JobExecution.query.count()
    else:
        assert hosted["data"]["resets_add_dates"] and response.status_code == 202
        agent.pin(1)
        assert _dispatch(agent, JobExecution.query.one().id).state == "failed"
    assert not world.requests and world.rows() == original


def test_large_order_refuses_late_pin_and_small_orders_cannot_opt_into_replacement(agent, worker, browser):
    world = agent.queued.world
    world.uris[:] = [f"spotify:track:{index:022d}" for index in range(101)]
    world.stamps[:] = [world.stamps[0]] * len(world.uris)

    def submit(count):
        indices = [2, 0, 1, *range(3, count)]
        return browser.post("/api/workshop/playlist/commit", json={
            "baseline_track_uris": world.uris[:count], "track_uris": [world.uris[i] for i in indices],
            "sources": indices, "baseline_added_at": world.stamps[:count], "reviewed_mode": "replace",
        }, headers={"Idempotency-Key": f"reviewed-replacement-{count}"})

    worker["workshop_review_version"] = 1
    assert submit(100).status_code == 409 and not JobExecution.query.count()
    assert submit(101).status_code == 202
    agent.pin(5)
    assert _dispatch(agent, JobExecution.query.one().id).state == "failed"
    assert not world.requests
    app, token, _, args = _stage(agent, [{"op": "move", "position": 3, "to": 1}])
    review, _ = _confirm(app, token, args)
    assert not review["resets_add_dates"] and review["move_count"] == 1
