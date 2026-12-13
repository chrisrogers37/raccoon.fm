"""Read-only agent OAuth: discovery, authorization, consent, token, /mcp, revocation, expiry and replay."""

import base64
import hashlib
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from shuffify.models.agent_grant import AgentCredential, AgentGrant
from shuffify.models.agent_oauth import AgentOAuthArtifact
from shuffify.models.db import db
from shuffify.services import agent_grants
from tests.routes.test_agent_connections import BASE, sign_in
from tests.routes.test_mcp_read_tools import call

ORIGIN = "http://localhost:5000"
CLAUDE = "https://claude.ai/oauth/claude-code-client-metadata"
CALLBACK = "http://localhost:4455/callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
CODEX = "https://chatgpt.com/oauth/codex/abcDEF123456/client.json"
CODEX_CALLBACK = "http://127.0.0.1:5001/callback/abcDEF123456"
HOSTED_CLAUDE = "https://claude.ai/oauth/mcp-oauth-client-metadata"
HOSTED_CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def oauth_app(db_app):
    db_app.config.update(AGENT_ACCESS_ENABLED=True, AGENT_OAUTH_ENABLED=True, PUBLIC_ORIGIN=ORIGIN)
    return db_app


def authorize_query(client_id=CLAUDE, redirect_uri=CALLBACK, **extra):
    params = {
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "scope": "workspace:read",
        "state": "xyz", "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": ORIGIN + "/mcp",
    }
    return urlencode({**params, **extra})


def start(client, **extra):
    response = client.get(f"/api/agent-oauth/authorize?{authorize_query(**extra)}")
    assert response.status_code == 302, response.get_data(as_text=True)
    return response.headers["Location"]


def decide(client, location, allow=True, **extra):
    ref = parse_qs(urlsplit(location).query)["request"][0]
    return client.post("/api/agent-oauth/decision", json={"request": ref, "allow": allow, **extra})


def code_from(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    query = parse_qs(urlsplit(response.json["redirect_url"]).query)
    assert query["state"] == ["xyz"]
    return query["code"][0]


def exchange(code, **extra):
    return {
        "grant_type": "authorization_code", "code": code, "client_id": CLAUDE, "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER, "resource": ORIGIN + "/mcp", **extra,
    }


def token(app, body):
    response = app.test_client().post("/api/agent-oauth/token", data=body)
    assert response.headers["Cache-Control"] == "no-store"
    return response


def connect(app, client, **extra):
    client.post(f"{BASE}/enable", json={})
    code = code_from(decide(client, start(client), **extra))
    response = token(app, exchange(code))
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def mcp(app, access):
    return app.test_client().post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Authorization": f"Bearer {access}"},
    )


def refresh(app, refresh_token, client_id=CLAUDE):
    return token(app, {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id})


def test_off_by_default_and_metadata_when_on(db_app, oauth_app):
    oauth_app.config["AGENT_OAUTH_ENABLED"] = False
    client = oauth_app.test_client()
    assert client.get("/.well-known/oauth-authorization-server").status_code == 404
    assert client.get(f"/api/agent-oauth/authorize?{authorize_query()}").status_code == 404
    assert client.post("/mcp").headers["WWW-Authenticate"] == "Bearer"
    oauth_app.config["AGENT_OAUTH_ENABLED"] = True
    meta = client.get("/.well-known/oauth-authorization-server").json
    assert meta["code_challenge_methods_supported"] == ["S256"] and meta["client_id_metadata_document_supported"]
    assert meta["token_endpoint_auth_methods_supported"] == ["none"]
    assert "registration_endpoint" not in meta
    resource = client.get("/.well-known/oauth-protected-resource/mcp").json
    assert resource["resource"] == ORIGIN + "/mcp" and resource["authorization_servers"] == [ORIGIN]
    challenge = client.post("/mcp", headers={"Authorization": "Bearer nope"}).headers["WWW-Authenticate"]
    assert 'resource_metadata="http://localhost:5000/.well-known/oauth-protected-resource/mcp"' in challenge
    assert 'scope="workspace:read"' in challenge


def test_resource_origin_must_be_valid(oauth_app):
    oauth_app.config["PUBLIC_ORIGIN"] = "http://example.test"
    assert oauth_app.test_client().get("/.well-known/oauth-authorization-server").status_code == 404
    oauth_app.config["PUBLIC_ORIGIN"] = "https://raccoon.example.test"
    assert oauth_app.test_client().get("/.well-known/oauth-authorization-server").status_code == 200


def test_connect_read_refresh_and_revoke(oauth_app):
    owner, workspace_id, user_id = sign_in(oauth_app)
    first = connect(oauth_app, owner)
    assert first["token_type"].lower() == "bearer" and first["expires_in"] == 900 and first["scope"] == "workspace:read"
    assert mcp(oauth_app, first["access_token"]).status_code == 200
    grants = owner.get(BASE).json
    assert grants["oauth_enabled"] is True
    (grant,) = grants["grants"]
    assert (grant["token_class"], grant["label"], grant["scope"]) == ("oauth", "Claude Code", "workspace:read")
    # Manual rotation refuses it.
    assert owner.post(f"{BASE}/grants/{grant['ref']}/rotate", json={}).status_code == 409
    assert owner.get(BASE).json["grants"][0]["verified_read_at"] is None
    second = refresh(oauth_app, first["refresh_token"]).json
    assert call(oauth_app, second["access_token"], "get_setup_status")["ok"] is True
    assert owner.get(BASE).json["grants"][0]["verified_read_at"] is not None
    # Reusing the spent refresh token revokes the whole family.
    assert refresh(oauth_app, first["refresh_token"]).status_code == 400
    assert owner.get(BASE).json["grants"][0]["state"] == "revoked"
    assert mcp(oauth_app, second["access_token"]).status_code == 401
    assert refresh(oauth_app, second["refresh_token"]).status_code == 400


@pytest.mark.parametrize(("client_id", "callback", "name"), [
    (HOSTED_CLAUDE, HOSTED_CALLBACK, "Claude"),
    (CLAUDE, "http://127.0.0.1:4455/callback", "Claude Code"),
    (CODEX, CODEX_CALLBACK, "Codex"),
])
def test_profile_consent_read_renewal_and_disconnect(oauth_app, client_id, callback, name):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    profile = {"client_id": client_id, "redirect_uri": callback}
    cancelled = decide(owner, start(owner, **profile), allow=False)
    url = urlsplit(cancelled.json["redirect_url"])
    assert url._replace(query="").geturl() == callback
    assert parse_qs(url.query)["error"] == ["access_denied"]
    assert owner.get(BASE).json["grants"] == []

    location = start(owner, **profile)
    ref = parse_qs(urlsplit(location).query)["request"][0]
    consent = owner.get(f"/api/agent-oauth/consent?request={ref}").json
    assert (consent["client_name"], consent["scope"]) == (name, "workspace:read")
    approved = decide(owner, location)
    assert urlsplit(approved.json["redirect_url"])._replace(query="").geturl() == callback
    issued = token(oauth_app, exchange(code_from(approved), **profile)).json
    assert call(oauth_app, issued["access_token"], "get_setup_status")["ok"]
    renewed = refresh(oauth_app, issued["refresh_token"], client_id).json
    assert call(oauth_app, renewed["access_token"], "list_recent_activity")["ok"]
    (grant,) = owner.get(BASE).json["grants"]
    assert grant["verified_read_at"] and grant["label"] == name
    assert owner.post(f"{BASE}/grants/{grant['ref']}/revoke", json={}).status_code == 200
    assert mcp(oauth_app, renewed["access_token"]).status_code == 401


def test_owner_revoke_and_expiry_end_both_tokens(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    issued = connect(oauth_app, owner)
    ref = owner.get(BASE).json["grants"][0]["ref"]
    assert owner.post(f"{BASE}/grants/{ref}/revoke", json={}).status_code == 200
    assert mcp(oauth_app, issued["access_token"]).status_code == 401
    assert refresh(oauth_app, issued["refresh_token"]).status_code == 400
    # Expiry: the access token lasts 15 minutes and the grant 30 days.
    other, _, _ = sign_in(oauth_app, "owner-b")
    issued = connect(oauth_app, other)
    with oauth_app.app_context():
        credential = AgentCredential.query.filter_by(token_class="oauth").one()
        assert credential.expires_at - credential.created_at == timedelta(minutes=15)
        grant = AgentGrant.query.filter_by(state="active").one()
        assert grant.expires_at - grant.created_at == timedelta(days=30)
        credential.expires_at = agent_grants.utcnow() - timedelta(seconds=1)
        db.session.commit()
    assert mcp(oauth_app, issued["access_token"]).status_code == 401
    assert refresh(oauth_app, issued["refresh_token"]).status_code == 200  # a refresh renews the access token
    with oauth_app.app_context():
        AgentGrant.query.filter_by(state="active").one().expires_at = agent_grants.utcnow() - timedelta(seconds=1)
        db.session.commit()
    assert refresh(oauth_app, issued["refresh_token"]).status_code == 400


def test_code_is_single_use_bound_and_revokes_on_replay(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    code = code_from(decide(owner, start(owner)))
    with oauth_app.app_context():
        assert AgentGrant.query.count() == 0  # nothing exists before the exchange
    for wrong in ({"code_verifier": "w" * 64}, {"redirect_uri": "http://localhost:4456/callback"},
                  {"client_id": CODEX}, {"resource": ORIGIN + "/other"}):
        assert token(oauth_app, exchange(code, **wrong)).status_code == 400
    code = code_from(decide(owner, start(owner)))
    issued = token(oauth_app, exchange(code))
    assert issued.status_code == 200
    assert token(oauth_app, exchange(code)).status_code == 400
    assert mcp(oauth_app, issued.json["access_token"]).status_code == 401  # replay ended what the code issued
    code = code_from(decide(owner, start(owner)))
    with oauth_app.app_context():
        AgentOAuthArtifact.query.filter_by(kind="code", used_at=None).one().expires_at = (
            agent_grants.utcnow() - timedelta(seconds=1)
        )
        db.session.commit()
    assert token(oauth_app, exchange(code)).status_code == 400


def test_exchange_rechecks_the_owner_switch(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    code = code_from(decide(owner, start(owner)))
    owner.post(f"{BASE}/disable", json={})
    assert token(oauth_app, exchange(code)).status_code == 400
    with oauth_app.app_context():
        assert AgentGrant.query.count() == 0


def test_approval_rechecks_the_switch_after_waiting_for_disable(oauth_app, monkeypatch):
    owner, workspace_id, user_id = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    location = start(owner)
    lock_workspace = agent_grants.lock_workspace

    def disable_before_lock(storage, workspace_id):
        agent_grants.set_enabled(storage, user_id, workspace_id, False)
        storage.commit()
        lock_workspace(storage, workspace_id)

    with monkeypatch.context() as patch:
        patch.setattr(agent_grants, "lock_workspace", disable_before_lock)
        assert decide(owner, location).status_code == 409
    assert AgentOAuthArtifact.query.filter_by(workspace_id=workspace_id).count() == 0


@pytest.mark.parametrize("kind", ["code", "refresh"])
def test_token_refuses_artifact_removed_while_waiting_for_workspace(oauth_app, monkeypatch, kind):
    owner, _, _ = sign_in(oauth_app)
    if kind == "code":
        owner.post(f"{BASE}/enable", json={})
        body = exchange(code_from(decide(owner, start(owner))))
    else:
        issued = connect(oauth_app, owner)
        body = {"grant_type": "refresh_token", "refresh_token": issued["refresh_token"], "client_id": CLAUDE}
    lock_workspace = agent_grants.lock_workspace

    def remove_before_lock(storage, workspace_id):
        row = AgentOAuthArtifact.query.filter_by(kind=kind, workspace_id=workspace_id).one()
        storage.delete(row)
        storage.commit()
        lock_workspace(storage, workspace_id)

    monkeypatch.setattr(agent_grants, "lock_workspace", remove_before_lock)
    response = token(oauth_app, body)
    assert response.status_code == 400
    assert response.json["error"] == "invalid_grant"


def test_unreadable_sign_in_link_returns_an_invalid_request(oauth_app):
    response = oauth_app.test_client().get("/api/agent-oauth/authorize", environ_overrides={
        "QUERY_STRING": authorize_query() + "\x07",  # pasted terminal link with a formatting character
    })
    assert response.status_code == 400 and "Location" not in response.headers


def test_unknown_clients_and_redirects_are_refused(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    for extra in ({"client_id": HOSTED_CLAUDE}, {"redirect_uri": HOSTED_CALLBACK},
                  {"client_id": HOSTED_CLAUDE, "redirect_uri": HOSTED_CALLBACK + "/"},
                  {"client_id": "https://evil.example/client.json"}, {"redirect_uri": "http://localhost:1/other"},
                  {"client_id": CODEX}, {"client_id": CODEX, "redirect_uri": "http://127.0.0.1:5001/callback/zzzzzzzzzzzz"}):
        assert owner.get(f"/api/agent-oauth/authorize?{authorize_query(**extra)}").status_code == 400
    for extra in ({"code_challenge_method": "plain"}, {"resource": ORIGIN + "/x"}, {"scope": "workspace:write"}):
        response = owner.get(f"/api/agent-oauth/authorize?{authorize_query(**extra)}")
        assert response.status_code == 302 and "error=" in response.headers["Location"]
        assert response.headers["Location"].startswith(CALLBACK)
    # Codex CLI's profile works.
    ok = owner.get(f"/api/agent-oauth/authorize?{authorize_query(CODEX, CODEX_CALLBACK)}")
    assert ok.headers["Location"].startswith("/settings/agent-connections/authorize?request=")


def test_consent_decision_cancel_replay_and_replacement(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    location = start(owner)
    ref = parse_qs(urlsplit(location).query)["request"][0]
    consent = owner.get(f"/api/agent-oauth/consent?request={ref}").json
    assert consent["client_name"] == "Claude Code" and consent["scope"] == "workspace:read"
    assert consent["replaceable"] == [] and consent["expires_at"]
    cancelled = decide(owner, location, allow=False).json["redirect_url"]
    assert parse_qs(urlsplit(cancelled).query) == {"error": ["access_denied"], "state": ["xyz"]}
    assert decide(owner, location).status_code == 404  # decided once
    assert owner.get(f"/api/agent-oauth/consent?request={ref}").status_code == 404
    # Fill the cap, then reconnect by replacing one.
    for _ in range(agent_grants.MAX_ACTIVE_GRANTS):
        assert token(oauth_app, exchange(code_from(decide(owner, start(owner))))).status_code == 200
    location = start(owner)
    ref = parse_qs(urlsplit(location).query)["request"][0]
    options = owner.get(f"/api/agent-oauth/consent?request={ref}").json["replaceable"]
    assert len(options) == agent_grants.MAX_ACTIVE_GRANTS and set(options[0]) == {"ref", "label"}
    assert decide(owner, location).status_code == 409
    response = decide(owner, location, replace_ref=options[0]["ref"])
    assert token(oauth_app, exchange(code_from(response))).status_code == 200
    states = [g["state"] for g in owner.get(BASE).json["grants"]]
    assert states.count("active") == agent_grants.MAX_ACTIVE_GRANTS and states.count("revoked") == 1


@pytest.mark.parametrize("allow", [True, False], ids=["approved", "declined"])
def test_stale_tab_cannot_decide_a_request_twice(oauth_app, monkeypatch, allow):
    monkeypatch.setattr(agent_grants, "MAX_ACTIVE_GRANTS", 1)
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    location = start(owner)
    ref = parse_qs(urlsplit(location).query)["request"][0]
    consent_url = f"/api/agent-oauth/consent?request={ref}"
    stale_tab = oauth_app.test_client()
    # Model a request that opened the same session before the other tab's response saved it.
    with owner.session_transaction() as current, stale_tab.session_transaction() as snapshot:
        snapshot.update(current)
    consent = stale_tab.get(consent_url)
    assert consent.status_code == 200

    first = decide(owner, location, allow=allow)
    assert first.status_code == 200
    assert decide(stale_tab, location).status_code == 404
    assert stale_tab.get(consent_url).status_code == 404

    marker = AgentOAuthArtifact.query.filter_by(kind="decision").one()
    assert marker.digest != ref and marker.grant_id is None
    assert marker.expires_at == datetime.fromisoformat(consent.json["expires_at"])
    assert AgentOAuthArtifact.query.filter_by(kind="code").count() == int(allow)
    assert AgentGrant.query.count() == 0
    if not allow:
        denied = parse_qs(urlsplit(first.json["redirect_url"]).query)
        assert denied == {"error": ["access_denied"], "state": ["xyz"]}
        first = decide(stale_tab, start(stale_tab))
    assert token(oauth_app, exchange(code_from(first))).status_code == 200


@pytest.mark.parametrize("allow", [True, False], ids=["approve", "decline"])
def test_decision_rechecks_expiry_after_acquiring_lock(oauth_app, monkeypatch, allow):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    location = start(owner)
    ref = parse_qs(urlsplit(location).query)["request"][0]
    consent = owner.get(f"/api/agent-oauth/consent?request={ref}")
    expires_at = datetime.fromisoformat(consent.json["expires_at"])
    lock_workspace = agent_grants.lock_workspace

    def expire_while_waiting(storage, workspace_id):
        lock_workspace(storage, workspace_id)
        monkeypatch.setattr(agent_grants, "utcnow", lambda: expires_at)

    monkeypatch.setattr(agent_grants, "lock_workspace", expire_while_waiting)
    assert decide(owner, location, allow=allow).status_code == 404
    assert AgentOAuthArtifact.query.count() == 0


@pytest.mark.parametrize("revoke_before_approval", [True, False])
def test_replacement_must_still_be_live_at_approval_and_exchange(oauth_app, revoke_before_approval):
    owner, _, _ = sign_in(oauth_app)
    connect(oauth_app, owner)
    location = start(owner)
    request_ref = parse_qs(urlsplit(location).query)["request"][0]
    consent_url = f"/api/agent-oauth/consent?request={request_ref}"
    (choice,) = owner.get(consent_url).json["replaceable"]
    ref = choice["ref"]
    if not revoke_before_approval:
        code = code_from(decide(owner, location, replace_ref=ref))
    assert owner.post(f"{BASE}/grants/{ref}/revoke", json={}).status_code == 200
    if revoke_before_approval:
        assert decide(owner, location, replace_ref=ref).status_code == 409
        assert owner.get(consent_url).json["replaceable"] == []
        assert token(oauth_app, exchange(code_from(decide(owner, location)))).status_code == 200
    else:
        response = token(oauth_app, exchange(code))
        assert response.status_code == 400
        assert response.json["error"] == "invalid_grant"


def test_authorize_preserves_pending_request_when_stale_session_is_cleared(oauth_app):
    client, _, _ = sign_in(oauth_app)
    with client.session_transaction() as session:
        session["google_sub"] = "stale-subject"
    location = start(client)
    assert location.startswith("/signin?next=agent-")
    ref = location.split("next=agent-")[1]
    with client.session_transaction() as session:
        assert "user_id" not in session
        assert session["agent_oauth_requests"][ref]["query"] == authorize_query()


def test_pending_request_is_bound_to_the_browser_and_survives_sign_in(oauth_app):
    anonymous = oauth_app.test_client()
    location = start(anonymous)
    assert location.startswith("/signin?next=agent-")
    ref = location.split("next=agent-")[1]
    assert anonymous.get(f"/api/agent-oauth/consent?request={ref}").status_code == 401
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    assert owner.get(f"/api/agent-oauth/consent?request={ref}").status_code == 404  # another browser's request


def test_token_endpoint_ignores_cookies_and_needs_form_input(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    code = code_from(decide(owner, start(owner)))
    # The signed-in browser's cookies change nothing: an invalid request is refused the same way.
    assert owner.post("/api/agent-oauth/token", json=exchange(code)).status_code == 400
    assert owner.post("/api/agent-oauth/token", data=exchange(code, grant_type="password")).status_code == 400
    assert token(oauth_app, exchange(code)).status_code == 200
    with oauth_app.app_context():
        stored = " ".join(str(v) for row in AgentOAuthArtifact.query for v in (row.digest, row.challenge))
        assert code not in stored and VERIFIER not in stored


def test_sign_in_keeps_the_pending_request_for_the_google_return(oauth_app):
    oauth_app.config.update(GOOGLE_CLIENT_ID="id", GOOGLE_REDIRECT_URI="http://localhost:5000/auth/google/callback")
    client = oauth_app.test_client()
    ref = start(client).split("next=agent-")[1]
    assert client.get(f"/login?legal_consent=1&next=agent-{ref}").status_code == 302
    with client.session_transaction() as session:
        returned = session["google_agent_return"]
        assert returned["ref"] == ref and returned["state"] == session["google_state"]
        assert returned["pending"] == session["agent_oauth_requests"][ref]
    client.get("/login?legal_consent=1&next=agent-" + "a" * 22)  # not this browser's request: nothing carried
    with client.session_transaction() as session:
        assert "google_agent_return" not in session


def test_oauth_access_follows_oauth_availability_and_credential_expiry(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    issued = connect(oauth_app, owner)
    assert call(oauth_app, issued["access_token"], "get_setup_status")["ok"] is True
    oauth_app.config["AGENT_OAUTH_ENABLED"] = False
    assert mcp(oauth_app, issued["access_token"]).status_code == 401
    assert owner.get(BASE).json["oauth_enabled"] is False
    oauth_app.config["AGENT_OAUTH_ENABLED"] = True
    oauth_app.config["PUBLIC_ORIGIN"] = "http://example.test"  # no longer a usable resource origin
    assert mcp(oauth_app, issued["access_token"]).status_code == 401
    assert owner.get(BASE).json["oauth_enabled"] is False
    oauth_app.config["PUBLIC_ORIGIN"] = ORIGIN
    assert owner.get(BASE).json["oauth_enabled"] is True
    assert mcp(oauth_app, issued["access_token"]).status_code == 200
    with oauth_app.app_context():
        context = _context(issued["access_token"])
        context = type(context)(**{**context.__dict__, "expires_at": agent_grants.utcnow()})
        with pytest.raises(agent_grants.AgentAuthError):  # the final proof under the lock sees the credential's end
            agent_grants.lock_current_grant(db.session, context)


def _context(access):
    return agent_grants.authenticate(db.session, f"Bearer {access}")


def test_manual_grants_work_while_oauth_is_off(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    manual = owner.post(f"{BASE}/grants", json={}).json["token"]
    oauth_app.config["AGENT_OAUTH_ENABLED"] = False
    assert call(oauth_app, manual, "get_setup_status")["ok"] is True


def test_refreshed_token_lifetime_never_outlives_the_grant(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    issued = connect(oauth_app, owner)
    with oauth_app.app_context():
        AgentGrant.query.one().expires_at = agent_grants.utcnow() + timedelta(seconds=120)
        db.session.commit()
    renewed = refresh(oauth_app, issued["refresh_token"]).json
    assert 100 <= renewed["expires_in"] <= 120
    with oauth_app.app_context():
        credential = AgentCredential.query.one()
        assert credential.expires_at == AgentGrant.query.one().expires_at


def test_refresh_invalidates_in_flight_first_read_and_preserves_verified_timestamp(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    issued = connect(oauth_app, owner)
    old_context = _context(issued["access_token"])
    renewed = refresh(oauth_app, issued["refresh_token"]).json
    with pytest.raises(agent_grants.AgentAuthError):
        agent_grants.mark_verified_read(db.session, old_context)
    db.session.rollback()
    assert owner.get(BASE).json["grants"][0]["verified_read_at"] is None
    assert mcp(oauth_app, issued["access_token"]).status_code == 401
    assert call(oauth_app, renewed["access_token"], "get_setup_status")["ok"]
    verified_at = owner.get(BASE).json["grants"][0]["verified_read_at"]
    assert verified_at

    renewed = refresh(oauth_app, renewed["refresh_token"]).json
    assert call(oauth_app, renewed["access_token"], "get_setup_status")["ok"]
    assert owner.get(BASE).json["grants"][0]["verified_read_at"] == verified_at


def test_disabling_discards_codes_and_prune_expires_decisions_with_the_requests(oauth_app, monkeypatch):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    now = agent_grants.utcnow()
    monkeypatch.setattr(agent_grants, "utcnow", lambda: now)
    code = code_from(decide(owner, start(owner)))
    owner.post(f"{BASE}/disable", json={})
    owner.post(f"{BASE}/enable", json={})
    assert token(oauth_app, exchange(code)).status_code == 400
    assert AgentGrant.query.count() == 0
    assert AgentOAuthArtifact.query.one().kind == "decision"
    code_from(decide(owner, start(owner)))
    assert agent_grants.prune(db.session, 10) == 0
    assert agent_grants.prune(db.session, 10, now=now + timedelta(minutes=6)) == 1
    assert AgentOAuthArtifact.query.filter_by(kind="decision").count() == 2
    assert agent_grants.prune(db.session, 10, now=now + timedelta(minutes=10)) == 2
    assert AgentOAuthArtifact.query.count() == 0


def test_full_workspace_without_oauth_connections_says_to_revoke_a_token(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    for index in range(agent_grants.MAX_ACTIVE_GRANTS):
        assert owner.post(f"{BASE}/grants", json={"label": f"Manual {index}"}).status_code == 201
    response = decide(owner, start(owner))
    assert response.status_code == 409
    assert "Revoke a token in Agent connections" in response.json["message"]


@pytest.mark.parametrize("configured", ["https://raccoon.example.test/", "https://RACCOON.example.test:443/"])
def test_oauth_uses_the_resource_origin_browser_setup_displays(oauth_app, configured):
    origin = "https://raccoon.example.test"
    oauth_app.config["PUBLIC_ORIGIN"] = configured
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    resource = owner.get("/.well-known/oauth-protected-resource/mcp").json
    assert resource["resource"] == origin + "/mcp"
    assert owner.get("/api/session").json["features"]["mcp_url"] == resource["resource"]
    assert resource["authorization_servers"] == [origin]
    assert owner.get("/.well-known/oauth-authorization-server").json["issuer"] == origin
    code = code_from(decide(owner, start(owner, resource=resource["resource"])))
    issued = token(oauth_app, exchange(code, resource=resource["resource"]))
    assert issued.status_code == 200
    response = oauth_app.test_client().post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Authorization": f"Bearer {issued.json['access_token']}", "Origin": origin},
    )
    assert response.status_code == 200


def test_replaceable_options_tell_same_day_connections_apart(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    owner.post(f"{BASE}/enable", json={})
    for _ in range(2):
        assert token(oauth_app, exchange(code_from(decide(owner, start(owner))))).status_code == 200
    ref = parse_qs(urlsplit(start(owner)).query)["request"][0]
    options = owner.get(f"/api/agent-oauth/consent?request={ref}").json["replaceable"]
    assert len({option["label"] for option in options}) == 2
    assert all(option["ref"][:6] in option["label"] and "UTC" in option["label"] for option in options)
