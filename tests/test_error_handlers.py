"""
Tests for global Flask error handlers.

Verifies that each service-layer exception is caught and converted
to the correct JSON error response with appropriate HTTP status code.
"""

import logging

import pytest
from flask import Flask

from raccoon.error_handlers import register_error_handlers
from raccoon.services import (
    AlreadyAtOriginalError,
    AuthenticationError,
    InvalidAlgorithmError,
    JobExecutionError,
    NoHistoryError,
    ParameterValidationError,
    PlaylistError,
    PlaylistNotFoundError,
    PlaylistUpdateError,
    ScheduleError,
    ShuffleError,
    ShuffleExecutionError,
    StateError,
    TokenValidationError,
)
from raccoon.spotify.dispatch_guard import SpotifyDispatchBusy
from raccoon.spotify.exceptions import SpotifyQuotaExceededError, SpotifyRateLimitError

MARKER = "upstream-7f3c.internal:5432"
# Errors whose handlers answer with a fixed message or the error's public_message.
WRAPPING_ERRORS = {
    cls.__name__: cls
    for cls in (JobExecutionError, PlaylistError, ScheduleError, ShuffleError)
}


@pytest.fixture
def app():
    """Create a test Flask app with error handlers registered."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    register_error_handlers(app)

    # Register routes that raise each exception type for testing
    @app.route("/raise/auth-error")
    def raise_auth_error():
        raise AuthenticationError("Test auth error")

    @app.route("/raise/token-validation-error")
    def raise_token_validation_error():
        raise TokenValidationError("Test token error")

    @app.route("/raise/playlist-not-found")
    def raise_playlist_not_found():
        raise PlaylistNotFoundError("Test not found")

    @app.route("/raise/playlist-update-error")
    def raise_playlist_update_error():
        raise PlaylistUpdateError("Test update error")

    @app.route("/raise/playlist-error")
    def raise_playlist_error():
        raise PlaylistError("Test playlist error")

    @app.route("/raise/invalid-algorithm")
    def raise_invalid_algorithm():
        raise InvalidAlgorithmError("Test invalid algorithm")

    @app.route("/raise/parameter-validation-error")
    def raise_parameter_validation_error():
        raise ParameterValidationError("Test param error")

    @app.route("/raise/shuffle-execution-error")
    def raise_shuffle_execution_error():
        raise ShuffleExecutionError("Test execution error")

    @app.route("/raise/shuffle-error")
    def raise_shuffle_error():
        raise ShuffleError("Test shuffle error")

    @app.route("/raise/no-history")
    def raise_no_history():
        raise NoHistoryError("Test no history")

    @app.route("/raise/already-at-original")
    def raise_already_at_original():
        raise AlreadyAtOriginalError("Test already original")

    @app.route("/raise/state-error")
    def raise_state_error():
        raise StateError("Test state error")

    @app.route("/raise/wrapped/<name>")
    def raise_wrapped(name):
        try:
            raise ConnectionError(MARKER)
        except ConnectionError as e:
            raise WRAPPING_ERRORS[name](f"Request failed: {e}") from e

    @app.route("/raise/public/<name>")
    def raise_public(name):
        # Two different texts, so a reply built from str(error) cannot pass.
        error = WRAPPING_ERRORS[name]("Internal detail.")
        error.public_message = "Shown to the user."
        raise error

    return app


@pytest.fixture
def client(app):
    """Create a test client."""
    return app.test_client()


class TestErrorHandlerResponseFormat:
    """Verify all error responses have the standard JSON structure."""

    def _assert_json_error(self, response, expected_status, expected_category="error"):
        """Helper to verify standard error response format."""
        assert response.status_code == expected_status
        data = response.get_json()
        assert data is not None, "Response should be JSON"
        assert "success" in data
        assert data["success"] is False
        assert "message" in data
        assert "category" in data
        assert data["category"] == expected_category

    def test_authentication_error_returns_401(self, client):
        response = client.get("/raise/auth-error")
        self._assert_json_error(response, 401)
        assert "log in" in response.get_json()["message"].lower()

    def test_token_validation_error_returns_401(self, client):
        response = client.get("/raise/token-validation-error")
        self._assert_json_error(response, 401)
        assert "session" in response.get_json()["message"].lower()

    def test_playlist_not_found_returns_404(self, client):
        response = client.get("/raise/playlist-not-found")
        self._assert_json_error(response, 404)

    def test_playlist_update_error_returns_500(self, client):
        response = client.get("/raise/playlist-update-error")
        self._assert_json_error(response, 500)

    def test_playlist_error_returns_400(self, client):
        response = client.get("/raise/playlist-error")
        self._assert_json_error(response, 400)

    def test_invalid_algorithm_returns_400(self, client):
        response = client.get("/raise/invalid-algorithm")
        self._assert_json_error(response, 400)

    def test_parameter_validation_error_returns_400(self, client):
        response = client.get("/raise/parameter-validation-error")
        self._assert_json_error(response, 400)

    def test_shuffle_execution_error_returns_500(self, client):
        response = client.get("/raise/shuffle-execution-error")
        self._assert_json_error(response, 500)

    def test_shuffle_error_returns_500(self, client):
        response = client.get("/raise/shuffle-error")
        self._assert_json_error(response, 500)

    def test_no_history_error_returns_404(self, client):
        response = client.get("/raise/no-history")
        self._assert_json_error(response, 404)

    def test_already_at_original_returns_400_with_info_category(self, client):
        response = client.get("/raise/already-at-original")
        self._assert_json_error(response, 400, expected_category="info")

    def test_state_error_returns_500(self, client):
        response = client.get("/raise/state-error")
        self._assert_json_error(response, 500)


class TestHandlersAnswerWithFixedMessages:
    """A reply never carries an error's own text, which can hold an upstream cause."""

    @pytest.mark.parametrize("name", sorted(WRAPPING_ERRORS))
    def test_the_cause_is_logged_and_kept_out_of_the_reply(self, client, caplog, name):
        with caplog.at_level(logging.ERROR, logger="raccoon.error_handlers"):
            response = client.get(f"/raise/wrapped/{name}")

        assert MARKER not in response.get_data(as_text=True)
        assert f"ConnectionError: {MARKER}" in caplog.text

    @pytest.mark.parametrize("name", sorted(WRAPPING_ERRORS))
    def test_a_public_message_is_the_reply(self, client, name):
        response = client.get(f"/raise/public/{name}")

        assert response.get_json()["message"] == "Shown to the user."


class TestHTTPErrorHandlers:
    """Test standard HTTP error handlers."""

    def test_404_for_api_route_returns_json(self, client):
        response = client.get("/api/nonexistent")
        assert response.status_code == 404
        data = response.get_json()
        assert data is not None
        assert data["success"] is False


class TestSpotifyRateLimitHandlers:
    """A rate limit passes in moments; a spent quota does not."""

    @pytest.fixture
    def client(self):
        app = Flask(__name__)
        app.config["TESTING"] = True
        register_error_handlers(app)

        @app.route("/raise/rate-limit")
        def raise_rate_limit():
            raise SpotifyRateLimitError("Rate limited", retry_after=7)

        @app.route("/raise/quota")
        def raise_quota():
            raise SpotifyQuotaExceededError("Spotify quota exceeded")

        return app.test_client()

    def test_rate_limit_asks_for_a_moment(self, client):
        response = client.get("/raise/rate-limit")
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "7"
        assert "wait a moment" in response.get_json()["message"]

    def test_spent_quota_does_not_promise_a_moment(self, client):
        response = client.get("/raise/quota")
        assert response.status_code == 429
        assert "Retry-After" not in response.headers
        message = response.get_json()["message"]
        assert "quota" in message and "moment" not in message


# A fraction of a second rounds up, never down to an earlier retry.
@pytest.mark.parametrize(("retry_after", "header"), [(10, "10"), (9.2, "10")])
def test_a_request_the_busy_workspace_kept_from_spotify_answers_503_with_retry_after(
    retry_after, header
):
    app = Flask(__name__)
    app.config["TESTING"] = True
    register_error_handlers(app)

    @app.route("/raise/dispatch-busy")
    def raise_dispatch_busy():
        raise SpotifyDispatchBusy(retry_after=retry_after)

    response = app.test_client().get("/raise/dispatch-busy")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == header
    assert "try again in a moment" in response.get_json()["message"]
