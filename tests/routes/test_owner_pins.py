"""Explicit position, saved identity and exact duplicate proof for terminal and connector pins."""

import json
import sys
from dataclasses import replace
from unittest.mock import patch

import jsonschema
import pytest

from shuffify.models.db import ActivityLog, TrackLock, db
from shuffify.services import agent_read
from shuffify.services.agent_read import ToolError
from shuffify.services.playlist_lock import PlaylistBusyError
from shuffify.services.track_lock_service import TrackLockService
from shuffify.services.workshop_commit_service import UnsupportedPlaylistItems, WorkshopCommitService
from tests.routes.test_agent_connections import BASE
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_cli_oauth import issue
from tests.routes.test_mcp_playlist_targets import D1, D2, DUP, H, K, connected, observed, provider, ref_of
from tests.routes.test_mcp_playlist_targets import api as api
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_owner_routines import Terminal, cli_for


@pytest.fixture
def pins(db_app, api):
    db_app.config["PUBLIC_ORIGIN"] = ORIGIN
    owner, wid, token, grant = connected(db_app)
    assert owner.post(f"{BASE}/grants/{grant}/write-access", json={"write_enabled": True}).status_code == 200
    current = observed((K, None), (DUP, D1.isoformat()), (H, None), (DUP, D2.isoformat()))
    with provider(api), patch.object(WorkshopCommitService, "read_complete", return_value=current) as read:
        ref = ref_of(db_app, token)
        yield db_app, wid, token, ref, owner, read
        assert not api.writes


def _page(pins, **kwargs):
    app, _, token, ref, *_ = pins
    result = call(app, token, "list_pins", {"playlist_ref": ref, **kwargs})["data"]
    jsonschema.validate(result, agent_read._DATA["list_pins"])
    return result


def _preview(pins, action, **selection):
    app, _, token, ref, *_ = pins
    args = {"playlist_ref": ref, "expected_revision": _page(pins)["revision"]}
    if action == "clear":
        return call(app, token, "preview_pin_clear", {**args, **selection})
    return call(app, token, "preview_pin_update", {**args, "action": action, **selection})


def _apply(pins, review):
    app, _, token, *_ = pins
    args = {"preview_ref": review["data"]["preview_ref"], "confirmed": True}
    return call(app, token, "apply_preview", args)


def test_distinct_copies_30_days_permanent_exact_remove_clear_and_replay(pins):
    app, wid, token, ref, owner, read = pins
    detail = call(app, token, "get_pin", {"playlist_ref": ref, "position": 4})["data"]
    jsonschema.validate(detail, agent_read._DATA["get_pin"])
    assert detail["position"] == 4 and detail["pin"] is None and detail["proof"] == "date"
    first = _preview(pins, "pin", position=4)
    assert first["data"]["lifetime_days"] == 30 and first["data"]["spotify_write_now"] is False
    assert not _page(pins)["items"]
    receipt = _apply(pins, first)
    assert receipt["ok"] and receipt["data"]["tier"] == "standard" and receipt["data"]["expires_at"]
    pin_ref = receipt["data"]["pin_ref"]
    assert _apply(pins, first) == receipt
    assert _preview(pins, "pin", position=4)["data"]["status"] == "no_changes"
    assert _apply(pins, _preview(pins, "pin", position=2))["ok"]
    page = _page(pins, limit=1)
    assert page["items"][0]["stored_position"] == 2
    assert _page(pins, cursor=page["next_cursor"])["items"][0]["pin_ref"] == pin_ref
    upgraded = _apply(pins, _preview(pins, "make_permanent", pin_ref=pin_ref))
    assert upgraded["data"]["tier"] == "super" and upgraded["data"]["expires_at"] is None
    assert _preview(pins, "make_permanent", position=4)["data"]["status"] == "no_changes"
    with app.app_context():
        locks = TrackLockService.get_locks_for_playlist(wid, "target")
        assert {(row.position, row.occurrence_added_at, row.lock_tier) for row in locks} == {
            (1, D1, "standard"), (3, D2, "super"),
        }
        assert ActivityLog.query.filter_by(workspace_id=wid, activity_type="track_lock").count() == 3
    release = _preview(pins, "unpin", pin_ref=pin_ref)
    assert _apply(pins, release)["data"]["removed"] == 1
    remaining = _page(pins)["items"]
    assert len(remaining) == 1 and remaining[0]["current_position"] == 2
    clear = _preview(pins, "clear")
    assert _apply(pins, clear)["data"]["removed"] == 1
    assert not _page(pins)["items"]
    text = json.dumps([detail, first, receipt, page, upgraded, release, clear])
    assert all(value not in text for value in (DUP, "spotify:", "Morning Mix", "Artist", D2.isoformat(), "Song"))
    assert read.call_args.kwargs["require_owner"] is True


def test_playlist_reorder_and_changed_pins_reject_old_previews(pins):
    app, wid, _, _, _, read = pins
    preview = _preview(pins, "pin", position=4)
    original = read.return_value
    read.return_value = observed((K, None), (DUP, D2.isoformat()), (H, None), (DUP, D1.isoformat()))
    assert _apply(pins, preview)["error"]["code"] == "review_changed"
    read.return_value = replace(original, snapshot_id="changed")
    assert _apply(pins, preview)["error"]["code"] == "review_changed"
    read.return_value = original
    with app.app_context():
        TrackLockService.toggle_lock(wid, "target", DUP, 1, added_at=D1)
    assert _apply(pins, preview)["error"]["code"] == "review_changed"
    assert _page(pins)["active_pin_count"] == 1


def test_snapshot_bound_tied_dates_unresolvable_pin_can_be_removed_only_by_reference(pins):
    app, wid, token, ref, _, read = pins
    tied = observed((DUP, D1.isoformat()), (DUP, D1.isoformat()))
    read.return_value = replace(tied, snapshot_id=None)
    assert _preview(pins, "pin", position=2)["error"]["code"] == "pin_unresolved"
    read.return_value = tied
    preview = _preview(pins, "pin", position=2)
    assert preview["data"]["proof"] == "snapshot"
    pin_ref = _apply(pins, preview)["data"]["pin_ref"]
    with app.app_context():
        row = TrackLock.query.filter_by(workspace_id=wid).one()
        assert row.occurrence_snapshot_id == tied.snapshot_id and row.position == 1
    read.return_value = replace(tied, snapshot_id="next")
    detail = call(app, token, "get_pin", {"playlist_ref": ref, "pin_ref": pin_ref})["data"]
    assert detail["proof"] == "unresolved" and detail["position"] is None
    assert _preview(pins, "unpin", position=2)["error"]["code"] == "pin_unresolved"
    assert _preview(pins, "make_permanent", pin_ref=pin_ref)["error"]["code"] == "pin_unresolved"
    read.side_effect = UnsupportedPlaylistItems()
    assert _apply(pins, _preview(pins, "unpin", pin_ref=pin_ref))["ok"]


def test_pin_refusal_busy_and_atomic_rollback(pins):
    app, wid, token, ref, *_ = pins
    for args in ({"position": True}, {"position": 0}, {"position": 5}, {"position": 1, "pin_ref": "A" * 32}):
        assert call(app, token, "get_pin", {"playlist_ref": ref, **args})["error"]["code"] == "invalid_input"
    preview = _preview(pins, "pin", position=2)
    with patch("shuffify.services.owner.pins.mutate_pins", side_effect=PlaylistBusyError):
        assert _apply(pins, preview)["error"]["code"] == "playlist_busy"
    with patch("shuffify.services.agent_writes._finish", side_effect=ToolError("review_changed")):
        assert _apply(pins, preview)["error"]["code"] == "review_changed"
    assert _page(pins)["active_pin_count"] == 0
    with app.app_context():
        assert ActivityLog.query.filter_by(workspace_id=wid, activity_type="track_lock").count() == 0
    assert _apply(pins, preview)["ok"]


def test_cli_reads_do_not_accept_another_grants_playlist_reference(pins):
    app, _, _, ref, owner, _ = pins
    headers = {"Authorization": f"Bearer {issue(app, owner)['access_token']}"}
    cli = app.test_client()
    assert cli.post("/api/owner/v1/pins/list", json={"playlist_ref": ref}, headers=headers).status_code == 404
    own = cli.post("/api/owner/v1/playlists/resolve", json={"name": "Morning Mix"}, headers=headers).json["data"]
    page = cli.post("/api/owner/v1/pins/list", json={"playlist_ref": own["playlist_ref"]}, headers=headers)
    assert page.json["data"]["active_pin_count"] == 0


def test_terminal_confirms_one_duplicate_and_connector_reads_the_same_saved_pin(pins, monkeypatch, capsys):
    app, _, _, _, owner, _ = pins
    cli = cli_for(app, owner, monkeypatch, capsys)
    page = cli("library", "list", "--name", "Morning Mix")
    [item] = page["items"]
    playlist = ("--playlist-ref", item["playlist_ref"])
    detail = cli("pin", "get", *playlist, "--position", "4")
    assert detail["pin"] is None and detail["proof"] == "date"
    preview = cli("pin", "update", *playlist, "--action", "pin", "--position", "4",
                  "--expected-revision", detail["revision"])
    assert preview["position"] == 4 and not _page(pins)["items"]
    apply = ("preview", "apply", "--preview-ref", preview["preview_ref"])
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli(*apply)
    assert receipt == cli(*apply)
    [pin] = _page(pins)["items"]
    assert pin["pin_ref"] == receipt["pin_ref"] and pin["current_position"] == 4
    assert cli("pin", "get", *playlist, "--pin-ref", pin["pin_ref"])["pin"] == pin
    assert cli("pin", "get", *playlist, "--position", "2")["pin"] is None


def _pin(pins, position):
    return _apply(pins, _preview(pins, "pin", position=position))["data"]["pin_ref"]


def test_cli_and_mcp_review_same_subset_keep_unselected_copy_and_replay(pins, monkeypatch, capsys):
    app, wid, token, _, owner, _ = pins
    first, keep, last = (_pin(pins, slot) for slot in (1, 2, 4))
    cli = cli_for(app, owner, monkeypatch, capsys)
    [item] = cli("library", "list", "--name", "Morning Mix")["items"]
    playlist = ("--playlist-ref", item["playlist_ref"])
    page = cli("pin", "list", *playlist)
    command = ("pin", "clear", *playlist, "--expected-revision", page["revision"], "--pin-refs")
    for invalid in ([], [first, first]):
        assert cli(*command, json.dumps(invalid), expected=2)["code"] == "invalid_input"
    review = cli(*command, json.dumps([last, first]))
    connector = _preview(pins, "clear", pin_refs=[first, last])
    assert review["selection"] == "selected" and review["remove_count"] == 2
    assert review["selected_pins"] == connector["data"]["selected_pins"] == [page["items"][0], page["items"][2]]
    assert review["revision"] == page["revision"] and review["active_pin_count"] == 3
    assert cli("preview", "get", "--preview-ref", review["preview_ref"]) == review
    assert review["spotify_write_now"] is False and _page(pins)["active_pin_count"] == 3
    assert call(app, token, "apply_preview", {
        "confirmed": True, "preview_ref": review["preview_ref"],
    })["error"]["code"] == "not_found"
    apply = ("preview", "apply", "--preview-ref", review["preview_ref"])
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli(*apply)
    assert receipt["removed"] == 2 and receipt["pin_refs"] == [first, last]
    assert cli(*apply) == receipt
    assert _apply(pins, connector)["error"]["code"] == "review_changed"
    [survivor] = _page(pins)["items"]
    assert survivor["pin_ref"] == keep and survivor["current_position"] == 2
    with app.app_context():
        assert TrackLock.query.filter_by(workspace_id=wid).one().occurrence_added_at == D1
        assert ActivityLog.query.filter_by(workspace_id=wid, activity_type="track_unlock").count() == 1


def test_clear_rejects_empty_duplicate_unknown_foreign_and_stale_pins(pins):
    app, wid, token, playlist, *_ = pins
    pin = _pin(pins, 2)
    args = {"playlist_ref": playlist, "expected_revision": _page(pins)["revision"]}
    with app.app_context():
        key = agent_read.parse_ref("pin", wid, pin)
        other_playlist = TrackLockService.toggle_lock(wid, "other", K, 0)
        unknown = agent_read.make_ref("pin", wid, key + 1000)
        foreign = agent_read.make_ref("pin", wid + 1, key)
        wrong_target = agent_read.make_ref("pin", wid, other_playlist["id"])
    for refs in (None, [], [pin, pin], [pin, 2], [pin, "bad"]):
        assert call(app, token, "preview_pin_clear", {**args, "pin_refs": refs})["error"]["code"] == "invalid_input"
    for ref in (unknown, foreign, wrong_target):
        assert call(app, token, "preview_pin_clear", {**args, "pin_refs": [pin, ref]})["error"]["code"] == "not_found"
    review = call(app, token, "preview_pin_clear", {**args, "pin_refs": [pin]})
    _pin(pins, 4)  # Even a change outside this subset invalidates the reviewed pin revision.
    assert call(app, token, "preview_pin_clear", {**args, "pin_refs": [pin]})["error"]["code"] == "review_changed"
    assert _apply(pins, review)["error"]["code"] == "review_changed"
    assert _page(pins)["active_pin_count"] == 2


def test_mcp_subset_atomic_on_incomplete_delete_or_lost_receipt_and_all_remains_available(pins):
    app, wid, *_ = pins
    first, keep, last = (_pin(pins, slot) for slot in (1, 2, 4))
    review = _preview(pins, "clear", pin_refs=[first, last])
    original = TrackLockService.bulk_unlock

    def short_delete(*args, lock_ids, **kwargs):
        return original(*args, lock_ids=lock_ids[:1], **kwargs)

    with patch.object(TrackLockService, "bulk_unlock", side_effect=short_delete):
        assert _apply(pins, review)["error"]["code"] == "review_changed"
    with patch("shuffify.services.agent_writes._finish", side_effect=ToolError("review_expired")):
        assert _apply(pins, review)["error"]["code"] == "review_expired"
    assert [pin["pin_ref"] for pin in _page(pins)["items"]] == [first, keep, last]
    with app.app_context():
        assert ActivityLog.query.filter_by(workspace_id=wid, activity_type="track_unlock").count() == 0
    receipt = _apply(pins, review)
    assert receipt["data"]["pin_refs"] == [first, last] and receipt["data"]["removed"] == 2
    assert _apply(pins, review) == receipt
    assert _preview(pins, "clear", pin_refs=[first, keep])["error"]["code"] == "not_found"
    all_pins = _preview(pins, "clear")
    assert all_pins["data"]["selection"] == "all" and all_pins["data"]["remove_count"] == 1
    assert _apply(pins, all_pins)["data"]["removed"] == 1
    assert _preview(pins, "clear")["data"]["status"] == "no_changes"


def test_maximum_subset_spans_pages_and_only_releases_named_unresolved_pins(pins):
    app, wid, _, _, _, read = pins
    read.side_effect = UnsupportedPlaylistItems()
    with app.app_context():
        db.session.add_all(TrackLock(workspace_id=wid, spotify_playlist_id="target", track_uri=DUP,
                                     position=slot, lock_tier="super") for slot in range(101))
        db.session.commit()
    page = _page(pins, limit=50)
    second = _page(pins, limit=50, cursor=page["next_cursor"])
    tail = _page(pins, cursor=second["next_cursor"])
    subset = page["items"] + second["items"]
    refs = [pin["pin_ref"] for pin in subset]
    [survivor] = tail["items"]
    assert _preview(pins, "clear", pin_refs=refs + [survivor["pin_ref"]])["error"]["code"] == "invalid_input"
    review = _preview(pins, "clear", pin_refs=refs)
    assert review["data"]["selected_pins"] == subset and all(pin["proof"] == "unresolved" for pin in subset)
    assert _apply(pins, review)["data"]["removed"] == 100
    assert _page(pins)["items"] == [survivor]
