"""Synthetic acceptance across invitation, Google sign-in and Spotify BYO routes."""

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from raccoon.models.db import ActivityLog, SpotifyConnection, User, WaitlistEntry, WaitlistInvitation, Workspace
from raccoon.spotify.auth import code_challenge
from tests.google_sign_in import unsigned_id_token
from tests.paths import api_path
from tests.routes.test_core_routes import (
    EXCHANGE,
    GOOGLE_CALLBACK,
    PROFILE,
    PUBLIC_ORIGIN,
    SPOTIFY_CALLBACK,
    exchanged,
    spotify_callback,
)
from tests.routes.test_spotify_app import APP, OTHER_APP, PATH, dashboard


def sign_in(client, subject, **claims):
    login = client.get("/login?legal_consent=1")
    assert login.status_code == 302
    state = parse_qs(urlsplit(login.location).query)["state"][0]
    identity = {"sub": subject, "email": f"{subject}@example.com", **claims}
    token = unsigned_id_token(state, **identity)
    with patch("raccoon.services.google_oidc.exchange_code", return_value=token):
        response = client.get(GOOGLE_CALLBACK, query_string={"code": "google-code", "state": state})
    assert response.status_code == 302
    session = client.get(api_path("/session"))
    assert session.status_code == 200
    return session.json


def start_connect(client, app_id):
    response = client.get("/spotify/connect")
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.location).query)
    assert query["client_id"] == [app_id]
    assert query["code_challenge_method"] == ["S256"]
    return query


def connect(client, app_id, spotify_id):
    query = start_connect(client, app_id)
    profile = {**PROFILE, "id": spotify_id, "uri": f"spotify:user:{spotify_id}"}
    with patch(EXCHANGE, autospec=True, return_value=exchanged(profile)) as exchange:
        response = client.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": query["state"][0]})
    assert response.status_code == 302
    exchange.assert_called_once()
    credentials, code = exchange.call_args.args
    assert credentials.client_id == app_id
    assert code == "spotify-code"
    assert query["code_challenge"] == [code_challenge(exchange.call_args.kwargs["code_verifier"])]
    assert query["redirect_uri"] == [exchange.call_args.kwargs["redirect_uri"]]
    assert client.get(api_path("/session")).json["setup"]["spotify_connected"] is True


def receive_invitation(app, entry, messages):
    operator = app.test_cli_runner()
    admitted = operator.invoke(args=["waitlist", "admit", str(entry.id)])
    assert admitted.exit_code == 0, admitted.output
    dispatched = operator.invoke(args=["waitlist", "dispatch"])
    assert dispatched.exit_code == 0, dispatched.output

    (message,) = messages
    assert message.recipient == entry.email
    link = urlsplit(next(line for line in message.body.splitlines() if line.startswith("http")))
    assert link.path == "/invite"
    return parse_qs(link.fragment)["token"][0]


def test_invitation_enrolls_independent_byo_owner_and_denies_outsider(db_app):
    messages = []
    db_app.config.update(
        CONFIG_NAME="production",
        PUBLIC_ORIGIN=PUBLIC_ORIGIN,
        WAITLIST_OPERATOR_EMAIL="",
        EMAIL_TRANSPORT=messages.append,
        GOOGLE_SIGNUP_SUBJECTS=frozenset({"original-owner"}),
    )
    original_owner = db_app.test_client()
    invited_owner = db_app.test_client()
    outsider = db_app.test_client()

    assert sign_in(original_owner, "original-owner")["signed_in"] is True
    assert original_owner.put(PATH, json={"dashboard_url": dashboard(APP)}).status_code == 200
    connect(original_owner, APP, "spotify-original")

    email = "invited-owner@example.com"
    claim_path = api_path("/waitlist/claim")
    joined = invited_owner.post(api_path("/waitlist"), json={"email": email})
    assert (joined.status_code, joined.json["accepted"]) == (202, True)
    assert sign_in(invited_owner, "invited-owner", email=email)["notice"]["code"] == "invitation_required"
    assert invited_owner.post(claim_path, json={"token": "fake-token"}).status_code == 400
    assert User.query.count() == Workspace.query.count() == 1
    entry = WaitlistEntry.query.filter_by(email=email).one()
    assert WaitlistInvitation.query.count() == 0
    assert messages == []
    assert invited_owner.get(api_path("/waitlist")).json["open"] is True
    token = receive_invitation(db_app, entry, messages)

    assert outsider.post(claim_path, json={"token": token}).status_code == 200
    mismatch = sign_in(outsider, "uninvited-owner")
    assert mismatch["signed_in"] is False
    assert mismatch["notice"]["code"] == "invitation_required"
    assert User.query.count() == Workspace.query.count() == 1

    assert invited_owner.post(claim_path, json={"token": token}).status_code == 200
    assert sign_in(invited_owner, "invited-owner", email=email, email_verified=True)["signed_in"] is True
    invitation = WaitlistInvitation.query.one()
    assert invitation.consumed_at is not None
    assert invitation.consumed_user_id == User.query.filter_by(google_sub="invited-owner").one().id
    assert outsider.post(claim_path, json={"token": token}).status_code == 400
    assert invited_owner.put(PATH, json={"dashboard_url": dashboard(APP)}).status_code == 200
    assert spotify_callback(invited_owner).location == "/setup/4"
    assert invited_owner.get(api_path("/session")).json["setup"]["connect_notice"] == "app_in_use_elsewhere"
    assert invited_owner.put(PATH, json={"dashboard_url": dashboard(OTHER_APP)}).status_code == 200

    # Declining provider consent leaves the workspace unverified and retryable.
    query = start_connect(invited_owner, OTHER_APP)
    with patch(EXCHANGE, autospec=True) as exchange:
        refused = invited_owner.get(
            SPOTIFY_CALLBACK, query_string={"error": "access_denied", "state": query["state"][0]}
        )
    assert refused.status_code == 302
    exchange.assert_not_called()
    setup = invited_owner.get(api_path("/session")).json["setup"]
    assert setup["connect_notice"] == "access_denied"
    assert setup["spotify_connected"] is False
    assert SpotifyConnection.query.count() == 1
    connect(invited_owner, OTHER_APP, "spotify-invited")

    assert sign_in(invited_owner, "invited-owner", email=email)["signed_in"] is True
    assert invited_owner.get(api_path("/session")).json["setup"]["spotify_connected"] is True

    before = (User.query.count(), Workspace.query.count(), ActivityLog.query.count())
    rejected = sign_in(outsider, "uninvited-owner")
    assert rejected["signed_in"] is False
    assert rejected["notice"]["code"] == "invitation_required"
    assert outsider.put(PATH, json={"dashboard_url": dashboard(OTHER_APP)}).status_code == 401
    assert (User.query.count(), Workspace.query.count(), ActivityLog.query.count()) == before

    owners_and_connections = {
        (workspace.user.google_sub, workspace.spotify_connection.client_id, workspace.spotify_connection.spotify_id)
        for workspace in Workspace.query.all()
    }
    assert owners_and_connections == {
        ("original-owner", APP, "spotify-original"),
        ("invited-owner", OTHER_APP, "spotify-invited"),
    }
