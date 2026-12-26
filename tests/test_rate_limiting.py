"""
Tests for rate limiting.

Verifies that Google sign-in and the Spotify connect pair are rate-limited
per address to prevent abuse of the OAuth flows, that a workspace's Spotify
app save is limited per person, that signed-out queue guards key by address,
and that a 429 says when its limit resets. Signed-in queue submissions are
exercised through real admission in the route tests.
"""

import logging
import time
from unittest.mock import patch

import pytest
import redis
from flask import abort
from flask_limiter.util import get_qualified_name, get_remote_address

import raccoon
from raccoon.models.db import db
from tests.workspaces import make_workspace, session_values, workspace_of, workspace_or_none

GOOGLE_CALLBACK = "/auth/google/callback"


@pytest.fixture
def rate_limited_app(monkeypatch):
    """Create a Flask app with rate limiting enabled (in-memory)."""
    import os

    os.environ["SECRET_KEY"] = "test-secret-key-for-testing"
    os.environ.pop("DATABASE_URL", None)

    from config import DevConfig
    from raccoon import create_app

    monkeypatch.setattr(DevConfig, "REDIS_URL", None)
    monkeypatch.setattr(DevConfig, "SQLALCHEMY_DATABASE_URI", "sqlite:///:memory:")
    app = create_app("development")
    app.config["TESTING"] = True
    app.config["SCHEDULER_ENABLED"] = False

    with app.app_context():
        from raccoon.models.db import db

        db.create_all()

    return app


@pytest.fixture
def rate_client(rate_limited_app):
    """Test client for rate limiting tests."""
    return rate_limited_app.test_client()


class TestLoginRateLimit:
    """Tests for rate limiting on the /login endpoint."""

    def test_login_allows_requests_under_limit(self, rate_client):
        """Requests under the limit should not return 429."""
        for _ in range(5):
            response = rate_client.get("/login")
            assert response.status_code != 429

    def test_login_returns_429_when_limit_exceeded(self, rate_client):
        """Exceeding the rate limit should return 429."""
        responses = []
        for _ in range(11):
            resp = rate_client.get("/login?legal_consent=true")
            responses.append(resp.status_code)
        assert 429 in responses

    def test_login_429_response_is_json(self, rate_client):
        """The 429 response should use standard JSON error format."""
        for _ in range(11):
            response = rate_client.get("/login")
        response = rate_client.get("/login")
        if response.status_code == 429:
            data = response.get_json()
            assert data is not None
            assert data["success"] is False
            assert "Too many requests" in data["message"]


class TestRateLimitLog:
    """A rate-limited request is logged at INFO, below the WARNING level error reporting records,
    and without the client's address."""

    def test_a_429_logs_at_info_without_the_client_address(self, rate_client, raccoon_logs):
        statuses = [
            rate_client.get(GOOGLE_CALLBACK, environ_base={"REMOTE_ADDR": "203.0.113.77"}).status_code
            for _ in range(21)
        ]
        assert 429 in statuses
        levels = {record.levelno for record in raccoon_logs.records if "Rate limit exceeded" in record.getMessage()}
        assert levels == {logging.INFO}
        assert "203.0.113.77" not in raccoon_logs.text


class TestCallbackRateLimit:
    """Tests for rate limiting on the Google sign-in callback."""

    def test_callback_allows_requests_under_limit(self, rate_client):
        """Requests under the limit should not return 429."""
        for _ in range(10):
            response = rate_client.get(GOOGLE_CALLBACK)
            assert response.status_code != 429

    def test_callback_returns_429_when_limit_exceeded(
        self, rate_client
    ):
        """Exceeding the rate limit should return 429."""
        responses = []
        for _ in range(21):
            resp = rate_client.get(GOOGLE_CALLBACK)
            responses.append(resp.status_code)
        assert 429 in responses

    def test_callback_429_response_is_json(self, rate_client):
        """The 429 response should use standard JSON error format."""
        for _ in range(21):
            response = rate_client.get(GOOGLE_CALLBACK)
        response = rate_client.get(GOOGLE_CALLBACK)
        if response.status_code == 429:
            data = response.get_json()
            assert data is not None
            assert data["success"] is False
            assert "Too many requests" in data["message"]


class TestRateLimitDoesNotAffectOtherRoutes:
    """Verify rate limits are scoped to auth endpoints only."""

    def test_health_endpoint_not_rate_limited(self, rate_client):
        """The /health endpoint should never return 429."""
        for _ in range(30):
            response = rate_client.get("/health")
            assert response.status_code == 200

    def test_session_context_not_rate_limited(self, rate_client):
        """Session reads remain independent of OAuth endpoint limits."""
        for _ in range(30):
            response = rate_client.get("/api/session")
            assert response.status_code != 429


class TestRetryAfter:
    """A limit's 429 says when the limit resets; any other 429 says nothing."""

    def test_a_429_carries_the_seconds_until_its_limit_resets(self, rate_client):
        statuses = [rate_client.get("/login").status_code for _ in range(10)]
        response = rate_client.get("/login")
        assert 429 not in statuses
        assert response.status_code == 429
        # /login allows 10 a minute, so its window resets within 60 seconds.
        assert response.headers["Retry-After"].isdigit()
        assert 1 <= int(response.headers["Retry-After"]) <= 60

    @pytest.mark.parametrize(("elapsed", "delay"), [(58.1, "2"), (59.5, "1")])
    def test_rounds_up_the_time_remaining_in_the_window(self, rate_client, elapsed, delay):
        start = int(time.time()) + 0.8
        with patch("time.time", return_value=start) as clock:
            for _ in range(10):
                assert rate_client.get("/login").status_code != 429
            clock.return_value = start + elapsed
            response = rate_client.get("/login")
        assert response.status_code == 429
        assert response.headers["Retry-After"] == delay

    def test_a_failed_reset_lookup_preserves_the_rejection(self, rate_limited_app, monkeypatch):
        client = rate_limited_app.test_client()
        for _ in range(10):
            assert client.get("/login").status_code != 429
        limiter, = rate_limited_app.extensions["limiter"]

        def unavailable(*args):
            raise redis.ConnectionError("Redis unavailable after breach")

        monkeypatch.setattr(limiter.limiter, "get_window_stats", unavailable)
        response = client.get("/login")
        assert response.status_code == 429
        assert response.json["error_code"] == "rate_limited"
        assert "Retry-After" not in response.headers

    @pytest.mark.parametrize("limit", [None, "100/minute"])
    def test_a_429_that_no_limit_raised_has_no_retry_after(self, rate_limited_app, limit):
        """A 429 from the view itself, on a route with no limit or one it has not reached."""

        def busy():
            abort(429)

        if limit:
            (limiter,) = rate_limited_app.extensions["limiter"]
            busy = limiter.limit(limit)(busy)
        rate_limited_app.add_url_rule("/busy", "busy", busy)
        response = rate_limited_app.test_client().get("/busy")
        assert response.status_code == 429
        assert "Retry-After" not in response.headers


# Documentation addresses (RFC 5737), never a real client's.
SHARED_ADDRESS = "192.0.2.10"
OTHER_ADDRESS = "198.51.100.20"
SHUFFLE = "/api/shuffle/examplePlaylist"
SAVE_APP = "/api/workspace/spotify-app"
SIGNED_OUT_QUEUE_GUARDS = [
    SHUFFLE,
    "/api/workshop/examplePlaylist/commit",
    "/api/schedules/1/run",
    "/api/playlist/examplePlaylist/setup/spotify-playlists",
]


def _signed_in(app, spotify_id):
    """A client signed in as the person whose workspace has the given Spotify account."""
    with app.app_context():
        workspace = workspace_or_none(spotify_id) or make_workspace(spotify_id, spotify_id)
        db.session.commit()
        values = session_values(workspace)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess.update(values)
    return client


def _status(client, method, path, address, headers=None):
    return client.open(path, method=method, headers=headers, environ_base={"REMOTE_ADDR": address}).status_code


def _allowed_before_429(client, method, path, address, headers=None, cap=50):
    """Send requests until the first 429 and return how many got through."""
    for sent in range(cap):
        if _status(client, method, path, address, headers) == 429:
            return sent
    raise AssertionError(f"{path} never answered 429 in {cap} requests")


class TestRateLimitKeys:
    """OAuth and signed-out queue guards remain per address; the Spotify app save is per person."""

    @pytest.mark.parametrize("path", ["/login", GOOGLE_CALLBACK, "/spotify/connect", "/spotify/callback"])
    def test_sign_in_routes_stay_per_address(self, app, path):
        alice, bob = _signed_in(app, "alice"), _signed_in(app, "bob")
        _allowed_before_429(alice, "GET", path, SHARED_ADDRESS)
        assert _status(bob, "GET", path, SHARED_ADDRESS) == 429
        assert _status(bob, "GET", path, OTHER_ADDRESS) != 429

    @pytest.mark.parametrize("path", SIGNED_OUT_QUEUE_GUARDS)
    def test_a_signed_out_request_falls_back_to_the_address(self, app, path):
        first, second = app.test_client(), app.test_client()
        allowed = _allowed_before_429(first, "POST", path, SHARED_ADDRESS)
        assert _status(second, "POST", path, SHARED_ADDRESS) == 429
        assert _allowed_before_429(second, "POST", path, OTHER_ADDRESS) == allowed

    def test_the_app_save_is_counted_per_person_whatever_their_address(self, app):
        alice, bob = _signed_in(app, "alice"), _signed_in(app, "bob")
        _allowed_before_429(alice, "PUT", SAVE_APP, SHARED_ADDRESS)
        assert _status(alice, "PUT", SAVE_APP, OTHER_ADDRESS) == 429
        assert _status(bob, "PUT", SAVE_APP, SHARED_ADDRESS) != 429

    def test_a_request_is_counted_under_the_last_forwarded_address(self, app):
        client = app.test_client()
        statuses = [
            _status(client, "GET", "/login", OTHER_ADDRESS, {"X-Forwarded-For": f"203.0.113.{n}, {SHARED_ADDRESS}"})
            for n in range(1, 12)
        ]
        assert [status == 429 for status in statuses] == [False] * 10 + [True]
        assert _status(client, "GET", "/login", OTHER_ADDRESS, {"X-Forwarded-For": "203.0.113.12"}) != 429

    @pytest.mark.parametrize("forwarded", ["user:{}", "{}"])
    def test_a_signed_out_request_never_counts_against_a_signed_in_user(self, app, forwarded):
        alice, stranger = _signed_in(app, "alice"), app.test_client()
        with app.app_context():
            alice_key = forwarded.format(workspace_of("alice").user_id)
        _allowed_before_429(stranger, "POST", SHUFFLE, SHARED_ADDRESS, headers={"X-Forwarded-For": alice_key})
        assert _status(alice, "POST", SHUFFLE, OTHER_ADDRESS) != 429


class TestAddressKey:
    """An IPv6 address counts by its /64; an IPv4-mapped one counts as its IPv4 address."""

    @pytest.mark.parametrize(
        ("address", "key"),
        [
            ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
            ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
            ("::ffff:192.0.2.10", "192.0.2.10"),
            ("192.0.2.10", "192.0.2.10"),
            ("not-an-address", "not-an-address"),
        ],
    )
    def test_the_key_for_an_address(self, app, address, key):
        with app.test_request_context(environ_base={"REMOTE_ADDR": address}):
            assert raccoon._address_key() == key
            assert raccoon._user_or_address_key() == f"ip:{key}"

    def test_addresses_in_one_ipv6_64_share_a_bucket(self, app):
        client = app.test_client()
        _allowed_before_429(client, "GET", "/login", "2001:db8:1:2::1")
        assert _status(client, "GET", "/login", "2001:db8:1:2:ffff:ffff:ffff:9") == 429
        assert _status(client, "GET", "/login", "2001:db8:1:3::1") != 429

    def test_an_ipv4_mapped_address_shares_its_ipv4_bucket(self, app):
        client = app.test_client()
        _allowed_before_429(client, "GET", "/login", SHARED_ADDRESS)
        assert _status(client, "GET", "/login", f"::ffff:{SHARED_ADDRESS}") == 429


# Each limited endpoint, with its limit and the function that keys its bucket,
# written out here rather than read from raccoon.RATE_LIMITS. The waitlist
# join, which has two limits, has a test of its own.
LIMITED_ENDPOINTS = {
    "api.claim_waitlist_invitation": ("10 per 1 minute", raccoon._address_key),
    "auth.login": ("10 per 1 minute", raccoon._address_key),
    "auth.google_callback": ("10 per 1 minute", raccoon._address_key),
    "auth.spotify_connect": ("10 per 1 minute", raccoon._address_key),
    "auth.spotify_callback": ("10 per 1 minute", raccoon._address_key),
    "api.shuffle": ("5 per 1 minute", raccoon._address_key),
    "api.workshop_commit": ("10 per 1 minute", raccoon._address_key),
    "api.run_schedule_now": ("5 per 1 minute", raccoon._address_key),
    "api.playlist_setup_create_playlist": ("10 per 1 minute", raccoon._address_key),
    "api.save_spotify_app": ("10 per 1 minute", raccoon._user_or_address_key),
    "api.chat_message": ("20 per 1 minute", raccoon._user_or_address_key),
    "api.chat_confirm": ("20 per 1 minute", raccoon._user_or_address_key),
    "api.chat_cancel": ("20 per 1 minute", raccoon._user_or_address_key),
}


@pytest.fixture
def production_app(production_boot_env, production_redis, no_schema_check):
    """The production app, built on conftest's stand-in Redis."""
    from raccoon import create_app

    return create_app("production")


def _applied_limits(app, endpoint):
    """The limits an endpoint's view runs under, as (limit, key function) pairs.

    The two things Flask-Limiter reads when a wrapped view runs: the limiter
    that made the wrapper, and the limits that limiter holds under the view's
    qualified name.
    """
    (limiter,) = app.extensions["limiter"]
    view = app.view_functions[endpoint]
    assert getattr(view, "__wrapper-limiter-instance", None) == limiter, endpoint
    return [
        (str(limit.limit), limit.key_func)
        for limit in limiter.limit_manager.decorated_limits(get_qualified_name(view))
    ]


class TestLimitsAtBoot:
    """Every limit is in place once the app is built, or the boot fails."""

    def test_production_wraps_each_limited_endpoint_in_its_limit(self, production_app):
        applied = {endpoint: _applied_limits(production_app, endpoint) for endpoint in LIMITED_ENDPOINTS}
        assert applied == {endpoint: [expected] for endpoint, expected in LIMITED_ENDPOINTS.items()}

    def test_production_wraps_the_waitlist_join_in_both_its_limits(self, production_app):
        assert _applied_limits(production_app, "api.join_waitlist") == [
            ("5 per 1 minute", raccoon._address_key),
            ("30 per 1 day", raccoon._address_key),
        ]

    def test_every_sign_in_and_connect_view_has_a_limit(self, production_app):
        """A sign-in, connect or app-saving view added without a registered limit fails here.

        The boot refuses a limit whose view is missing, never a view whose
        limit is missing, so this walks the views. Logout is the one auth view
        without a limit.
        """
        (limiter,) = production_app.extensions["limiter"]
        auth_views = [
            endpoint
            for endpoint in production_app.view_functions
            if endpoint.startswith("auth.") and endpoint != "auth.logout"
        ]
        assert auth_views
        for endpoint in [*auth_views, "api.save_spotify_app"]:
            assert endpoint in raccoon.RATE_LIMITS, endpoint
            view = production_app.view_functions[endpoint]
            assert getattr(view, "__wrapped__", None) is not None, endpoint
            assert getattr(view, "__wrapper-limiter-instance", None) == limiter, endpoint

    @pytest.mark.parametrize("limiter_available", [True, False])
    def test_a_limited_endpoint_that_is_not_registered_fails_the_boot(self, monkeypatch, limiter_available):
        if not limiter_available:
            monkeypatch.setattr(raccoon, "_init_limiter", lambda *_: None)
        monkeypatch.setitem(raccoon.RATE_LIMITS, "api.renamed_endpoint", ("5/minute", None, get_remote_address))

        from raccoon import create_app

        with pytest.raises(RuntimeError, match="api.renamed_endpoint"):
            create_app("testing")
