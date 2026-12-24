"""The commit route refuses, in the editor's words, a save that would break a track lock."""

from unittest.mock import patch

import pytest

from raccoon.enums import LockTier
from raccoon.models.db import TrackLock, db
from raccoon.services.workshop_save_plan import SAVE_PLAN_ERRORS
from tests.mutable_spotify import uri
from tests.paths import api_path
from tests.workspaces import workspace_of

BASELINE = [uri(1), uri(2), uri(3)]


@pytest.mark.parametrize(("sources", "mode", "refusal"), [
    ([1, 2], "remove", "pin_moved"),
    ([0, 2], "remove", "pin_moved"),
    ([0, 1], "remove", None),
    ([0, 1, None], "replace", "pin_unresolved"),
])
def test_reviewed_save_is_held_to_the_locked_slot(auth_client, sources, mode, refusal):
    with auth_client.application.app_context():
        db.session.add(TrackLock(
            workspace_id=workspace_of("user123").id, spotify_playlist_id="pl1",
            track_uri=BASELINE[1], position=1, lock_tier=LockTier.SUPER,
        ))
        db.session.commit()
    body = {
        "baseline_track_uris": BASELINE,
        "track_uris": [uri(9) if source is None else BASELINE[source] for source in sources],
        "sources": sources,
        "baseline_added_at": ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"],
        "baseline_snapshot_id": "reviewed-revision",
        "reviewed_mode": mode,
    }
    with (
        patch("raccoon.services.worker_control.WorkerControlClient", autospec=True),
        patch("raccoon.services.worker_control.review_worker_ready", autospec=True, return_value=True),
    ):
        response = auth_client.post(api_path("/workshop/pl1/commit"), json=body)
    if refusal is None:
        assert response.status_code == 202, response.get_json()
    else:
        result = response.get_json()
        assert response.status_code == 409
        assert (result["error_code"], result["target_status"]) == ("preflight_failed", "not_written")
        assert result["message"] == SAVE_PLAN_ERRORS[refusal]
