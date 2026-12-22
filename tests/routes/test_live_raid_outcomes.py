"""HTTP outcomes from real Raid/Drip execution against mutable local state."""

from unittest.mock import patch

import pytest

from raccoon.enums import JobType, PendingRaidStatus
from raccoon.models.db import (
    ActivityLog,
    JobExecution,
    PendingRaidTrack,
    Schedule,
    db,
)
from raccoon.spotify.exceptions import (
    SpotifyAPIError,
    SpotifyWriteRejectedError,
)
from tests.paths import api_path
from tests.queued_operations import post_and_run
from tests.routes.live_review_helpers import reviewed_run, serving


def uri(number):
    return "spotify:track:" + str(number).zfill(22)


class MutableSpotify:
    """Writes change real fake state before any injected transport failure."""

    def __init__(self):
        self.playlists = {
            "target": [uri(1)], "collection": [],
            "persisted": [uri(2)], "extra": [uri(3)],
        }
        self.writes = []
        self.reject_target = False
        self.lose_collection_add = False
        self.lose_collection_remove = False
        self.fail_read_after_remove = False
        self.removed = False

    @staticmethod
    def track(track_uri):
        return {"id": track_uri.rsplit(":", 1)[1], "uri": track_uri,
                "name": track_uri, "artists": [{"name": "Artist"}],
                "album": {"name": "Album", "images": []}, "type": "track"}

    def get_playlist(self, playlist_id, **_kwargs):
        return {"id": playlist_id, "name": f"Fresh {playlist_id}",
                "owner": {"id": "user123"}, "collaborative": False,
                "snapshot_id": repr(self.playlists[playlist_id]),
                "tracks": {"total": len(self.playlists[playlist_id])}}

    def get_playlist_summary(self, playlist_id, **_kwargs):
        return self.get_playlist(playlist_id)

    def get_playlist_tracks(self, playlist_id, **_kwargs):
        return [self.track(item) for item in self.playlists[playlist_id]]

    def get_playlist_items_raw(self, playlist_id, limit=50, offset=0, fields=None):
        if self.fail_read_after_remove and self.removed and playlist_id == "collection":
            raise SpotifyAPIError("private verification detail")
        tracks = self.get_playlist_tracks(playlist_id)
        end = offset + limit
        return {"items": [{"track": t} for t in tracks[offset:end]],
                "total": len(tracks), "offset": offset,
                "next": f"http://local/items?offset={end}" if end < len(tracks) else None}

    def get_tracks(self, uris):
        return [self.track(item) for item in uris]

    def playlist_add_items(self, playlist_id, uris, position=None):
        self.writes.append(("add", playlist_id, list(uris)))
        if playlist_id == "target" and self.reject_target:
            raise SpotifyWriteRejectedError("private rejected detail")
        index = len(self.playlists[playlist_id]) if position is None else position
        self.playlists[playlist_id][index:index] = list(uris)
        if playlist_id == "collection" and self.lose_collection_add:
            raise SpotifyAPIError("private lost add response")

    def playlist_remove_items(self, playlist_id, uris):
        self.writes.append(("remove", playlist_id, list(uris)))
        self.playlists[playlist_id] = [u for u in self.playlists[playlist_id] if u not in uris]
        self.removed = True
        if self.lose_collection_remove:
            raise SpotifyAPIError("private lost remove response")

    def update_playlist_tracks(self, playlist_id, uris):
        self.writes.append(("replace", playlist_id, list(uris)))
        self.playlists[playlist_id] = list(uris)
        return True


@pytest.fixture
def live_raid(raid_target):
    api = MutableSpotify()
    with serving(api):
        yield raid_target.client, api, raid_target.workspace, raid_target.link


def test_collect_keeps_saved_composite_paused_and_target_untouched(live_raid):
    client, api, workspace, _link = live_raid
    routine = Schedule(
        workspace_id=workspace.id, target_playlist_id="target", target_playlist_name="Target",
        job_type=JobType.RAID_AND_DRIP, is_enabled=False,
        schedule_type="interval", schedule_value="daily", source_playlist_ids=["persisted"],
    )
    db.session.add(routine)
    db.session.commit()
    with patch("raccoon.scheduler.add_job_for_schedule") as register:
        response = post_and_run(
            client, api,
            api_path("/playlist/target/raid-now"), json={"source_playlist_ids": ["extra"]},
        )
    data = response.get_json()
    assert response.status_code == 200, data
    assert data["success"] is True
    assert data["tracks_added"] == 2  # persisted sources plus supplied extras
    assert api.playlists["target"] == [uri(1)]
    assert set(api.playlists["collection"]) == {uri(2), uri(3)}
    assert {playlist for _method, playlist, _uris in api.writes} == {"collection"}
    row = db.session.get(JobExecution, data["execution_id"])
    assert row.schedule_id is None
    assert data["started_at"] == row.started_at.isoformat()
    assert data["operation"]["kind"] == "raid"
    assert data["operation"]["resources"][0]["resource_name"] == "Fresh collection"
    db.session.refresh(routine)
    assert routine.is_enabled is False
    assert routine.last_run_at is None
    register.assert_not_called()
    assert ActivityLog.query.count() == 1


def test_combined_retains_collection_when_drip_first_write_rejected(live_raid):
    client, api, workspace, link = live_raid
    # An existing enabled composite must not add an undeclared extra Drip.
    db.session.add(Schedule(
        workspace_id=workspace.id, target_playlist_id="target", target_playlist_name="Target",
        job_type=JobType.RAID_AND_DRIP, is_enabled=True,
        schedule_type="interval", schedule_value="daily", source_playlist_ids=["persisted"],
    ))
    db.session.commit()
    api.reject_target = True
    response = post_and_run(client, api, api_path("/playlist/target/raid-and-drip"), json={})
    data = response.get_json()
    assert response.status_code == 200, data
    assert data["success"] is False
    assert data["tracks_raided"] == 1
    assert data["operation"]["aggregate_status"] == "partial"
    assert data["operation"]["retryable"] is False
    assert data["execution_id"] == response.operation["id"]
    raid, drip = data["operation"]["steps"]
    assert raid["aggregate_status"] == "complete"
    assert drip["aggregate_status"] == "partial"
    assert raid["execution_id"] == drip["execution_id"] == response.operation["id"]
    assert [raid["step_index"], drip["step_index"]] == [0, 1]
    assert all(db.session.get(JobExecution, s["execution_id"]) for s in (raid, drip))
    assert api.playlists["target"] == [uri(1)]
    assert api.playlists["collection"] == [uri(2)]
    assert [item[:2] for item in api.writes] == [("add", "collection"), ("add", "target")]
    resources = {(r["step"], r["resource"]): r for r in data["operation"]["resources"]}
    assert resources[("raid", "collection")]["status"] == "complete"
    assert resources[("drip", "target")]["status"] == "failed"
    assert PendingRaidTrack.query.one().status == PendingRaidStatus.PENDING
    db.session.refresh(link)
    assert link.drip_enabled is False
    assert "private" not in response.get_data(as_text=True)


def test_collection_db_failure_keeps_verified_spotify_effect(live_raid):
    client, api, _user, _link = live_raid
    with patch(
        "raccoon.services.operations.commands.routines.apply_raid_local",
        side_effect=RuntimeError("private staging detail"),
    ):
        response = post_and_run(client, api, api_path("/playlist/target/raid-now"), json={})
    data = response.get_json()
    assert response.status_code == 200, data
    assert data["success"] is False
    assert data["operation"]["aggregate_status"] == "partial"
    assert data["operation"]["retryable"] is False
    resource = data["operation"]["resources"][0]
    assert resource["status"] == "complete"
    assert resource["current_track_uris"] == [uri(2)]
    staging = next(b for b in data["operation"]["bookkeeping"] if b["kind"] == "pending_stage")
    assert staging["status"] == "failed"
    assert api.playlists["target"] == [uri(1)]
    assert api.playlists["collection"] == [uri(2)]
    assert len(api.writes) == 1
    assert PendingRaidTrack.query.count() == 0
    assert "private" not in response.get_data(as_text=True)


def test_lost_remove_response_is_reconciled_and_the_current_step_is_restored(live_raid):
    client, api, _user, _link = live_raid
    api.playlists["collection"] = [uri(2)]
    api.lose_collection_remove = True
    response = post_and_run(client, api, api_path("/playlist/target/drip-now"))
    data = response.get_json()
    assert response.status_code == 200, data
    assert response.operation["state"] == "rolled_back"
    assert data["success"] is False
    assert data["status"] == "failed_rolled_back"
    assert data["operation"]["aggregate_status"] == "partial"
    assert {item["status"] for item in data["operation"]["resources"]} == {"restored"}
    assert data["execution_id"] == response.operation["id"]
    assert api.playlists["target"] == [uri(1)]
    assert api.playlists["collection"] == [uri(2)]
    assert len(api.writes) == 4
    promotion = next(item for item in data["operation"]["bookkeeping"] if item["kind"] == "pending_promotion")
    assert (promotion["status"], promotion["affected_count"]) == ("not_required", 0)
    assert PendingRaidTrack.query.count() == 0
    assert "private" not in response.get_data(as_text=True)


def test_unreadable_collection_after_remove_keeps_uncertain_facts_and_does_not_guess(live_raid):
    client, api, _user, _link = live_raid
    api.playlists["collection"] = [uri(2)]
    api.fail_read_after_remove = True
    response = post_and_run(client, api, api_path("/playlist/target/drip-now"))
    data = response.get_json()
    assert response.status_code == 200, data
    assert response.operation["state"] == "needs_attention"
    assert data["success"] is False
    assert data["operation"]["aggregate_status"] == "unknown"
    assert data["operation"]["retryable"] is False
    by_id = {item["resource"]: item for item in data["operation"]["resources"]}
    assert by_id["collection"]["status"] == "unknown"
    assert "current_track_uris" not in by_id["collection"]
    assert by_id["target"]["desired_track_uris"] == [uri(2), uri(1)]
    assert data["execution_id"] == response.operation["id"]
    assert api.playlists["target"] == [uri(2), uri(1)]
    assert api.playlists["collection"] == []
    assert len(api.writes) == 2
    assert PendingRaidTrack.query.count() == 0
    assert "private" not in response.get_data(as_text=True)


def test_combined_lost_collect_response_restores_unaccepted_collect_without_drip(live_raid):
    client, api, _user, _link = live_raid
    api.lose_collection_add = True
    response = post_and_run(client, api, api_path("/playlist/target/raid-and-drip"))
    data = response.get_json()
    assert response.status_code == 200, data
    assert response.operation["state"] == "rolled_back"
    assert data["operation"]["aggregate_status"] == "partial"
    raid, drip = data["operation"]["steps"]
    assert raid["execution_id"] == drip["execution_id"] == response.operation["id"]
    assert raid["status"] == "restored"
    assert drip["execution_state"] == "not_started"
    assert drip["status"] == "not_started"
    assert drip["tracks_added"] == 0
    promotion = [b for b in data["operation"]["bookkeeping"] if b["kind"] == "pending_promotion"]
    assert [(b["step"], b["status"]) for b in promotion] == [("drip", "not_required")]
    assert JobExecution.query.count() == 1
    assert api.playlists["target"] == [uri(1)]
    assert api.playlists["collection"] == []
    assert [item[:2] for item in api.writes] == [("add", "collection"), ("replace", "collection")]
    assert PendingRaidTrack.query.count() == 0


@pytest.mark.parametrize("enabled", [False, True])
def test_direct_drip_runs_once_without_changing_saved_routine(live_raid, enabled):
    client, api, workspace, link = live_raid
    api.playlists["collection"] = [uri(2)]
    routine = Schedule(
        workspace_id=workspace.id, target_playlist_id="target", target_playlist_name="Target",
        job_type=JobType.DRIP, is_enabled=enabled,
        schedule_type="interval", schedule_value="daily", algorithm_params={"drip_count": 1},
    )
    db.session.add(routine)
    db.session.commit()
    with patch("raccoon.scheduler.add_job_for_schedule") as register:
        response = post_and_run(client, api, api_path("/playlist/target/drip-now"), json={})
    data = response.get_json()
    assert response.status_code == 200, data
    assert data["tracks_added"] == 1
    assert JobExecution.query.count() == 1
    assert db.session.get(JobExecution, data["execution_id"]).schedule_id is None
    assert JobExecution.query.filter_by(schedule_id=routine.id).count() == 0
    db.session.refresh(routine)
    db.session.refresh(link)
    assert routine.is_enabled is enabled
    assert routine.last_run_at is None
    assert routine.last_status is None
    assert routine.algorithm_params == {"drip_count": 1}
    assert link.drip_enabled is False
    register.assert_not_called()


def test_schedule_run_returns_exact_failed_child_in_legacy_envelope(live_raid):
    client, api, workspace, link = live_raid
    from datetime import datetime, timedelta, timezone

    api.playlists["collection"] = [uri(2)]
    api.lose_collection_remove = True
    # A saved routine honors this gate; the test intentionally runs Drip.
    link.drip_enabled = True
    routine = Schedule(
        workspace_id=workspace.id, target_playlist_id="target", target_playlist_name="Target",
        job_type=JobType.DRIP, is_enabled=False,
        schedule_type="interval", schedule_value="daily", algorithm_params={"drip_count": 1},
    )
    db.session.add(routine)
    db.session.commit()
    # This unrelated row sorts later than our current invocation. A route must
    # forward the runner's identity rather than query latest history.
    unrelated = JobExecution(
        workspace_id=workspace.id, schedule_id=routine.id, status="success", tracks_added=99,
        started_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db.session.add(unrelated)
    db.session.commit()
    body = reviewed_run(client, routine.id)
    response = post_and_run(client, api, api_path(f"/schedules/{routine.id}/run"), json=body)
    data = response.get_json()
    assert response.status_code == 200, data
    assert data["success"] is False
    assert response.operation["state"] == "rolled_back"
    assert data["operation"]["aggregate_status"] == "partial"
    assert "operation" not in data["result"]
    assert data["result"]["execution_id"] != unrelated.id
    row = db.session.get(JobExecution, data["result"]["execution_id"])
    assert row.status == data["status"] == "failed_rolled_back"
    assert data["result"]["started_at"] == row.started_at.isoformat()
    assert len(api.writes) == 4
    assert api.playlists["target"] == [uri(1)]
    assert api.playlists["collection"] == [uri(2)]
    assert routine.is_enabled is False


def test_schedule_missing_is_preflight_and_makes_no_writes(live_raid):
    client, api, _user, _link = live_raid
    response = post_and_run(client, api, api_path("/schedules/999/run"))
    data = response.get_json()
    assert response.status_code == 404, data
    assert data["success"] is False
    assert data["operation"]["aggregate_status"] == "partial"
    assert data["result"]["execution_state"] == "not_started"
    assert data["result"]["execution_id"] is None
    assert JobExecution.query.count() == 0
    assert api.writes == []


@pytest.mark.parametrize("endpoint", ["raid-now", "raid-and-drip"])
@pytest.mark.parametrize("body", [[], {"source_playlist_ids": []}, {"source_playlist_ids": [""]}])
def test_invalid_legacy_body_is_structured_preflight_without_execution(live_raid, endpoint, body):
    client, api, _user, _link = live_raid
    response = post_and_run(client, api, api_path(f"/playlist/target/{endpoint}"), json=body)
    data = response.get_json()
    assert response.status_code == 400
    assert data["success"] is False
    assert data["operation"]["aggregate_status"] == "partial"
    assert data["execution_state"] == "not_started"
    assert JobExecution.query.count() == 0
    assert api.writes == []


@pytest.mark.parametrize("status", ["failed", "failed_rolled_back", "skipped"])
@pytest.mark.parametrize("action", ["raid", "schedule", "combined"])
def test_contradictory_legacy_label_cannot_report_success_or_start_drip(
    live_raid, action, status,
):
    client, api, _user, _link = live_raid
    # Deliberately inconsistent producer, with no error field to warn the
    # adapter. It must retain facts but cannot turn the label into success.
    result = {
        "status": status, "execution_id": 91, "execution_state": "recorded",
        "tracks_added": 4, "tracks_total": 9,
        "operation": {"kind": "raid", "aggregate_status": "complete",
                      "resources": [], "bookkeeping": [], "retryable": False},
    }
    from raccoon.services.operations.commands import routines

    if action == "schedule":
        routine = Schedule(
            workspace_id=_user.id, target_playlist_id="target", job_type=JobType.RAID,
            schedule_type="interval", schedule_value="daily", source_playlist_ids=["persisted"],
        )
        db.session.add(routine)
        db.session.commit()
    endpoint = {
        "raid": api_path("/playlist/target/raid-now"),
        "schedule": api_path(f"/schedules/{routine.id}/run") if action == "schedule" else "",
        "combined": api_path("/playlist/target/raid-and-drip"),
    }[action]
    prepare, execute = routines.EXECUTORS["raid"]

    def inconsistent(*args, **kwargs):
        value = execute(*args, **kwargs)
        value["result"].update(result, success=True)
        return value

    with patch.dict(routines.EXECUTORS, {"raid": (prepare, inconsistent)}):
        body = reviewed_run(client, routine.id) if action == "schedule" else {}
        response = post_and_run(client, api, endpoint, json=body)
    data = response.get_json()
    assert response.status_code == 200
    assert data["success"] is False
    assert data["operation"]["aggregate_status"] == "unknown"
    assert data["operation"]["retryable"] is False
    assert all(playlist == "collection" for _method, playlist, _uris in api.writes)
    if action == "combined":
        assert data["tracks_raided"] == 1
        assert data["operation"]["steps"][0]["execution_id"] == response.operation["id"]
    else:
        summary = data["result"] if action == "schedule" else data
        assert summary["tracks_added"] == 1
        assert summary["execution_id"] == response.operation["id"]
    assert api.writes == [("add", "collection", [uri(2)])]


@pytest.mark.parametrize("endpoint", ["raid-now", "raid-and-drip"])
@pytest.mark.parametrize("body", [
    {"source_playlist_ids": [f"src{i}" for i in range(11)]},
    {"source_playlist_ids": ["has-a-dash"]},
    {"source_playlist_ids": []},
])
def test_invalid_source_playlist_ids_are_structured_preflight(auth_client, endpoint, body):
    with (
        patch("raccoon.routes.routine_queue.enqueue_command") as enqueue,
        patch("raccoon.routes.require_auth") as authenticate_spotify,
    ):
        response = auth_client.post(api_path(f"/playlist/target/{endpoint}"), json=body)
    data = response.get_json()
    assert response.status_code == 400
    assert data["success"] is False
    assert data["operation"]["error_code"] == "preflight_failed"
    assert data["operation"]["aggregate_status"] == "partial"
    assert data["execution_state"] == "not_started"
    enqueue.assert_not_called()
    authenticate_spotify.assert_not_called()
    assert JobExecution.query.count() == 0


@pytest.mark.parametrize("endpoint", ["raid-now", "raid-and-drip"])
@pytest.mark.parametrize("body", [
    {"json": {"source_playlist_ids": [f"src{i}" for i in range(10)]}},
    {"json": {"source_playlist_ids": None}},
    {"json": {}},
    {},
])
def test_raid_source_selection_reaches_queue(raid_target, endpoint, body):
    with (
        patch("raccoon.routes.require_auth") as authenticate_spotify,
        patch("requests.sessions.Session.request") as request,
    ):
        response = raid_target.client.post(api_path(f"/playlist/target/{endpoint}"), **body)
    assert response.status_code == 202
    row = JobExecution.query.one()
    assert row.kind == endpoint.replace("-", "_")
    assert row.payload["command"]["definition"]["source_playlist_ids"] == body.get("json", {}).get(
        "source_playlist_ids",
    )
    authenticate_spotify.assert_not_called()
    request.assert_not_called()
