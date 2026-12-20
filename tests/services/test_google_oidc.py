"""Google sign-in's three legs, with no network.

The claim checks carry the weight: ``iss``, ``aud``, ``azp``, ``exp``, ``iat``,
the nonce and ``sub`` are each refused by name, and identity keys on ``sub`` while
the email address is kept with whether Google verified it. The exchange is
driven through a stand-in for ``requests.post``, so the request's shape is
pinned without a provider call.
"""

import base64
import importlib.util
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from raccoon.services import google_oidc as oidc
from tests.google_sign_in import CLIENT_ID, unsigned_id_token
from tests.netrc_server import netrc_named_server

STATE = "state-abc"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _claims(**over) -> dict:
    return oidc.decode_id_token(unsigned_id_token(STATE, **over))


def _verify(**over):
    return oidc.verify_id_token(_claims(**over), client_id=CLIENT_ID, nonce=oidc.nonce_for(STATE))


class TestAuthorizationUrl:
    def test_carries_state_and_a_derived_nonce(self):
        url = oidc.authorization_url(
            client_id=CLIENT_ID, redirect_uri="https://different-site.invalid/auth/google/callback", state=STATE
        )
        parts = urlsplit(url)
        assert (parts.scheme, parts.netloc, parts.path) == ("https", "accounts.google.com", "/o/oauth2/v2/auth")
        query = parse_qs(parts.query)
        assert query["response_type"] == ["code"]
        assert query["client_id"] == [CLIENT_ID]
        assert query["redirect_uri"] == ["https://different-site.invalid/auth/google/callback"]
        assert query["state"] == [STATE]
        assert query["nonce"] == [oidc.nonce_for(STATE)]
        assert query["prompt"] == ["select_account"]
        assert set(query["scope"][0].split()) == {"openid", "email", "profile"}
        assert set(query) == {"response_type", "client_id", "redirect_uri", "scope", "state", "nonce", "prompt"}

    def test_the_nonce_is_a_pure_function_of_the_state(self):
        assert oidc.nonce_for(STATE) == oidc.nonce_for(STATE)
        assert oidc.nonce_for(STATE) != oidc.nonce_for(STATE + "x")


class TestVerifyIdToken:
    def test_accepts_a_good_token_and_lowercases_the_email(self):
        who = _verify(email="Person@Example.com")
        assert who.sub == "google-sub-1"
        assert who.email == "person@example.com"
        assert who.email_verified is True
        assert who.name == "Person"
        assert who.picture == "https://example.com/person.png"

    def test_both_issuer_spellings_are_google(self):
        for iss in ("https://accounts.google.com", "accounts.google.com"):
            assert _verify(iss=iss).sub

    @pytest.mark.parametrize("verified", [False, None, "false"])
    def test_an_unverified_email_is_kept_as_unverified(self, verified):
        who = _verify(email_verified=verified)
        assert who.email == "person@example.com"
        assert who.email_verified is False

    def test_no_email_is_never_verified(self):
        who = _verify(email=None, email_verified=True)
        assert (who.email, who.email_verified) == (None, False)

    def test_an_audience_list_holding_only_this_client_is_accepted(self):
        assert _verify(aud=[CLIENT_ID]).sub

    def test_an_authorized_party_that_is_this_client_is_accepted(self):
        assert _verify(azp=CLIENT_ID).sub

    @pytest.mark.parametrize(
        "over, reason",
        [
            ({"iss": "https://evil.example"}, "issuer"),
            ({"iss": []}, "issuer"),
            # The override moves the hosts, never the issuers.
            ({"iss": "http://127.0.0.1:8901"}, "issuer"),
            ({"aud": "someone-else"}, "audience"),
            ({"aud": None}, "audience"),
            # Every audience must be this client, not merely one of them.
            ({"aud": ["another-client", CLIENT_ID]}, "audience"),
            ({"aud": []}, "audience"),
            ({"azp": "another-client"}, "authorized_party"),
            ({"exp": lambda now: now - 3600}, "expired"),
            ({"exp": None}, "expired"),
            ({"iat": lambda now: now + 3600}, "future"),
            ({"nonce": "not-ours"}, "nonce"),
            ({"nonce": None}, "nonce"),
            # compare_digest raises TypeError on a str that is not ASCII.
            ({"nonce": "nönce"}, "nonce"),
            ({"sub": ""}, "subject"),
            ({"sub": None}, "subject"),
            ({"sub": 12345}, "subject"),
            ({"sub": "a" * 256}, "subject"),
            ({"sub": "\u0000"}, "subject"),
        ],
    )
    def test_each_claim_is_refused_by_name(self, over, reason):
        # Times are read when the case runs, not when pytest collects it.
        now = int(time.time())
        over = {name: value(now) if callable(value) else value for name, value in over.items()}
        with pytest.raises(oidc.GoogleSignInRefused) as refused:
            _verify(**over)
        assert refused.value.reason == reason

    @pytest.mark.parametrize("claim, reason", [("exp", "expired"), ("iat", "issued_at")])
    @pytest.mark.parametrize("value", [None, True, False, "500", [], {}, float("nan"), float("inf"), -float("inf")])
    def test_numeric_dates_must_be_finite_numbers(self, claim, reason, value):
        claims = _claims(exp=500.25, iat=0.25)
        claims[claim] = value
        with pytest.raises(oidc.GoogleSignInRefused) as refused:
            oidc.verify_id_token(claims, client_id=CLIENT_ID, nonce=oidc.nonce_for(STATE), now=0)
        assert refused.value.reason == reason

    @pytest.mark.parametrize("claim", ["exp", "iat"])
    def test_both_numeric_dates_are_required(self, claim):
        claims = _claims()
        del claims[claim]
        with pytest.raises(oidc.GoogleSignInRefused):
            oidc.verify_id_token(claims, client_id=CLIENT_ID, nonce=oidc.nonce_for(STATE))

    def test_finite_fractional_seconds_are_valid(self):
        assert oidc.verify_id_token(
            _claims(exp=500.25, iat=100.25), client_id=CLIENT_ID, nonce=oidc.nonce_for(STATE), now=200
        ).sub == "google-sub-1"

    def test_the_skew_tolerance_is_bounded(self):
        now = 1_000_000
        nonce = oidc.nonce_for(STATE)
        oidc.verify_id_token(
            _claims(exp=now - oidc.CLOCK_SKEW_SECONDS + 1, iat=now - 10), client_id=CLIENT_ID, nonce=nonce, now=now
        )
        with pytest.raises(oidc.GoogleSignInRefused):
            oidc.verify_id_token(
                _claims(exp=now - oidc.CLOCK_SKEW_SECONDS - 1, iat=now - 10), client_id=CLIENT_ID, nonce=nonce, now=now
            )


class TestDecodeIdToken:
    def test_round_trips_the_payload_of_a_token_with_an_empty_signature(self):
        token = unsigned_id_token(STATE, sub="x")
        assert token.endswith(".")
        assert oidc.decode_id_token(token)["sub"] == "x"

    @pytest.mark.parametrize(
        "token",
        ["", "a.b", "a.b.c.d", "a.!!!.c", "a." + base64.urlsafe_b64encode(b"[1]").decode() + ".c"],
    )
    def test_malformed_is_refused(self, token):
        with pytest.raises(oidc.GoogleSignInRefused) as refused:
            oidc.decode_id_token(token)
        assert refused.value.reason == "malformed_id_token"


class _TokenEndpoint:
    """Stands in for ``requests.post``: records the call and answers as told."""

    def __init__(self, status=200, body=None, error=None):
        self.status, self.body, self.error = status, body, error
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error

        def json():
            if self.body is None:
                raise ValueError("not JSON")
            return self.body

        return SimpleNamespace(status_code=self.status, json=json)


def _exchange():
    return oidc.exchange_code(
        code="c0de",
        redirect_uri="https://different-site.invalid/auth/google/callback",
        client_id=CLIENT_ID,
        client_secret="s3cret",
    )


class TestExchangeCode:
    def test_posts_the_code_grant_to_the_token_endpoint_and_follows_no_redirect(self, monkeypatch):
        endpoint = _TokenEndpoint(body={"id_token": "tok", "access_token": "unused"})
        monkeypatch.setattr(requests, "post", endpoint)
        assert _exchange() == "tok"
        [(url, kwargs)] = endpoint.calls
        assert url == oidc.TOKEN_URL == "https://oauth2.googleapis.com/token"
        assert kwargs["data"] == {
            "code": "c0de",
            "client_id": CLIENT_ID,
            "client_secret": "s3cret",
            "redirect_uri": "https://different-site.invalid/auth/google/callback",
            "grant_type": "authorization_code",
        }
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] > 0

    def test_the_token_request_verifies_the_endpoints_certificate(self, monkeypatch):
        # The claims are trusted because the token arrives over verified TLS.
        endpoint = _TokenEndpoint(body={"id_token": "tok"})
        monkeypatch.setattr(requests, "post", endpoint)
        _exchange()
        [(_, kwargs)] = endpoint.calls
        assert kwargs.get("verify", True) is True

    def test_the_exchange_carries_no_credentials_a_netrc_file_holds(self, monkeypatch, tmp_path):
        with netrc_named_server(monkeypatch, tmp_path, b'{"id_token": "tok"}') as (origin, received):
            monkeypatch.setattr(oidc, "TOKEN_URL", f"{origin}/token")
            assert _exchange() == "tok"

        assert received == [("/token", None)]

    @pytest.mark.parametrize("status", [400, 401, 307, 308, 500])
    def test_any_answer_but_200_is_refused_by_name(self, monkeypatch, status):
        monkeypatch.setattr(requests, "post", _TokenEndpoint(status=status, body={"error": "invalid_grant"}))
        with pytest.raises(oidc.GoogleSignInRefused) as refused:
            _exchange()
        assert refused.value.reason == "exchange_failed"
        assert str(status) in str(refused.value)

    def test_a_body_that_is_not_json_is_refused(self, monkeypatch):
        monkeypatch.setattr(requests, "post", _TokenEndpoint(body=None))
        with pytest.raises(oidc.GoogleSignInRefused) as refused:
            _exchange()
        assert refused.value.reason == "exchange_failed"

    @pytest.mark.parametrize("body", [{"access_token": "only"}, {"id_token": ""}, {"id_token": 7}, ["id_token"]])
    def test_a_response_without_an_id_token_is_refused(self, monkeypatch, body):
        monkeypatch.setattr(requests, "post", _TokenEndpoint(body=body))
        with pytest.raises(oidc.GoogleSignInRefused) as refused:
            _exchange()
        assert refused.value.reason == "no_id_token"

    def test_a_failed_request_is_refused_without_carrying_the_request(self, monkeypatch):
        monkeypatch.setattr(requests, "post", _TokenEndpoint(error=requests.ConnectionError("refused")))
        with pytest.raises(oidc.GoogleSignInRefused) as refused:
            _exchange()
        assert refused.value.reason == "exchange_failed"
        # Raised after the handler: the caught error, which holds the form with
        # the client secret, is neither its cause nor its context.
        assert refused.value.__cause__ is None and refused.value.__context__ is None
        assert "s3cret" not in str(refused.value) and "c0de" not in str(refused.value)


def test_the_identity_repr_names_no_one():
    who = _verify()
    text = repr(who)
    for value in (who.sub, who.email, who.name, who.picture):
        assert value not in text
    assert "email_verified=True" in text


def _load_module(monkeypatch, base_url):
    """A fresh, unregistered copy of the module, loaded with GOOGLE_BASE_URL set."""
    spec = importlib.util.spec_from_file_location("_google_oidc_probe", REPO_ROOT / "raccoon/services/google_oidc.py")
    monkeypatch.setenv("GOOGLE_BASE_URL", base_url)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_override_moves_both_hosts_and_no_issuer(monkeypatch):
    module = _load_module(monkeypatch, "http://127.0.0.1:8901/")
    assert module.AUTHORIZE_URL == "http://127.0.0.1:8901/o/oauth2/v2/auth"
    assert module.TOKEN_URL == "http://127.0.0.1:8901/token"
    assert module.ISSUERS == frozenset({"https://accounts.google.com", "accounts.google.com"})


@pytest.mark.parametrize(
    "base_url", ["https://google-proxy.example.com", "http://127.0.0.1:8901/token", "http://127.attacker.example"]
)
def test_an_override_that_is_not_a_bare_loopback_origin_fails_at_import(monkeypatch, base_url):
    with pytest.raises(Exception, match="GOOGLE_BASE_URL must be a bare loopback origin"):
        _load_module(monkeypatch, base_url)
