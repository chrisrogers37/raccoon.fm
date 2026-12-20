"""The client address from the site's edge, for requests that carry the shared value.

Requests run through the app's own WSGI stack, ProxyFix included. The address
Railway's edge reports arrives as the last X-Forwarded-For entry.
"""

from unittest.mock import patch

import pytest
from flask import request

from raccoon.models.db import LoginHistory
from tests.google_sign_in import unsigned_id_token

# Fixed test values, never a deployed one. Documentation addresses (RFC 5737, RFC 3849).
EDGE_VALUE = "fixture-edge-origin-value-8c2f6a1e5b3d7094"
NEXT_VALUE = "fixture-edge-origin-next-value-41d9e07b6c25"
REPORTED = "198.51.100.7"
VISITOR = "203.0.113.42"
OTHER_VISITOR = "203.0.113.43"


def _edge(origin=EDGE_VALUE, visitor=VISITOR):
    """Request headers as the site's edge sends them, with any value left out when None."""
    headers = {"X-Forwarded-For": REPORTED}
    if origin is not None:
        headers["X-Raccoon-Origin-Authorization"] = origin
    if visitor is not None:
        headers["X-Raccoon-Visitor-Authorization"] = visitor
    return headers


@pytest.fixture
def echo_app(app):
    """The test app with a view that reports the client address and any edge header it can see."""

    @app.get("/edge-echo")
    def edge_echo():
        return {
            "address": request.remote_addr,
            "headers": sorted(name for name in request.headers.keys() if name.lower().startswith("x-raccoon")),
        }

    return app


@pytest.fixture
def edge_app(echo_app, monkeypatch):
    monkeypatch.setitem(echo_app.config, "EDGE_ORIGIN_SECRET", EDGE_VALUE)
    return echo_app


def _seen(app, headers=None, **environ):
    response = app.test_client().get("/edge-echo", headers=headers, environ_overrides=environ)
    assert response.status_code == 200
    return response.json


def _unchanged(address=REPORTED):
    return {"address": address, "headers": []}


class TestEdgeVisitorAddress:
    def test_the_shared_value_and_one_address_set_the_client_address(self, edge_app):
        assert _seen(edge_app, _edge()) == _unchanged(VISITOR)

    def test_the_next_value_is_accepted_while_the_value_changes(self, edge_app, monkeypatch):
        monkeypatch.setitem(edge_app.config, "EDGE_ORIGIN_SECRET_NEXT", NEXT_VALUE)
        assert _seen(edge_app, _edge(origin=NEXT_VALUE)) == _unchanged(VISITOR)
        assert _seen(edge_app, _edge(origin=EDGE_VALUE)) == _unchanged(VISITOR)

    @pytest.mark.parametrize(
        "origin",
        [None, "", "another-value", EDGE_VALUE[:-1], EDGE_VALUE + "0", EDGE_VALUE.upper(), NEXT_VALUE],
    )
    def test_without_the_shared_value_the_reported_address_stands(self, edge_app, origin):
        assert _seen(edge_app, _edge(origin=origin)) == _unchanged()

    @pytest.mark.parametrize(
        "visitor",
        [
            None, "", "not-an-address", f"{VISITOR}, {OTHER_VISITOR}", f"{VISITOR}/32", "fe80::1%eth0",
            # A port, brackets, spaces at either end and a leading zero in a byte.
            f"{VISITOR}:443", "[2001:db8::1]", f" {VISITOR} ", "203.0.113.042",
        ],
    )
    def test_a_visitor_value_that_is_not_one_address_is_ignored(self, edge_app, visitor):
        assert _seen(edge_app, _edge(visitor=visitor)) == _unchanged()

    def test_an_ipv6_visitor_is_kept_in_its_standard_form(self, edge_app):
        assert _seen(edge_app, _edge(visitor="2001:DB8:0:0::42")) == _unchanged("2001:db8::42")

    @pytest.mark.parametrize("origin", ["", EDGE_VALUE])
    def test_with_no_value_configured_nothing_is_trusted(self, echo_app, origin):
        assert _seen(echo_app, _edge(origin=origin)) == _unchanged()

    def test_a_value_outside_latin_1_is_refused_without_an_error(self, edge_app):
        assert _seen(
            edge_app, {"X-Forwarded-For": REPORTED},
            HTTP_X_RACCOON_ORIGIN_AUTHORIZATION=EDGE_VALUE + "一", HTTP_X_RACCOON_VISITOR_AUTHORIZATION=VISITOR,
        ) == _unchanged()


def _sign_in_status(client, origin=EDGE_VALUE, visitor=VISITOR):
    return client.get("/login", headers=_edge(origin=origin, visitor=visitor)).status_code


class TestThroughTheSite:
    @pytest.mark.parametrize("path", ["/health", "/api/session"])
    def test_public_responses_keep_internal_headers_private(self, edge_app, path):
        response = edge_app.test_client().get(path, headers=_edge())
        assert response.status_code == 200
        assert not any(name.lower().startswith(("x-raccoon-", "x-middleware-")) for name in response.headers.keys())
        assert EDGE_VALUE not in response.get_data(as_text=True)

    def test_two_visitors_keep_separate_sign_in_buckets(self, edge_app, shuffify_logs):
        first, second = edge_app.test_client(), edge_app.test_client()
        statuses = [_sign_in_status(first) for _ in range(11)]
        assert statuses == [302] * 10 + [429]
        assert _sign_in_status(second, visitor=OTHER_VISITOR) == 302
        assert EDGE_VALUE not in shuffify_logs.text
        assert VISITOR not in shuffify_logs.text

    def test_without_the_value_a_claimed_visitor_shares_the_reported_bucket(self, edge_app):
        client = edge_app.test_client()
        statuses = [_sign_in_status(client, origin="another-value", visitor=f"203.0.113.{n}") for n in range(1, 12)]
        assert [status == 429 for status in statuses] == [False] * 10 + [True]

    def test_login_history_records_the_visitor_address(self, db_app, monkeypatch):
        monkeypatch.setitem(db_app.config, "EDGE_ORIGIN_SECRET", EDGE_VALUE)
        client = db_app.test_client()
        with client.session_transaction() as sess:
            sess["google_state"] = "state-edge"
        token = unsigned_id_token("state-edge", sub="google-sub-edge", email="edge@example.com")
        with patch("raccoon.services.google_oidc.exchange_code", return_value=token):
            response = client.get("/auth/google/callback?code=code-edge&state=state-edge", headers=_edge())
        assert response.status_code == 302
        with db_app.app_context():
            assert [row.ip_address for row in LoginHistory.query.all()] == [VISITOR]
