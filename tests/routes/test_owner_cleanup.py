"""Private staged sources, a verified target and separately confirmed cleanup."""

import json
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest
from requests import Response

from raccoon.models.db import JobExecution, PlaylistPair, RaidPlaylistLink, db
from raccoon.services.agent_read import ToolError
from raccoon.services.operations.retention import cleanup_page
from raccoon.services.owner import cleanup, direct_order
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS
from tests.playlist_setup_fixtures import add_pair
from tests.routes.test_agent_routine_run import _dispatch
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_draft_commit import COMMIT, _confirm, _stage
from tests.routes.test_owner_drafts import _which
from tests.routes.test_owner_inbox import _pending
from tests.routes.test_owner_routines import Terminal
from tests.routes.test_owner_routines import browser as browser
from tests.routes.test_owner_routines import cli as cli
from tests.services.operations.test_workshop_positional_save import FOURTH, H, K, World, X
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


ARCHIVE = "archive"
OLD, NEW = (f"spotify:track:{c * 22}" for c in "od")
WITHOUT = "or remove without the archive (archive_removed: false)."


class Shelf(World):
    """The linked archive beside the target. Its reads count every request that reaches it."""

    def __init__(self, uris):
        super().__init__([(uri, "2026-01-01T00:00:00Z") for uri in uris])
        self.status = 200

    def fill(self, count):
        self.uris, self.stamps = [OLD] * count, ["2026-01-01T00:00:00Z"] * count
        self.revision += 1

    def add(self, uris):
        self.uris += uris
        self.stamps += ["2026-02-01T00:00:00Z"] * len(uris)
        self.revision += 1

    def drop(self, uris):
        kept = [(uri, stamp) for uri, stamp in self.rows() if uri not in uris]
        self.uris, self.stamps = [uri for uri, _ in kept], [stamp for _, stamp in kept]
        self.revision += 1

    def asked(self):
        return [kind for kind, _ in self.reads]


@pytest.fixture
def shelf(agent, worker, monkeypatch):
    worker.update(workshop_review_version=1, cleanup_review_version=1)
    api, target, archive = agent.queued.api, agent.queued.world, Shelf([OLD])
    add_pair(agent.queued.workspace, ARCHIVE, target=PLAYLIST)
    send = api._http._session.request

    def request(method, url, **kwargs):
        playlist = url.split("/playlists/")[1].split("/")[0]
        if playlist == PLAYLIST:
            return send(method, url, **kwargs)
        if method == "GET":
            body = {"id": playlist, **archive.get_playlist(playlist, skip_cache=True)}
        else:
            assert method in ("POST", "DELETE") and url.endswith("/items")
            archive.requests.append((method, kwargs["json"]))
            if method == "POST":
                archive.add(kwargs["json"]["uris"])
            else:
                archive.drop([item["uri"] for item in kwargs["json"]["items"]])
            body = {"snapshot_id": str(archive.revision)}
        response = Response()
        response.status_code = archive.status
        response._content = json.dumps(body).encode()
        return response

    def by_playlist(name):
        return lambda playlist, *args, **kwargs: getattr(
            target if playlist == PLAYLIST else archive, name)(playlist, *args, **kwargs)

    monkeypatch.setattr(api._http._session, "request", request)
    for name in ("get_playlist", "get_playlist_items_raw"):
        monkeypatch.setattr(api, name, by_playlist(name))
    return archive


def _remove(agent, *positions):
    """A draft without these rows. The last one goes first, so every position is the original one."""
    return _stage(agent, [{"op": "remove", "position": p} for p in sorted(positions, reverse=True)])


def _setting(value):
    PlaylistPair.query.one().auto_archive_on_remove = value
    db.session.commit()


GOES = {
    1: "1 removed song goes to the linked archive in a step of its own. Confirm that step right after "
       "this save, before the playlist or the archive changes again. Until then it is only removed.",
    2: "2 removed songs go to the linked archive in a step of its own. Confirm that step right after "
       "this save, before the playlist or the archive changes again. Until then they are only removed.",
}
STAYS_OUT = {
    1: "1 removed song does not go to the linked archive, although it is set to receive removed songs automatically.",
    2: "2 removed songs do not go to the linked archive, although it is set to receive them automatically.",
}


@pytest.mark.parametrize("positions", [(1,), (1, 4)], ids=["one", "two"])
@pytest.mark.parametrize("automatic, choice, goes", [
    (True, {}, True), (True, {"archive_removed": True}, True), (True, {"archive_removed": False}, False),
    (False, {}, None), (False, {"archive_removed": True}, True), (False, {"archive_removed": False}, None),
])
def test_an_omitted_choice_follows_the_archive_setting(agent, shelf, automatic, choice, goes, positions):
    _setting(automatic)
    app, token, _, args = _remove(agent, *positions)
    count = len(positions)
    review, _ = _confirm(app, token, {**args, **choice})
    assert review["removed_count"] == count and review["order_method"] == "remove"
    if goes:
        assert review["to_archive_count"] == count and review["archive_notice"] == GOES[count]
        assert review["source_tasks"] == [{
            "kind": "append", "selected_count": count, "matching_source_count": None,
            "affects_all_matching_copies": False,
        }]
        assert shelf.asked() == ["metadata"]
    else:
        assert review.get("archive_notice") == (STAYS_OUT[count] if goes is False else None)
        assert "to_archive_count" not in review and "source_tasks" not in review and not shelf.reads
    assert not JobExecution.query.count() and not shelf.requests


def test_nothing_removed_or_no_archive_reads_as_before(agent, shelf):
    app, token, _, args = _stage(agent, [{"op": "move", "position": 1, "to": 3}])
    review, _ = _confirm(app, token, args)
    assert not {"to_archive_count", "archive_notice", "source_tasks"} & review.keys()
    for invalid in (True, None):
        assert call(app, token, COMMIT, {**args, "archive_removed": invalid})["error"]["code"] == "invalid_input"
    db.session.delete(PlaylistPair.query.one())
    db.session.commit()
    app, token, _, args = _remove(agent, 1)
    review, _ = _confirm(app, token, args)
    assert not {"to_archive_count", "archive_notice", "source_tasks"} & review.keys()
    assert call(app, token, COMMIT, {**args, "archive_removed": True})["error"]["code"] == "not_found"
    assert not shelf.reads


def test_removed_songs_reach_the_archive_with_their_own_confirmation(agent, shelf):
    world = agent.queued.world
    app, token, _, args = _remove(agent, 1, 4)
    _, approval = _confirm(app, token, args)
    # Another song may reach the archive between the review and the yes. The step starts from the newest list.
    shelf.add([K])
    shelf.reads.clear()
    receipt = _data(app, token, "apply_preview", approval)
    assert shelf.asked() == ["metadata", "items", "metadata"]
    assert _data(app, token, "apply_preview", approval) == receipt
    saved = JobExecution.query.one()
    assert saved.payload["command"]["cleanup"][0]["archive_before"] == [OLD, K]
    assert _dispatch(agent, saved.id).state == "succeeded"
    assert world.uris == [X, H, X] and shelf.uris == [OLD, K]
    writes = list(world.requests)

    task, = _data(app, token, "list_cleanup", {"run_ref": receipt["run_ref"]})["items"]
    lookup = {"task_ref": task["task_ref"]}
    step = _data(app, token, "inspect_cleanup", lookup)
    assert step["kind"] == "append" and step["status"] == "ready" and step["selected_count"] == 2
    assert step["matching_source_count"] == 1
    preview = _data(app, token, "preview_cleanup_retry", {**lookup, "expected_revision": step["revision"]})
    confirm = {"preview_ref": preview["preview_ref"], "confirmed": True}
    accepted = _data(app, token, "apply_preview", confirm)
    child = JobExecution.query.filter_by(kind="workshop_archive_append").one()
    assert _dispatch(agent, child.id).state == "succeeded"
    assert shelf.uris == [OLD, K, K, FOURTH] and world.requests == writes
    assert _data(app, token, "apply_preview", confirm) == accepted
    done = _data(app, token, "inspect_cleanup", lookup)
    assert done["status"] == "complete" and not done["retry_allowed"]
    assert len(shelf.requests) == 1 and JobExecution.query.count() == 2


@pytest.mark.parametrize("before, rows, leaving", [
    pytest.param([K, X, H, X], [(1, K), (3, H)], [X, X], id="both-copies"),
    pytest.param([K, X, H, X], [(1, K), (2, X), (3, H)], [X], id="one-copy"),
    pytest.param([K, X, H], [(None, K), (2, X), (3, H)], [], id="added-again"),
    pytest.param([X, K, X], [(None, X), (2, K)], [X], id="one-of-two-added-again"),
    pytest.param([K, X, H], [(None, NEW), (None, H)], [K, X], id="replaced"),
    pytest.param([K, X, H], [(3, H), (1, K), (2, X)], [], id="moved"),
    pytest.param([K, X, H], [], [K, X, H], id="emptied"),
    pytest.param([X, K, X], [(1, X)], [K, X], id="old-order"),
])
def test_only_copies_that_leave_the_playlist_count_as_removed(before, rows, leaving):
    draft = [{"source": "live" if position else "catalog", "position": position or 1, "uri": uri}
             for position, uri in rows]
    assert cleanup._leaving(draft, before) == leaving


@pytest.mark.parametrize("case, code, retryable, reason", [
    ("busy", "playlist_busy", True, "The linked archive is busy. Try again shortly,"),
    ("review", "check_playlist", False, "The linked archive needs a review. In Workshop, open it, then open Tools "
                                        "and select Review playlist hold,"),
    ("full", "unsupported_change", False, "The linked archive is full. Make room there first,"),
    ("foreign", "not_found", False, "The linked archive cannot be opened in Spotify. Link another one first,"),
    ("deleted", "not_found", False, "The linked archive cannot be opened in Spotify. Link another one first,"),
    ("denied", "not_found", False, "The linked archive cannot be opened in Spotify. Link another one first,"),
    ("partial", "unavailable", True, "The linked archive could not be read completely. Try again shortly,"),
])
def test_an_archive_that_cannot_take_the_songs_names_the_way_out(
    agent, shelf, monkeypatch, case, code, retryable, reason,
):
    app, token, _, args = _remove(agent, 1, 4)
    _, approval = _confirm(app, token, args)
    if case in ("busy", "review"):
        monkeypatch.setattr(direct_order, "blocked_reason", lambda _, playlist: code if playlist == ARCHIVE else None)
    elif case == "full":
        shelf.fill(MAX_PLAYLIST_TRACKS - 1)
    elif case == "foreign":
        shelf.owner = "someone else"
    elif case == "partial":
        shelf.metadata_transform = lambda meta: {**meta, "items": None}
    else:
        shelf.status = {"deleted": 404, "denied": 403}[case]
    refusal = {"code": code, "retryable": retryable, "next_action": f"{reason} {WITHOUT}"}
    assert call(app, token, COMMIT, args)["error"] == refusal
    assert call(app, token, COMMIT, {**args, "archive_removed": True})["error"] == refusal
    assert call(app, token, "apply_preview", approval)["error"] == refusal
    assert not JobExecution.query.count() and not agent.queued.world.requests
    review, _ = _confirm(app, token, {**args, "archive_removed": False})
    assert review["archive_notice"] == STAYS_OUT[2]


def test_the_last_free_places_of_an_archive_can_be_used(agent, shelf):
    shelf.fill(MAX_PLAYLIST_TRACKS - 2)
    app, token, _, args = _remove(agent, 1, 4)
    review, _ = _confirm(app, token, args)
    assert review["to_archive_count"] == 2 and shelf.asked() == ["metadata"]


def test_an_archive_that_cannot_be_read_stops_the_save_and_names_the_way_out(agent, shelf):
    app, token, _, args = _remove(agent, 1)
    _, approval = _confirm(app, token, args)
    stamped = shelf.page_transform

    def unavailable(page):
        page["items"][0]["item"]["restrictions"] = {"reason": "market"}
        return stamped(page)

    shelf.page_transform = unavailable
    assert call(app, token, "apply_preview", approval)["error"] == {
        "code": "unsupported_change", "retryable": False,
        "next_action": f"The linked archive has items that cannot be checked. Take them out first, {WITHOUT}",
    }
    assert not JobExecution.query.count() and not agent.queued.world.requests


@pytest.mark.parametrize("change", ["off", "on", "unlinked", "relinked"])
def test_a_changed_archive_or_setting_needs_a_new_review(agent, shelf, change):
    _setting(change != "on")
    app, token, _, args = _remove(agent, 1)
    _, approval = _confirm(app, token, args)
    if change == "unlinked":
        db.session.delete(PlaylistPair.query.one())
    elif change == "relinked":
        PlaylistPair.query.one().archive_playlist_id = "another"
    else:
        _setting(change == "on")
    db.session.commit()
    assert call(app, token, "apply_preview", approval)["error"]["code"] == "review_changed"
    assert not JobExecution.query.count()


@pytest.mark.parametrize("choice", [False, True])
def test_an_explicit_choice_against_the_setting_is_what_gets_saved(agent, shelf, choice):
    _setting(not choice)
    app, token, _, args = _remove(agent, 1)
    _, approval = _confirm(app, token, {**args, "archive_removed": choice})
    _data(app, token, "apply_preview", approval)
    command = JobExecution.query.one().payload["command"]
    assert [task["track_uris"] for task in command.get("cleanup", [])] == ([[K]] if choice else [])


def test_a_return_and_a_removal_share_the_archive_in_the_order_listed(agent, shelf, monkeypatch):
    worlds = {PLAYLIST: agent.queued.world, ARCHIVE: shelf}
    monkeypatch.setattr(agent.queued.api, "get_playlist_summary", lambda key, **_: {
        "id": key, **worlds[key].get_playlist(key, skip_cache=True),
    }, raising=False)
    shelf.add([NEW])
    app, token, ref, args = _remove(agent, 1)
    listed = _data(app, token, "list_archived_tracks", {"playlist_ref": ref})
    oldest, = (row["occurrence_ref"] for row in listed["items"] if row["position"] == 1)
    staged = _data(app, token, "stage_archived", {
        **args, "archive_revision": listed["revision"], "occurrence_refs": [oldest],
    })
    assert staged["archive_count"] == 1
    review, approval = _confirm(app, token, _which(staged))
    assert [task["kind"] for task in review["source_tasks"]] == ["return", "append"]
    assert review["to_archive_count"] == 1 and review["cleanup_notice"].endswith("in the order listed.")
    receipt = _data(app, token, "apply_preview", approval)
    saved = JobExecution.query.one()
    assert saved.payload["command"]["cleanup"][1]["archive_before"] == [NEW]
    assert _dispatch(agent, saved.id).state == "succeeded"
    agent.queued.world.stamps = ["2026-01-01T00:00:00Z"] * len(agent.queued.world.uris)

    steps = _data(app, token, "list_cleanup", {"run_ref": receipt["run_ref"]})["items"]
    assert [step["kind"] for step in steps] == ["return", "append"]
    assert not _data(app, token, "inspect_cleanup", {"task_ref": steps[1]["task_ref"]})["retry_allowed"]
    for step in steps:
        lookup = {"task_ref": step["task_ref"]}
        view = _data(app, token, "inspect_cleanup", lookup)
        assert view["retry_allowed"], view
        preview = _data(app, token, "preview_cleanup_retry", {**lookup, "expected_revision": view["revision"]})
        _data(app, token, "apply_preview", {"preview_ref": preview["preview_ref"], "confirmed": True})
        child = JobExecution.query.order_by(JobExecution.id.desc()).first()
        assert _dispatch(agent, child.id).state == "succeeded"
    assert shelf.uris == [NEW, K]


def test_a_shared_playlist_never_promises_an_archive_step(agent, shelf):
    workspace, observed = agent.workspace_id, SimpleNamespace(track_uris=[K, X, H])
    body = {"playlist": PLAYLIST, "role": "library_collaborator",
            "rows": [{"source": "live", "position": 1, "uri": K}]}
    for choice in (None, False):
        removed = cleanup.removed_songs(workspace, body, observed, choice)
        assert removed.archive is None and removed.public == {"archive_notice": STAYS_OUT[2]}
    with pytest.raises(ToolError, match="unsupported_change") as refused:
        cleanup.removed_songs(workspace, body, observed, True)
    assert refused.value.next_action == (
        f"Songs removed from someone else's playlist cannot be archived here. Archive them by hand first, {WITHOUT}")


def test_the_command_line_shows_the_archive_step_and_the_way_out(agent, shelf, cli, monkeypatch):
    from raccoon_cli import render

    worlds = {PLAYLIST: agent.queued.world, ARCHIVE: shelf}
    monkeypatch.setattr(agent.queued.api, "get_playlist_summary", lambda key, **kwargs: {
        "id": key, **worlds[key].get_playlist(key, skip_cache=True),
    })
    ref = cli("playlist", "resolve", "--url", "https://open.spotify.com/playlist/playlist")["playlist_ref"]
    base = cli("workshop", "get", "--playlist-ref", ref)
    staged = cli("draft", "stage", "--playlist-ref", ref, "--expected-revision", base["revision"],
                 "--edits", json.dumps([{"op": "remove", "position": 4}, {"op": "remove", "position": 1}]))
    commit = ("workshop", "commit", "--draft-ref", staged["draft_ref"], "--expected-revision", staged["revision"])
    review = cli(*commit)
    assert {f"Archive notice  {GOES[2]}", "To archive count  2"} <= set(render.readable(review).splitlines())
    with monkeypatch.context() as streams:
        prompt = Terminal()
        streams.setattr(sys, "stdin", Terminal("no\n"))
        streams.setattr(sys, "stderr", prompt)
        cli("preview", "apply", "--preview-ref", review["preview_ref"], expected=4)
    assert GOES[2] in prompt.getvalue()
    monkeypatch.setattr(direct_order, "blocked_reason",
                        lambda _, playlist: "playlist_busy" if playlist == ARCHIVE else None)
    refused = cli(*commit, expected=5)
    assert refused["next_action"] == f"The linked archive is busy. Try again shortly, {WITHOUT}"
    assert cli(*commit, "--archive-removed", "false")["archive_notice"] == STAYS_OUT[2]
