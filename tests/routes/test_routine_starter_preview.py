"""The starter example reads the current owned order and preserves pins and occurrences."""

import random
from collections import Counter
from datetime import datetime
from unittest.mock import ANY, Mock, call

import pytest
from sqlalchemy import event

from raccoon.models.db import Schedule, TrackLock, db
from raccoon.services.track_lock_service import TrackLockService
from raccoon.services.workspace_control import set_workspace_paused, withdraw_workspace
from tests.workspaces import saved_workspace, workspace_of

PREVIEW = "/api/playlist/target/routines/starter-preview"


def _item(letter, name=None):
    return {"item": {
        "uri": f"spotify:track:{letter * 22}", "name": name or letter, "artists": [{"name": "Artist"}],
    }}


@pytest.fixture
def spotify(db_app, monkeypatch):
    db_app.config.update(SCHEDULER_ENABLED=True)
    api = Mock(spec=["get_playlist_summary", "get_playlist_items_raw"])
    auth = Mock(return_value=api)
    monkeypatch.setattr("raccoon.routes.require_auth", auth)
    _order(api, [_item("A"), _item("B")])
    return api, auth


def _order(api, items, *, owner="user123", collaborative=False, snapshot="stable"):
    api.get_playlist_summary.return_value = {
        "name": "Morning Mix", "owner": {"id": owner}, "collaborative": collaborative,
        "snapshot_id": snapshot, "items": {"total": len(items)},
    }
    api.get_playlist_items_raw.return_value = {"items": items, "offset": 0, "total": len(items), "next": None}


def test_preview_is_stable_read_only_and_lists_exact_scoped_candidates(auth_client, spotify):
    api, _ = spotify
    items = [_item("A", "First A"), _item("B"), _item("A", "Second A"), _item("C"), _item("D")]
    _order(api, items)
    workspace = workspace_of("user123")
    other = saved_workspace("other")
    TrackLockService.toggle_lock(workspace.id, "target", items[2]["item"]["uri"], 2)
    TrackLockService.toggle_lock(workspace.id, "target", items[3]["item"]["uri"], 0)  # stale position
    schedules = [
        Schedule(workspace_id=workspace.id, target_playlist_id="target", job_type="shuffle",
                 schedule_type="interval", schedule_value="every_6h", is_enabled=False),
        Schedule(workspace_id=workspace.id, target_playlist_id="target", job_type="shuffle",
                 schedule_type="cron", schedule_value="0 9 * * mon", timezone="America/New_York"),
        Schedule(workspace_id=workspace.id, target_playlist_id="target", job_type="raid"),
        Schedule(workspace_id=workspace.id, target_playlist_id="different", job_type="shuffle"),
        Schedule(workspace_id=other.id, target_playlist_id="target", job_type="shuffle"),
    ]
    db.session.add_all(schedules)
    db.session.commit()
    writes = []

    def observe(_connection, _cursor, statement, _params, _context, _executemany):
        if statement.lstrip().split(maxsplit=1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    event.listen(db.engine, "before_cursor_execute", observe)
    try:
        state = random.getstate()
        response = auth_client.get(PREVIEW)
        repeated = auth_client.get(PREVIEW)
        assert random.getstate() == state
    finally:
        event.remove(db.engine, "before_cursor_execute", observe)

    assert response.status_code == 200 and response.json == repeated.json
    assert response.headers["Cache-Control"] == "no-store"
    assert set(response.json) == {"success", "playlist", "example", "candidates"}
    assert response.json["success"] is True
    assert response.json["playlist"] == {"id": "target", "name": "Morning Mix"}
    before, after = (response.json["example"][key] for key in ("before", "after"))
    assert [row["position"] for row in before] == [row["position"] for row in after] == list(range(1, 6))
    assert Counter(row["title"] for row in before) == Counter(row["title"] for row in after)
    assert before[2] == after[2] == {"position": 3, "title": "Second A", "artist": "Artist", "locked": True}
    assert sum(row["locked"] for row in before) == sum(row["locked"] for row in after) == 1
    assert response.json["candidates"] == [
        {"id": schedules[0].id, "label": f"Shuffle routine #{schedules[0].id}", "timing": "Every 6 hours"},
        {"id": schedules[1].id, "label": f"Shuffle routine #{schedules[1].id}",
         "timing": "Every Monday at 09:00 America/New_York"},
    ]
    assert api.mock_calls == [
        call.get_playlist_summary("target", include_revision=True),
        call.get_playlist_items_raw("target", fields=ANY, limit=50, offset=0),
        call.get_playlist_summary("target", include_revision=True),
    ] * 2
    assert writes == []


@pytest.mark.parametrize(("snapshot", "moved"), [("moves", [7, 9]), ("move", [])])
def test_preview_shows_later_moves_and_allows_an_unchanged_draw(auth_client, spotify, snapshot, moved):
    api, _ = spotify
    items = [_item(letter) for letter in "ABCDEFGHI"]
    _order(api, items, snapshot=snapshot)
    workspace_id = workspace_of("user123").id
    for position in range(8):
        if position != 6:
            TrackLockService.toggle_lock(workspace_id, "target", items[position]["item"]["uri"], position)
    response = auth_client.get(PREVIEW)
    assert response.status_code == 200, response.json
    before, after = (response.json["example"][key] for key in ("before", "after"))
    assert len(before) == len(after) == 6
    assert [row["position"] for row in before] == [row["position"] for row in after]
    assert [old["position"] for old, new in zip(before, after) if old["title"] != new["title"]] == moved


def test_preview_lists_existing_shuffle_when_pins_prevent_a_new_one(auth_client, spotify):
    workspace_id = workspace_of("user123").id
    TrackLockService.toggle_lock(workspace_id, "target", _item("A")["item"]["uri"], 0)
    exact = Schedule(workspace_id=workspace_id, target_playlist_id="target", job_type="shuffle",
                     schedule_type="interval", schedule_value="every_6h")
    db.session.add_all([exact, Schedule(workspace_id=workspace_id, target_playlist_id="target", job_type="raid")])
    db.session.commit()

    response = auth_client.get(PREVIEW)

    assert response.status_code == 200
    assert response.json == {
        "success": True,
        "playlist": {"id": "target", "name": "Morning Mix"},
        "example": None,
        "candidates": [{"id": exact.id, "label": f"Shuffle routine #{exact.id}", "timing": "Every 6 hours"}],
    }


@pytest.mark.parametrize("lock_order", ["AB", "BA"])
@pytest.mark.parametrize("slot_zero", ["A", "B"])
def test_preview_holds_the_exact_row_when_legacy_locks_share_a_slot(auth_client, spotify, lock_order, slot_zero):
    api, _ = spotify
    stale = "B" if slot_zero == "A" else "A"
    items = [_item(slot_zero, "Matching row"), _item(stale), _item(slot_zero, "Other copy"), _item("C")]
    _order(api, [{**item, "added_at": "2026-01-01T00:00:00Z"} for item in items])
    workspace_id = workspace_of("user123").id
    db.session.add_all([
        TrackLock(workspace_id=workspace_id, spotify_playlist_id="target", track_uri=_item(letter)["item"]["uri"],
                  position=0, created_at=datetime.fromisoformat("2026-01-15T00:00:00Z"))
        for letter in lock_order
    ])
    db.session.commit()

    response = auth_client.get(PREVIEW)

    assert response.status_code == 200, response.json
    before, after = (response.json["example"][key] for key in ("before", "after"))
    assert before[0] == after[0] == {"position": 1, "title": "Matching row", "artist": "Artist", "locked": True}
    assert [row["position"] for row in before if row["locked"]] == [1]
    assert [row["position"] for row in after if row["locked"]] == [1]


@pytest.mark.parametrize("mixed", [False, True], ids=["legacy-only", "with-dated-pin"])
def test_preview_matches_routine_slots_for_relocated_copies(auth_client, spotify, mixed):
    api, _ = spotify
    january, february = "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"
    items = [{**_item("A", "February"), "added_at": february}, _item("B"),
             {**_item("A", "January"), "added_at": january}, _item("C")]
    _order(api, items)
    workspace_id = workspace_of("user123").id
    uri = items[0]["item"]["uri"]
    db.session.add(TrackLock(workspace_id=workspace_id, spotify_playlist_id="target", track_uri=uri,
                             position=0, created_at=datetime.fromisoformat("2026-01-15T00:00:00Z")))
    if mixed:
        db.session.add(TrackLock(workspace_id=workspace_id, spotify_playlist_id="target", track_uri=uri,
                                 position=2, occurrence_added_at=datetime.fromisoformat(february)))
    db.session.commit()

    response = auth_client.get(PREVIEW)

    assert response.status_code == 200, response.json
    before, after = (response.json["example"][key] for key in ("before", "after"))
    expected = ["February", "January"] if mixed else ["February"]
    for rows in (before, after):
        assert [row["title"] for row in rows if row["locked"]] == expected
    assert before[0] == after[0]
    if mixed:
        assert before[2] == after[2]


@pytest.mark.parametrize(("rows", "locked_slot"), [
    (("date", "other"), 0),
    (("other", "date"), 1),
    ((None, "other"), None),
    (("date", None), None),
    (("date", "date"), None),
])
def test_preview_resolves_only_a_complete_unique_dated_pin(auth_client, spotify, rows, locked_slot):
    api, _ = spotify
    date = "2026-10-16T00:00:00Z"
    dates = {"date": date, "other": "2026-10-17T00:00:00Z", None: None}
    items = [{**_item("A", title), "added_at": dates[key]} for key, title in zip(rows, ("First A", "Second A"))]
    _order(api, [*items, _item("B"), _item("C")])
    workspace_id = workspace_of("user123").id
    TrackLockService.toggle_lock(
        workspace_id, "target", items[0]["item"]["uri"], 0, added_at=datetime.fromisoformat(date),
    )

    response = auth_client.get(PREVIEW)

    if locked_slot is None:
        assert (response.status_code, response.json["error_code"]) == (422, "starter_playlist_ineligible")
        assert "Remove the affected lock in Workshop" in response.json["message"]
        assert "example" not in response.json
    else:
        assert response.status_code == 200, response.json
        before, after = (response.json["example"][key] for key in ("before", "after"))
        assert [index for index, row in enumerate(before) if row["locked"]] == [locked_slot]
        assert before[locked_slot] == after[locked_slot]


def test_preview_rechecks_the_gate_after_reading_playlist_data(auth_client, db_app, spotify):
    api, _ = spotify

    def read_items(*_args, **_kwargs):
        db_app.config["SCHEDULER_ENABLED"] = False
        return api.get_playlist_items_raw.return_value

    api.get_playlist_items_raw.side_effect = read_items
    response = auth_client.get(PREVIEW)
    assert response.status_code == 409
    assert response.json["error_code"] == "starter_unavailable"
    assert "example" not in response.json and "candidates" not in response.json


@pytest.mark.parametrize("refusal", ["scheduler", "paused", "withdrawn", "unsigned", "malformed"])
def test_preview_refuses_before_spotify_preflight(auth_client, db_app, spotify, refusal):
    _, auth = spotify
    client, url = auth_client, PREVIEW
    workspace_id = workspace_of("user123").id
    if refusal == "scheduler":
        db_app.config["SCHEDULER_ENABLED"] = False
    elif refusal == "paused":
        set_workspace_paused(db.session, workspace_id, True)
        db.session.commit()
    elif refusal == "withdrawn":
        withdraw_workspace(db.session, workspace_id)
        db.session.commit()
    elif refusal == "unsigned":
        client = db_app.test_client()
    else:
        url = PREVIEW.replace("target", "bad-id")

    response = client.get(url)
    assert response.status_code == {"withdrawn": 401, "unsigned": 401, "malformed": 400}.get(refusal, 409)
    assert response.headers["Cache-Control"] == "no-store"
    assert "example" not in response.json and "candidates" not in response.json
    auth.assert_not_called()


@pytest.mark.parametrize("refusal", [
    "foreign", "collaborative", "ownership_changed", "unsupported", "identical", "pinned", "incomplete", "stale",
])
def test_preview_distinguishes_incomplete_reads_from_ineligible_targets(auth_client, spotify, refusal):
    api, _ = spotify
    workspace_id = workspace_of("user123").id
    if refusal not in ("identical", "pinned"):
        db.session.add(Schedule(workspace_id=workspace_id, target_playlist_id="target", job_type="shuffle"))
        db.session.commit()
    if refusal in ("foreign", "collaborative"):
        _order(api, [_item("A"), _item("B")], owner="other", collaborative=refusal == "collaborative")
    elif refusal == "unsupported":
        _order(api, [_item("A"), {"item": None}])
    elif refusal == "identical":
        _order(api, [_item("A"), _item("A")])
    elif refusal == "pinned":
        TrackLockService.toggle_lock(workspace_id, "target", _item("A")["item"]["uri"], 0)
    elif refusal == "incomplete":
        api.get_playlist_items_raw.return_value["offset"] = 1
    else:
        metadata = api.get_playlist_summary.return_value
        changed = {"snapshot_id": "changed"} if refusal == "stale" else {"owner": {"id": "other"}}
        api.get_playlist_summary.side_effect = [metadata, {**metadata, **changed}]

    response = auth_client.get(PREVIEW)
    assert "example" not in response.json and "candidates" not in response.json
    if refusal in ("incomplete", "stale"):
        assert response.status_code == 503
        assert response.json["error_code"] == "starter_playlist_unavailable"
        assert response.json["retryable"] is True
    else:
        assert response.status_code == 422
        assert response.json["error_code"] == "starter_playlist_ineligible"
    if refusal in ("foreign", "collaborative"):
        api.get_playlist_items_raw.assert_not_called()
