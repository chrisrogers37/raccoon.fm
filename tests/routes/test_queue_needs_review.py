"""The queue route's 409s: an unresolved needs_attention run, a busy playlist, and a workspace taking no commands."""

from types import SimpleNamespace

import pytest

from raccoon.routes.queue import enqueue_command
from raccoon.services.operations.repository import BusyOperation, PlaylistNeedsReview
from raccoon.services.workspace_control import WorkspaceAdmissionBlocked

# Each workspace state that takes no new commands, and the words its 409 shows.
WORKSPACE_STATE_WORDS = {
    "missing": "This workspace is missing.",
    "paused": "This workspace is paused.",
    "disconnected": "This workspace is disconnected.",
    "withdrawn": "This workspace is withdrawn.",
}


def reply(app, monkeypatch, error):
    class Repository:
        def enqueue(self, **kwargs):
            raise error

    monkeypatch.setattr("raccoon.routes.queue.OperationRepository", Repository)
    connection = SimpleNamespace(id=1, credential_generation=1, control_generation=1)
    workspace = SimpleNamespace(id=1, spotify_connection=connection)
    with app.test_request_context("/api/example", method="POST"):
        response, status = enqueue_command(workspace, "example", {}, lambda storage: None)[:2]
        return response.get_json(), status


def test_refusal_names_the_blocking_run_and_is_not_retryable(app, monkeypatch):
    body, status = reply(app, monkeypatch, PlaylistNeedsReview(41, owner_id=1))
    assert status == 409
    assert body["error_code"] == "playlist_needs_review"
    assert body["operation_id"] == 41 and body["reason"] == "needs_attention"
    assert body["retryable"] is False
    assert "Restore or resolve it first" in body["message"]


def test_a_busy_refusal_is_unchanged(app, monkeypatch):
    body, status = reply(app, monkeypatch, BusyOperation(7, owner_id=1))
    assert (status, body["error_code"], body["retryable"], body["operation_id"]) == (409, "playlist_busy", True, 7)


@pytest.mark.parametrize("state", WORKSPACE_STATE_WORDS)
def test_a_workspace_refusal_shows_its_states_fixed_words(app, monkeypatch, state):
    error = WorkspaceAdmissionBlocked(state)
    error.args = ("Text that is not one of the fixed words.",)
    body, status = reply(app, monkeypatch, error)
    assert status == 409
    assert body == {
        "success": False, "error_code": f"workspace_{state}", "message": WORKSPACE_STATE_WORDS[state],
        "category": "error", "retryable": False,
    }
