"""A step refused after its save stays listed on the playlist and keeps no later save waiting."""

from types import SimpleNamespace

import pytest

from raccoon.models.db import PendingRaidTrack, PlaylistPair, RaidPlaylistLink, db
from raccoon.services.workshop_recovery import source_save_open, still_open
from raccoon.services.workspace_control import set_workspace_paused
from raccoon.spotify.exceptions import SpotifyQuotaExceededError, SpotifyWriteUnverifiedError
from tests.mutable_spotify import MutableSpotify, uri
from tests.paths import api_path
from tests.queued_operations import post_and_run, run_operation, worker_api
from tests.routes.test_mcp_writes import worker as worker
from tests.workspaces import workspace_of

SONGS = [uri(1), uri(2), uri(3)]
STEPS = {
    "archive": ("archive_append", "pair/archive"),
    "return": ("archive_restore", "pair/finalize-restore"),
    "inbox": ("raid_promotion", "pending-raids/finalize"),
}


class World(MutableSpotify):
    def get_playlist_tracks(self, playlist_id, **kwargs):
        return [{"id": u.rsplit(":", 1)[1], "uri": u, "name": u, "artists": [{"name": "Artist"}], "album": {},
                 "added_at": self.dates(playlist_id)[i]} for i, u in enumerate(self.playlists[playlist_id])]

    def dates(self, playlist_id):
        rows = self.get_playlist_items_raw(playlist_id, limit=100)["items"]
        return [row["added_at"] for row in rows]

    def change(self, playlist_id, uris):
        """Somebody, or a routine, changes the playlist outside this page."""
        self.playlists[playlist_id] = list(uris)
        self.revisions[playlist_id] += 1


class Page:
    """The requests the Workshop page sends, against the real routes and the real worker."""

    def __init__(self, client, world, monkeypatch):
        self.client, self.world = client, world
        with client.session_transaction() as session:
            token = dict(session["spotify_token"])
        monkeypatch.setattr("raccoon.routes.require_auth", lambda: worker_api(world, token))

    def unfinished(self):
        response = self.client.get(api_path("/workshop/target"))
        assert response.status_code == 200, response.get_json()
        return response.get_json().get("pending_source_save")

    def waits(self):
        """Whether the playlist's current state still asks for an earlier save to be settled."""
        scope = self.client.get(api_path("/session")).get_json()["setup"]["spotify_grant_scope"]
        response = self.client.get(api_path("/workshop/target/current-state"), headers={"X-Spotify-Grant-Scope": scope})
        assert response.status_code == 200, response.get_json()
        return response.get_json()["recovery_blocked"]

    def post(self, path, body, **headers):
        return post_and_run(self.client, self.world, api_path(path), json=body, headers={
            {"key": "Idempotency-Key", "parent": "X-Workshop-Parent"}[name]: value for name, value in headers.items()
        })

    def review(self, kind, name="step"):
        """The reviewed save for one kind of step, exactly as the page reads and sends it."""
        world, target = self.world, list(self.world.playlists["target"])
        source = "collection" if kind == "inbox" else "archive"
        read = self.client.get(api_path(
            f"/workshop/target/source-context?raid={int(kind == 'inbox')}&archive={int(kind != 'inbox')}",
        )).get_json()["raid" if kind == "inbox" else "archive"]
        body = {"source_playlist_id": source}
        if kind == "archive":
            desired, places = target[1:], [*range(1, len(target))]
            body.update(track_uris=[target[0]], baseline_track_uris=read["baseline_track_uris"])
        else:
            song = world.playlists[source][0]
            desired, places = [*target, song], [*range(len(target)), None]
            body["source_review"] = {"snapshot_id": read["snapshot_id"], "track_uris": [song]}
            if kind == "inbox":
                body["track_ids"] = [PendingRaidTrack.query.one().id]
            else:
                body["track_uris"] = [song]
        return {
            "baseline_track_uris": target, "track_uris": desired, "sources": places,
            "baseline_added_at": world.dates("target"), "baseline_snapshot_id": str(world.revisions["target"]),
            "reviewed_mode": "remove" if kind == "archive" else "add",
            "source_plan": {"steps": [
                {"key": name, "kind": STEPS[kind][0], "source_name": read["name"], "body": body},
            ]},
        }

    def save(self, reviewed, key="save"):
        saved = self.post("/workshop/target/commit", reviewed, key=key)
        assert saved.operation["state"] == "succeeded", saved.operation
        assert self.world.playlists["target"] == reviewed["track_uris"]

    def reorder(self, key):
        order = self.world.playlists["target"]
        self.save({"baseline_track_uris": list(order), "track_uris": order[::-1]}, key)

    def step(self, kind, receipt):
        task = receipt["tasks"][0]
        return self.post(f"/playlist/target/{STEPS[kind][1]}", task["body"], key=task["key"], parent=receipt["key"])


@pytest.fixture
def page(auth_client, worker, monkeypatch):
    worker["workshop_review_version"] = 1
    owner = workspace_of("user123")
    db.session.add_all([
        PlaylistPair(workspace_id=owner.id, production_playlist_id="target", archive_playlist_id="archive"),
        RaidPlaylistLink(workspace_id=owner.id, target_playlist_id="target", raid_playlist_id="collection"),
        PendingRaidTrack(workspace_id=owner.id, target_playlist_id="target", track_uri=uri(7),
                         track_name="Find", status="pending"),
    ])
    db.session.commit()
    world = World(SimpleNamespace(spotify_id="user123"), target=SONGS, archive=[uri(5), uri(6)], collection=[uri(7)])
    return Page(auth_client, world, monkeypatch)


def _changed(page, kind, changed):
    """Somebody changes a playlist after the review: the source before the save, the target before the step."""
    reviewed = page.review(kind)
    source = "collection" if kind == "inbox" else "archive"
    if changed == "source":
        page.world.change(source, [*page.world.playlists[source], uri(9)])
    page.save(reviewed)
    if changed == "target":
        page.world.change("target", page.world.playlists["target"][::-1])
    return reviewed["source_plan"]["steps"][0]


@pytest.mark.parametrize("kind", ["archive", "return", "inbox"])
@pytest.mark.parametrize("changed", ["target", "source"])
def test_a_refused_step_stays_listed_and_keeps_no_save_waiting(page, kind, changed):
    reviewed = _changed(page, kind, changed)
    receipt = page.unfinished()
    assert page.waits() and not receipt["children"]  # It has not been tried yet.
    writes = list(page.world.writes)
    refused = page.step(kind, receipt)
    result = refused.operation["result"]
    assert refused.operation["state"] == result["status"] == "failed", refused.operation
    assert (result["error_code"], result["retryable"]) == (f"{changed}_changed", False)
    assert refused.operation["progress"]["total_batches"] == 0 and page.world.writes == writes
    if kind == "inbox":  # All that its receipt says about the collection.
        assert result["source_status"] == "unknown"

    for number in range(3):
        assert not page.waits()
        listed = page.unfinished()
        assert listed["key"] == "save" and listed["refused"] == []
        assert listed["children"][0]["operation"]["id"] == refused.operation["id"]
        assert {key: listed["tasks"][0]["body"][key] for key in reviewed["body"]} == reviewed["body"]
        page.reorder(f"later-{number}")


def test_every_refused_step_is_listed_beside_the_newest(page):
    for number in range(3):
        reviewed = page.review("archive", f"step-{number}")
        if number < 2:
            page.world.change("archive", [*page.world.playlists["archive"], uri(20 + number)])
        page.save(reviewed, f"save-{number}")
        receipt = page.unfinished()
        assert receipt["key"] == f"save-{number}"
        page.step("archive", receipt)
        page.world.change("target", [uri(30 + number), *page.world.playlists["target"], uri(40 + number)])
    # The third step finished. The two before it are still there with their songs, newest first.
    listed = page.unfinished()
    assert [listed["key"], *(save["key"] for save in listed["refused"])] == ["save-1", "save-0"]
    songs = [save["tasks"][0]["body"]["track_uris"] for save in (listed, *listed["refused"])]
    assert songs == [[uri(30)], [uri(1)]] and not page.waits()

    # A step that can still run comes first. The refused ones stay beside it.
    page.save(page.review("return", "step-3"), "save-3")
    waiting = page.unfinished()
    assert page.waits() and waiting["key"] == "save-3"
    assert [save["key"] for save in waiting["refused"]] == ["save-1", "save-0"]
    reviewed = page.review("archive", "step-4")
    page.world.change("archive", [*page.world.playlists["archive"], uri(24)])
    page.save(reviewed, "save-4")
    newest = {"key": "save-4", "tasks": [{"key": "step-4", "body": {
        **reviewed["source_plan"]["steps"][0]["body"], "target_track_uris": reviewed["track_uris"],
    }}]}
    assert page.step("archive", newest).operation["state"] == "failed"
    waiting = page.unfinished()
    assert waiting["key"] == "save-3"
    assert [save["key"] for save in waiting["refused"]] == ["save-4", "save-1", "save-0"]
    page.save(page.review("archive", "step-5"), "save-5")  # save-3 can still run too, so it is not among the refused.
    waiting = page.unfinished()
    assert waiting["key"] == "save-5"
    assert [save["key"] for save in waiting["refused"]] == ["save-4", "save-1", "save-0"]
    assert waiting["operation"]["result"]["target_status"] == "saved"
    for save in waiting["refused"]:
        assert save["operation"]["result"] is None and save["operation"]["state"] == "succeeded"
        assert save["children"][0]["operation"]["result"]["error_code"] == "source_changed"


def test_a_step_that_can_be_tried_again_waits_only_while_the_playlist_is_as_saved(page):
    def no_quota(*args):
        raise SpotifyQuotaExceededError("Fictional quota refusal")

    page.save(page.review("archive"))
    page.world.faults[("add", "archive")] = no_quota
    refused = page.step("archive", page.unfinished())
    assert refused.operation["result"]["retryable"] is True and page.waits()
    saved = list(page.world.playlists["target"])
    page.world.change("target", saved[::-1])
    assert not page.waits() and page.unfinished()["key"] == "save"
    page.world.change("target", saved)
    assert page.waits()


def test_a_step_without_an_answer_stays_uncertain_and_keeps_the_save_waiting(page):
    def no_answer(*args):
        raise SpotifyWriteUnverifiedError("Fictional missing acknowledgment")

    page.save(page.review("archive"))
    page.world.faults[("add", "archive")] = no_answer
    unclear = page.step("archive", page.unfinished())
    assert (unclear.operation["state"], unclear.operation["result"]["status"]) == ("needs_attention", "unknown")
    page.world.change("target", page.world.playlists["target"][::-1])
    assert source_save_open(db.session, workspace_of("user123"), "target", page.world.playlists["target"])
    assert page.waits()
    assert page.unfinished()["children"][0]["operation"]["result"]["status"] == "unknown"


def _accepted(page):
    page.save(page.review("archive"))
    task, = page.unfinished()["tasks"]
    accepted = page.client.post(api_path("/playlist/target/pair/archive"), json=task["body"],
                                headers={"Idempotency-Key": "step"})
    assert accepted.status_code == 202 and page.waits()
    return accepted


def test_a_step_refused_before_it_was_planned_keeps_no_save_waiting(page):
    accepted = _accepted(page)
    PlaylistPair.query.one().archive_playlist_id = "another"
    db.session.commit()
    refused = run_operation(page.client, page.world, accepted.get_json()["operation_id"], accepted)
    assert (refused.operation["state"], refused.operation["progress"]) == ("failed", {})
    assert refused.operation["result"]["error_code"] == "source_changed"
    assert not page.waits() and page.unfinished()["key"] == "save"


@pytest.mark.parametrize("state, result, batches", [
    ("failed", {"status": "failed", "retryable": False}, 1),  # Nothing shows that no request was sent.
    ("needs_attention", {"status": "unknown", "retryable": True}, 1),
    ("failed", {"status": "unknown", "retryable": False}, 0),
])
def test_only_a_proven_refusal_is_over(state, result, batches):
    operation = {"state": state, "result": result, "progress": {"total_batches": batches}}
    receipt = {"tasks": [{"key": "step", "dependsOn": []}], "children": [{"key": "step", "operation": operation}],
               "track_uris": SONGS}
    assert still_open(receipt, SONGS[::-1])


def test_a_step_canceled_before_it_ran_keeps_no_save_waiting(page):
    _accepted(page)
    for paused in (True, False):
        set_workspace_paused(db.session, workspace_of("user123").id, paused)
    db.session.commit()
    child, = page.unfinished()["children"]
    assert (child["operation"]["state"], child["operation"]["result"]["target_status"]) == ("failed", "not_written")
    assert not page.waits()


def test_a_step_waiting_for_a_refused_one_is_over_with_it(page):
    reviewed = page.review("return")
    kept = reviewed["track_uris"][1:]
    append = {"key": "append", "kind": "archive_append", "source_name": "Archive", "body": {
        "source_playlist_id": "archive", "track_uris": [SONGS[0]], "baseline_track_uris": [uri(6)],
    }}
    reviewed["source_plan"]["steps"].append(append)
    reviewed.update(track_uris=kept, sources=[1, 2, None], reviewed_mode="replace")
    page.world.change("archive", [*page.world.playlists["archive"], uri(9)])
    page.save(reviewed)
    receipt = page.unfinished()
    assert receipt["tasks"][1]["dependsOn"] == ["step"] and page.waits()
    assert page.step("return", receipt).operation["state"] == "failed"
    assert not page.waits() and len(page.unfinished()["tasks"]) == 2
