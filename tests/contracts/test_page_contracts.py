"""Actual Flask contexts and shared examples obey schemas generated from TypeScript."""

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from jsonschema import Draft7Validator

from raccoon.enums import BrokenReason, ConnectionStatus
from raccoon.models.db import ActivityLog, JobExecution, PlaylistPreference, PlaylistShuffleMethod, Schedule, db
from raccoon.models.playlist import Playlist
from raccoon.services import PlaylistNotFoundError, PlaylistService
from raccoon.services.auth_notice import AUTH_NOTICE_CODES, CONNECT_NOTICE, CONNECT_NOTICE_CODES
from raccoon.services.operations.repository import ACTIVE_STATES, TERMINAL_STATES
from raccoon.spotify.api import SpotifyAPI
from tests.mutable_spotify import uri
from tests.paths import api_path
from tests.routes.test_core_routes import set_flow
from tests.services.test_routine_incidents import MON, accepted, finish, skip
from tests.workspaces import workspace_of

WEB = Path(__file__).resolve().parents[2] / "web"
CASES = json.loads((WEB / "fixtures" / "contract-cases.json").read_text())


def validator(name):
    schema = json.loads((WEB / "schemas" / f"{name}.schema.json").read_text())
    Draft7Validator.check_schema(schema)
    return Draft7Validator(schema)


def check_response(response, schema, status=200):
    assert response.status_code == status, response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.get_json()
    problems = list(validator(schema).iter_errors(payload))
    assert not problems, "\n".join(f"{list(error.absolute_path)}: {error.message}" for error in problems)
    return payload


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_typescript_and_python_share_valid_and_invalid_examples(case):
    payload = (
        json.loads((WEB / "fixtures" / case["fixture"]).read_text())
        if "fixture" in case else case["data"]
    )
    assert validator(case["schema"]).is_valid(payload) is case["valid"]


@pytest.fixture
def page_reads(monkeypatch):
    playlists = [
        {"id": key, "name": name, "images": [], "tracks": {"total": 2}, "snapshot_id": "revision",
         "owner": {"id": "user123"}, "public": False,
         "external_urls": {"spotify": f"https://open.spotify.com/playlist/{key}"}}
        for key, name in [("first", "Morning Mix"), ("second", "Evening Mix"), ("hidden", "Hidden Mix")]
    ]
    tracks = [{
        "id": uri(1).rsplit(":", 1)[1], "name": "Example Song", "uri": uri(1),
        "duration_ms": 123000, "is_local": False, "added_at": None,
        "artists": ["Example Artist"], "artist_urls": [None], "album_name": "Example Album",
        "album_image_url": None, "track_url": f"https://open.spotify.com/track/{uri(1).rsplit(':', 1)[1]}",
    }] * 2
    calls = []

    def list_playlists(_service, skip_cache=False):
        calls.append(skip_cache)
        return copy.deepcopy(playlists)

    def load_playlist(_service, playlist_id):
        if playlist_id not in {row["id"] for row in playlists}:
            raise PlaylistNotFoundError("Playlist not found.")
        return Playlist(
            playlist_id, "Morning Mix", "user123", total_tracks=2,
            public=False, tracks=copy.deepcopy(tracks),
        )

    def editable_playlist(_service, playlist_id, user_spotify_id, *, skip_cache=False, lean=False, revision=False):
        for playlist in playlists:
            if playlist["id"] == playlist_id and playlist["owner"]["id"] == user_spotify_id:
                return copy.deepcopy(playlist)
        raise PlaylistNotFoundError("Playlist not found.")

    api = create_autospec(SpotifyAPI, instance=True)
    api.get_playlist.side_effect = lambda key, **kwargs: next(row for row in playlists if row["id"] == key)
    api.get_playlist_items_raw.return_value = {
        "items": [{"item": {"uri": row["uri"]}, "added_at": row["added_at"]} for row in tracks],
        "offset": 0, "total": len(tracks), "next": None,
    }
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: api)
    monkeypatch.setattr(PlaylistService, "get_user_playlists", list_playlists)
    monkeypatch.setattr(PlaylistService, "get_playlist", load_playlist)
    monkeypatch.setattr(PlaylistService, "validate_user_can_edit", editable_playlist)
    return calls


def test_signed_out_session_never_requires_auth_and_omits_csrf(client):
    payload = check_response(client.get(api_path("/session")), "session-context")
    assert payload["signed_in"] is False
    assert "csrf_token" not in payload


def test_signed_in_session_projects_only_public_profile_fields(auth_client):
    payload = check_response(auth_client.get(api_path("/session")), "session-context")
    assert payload["signed_in"] is True
    assert set(payload["user"]) == {"id", "display_name", "image_url"}
    assert set(payload["workspace"]) == {"id", "name"}
    assert set(payload["setup"]) == {
        "spotify_app", "spotify_connected", "spotify_app_pending", "redirect_url",
        "connect_notice", "broken_reason", "enabled_schedule_count", "routine_starter_enabled", "spotify_grant_scope",
    }
    assert payload["csrf_token"]


@pytest.mark.parametrize("code", sorted(CONNECT_NOTICE_CODES))
def test_the_session_reports_each_connect_notice_within_its_schema(auth_client, code):
    set_flow(auth_client, {CONNECT_NOTICE: code})
    payload = check_response(auth_client.get(api_path("/session")), "session-context")
    assert payload["setup"]["connect_notice"] == code


@pytest.mark.parametrize("reason", sorted(BrokenReason))
def test_the_session_reports_each_broken_reason_within_its_schema(auth_client, reason):
    connection = workspace_of("user123").spotify_connection
    connection.status, connection.broken_reason = ConnectionStatus.BROKEN, reason
    db.session.commit()
    payload = check_response(auth_client.get(api_path("/session")), "session-context")
    assert (payload["setup"]["spotify_app"], payload["setup"]["broken_reason"]) == ("broken", reason)


def test_signed_out_callback_notice_is_consumed_once(client):
    response = client.get("/auth/google/callback?error=access_denied&error_description=untrusted-query-text")
    assert response.status_code == 302
    first = check_response(client.get(api_path("/session")), "session-context")
    assert first["notice"]["code"] == "access_denied"
    assert "untrusted-query-text" not in first["notice"]["message"]
    second = check_response(client.get(api_path("/session")), "session-context")
    assert second["notice"] is None


def test_schema_enums_match_the_python_notice_codes_and_operation_states():
    session = json.loads((WEB / "schemas" / "session-context.schema.json").read_text())
    operation = json.loads((WEB / "schemas" / "operation-context.schema.json").read_text())
    assert set(session["definitions"]["AuthNoticeCode"]["enum"]) == AUTH_NOTICE_CODES
    assert set(session["definitions"]["ConnectNoticeCode"]["enum"]) == CONNECT_NOTICE_CODES
    assert set(session["definitions"]["BrokenReason"]["enum"]) == set(BrokenReason)
    assert set(operation["definitions"]["OperationState"]["enum"]) == ACTIVE_STATES | TERMINAL_STATES


@pytest.mark.parametrize("path,schema", [
    ("/settings", "settings-context"), ("/activity", "activity-context"),
    ("/library", "library-context"), ("/routines", "routines-context"),
    ("/workshop/first", "workshop-context"), ("/user-playlists", "user-playlists-context"),
])
def test_page_contexts_match_generated_contracts(auth_client, page_reads, path, schema):
    check_response(auth_client.get(api_path(path)), schema)


def test_settings_save_returns_the_same_context_as_read(auth_client, page_reads):
    payload = check_response(auth_client.post(api_path("/settings"), json={
        "max_snapshots_per_playlist": 17,
    }), "settings-context")
    assert payload["settings"]["max_snapshots_per_playlist"] == 17
    assert payload["algorithms"]
    assert payload["algorithm_options"]
    check_response(auth_client.post(api_path("/settings"), json={
        "max_snapshots_per_playlist": 51,
    }), "api-error", 400)


def test_library_sections_keep_preference_order_and_undo(auth_client, db_app, page_reads):
    with db_app.app_context():
        owner = workspace_of("user123")
        db.session.add_all([
            PlaylistPreference(workspace_id=owner.id, spotify_playlist_id="second", is_pinned=True, sort_order=0),
            PlaylistPreference(workspace_id=owner.id, spotify_playlist_id="hidden", is_hidden=True),
            PlaylistShuffleMethod(workspace_id=owner.id, spotify_playlist_id="second", algorithm="BasicShuffle",
                                  params={"keep_first": 1}),
        ])
        db.session.commit()
    with auth_client.session_transaction() as session:
        session["playlist_states"] = {"second": {"states": [["a", "b"], ["b", "a"]], "current_index": 1}}
    payload = check_response(auth_client.get(api_path("/library?refresh=1")), "library-context")
    sections = payload["sections"]
    assert [row["id"] for row in sections["favorites"]] == ["second"]
    assert [row["id"] for row in sections["playlists"]] == ["first"]
    assert [row["id"] for row in sections["hidden"]] == ["hidden"]
    assert sections["favorites"][0]["can_undo"] is True
    assert sections["favorites"][0]["shuffle_method"] == {"algorithm": "BasicShuffle", "params": {"keep_first": 1}}
    assert page_reads == [True]
    picker = check_response(auth_client.get(api_path("/user-playlists")), "user-playlists-context")
    assert [row["id"] for row in picker["playlists"]] == ["second", "first"]
    for row in picker["playlists"]:
        library_row = next(item for group in sections.values() for item in group if item["id"] == row["id"])
        assert row == {key: library_row[key] for key in row}


def test_workshop_keeps_duplicate_occurrences_and_returns_missing_as_404(auth_client, page_reads):
    payload = check_response(auth_client.get(api_path("/workshop/first")), "workshop-context")
    assert len(payload["tracks"]) == 2
    assert payload["tracks"][0]["uri"] == payload["tracks"][1]["uri"]
    assert payload["snapshot_id"] == "revision"
    check_response(auth_client.get(api_path("/workshop/missing")), "api-error", 404)
    with auth_client.session_transaction() as session:
        assert session["google_sub"] == "google-user123"


def test_populated_activity_and_routines_preserve_full_contract(auth_client, db_app, page_reads):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with db_app.app_context():
        owner = workspace_of("user123")
        schedule = Schedule(
            workspace_id=owner.id, job_type="shuffle", target_playlist_id="first", target_playlist_name="Morning Mix",
            algorithm_name="BasicShuffle", schedule_type="interval", schedule_value="daily", is_enabled=False,
        )
        db.session.add(schedule)
        db.session.flush()
        for index in range(105):
            db.session.add(ActivityLog(
                workspace_id=owner.id, activity_type="shuffle", description="Shuffled Morning Mix",
                playlist_id="first", playlist_name="Morning Mix", created_at=now + timedelta(seconds=index),
                metadata_json={"triggered_by": "manual", "algorithm": "BasicShuffle"},
            ))
        for index in range(25):
            db.session.add(JobExecution(
                workspace_id=owner.id, schedule_id=schedule.id, status="success",
                started_at=now + timedelta(seconds=index),
                result_json={"version": 1, "operation": "shuffle", "execution_id": index + 1, "outcome": "complete",
                             "steps": [{"step": "shuffle", "status": "complete", "counts": {"tracks_reordered": 2},
                                        "resources": [{"resource": "first", "status": "complete", "kind": "target",
                                                       "mutation_type": "track_order", "dispatched": True}],
                                        "bookkeeping": []}]},
            ))
        db.session.commit()
    activity = check_response(auth_client.get(api_path("/activity")), "activity-context")
    assert len(activity["activities"]) == 100
    assert len(activity["executions"]) == 20
    assert activity["activities"][0]["triggered_by"] == "manual"
    assert activity["activities"][0]["metadata"]["algorithm"] == "BasicShuffle"
    assert activity["executions"][0]["result_detail"]["steps"][0]["counts"] == {"tracks_reordered": 2}
    check_response(auth_client.get(api_path("/routines")), "routines-context")
    check_response(auth_client.get(api_path("/library")), "library-context")


def test_the_library_names_a_held_routine_until_its_history_has_led_to_the_decision(auth_client, db_app, page_reads):
    with db_app.app_context():
        routine = Schedule(workspace_id=workspace_of("user123").id, job_type="shuffle", target_playlist_id="first",
                           target_playlist_name="Morning Mix", algorithm_name="BasicShuffle",
                           schedule_type="interval", schedule_value="daily", created_at=MON - timedelta(days=1))
        db.session.add(routine)
        db.session.flush()
        routine.definition_changed_at = routine.created_at
        finish(db.session, accepted(db.session, routine, 0), "unverified").targets = ["first"]
        skip(db.session, routine, 1, "needs_attention", metadata={"triggered_by": "scheduler"})
        db.session.commit()
        routine_id = routine.id

    def named():
        library = check_response(auth_client.get(api_path("/library")), "library-context")
        return library["greeting"]["problem_routine_ids"]

    def newest_run():
        return auth_client.get(api_path(f"/schedules/{routine_id}/history")).json["history"][0]

    assert named() == [routine_id]
    held = newest_run()
    assert held["scheduled_skip"]["reason"] == "An earlier operation on this playlist needs review."
    decision = api_path(f"/playlist/{held['held_playlist_id']}/operation-review")
    review = auth_client.get(decision).json["review"]
    assert auth_client.post(decision, json={"review": review}).status_code == 200
    assert named() == [] and "held_playlist_id" not in newest_run()


def test_stored_routine_parameters_remain_lossless_in_read_contexts(auth_client, db_app, page_reads):
    params = {"keep_first": "2", "retired_option": {"mode": "custom"}}
    with db_app.app_context():
        owner = workspace_of("user123")
        db.session.add(Schedule(
            workspace_id=owner.id, job_type="shuffle", target_playlist_id="first", target_playlist_name="Morning Mix",
            algorithm_name="BasicShuffle", algorithm_params=params,
            schedule_type="interval", schedule_value="daily", is_enabled=True,
        ))
        db.session.commit()
    routines = check_response(auth_client.get(api_path("/routines")), "routines-context")
    assert routines["routines"][0]["schedule"]["algorithm_params"] == params
    assert routines["routines"][0]["definition"]["algorithm_params"] == params
