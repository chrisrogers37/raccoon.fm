"""Manual snapshots can select an exact Workshop draft, independently of a commit."""

import json
import sys

from shuffify.models.db import PlaylistSnapshot
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_owner_drafts import _apply, _grant, _stage, _which, _write
from tests.routes.test_owner_routines import Terminal, cli_for
from tests.routes.test_owner_selections import URL, _read
from tests.routes.test_owner_selections import choices as choices
from tests.services.operations.test_crash_recovery import uri

TOOL = "preview_snapshot_create"
NOTE = "Before this week's show"


def test_snapshot_preserves_private_description_and_duplicate_order_in_the_draft(choices):
    _grant(choices)
    opened = _stage(choices, [{"op": "move", "position": 3, "to": 1}])
    request = {"playlist_ref": choices.target, **_which(opened), "description": NOTE}
    review = _write(choices, TOOL, **request)
    assert review["source"] == "workshop_draft" and review["expected_revision"] == opened["revision"]
    assert review["description_length"] == len(NOTE) and NOTE not in json.dumps(review)
    assert not PlaylistSnapshot.query.count()
    receipt = _apply(choices, review)
    assert receipt["track_count"] == 3 and receipt["changes_spotify"] is False
    saved = PlaylistSnapshot.query.one()
    assert saved.trigger_description == NOTE and saved.track_uris == [uri(1), uri(1), uri(2)]
    assert _read(choices, "get_draft", draft_ref=opened["draft_ref"]) == opened


def test_snapshot_rejects_discarded_or_mutated_draft_and_stale_live_selection(choices):
    _grant(choices)
    opened = _stage(choices)
    request = {"playlist_ref": choices.target, **_which(opened)}
    invalid = {"playlist_ref": choices.target, "draft_ref": opened["draft_ref"]}
    assert call(choices.app, choices.token, TOOL, invalid)["error"]["code"] == "invalid_input"
    review = _write(choices, TOOL, **request)
    changed = _read(choices, "stage_draft", **request, edits=[{"op": "remove", "position": 1}])
    decision = {"preview_ref": review["preview_ref"], "confirmed": True}
    assert call(choices.app, choices.token, "apply_preview", decision)["error"]["code"] == "review_changed"
    current = _write(choices, TOOL, playlist_ref=choices.target, **_which(changed))
    _read(choices, "discard_draft", **_which(changed))
    decision["preview_ref"] = current["preview_ref"]
    assert call(choices.app, choices.token, "apply_preview", decision)["error"]["code"] == "not_found"
    live = _read(choices, "get_workshop", playlist_ref=choices.target)
    fresh = _write(choices, TOOL, playlist_ref=choices.target, expected_revision=live["revision"])
    decision["preview_ref"] = fresh["preview_ref"]
    choices.api.snap += "changed"
    assert call(choices.app, choices.token, "apply_preview", decision)["error"]["code"] == "review_changed"
    assert not PlaylistSnapshot.query.count()


def test_cli_snapshot_draft_arguments(choices, monkeypatch, capsys):
    cli = cli_for(choices.app, choices.owner, monkeypatch, capsys)
    ref = cli("playlist", "resolve", "--url", URL)["playlist_ref"]
    revision = cli("workshop", "get", "--playlist-ref", ref)["revision"]
    draft = cli("draft", "stage", "--playlist-ref", ref, "--expected-revision", revision, "--edits",
                json.dumps([{"op": "remove", "position": 3}]))
    review = cli("snapshot", "create", "--playlist-ref", ref, "--draft-ref", draft["draft_ref"],
                 "--expected-revision", draft["revision"], "--description", NOTE)
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("y\n"))
        streams.setattr(sys, "stderr", Terminal())
        result = cli("preview", "apply", "--preview-ref", review["preview_ref"])
    assert result["status"] == "applied" and result["track_count"] == 2
    assert PlaylistSnapshot.query.one().trigger_description == NOTE
