"""The fake Google the harness signs in through, driven by the app's own Google client."""

from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from harness.fake_google import create_app, load_people
from harness.fake_google.app import CLIENT_ID, CLIENT_SECRET
from raccoon.services import google_oidc

REDIRECT = "http://127.0.0.1:8000/auth/google/callback"
STATE = "state-5d41"


@pytest.fixture
def fake():
    return create_app(redirect_uris=[REDIRECT])


@pytest.fixture
def client(fake):
    return fake.test_client()


@pytest.fixture
def exchange(client, monkeypatch):
    """``google_oidc.exchange_code`` with its token request answered by the fake."""

    def through_the_fake(send, method, url, *, data, **kwargs):
        answer = client.post("/token", data=data)
        response = requests.Response()
        response.status_code, response._content = answer.status_code, answer.data
        return response

    monkeypatch.setattr(google_oidc, "request_with_deadline", through_the_fake)
    return lambda code, redirect_uri=REDIRECT: google_oidc.exchange_code(
        code=code, redirect_uri=redirect_uri, client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
    )


def sign_in_url(**overrides):
    """The fake's path with the query the app sends."""
    query = urlsplit(google_oidc.authorization_url(client_id=CLIENT_ID, redirect_uri=REDIRECT, state=STATE)).query
    params = {key: values[0] for key, values in parse_qs(query).items()}
    params.update(overrides)
    return "/o/oauth2/v2/auth", {key: value for key, value in params.items() if value is not None}


def code_for(client, person="alice"):
    path, params = sign_in_url(fake_user=person)
    response = client.get(path, query_string=params)
    assert response.status_code == 302
    back = urlsplit(response.headers["Location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT
    query = parse_qs(back.query)
    assert query["state"] == [STATE]
    return query["code"][0]


def test_the_fake_accepts_the_harness_credentials_and_no_others():
    from config import HARNESS_FAKE_GOOGLE_CLIENT_ID, HARNESS_FAKE_GOOGLE_CLIENT_SECRET

    assert (CLIENT_ID, CLIENT_SECRET) == (HARNESS_FAKE_GOOGLE_CLIENT_ID, HARNESS_FAKE_GOOGLE_CLIENT_SECRET)


def test_the_chooser_lists_every_seeded_person_and_cancel_returns_access_denied(client):
    path, params = sign_in_url()
    page = client.get(path, query_string=params).get_data(as_text=True)
    for person in load_people():
        assert f'data-user="{person}"' in page

    path, params = sign_in_url(deny="1")
    back = urlsplit(client.get(path, query_string=params).headers["Location"])
    assert parse_qs(back.query) == {"error": ["access_denied"], "state": [STATE]}


@pytest.mark.parametrize(("person", "domain"), [("alice", "harness.invalid"), ("bob", "harness.invalid"),
                                              ("carol", None), ("hana", None)])
def test_the_exchanged_id_token_passes_the_apps_checks(client, exchange, fake, person, domain):
    seeded = load_people()[person]

    token = exchange(code_for(client, person))
    identity = google_oidc.verify_id_token(
        google_oidc.decode_id_token(token), client_id=CLIENT_ID, nonce=google_oidc.nonce_for(STATE),
    )

    assert (identity.sub, identity.email, identity.email_verified, identity.name) == (
        seeded["sub"], seeded["email"], seeded["email_verified"], seeded["name"],
    )
    assert identity.hosted_domain == domain
    assert fake.config["VIOLATIONS"] == []


def test_a_code_works_once_and_only_for_its_redirect_uri(client, exchange, fake):
    code = code_for(client)
    exchange(code)
    with pytest.raises(google_oidc.GoogleSignInRefused) as replayed:
        exchange(code)
    with pytest.raises(google_oidc.GoogleSignInRefused) as elsewhere:
        exchange(code_for(client), redirect_uri="http://127.0.0.1:8000/elsewhere")

    assert replayed.value.reason == elsewhere.value.reason == "exchange_failed"
    assert fake.config["VIOLATIONS"] == ["POST /token: invalid_grant", "POST /token: redirect_uri_mismatch"]


def test_a_wrong_client_secret_is_refused(client, fake):
    response = client.post("/token", data={
        "code": code_for(client), "client_id": CLIENT_ID, "client_secret": "not-the-secret",
        "redirect_uri": REDIRECT, "grant_type": "authorization_code",
    })
    assert response.status_code == 401 and response.get_json()["error"] == "invalid_client"
    assert fake.config["VIOLATIONS"] == ["POST /token: invalid_client"]


@pytest.mark.parametrize("change,status,error", [
    ({"client_id": "another-client"}, 401, "invalid_client"),
    ({"redirect_uri": "http://127.0.0.1:8000/elsewhere"}, 400, "redirect_uri_mismatch"),
    ({"response_type": "token"}, 400, "unsupported_response_type"),
    ({"scope": "email profile"}, 400, "invalid_scope"),
    ({"nonce": None}, 400, "invalid_request"),
    ({"state": None}, 400, "invalid_request"),
])
def test_a_sign_in_request_google_would_refuse_is_refused_and_recorded(client, fake, change, status, error):
    path, params = sign_in_url(fake_user="alice", **change)
    response = client.get(path, query_string=params)
    assert response.status_code == status
    assert "Location" not in response.headers
    assert fake.config["VIOLATIONS"] == [f"GET /o/oauth2/v2/auth: {error}"]


def test_the_openid_scope_alone_carries_no_email_or_name(client, fake):
    path, params = sign_in_url(fake_user="alice", scope="openid")
    code = parse_qs(urlsplit(client.get(path, query_string=params).headers["Location"]).query)["code"][0]
    token = client.post("/token", data={
        "code": code, "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
        "redirect_uri": REDIRECT, "grant_type": "authorization_code",
    }).get_json()["id_token"]
    claims = google_oidc.decode_id_token(token)
    assert claims["sub"] == load_people()["alice"]["sub"]
    assert not {"email", "email_verified", "hd", "name", "picture"} & claims.keys()


def test_reset_forgets_outstanding_codes(client, exchange):
    code = code_for(client)
    assert client.post("/_fake/reset").status_code == 200
    with pytest.raises(google_oidc.GoogleSignInRefused):
        exchange(code)


def test_a_call_to_a_path_it_does_not_serve_is_recorded(client, fake):
    assert client.get("/oauth2/v3/userinfo").status_code == 404
    assert client.get("/favicon.ico").status_code == 404
    assert fake.config["VIOLATIONS"] == ["GET /oauth2/v3/userinfo: not an endpoint the fake serves"]
