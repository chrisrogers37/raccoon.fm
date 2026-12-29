"""A busy workspace ends a signed-in view with the app's busy answer, and its unfinished work is rolled back."""

from contextlib import nullcontext
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError

from raccoon.models.db import User, db
from raccoon.routes import require_auth_and_db
from raccoon.spotify.dispatch_guard import (
    SpotifyDispatchBusy,
    SpotifyDispatchBusyCancel,
    authorize_spotify_wire,
    cancel_request_when_busy,
    guard_spotify_wire,
)
from tests.busy_workspace import assert_busy_answer, busy_workspace


def test_a_view_that_falls_back_on_any_exception_still_answers_busy_and_keeps_nothing(auth_client):
    def busy_write(api=None, workspace=None):
        db.session.add(User(google_sub="synthetic-unfinished-write"))
        db.session.flush()
        try:
            with authorize_spotify_wire():
                pass
        except Exception:
            db.session.rollback()
            return {"success": False, "error_code": "fallback", "message": "Fell back."}, 502
        return {"success": True}, 200

    auth_client.application.add_url_rule("/api/busy-write", view_func=require_auth_and_db(busy_write))
    with patch("raccoon.routes.require_auth", return_value=object()), busy_workspace():
        response = auth_client.get("/api/busy-write")
    assert_busy_answer(response)
    # The request's own session, still open: the flushed row is gone.
    assert User.query.filter_by(google_sub="synthetic-unfinished-write").count() == 0


def test_only_a_request_that_asks_turns_a_busy_reservation_into_its_cancel():
    busy = SpotifyDispatchBusy(retry_after=10)

    def gives_up():
        raise busy

    with guard_spotify_wire(gives_up):
        # The worker, the Spotify connect callback and logout never ask: they get the busy error itself.
        with pytest.raises(SpotifyDispatchBusy), authorize_spotify_wire():
            pass
    with cancel_request_when_busy(), guard_spotify_wire(nullcontext):
        # The authenticated client guards its own transport inside the request's guard; the ask still holds.
        with guard_spotify_wire(gives_up), pytest.raises(SpotifyDispatchBusyCancel) as cancel:
            with authorize_spotify_wire():
                pass
    assert cancel.value.busy is busy


def test_dispatch_database_failure_is_not_reported_as_a_spotify_api_error(auth_client):
    def profile(api=None, workspace=None):
        return api.get_current_user()

    def at_the_lock(*args, **kwargs):
        with authorize_spotify_wire():
            raise AssertionError("The request was sent")

    failure = OperationalError(None, None, RuntimeError("database unavailable"))
    auth_client.application.add_url_rule("/api/guarded-profile", view_func=require_auth_and_db(profile))

    with patch("raccoon.services.workspace_control.require_current_grant", side_effect=failure), patch(
        "requests.Session.request", side_effect=at_the_lock,
    ), patch("raccoon.error_handlers.report_blocking_incident") as incident:
        response = auth_client.get("/api/guarded-profile")

    assert response.status_code == 500
    assert response.get_json()["message"] == "An unexpected error occurred."
    incident.assert_not_called()
