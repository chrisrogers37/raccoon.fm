"""A Workshop baseline can identify indistinguishable copies only within one Spotify revision."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from shuffify.models.playlist import Playlist
from shuffify.services.playlist_service import PlaylistService
from shuffify.services.track_lock_service import TrackLockService
from shuffify.spotify.exceptions import SpotifyRateLimitError, SpotifyReadTransientError
from tests.mutable_spotify import uri
from tests.routes.test_track_locks_routes import _observed_copies


def test_releasing_one_saved_pin_preserves_siblings_and_is_idempotent(auth_client):
    duplicate = uri(1)
    api = _observed_copies(duplicate, [None, None])
    path = "/api/workshop/pl1/locks"
    with patch("shuffify.routes.require_auth", return_value=api):
        pins = [
            auth_client.post(path + "/toggle", json={"track_uri": duplicate, "position": slot}).json["lock"]
            for slot in (0, 1)
        ]
        saved_id = pins[1]["id"]
        wrong = auth_client.delete(f"/api/workshop/other/locks/{saved_id}")
        assert (wrong.status_code, wrong.json["count"]) == (200, 0)
        removed = auth_client.delete(f"{path}/{saved_id}")
        repeated = auth_client.delete(f"{path}/{saved_id}")
        assert (removed.status_code, removed.json["count"]) == (200, 1)
        assert (repeated.status_code, repeated.json["count"]) == (200, 0)
        assert auth_client.get(path).json["locks"] == [pins[0]]
        api.get_playlist.assert_not_called()
        api.get_playlist_items_raw.assert_not_called()


@pytest.mark.parametrize(("dates", "reordered", "expected"), [
    ([None, "2026-12-11T23:42:00Z"], False, "fresh"),
    ([None, "2026-12-11T23:42:00Z"], True, None),
    (["2026-10-16T02:39:41Z", "2026-12-11T23:42:00Z"], False, None),
])
def test_bootstrap_certifies_only_ambiguous_rows_in_the_rendered_order(auth_client, dates, reordered, expected):
    duplicate = uri(1)
    tracks = [{"uri": duplicate, "added_at": date} for date in dates]
    observed_dates = dates[::-1] if reordered else dates
    api = _observed_copies(duplicate, observed_dates)
    with (
        patch("shuffify.routes.require_auth", return_value=api),
        patch("shuffify.routes.contexts.PlaylistService", autospec=PlaylistService) as playlists,
    ):
        playlists.return_value.get_playlist.return_value = Playlist(
            "pl1", "Two copies", "user123", tracks=tracks,
        )
        playlists.return_value.get_user_playlists.return_value = []
        response = auth_client.get("/api/workshop/pl1")
        if all(dates):
            api.get_playlist_items_raw.assert_not_called()
        observed = auth_client.get("/api/workshop/pl1/current-state")
    assert response.status_code == observed.status_code == 200
    # A certified snapshot must describe the actual rows from that read,
    # including their display metadata. Otherwise keep the original cache.
    rendered = response.json["tracks"]
    assert [(row["uri"], row["added_at"]) for row in rendered] == [(duplicate, date) for date in dates]
    if expected:
        assert rendered == [dict(row, artist_urls=[]) for row in observed.json["current_tracks"]]
    else:
        assert rendered == tracks
    assert response.json.get("snapshot_id") == expected
    assert observed.json["snapshot_id"] == "fresh"
    assert [row["added_at"] for row in observed.json["current_tracks"]] == observed_dates


@pytest.mark.parametrize("failure", [SpotifyRateLimitError("Slow", retry_after=9), SpotifyReadTransientError("Busy")])
def test_optional_pin_revision_failure_keeps_loaded_workshop_available(auth_client, failure):
    duplicate = uri(1)
    tracks = [{"uri": duplicate, "added_at": None}] * 2
    api = _observed_copies(duplicate, [None, None])
    api.get_playlist_items_raw.side_effect = failure
    with (
        patch("shuffify.routes.require_auth", return_value=api),
        patch("shuffify.routes.contexts.PlaylistService", autospec=PlaylistService) as playlists,
    ):
        playlists.return_value.get_playlist.return_value = Playlist("pl1", "Two copies", "user123", tracks=tracks)
        playlists.return_value.get_user_playlists.return_value = []
        response = auth_client.get("/api/workshop/pl1")
    assert response.status_code == 200
    assert response.json["tracks"] == tracks
    assert "snapshot_id" not in response.json


def test_stale_tab_cannot_pin_an_indistinguishable_replacement(auth_client):
    duplicate = uri(1)
    api = _observed_copies(duplicate, [None, None])
    endpoint = "/api/workshop/pl1/locks"
    selection = {"track_uri": duplicate, "position": 1, "added_at": None}
    with patch("shuffify.routes.require_auth", return_value=api):
        refused = auth_client.post(f"{endpoint}/toggle", json={**selection, "expected_snapshot_id": "old"})
        assert (refused.status_code, refused.json["error_code"]) == (409, "stale_pin_baseline")
        wrong_row = auth_client.post(
            f"{endpoint}/toggle", json={**selection, "track_uri": uri(2), "expected_snapshot_id": "fresh"},
        )
        assert (wrong_row.status_code, wrong_row.json["error_code"]) == (409, "stale_pin_baseline")
        assert auth_client.get(endpoint).json["locks"] == []
        accepted = auth_client.post(f"{endpoint}/toggle", json={**selection, "expected_snapshot_id": "fresh"})
        assert accepted.status_code == 200
        assert accepted.json["lock"]["position"] == 1

    assert [call.kwargs for call in api.get_playlist_items_raw.call_args_list] == [
        {"limit": 1, "offset": 1},
        {"limit": 1, "offset": 1},
    ]


@pytest.mark.parametrize("date", [None, "2026-10-16T00:00:00Z"])
def test_snapshot_bound_lock_id_must_still_belong_to_selected_copy(auth_client, date):
    duplicate = uri(1)
    added = uri(2)
    url = "/api/workshop/pl1/locks/toggle"
    api = _observed_copies(duplicate, [date, date])
    body = {"track_uri": duplicate, "position": 0, "added_at": date, "expected_snapshot_id": "fresh"}
    with patch("shuffify.routes.require_auth", return_value=api):
        first = auth_client.post(url, json=body)
        assert first.status_code == 200
        pin = first.json["lock"]
        with auth_client.session_transaction() as session:
            workspace_id = session["workspace_id"]
        with auth_client.application.app_context():
            TrackLockService.update_positions_after_reorder(
                workspace_id, "pl1", [added, duplicate, duplicate], sources=[None, 0, 1],
                before_uris=[duplicate, duplicate], before_added_at=[date, date],
                after_added_at=[None, date, date], before_snapshot_id="fresh", after_snapshot_id="after",
            )
        api.get_playlist.return_value.update(snapshot_id="after", items={"total": 3})
        page = api.get_playlist_items_raw.return_value
        page["items"].insert(0, {"item": {"uri": added}, "added_at": None})
        page["total"] = 3

        stale = auth_client.post(url, json={**body, "position": 1, "lock_id": pin["id"]})
        assert (stale.status_code, stale.json["error_code"]) == (409, "stale_pin_baseline")
        misattributed = auth_client.post(url, json={
            **body, "position": 2, "lock_id": pin["id"], "expected_snapshot_id": "after",
        })
        assert (misattributed.status_code, misattributed.json["error_code"]) == (409, "stale_pin_baseline")
        assert pin["occurrence_snapshot_id"] == "fresh"
        expected_pin = {**pin, "position": 1, "occurrence_snapshot_id": "after"}
        assert auth_client.get(url.removesuffix("/toggle")).json["locks"] == [expected_pin]

        valid = auth_client.post(url, json={
            **body, "position": 1, "lock_id": pin["id"], "expected_snapshot_id": "after",
        })
        assert (valid.status_code, valid.json["lock"]["lock_tier"]) == (200, "super")
        api.reset_mock()
        legacy = auth_client.post(url, json={
            "track_uri": duplicate, "position": 2, "lock_id": pin["id"],
        })
        assert (legacy.status_code, legacy.json["lock"]) == (200, None)
        api.get_playlist_items_raw.assert_not_called()


@pytest.mark.parametrize(("rows", "position", "status"), [
    (("date", "other"), 0, 200),
    (("other", "date"), 1, 200),
    ((None, "date"), 1, 409),
    (("other", None), 1, 409),
    (("date", "date"), 1, 409),
])
def test_snapshot_bound_dated_lock_id_follows_only_a_complete_unique_date(auth_client, rows, position, status):
    duplicate = uri(1)
    date, other = "2026-10-16T00:00:00Z", "2026-10-17T00:00:00Z"
    url = "/api/workshop/pl1/locks/toggle"
    api = _observed_copies(duplicate, [date, other])
    body = {"track_uri": duplicate, "position": 0, "added_at": date, "expected_snapshot_id": "fresh"}
    with patch("shuffify.routes.require_auth", return_value=api):
        created = auth_client.post(url, json=body)
        assert created.status_code == 200, created.json
    pin = created.json["lock"]
    assert "occurrence_snapshot_id" not in pin

    dates = {"date": date, "other": other, None: None}
    moved = _observed_copies(duplicate, [dates[key] for key in rows])
    moved.get_playlist.return_value["snapshot_id"] = "after"
    with patch("shuffify.routes.require_auth", return_value=moved):
        reply = auth_client.post(url, json={
            **body, "lock_id": pin["id"], "position": position,
            "added_at": dates[rows[position]], "expected_snapshot_id": "after",
        })
        if status == 409:
            assert (reply.status_code, reply.json["error_code"]) == (409, "stale_pin_baseline")
            assert auth_client.get(url.removesuffix("/toggle")).json["locks"] == [pin]
        else:
            assert reply.status_code == 200, reply.json
            assert (reply.json["lock"]["id"], reply.json["lock"]["lock_tier"]) == (pin["id"], "super")
    expected_reads = [{"limit": 1, "offset": position}]
    if rows[position] is not None:
        expected_reads.append({"limit": 100, "offset": 0})
    assert [call.kwargs for call in moved.get_playlist_items_raw.call_args_list] == expected_reads


def test_unanchored_dated_id_refuses_a_fresh_tie_even_at_the_saved_slot(auth_client):
    duplicate = uri(1)
    date, other = "2026-10-16T00:00:00Z", "2026-10-17T00:00:00Z"
    endpoint = "/api/workshop/pl1/locks"
    body = {"track_uri": duplicate, "position": 1, "added_at": date}
    with patch("shuffify.routes.require_auth", return_value=_observed_copies(duplicate, [other, date])):
        created = auth_client.post(f"{endpoint}/toggle", json=body)
    assert created.status_code == 200
    pin = created.json["lock"]
    assert "occurrence_snapshot_id" not in pin

    api = _observed_copies(duplicate, [date, date])
    with patch("shuffify.routes.require_auth", return_value=api):
        refused = auth_client.post(f"{endpoint}/toggle", json={
            **body, "lock_id": pin["id"], "expected_snapshot_id": "fresh",
        })
        assert (refused.status_code, refused.json["error_code"]) == (409, "stale_pin_baseline")
        create = auth_client.post(f"{endpoint}/toggle", json={**body, "position": 0})
        assert (create.status_code, create.json["error_code"]) == (409, "stale_pin_baseline")
        assert auth_client.get(endpoint).json["locks"] == [pin]

        api.reset_mock()
        legacy = auth_client.post(f"{endpoint}/toggle", json={**body, "lock_id": pin["id"]})
        assert (legacy.status_code, legacy.json["lock"]["lock_tier"]) == (200, "super")
        api.get_playlist_items_raw.assert_not_called()


@pytest.mark.parametrize(("initial_date", "observed_date", "status"), [
    ("2026-10-16T00:00:00Z", None, 200),
    (None, "2026-10-16T00:00:00Z", 200),
    ("2026-10-16T00:00:00Z", "2026-10-17T00:00:00Z", 409),
])
def test_revision_bound_id_tolerates_missing_dates_but_not_known_conflicts(
    auth_client, initial_date, observed_date, status,
):
    duplicate = uri(1)
    date = "2026-10-16T00:00:00Z"
    endpoint = "/api/workshop/pl1/locks"
    api = _observed_copies(duplicate, [date, initial_date])
    body = {"track_uri": duplicate, "position": 1, "added_at": initial_date, "expected_snapshot_id": "fresh"}
    with patch("shuffify.routes.require_auth", return_value=api):
        created = auth_client.post(f"{endpoint}/toggle", json=body)
    assert created.status_code == 200
    pin = created.json["lock"]
    assert pin["occurrence_snapshot_id"] == "fresh"

    same_revision = _observed_copies(duplicate, [date, observed_date])
    with patch("shuffify.routes.require_auth", return_value=same_revision):
        reply = auth_client.post(f"{endpoint}/toggle", json={
            **body, "lock_id": pin["id"], "added_at": observed_date,
        })
        if status == 200:
            assert (reply.status_code, reply.json["lock"]["lock_tier"]) == (200, "super")
            assert reply.json["lock"]["added_at"] == pin["added_at"]
        else:
            assert (reply.status_code, reply.json["error_code"]) == (409, "stale_pin_baseline")
            assert auth_client.get(endpoint).json["locks"] == [pin]


@pytest.mark.parametrize("date_known", [False, True])
def test_snapshot_bound_pin_does_not_rebind_after_an_external_revision(auth_client, date_known):
    duplicate = uri(1)
    date = "2026-10-16T00:00:00Z"
    endpoint = "/api/workshop/pl1/locks"
    selected_date = date if date_known else None
    api = _observed_copies(duplicate, [date, selected_date])
    body = {"track_uri": duplicate, "position": 1, "added_at": selected_date, "expected_snapshot_id": "fresh"}
    with patch("shuffify.routes.require_auth", return_value=api):
        created = auth_client.post(f"{endpoint}/toggle", json=body)
        assert created.status_code == 200, created.json
        pin = created.json["lock"]
        assert pin["occurrence_snapshot_id"] == "fresh"
        dated = auth_client.post(f"{endpoint}/toggle", json={**body, "position": 0, "added_at": date})
        assert dated.status_code == 200, dated.json
        if date_known:
            api.get_playlist_items_raw.return_value["items"].reverse()
        api.get_playlist.return_value["snapshot_id"] = "external"
        fresh = {**body, "expected_snapshot_id": "external"}
        wrong_id = auth_client.post(f"{endpoint}/toggle", json={**fresh, "lock_id": pin["id"]})
        assert (wrong_id.status_code, wrong_id.json["error_code"]) == (409, "stale_pin_baseline")
        replacement = auth_client.post(f"{endpoint}/toggle", json=fresh)
        assert (replacement.status_code, replacement.json["error_code"]) == (409, "conflict")
        assert sorted(auth_client.get(endpoint).json["locks"], key=lambda lock: lock["position"]) == [
            dated.json["lock"], pin,
        ]


@pytest.mark.parametrize(("rows", "position", "status"), [
    (("predating", "predating", "predating"), 2, 200),
    (("newer", "predating", "newer"), 1, 200),
    (("predating", "predating", "newer"), 2, 409),
    (("earlier", "predating", "predating"), 2, 409),
    ((None, "predating", "predating"), 2, 409),
    (("predating", "predating", None), 2, 409),
])
def test_snapshot_bound_legacy_upgrade_uses_observed_predating_copies(auth_client, rows, position, status):
    duplicate = uri(1)
    endpoint = "/api/workshop/pl1/locks"
    selection = {"track_uri": duplicate, "position": 2}
    with patch("shuffify.routes.require_auth", return_value=_observed_copies(duplicate, [])):
        first = auth_client.post(f"{endpoint}/toggle", json=selection)
    assert first.status_code == 200
    pin = first.json["lock"]
    assert pin["added_at"] is None
    created_at = datetime.fromisoformat(pin["created_at"])
    dates = {
        "earlier": (created_at - timedelta(days=2)).isoformat(),
        "predating": (created_at - timedelta(days=1)).isoformat(),
        "newer": (created_at + timedelta(days=1)).isoformat(),
        None: None,
    }
    api = _observed_copies(duplicate, [dates[row] for row in rows])
    with patch("shuffify.routes.require_auth", return_value=api):
        reply = auth_client.post(f"{endpoint}/toggle", json={
            **selection, "position": position, "lock_id": pin["id"],
            "added_at": dates[rows[position]], "expected_snapshot_id": "fresh",
        })
        locks = auth_client.get(endpoint).json["locks"]

    assert reply.status_code == status, reply.json
    if status == 200:
        assert (reply.json["lock"]["id"], reply.json["lock"]["lock_tier"]) == (pin["id"], "super")
        assert locks == [reply.json["lock"]]
    else:
        assert reply.json["error_code"] == "stale_pin_baseline"
        assert locks == [pin]
    assert [call.kwargs for call in api.get_playlist_items_raw.call_args_list] == [
        {"limit": 1, "offset": position}, {"limit": 100, "offset": 0},
    ]


@pytest.mark.parametrize(("dates", "status", "reads"), [
    ([None, None], 409, 0),
    (["2026-10-16T00:00:00Z", "2026-10-16T00:00:00Z"], 409, 1),
    (["2026-10-16T00:00:00Z", None], 409, 1),
    (["2026-10-16T00:00:00Z", "2026-10-17T00:00:00Z"], 200, 1),
])
def test_tokenless_positional_create_requires_provable_date_uniqueness(auth_client, dates, status, reads):
    duplicate = uri(1)
    endpoint = "/api/workshop/pl1/locks"
    api = _observed_copies(duplicate, dates)
    with patch("shuffify.routes.require_auth", return_value=api):
        result = auth_client.post(f"{endpoint}/toggle", json={
            "track_uri": duplicate, "position": 0, "added_at": dates[0],
        })
        assert result.status_code == status, result.json
        locks = auth_client.get(endpoint).json["locks"]
        if status == 409:
            assert result.json["error_code"] == "stale_pin_baseline"
            assert locks == []
        else:
            assert locks == [result.json["lock"]]
    assert api.get_playlist_items_raw.call_count == reads
