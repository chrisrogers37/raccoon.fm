"""The standalone CLI and MCP share an OAuth server but have distinct audiences and consent."""

from dataclasses import replace
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from werkzeug.datastructures import MultiDict

from shuffify.models.agent_grant import AgentCredential, AgentGrant
from shuffify.models.db import db
from shuffify.services import agent_grants
from tests.routes.test_agent_connections import BASE, create, sign_in
from tests.routes.test_agent_oauth import (
    ORIGIN,
    authorize_query,
    code_from,
    connect,
    decide,
    exchange,
    mcp,
    refresh,
    start,
    token,
)
from tests.routes.test_agent_oauth import oauth_app as oauth_app

CLI = "raccoon-cli"
RESOURCE = ORIGIN + "/api/owner/v1"
PROFILE = {"client_id": CLI, "redirect_uri": "http://127.0.0.1:49281/callback", "resource": RESOURCE}
SESSIONS = "/api/cli-sessions"


def consent(owner, location):
    ref = parse_qs(urlsplit(location).query)["request"][0]
    return owner.get(f"/api/agent-oauth/consent?request={ref}").json


def authorize(owner, **extra):
    return code_from(decide(owner, start(owner, **PROFILE), **extra))


def issue(app, owner, **extra):
    response = token(app, exchange(authorize(owner, **extra), **PROFILE))
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def renew(app, issued, **extra):
    return token(app, {
        "client_id": CLI, "resource": RESOURCE, "grant_type": "refresh_token",
        "refresh_token": issued["refresh_token"], **extra,
    })


def status(app, issued, action="status"):
    return app.test_client().post(f"/api/owner/v1/auth/{action}", json={},
                                  headers={"Authorization": f"Bearer {issued['access_token']}"})


def context(issued):
    return agent_grants.authenticate(db.session, f"Bearer {issued['access_token']}", audience="cli")


def test_cli_requires_exact_client_resource_state_and_loopback(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    for redirect in ("http://localhost:8080/callback", "http://127.0.0.1:0/callback",
                     "http://127.0.0.1:65536/callback", "http://127.0.0.1:8080/callback/abcdef123456",
                     "https://127.0.0.1:8080/callback", "http://example.test:8080/callback"):
        query = authorize_query(**{**PROFILE, "redirect_uri": redirect})
        assert owner.get(f"/api/agent-oauth/authorize?{query}").status_code == 400
    for override in ({"state": ""}, {"resource": ORIGIN + "/mcp"}, {"resource": ""},
                     {"code_challenge_method": "plain"}, {"scope": "workspace:write"}):
        assert "error=" in start(owner, **{**PROFILE, **override})
    assert "error=" in start(owner, resource=RESOURCE)
    location = start(owner, **PROFILE)
    assert consent(owner, location)["client_name"] == "Raccoon CLI"
    denied = decide(owner, location, allow=False)
    assert denied.json["redirect_url"] == PROFILE["redirect_uri"] + "?error=access_denied&state=xyz"
    assert decide(owner, location).status_code == 404
    assert owner.get(SESSIONS).json == {"success": True, "grants": []}


def test_cli_exchange_binds_client_pkce_and_resource_at_every_step(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    for override in ({"redirect_uri": "http://127.0.0.1:49282/callback"}, {"code_verifier": "z" * 64}):
        assert token(oauth_app, exchange(authorize(owner), **{**PROFILE, **override})).status_code == 400
    body = exchange(authorize(owner), **PROFILE)
    assert token(oauth_app, exchange(body["code"])).status_code == 400
    assert token(oauth_app, {**body, "resource": ORIGIN + "/mcp"}).status_code == 400
    assert token(oauth_app, {k: v for k, v in body.items() if k != "resource"}).status_code == 400
    duplicate = MultiDict(body)
    duplicate.add("resource", ORIGIN + "/mcp")
    assert token(oauth_app, duplicate).status_code == 400
    issued = token(oauth_app, body).json
    assert issued["access_token"].startswith("sfc1_")
    assert issued["expires_in"] == 900
    assert len(issued["grant_ref"]) == 22 and len(issued["workspace_ref"]) == 32
    assert status(oauth_app, issued).json["data"]["workspace_ref"] == issued["workspace_ref"]
    assert refresh(oauth_app, issued["refresh_token"]).status_code == 400
    assert refresh(oauth_app, issued["refresh_token"], CLI).status_code == 400
    assert renew(oauth_app, issued, resource=ORIGIN + "/mcp").status_code == 400
    renewed = renew(oauth_app, issued).json
    assert renewed["workspace_ref"] == issued["workspace_ref"]
    assert renewed["grant_ref"] == issued["grant_ref"]
    assert renewed["refresh_token"] != issued["refresh_token"]
    assert status(oauth_app, issued).status_code == 401
    assert status(oauth_app, renewed).status_code == 200
    assert renew(oauth_app, issued).status_code == 400  # Reuse revokes the grant.
    assert status(oauth_app, renewed).status_code == 401


def test_cli_and_mcp_isolate_grants_even_for_the_same_owner(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    cli = issue(oauth_app, owner)
    agent = connect(oauth_app, owner)
    (agent_grant,) = owner.get(BASE).json["grants"]
    (session,) = owner.get(SESSIONS).json["grants"]
    assert session["ref"] == cli["grant_ref"]
    session_status = status(oauth_app, cli).json["data"]
    assert session_status["expires_at"] < session_status["session_expires_at"]
    assert session_status["write_enabled"] is False
    assert not session["write_enabled"]
    assert status(oauth_app, agent).status_code == 401
    assert mcp(oauth_app, cli["access_token"]).status_code == 401
    assert renew(oauth_app, agent).status_code == 400
    assert mcp(oauth_app, agent["access_token"]).status_code == 200
    for base, ref, params in [(BASE, session["ref"], {}), (SESSIONS, agent_grant["ref"], PROFILE)]:
        assert owner.post(f"{base}/grants/{ref}/revoke", json={}).status_code == 404
        assert owner.post(f"{base}/grants/{ref}/write-access", json={"write_enabled": True}).status_code == 404
        location = start(owner, **params)
        assert ref not in {r["ref"] for r in consent(owner, location)["replaceable"]}
        assert decide(owner, location, replace_ref=ref).status_code == (409 if base == BASE else 400)
    assert session["ref"] not in {row["grant_ref"] for row in owner.get(f"{BASE}/history").json["items"]}
    assert status(oauth_app, cli).json["data"]["write_enabled"] is False
    with oauth_app.app_context():
        wrong = replace(context(cli), audience="mcp")
        with pytest.raises(agent_grants.AgentAuthError):
            agent_grants.lock_current_grant(db.session, wrong)
        assert not agent_grants.playlist_access_current(db.session, wrong)


def test_agent_switch_and_pending_codes_do_not_control_sessions(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    cli = issue(oauth_app, owner)
    grant, _ = create(owner)
    pending_cli = authorize(owner)
    pending_agent = code_from(decide(owner, start(owner)))
    owner.post(f"{BASE}/disable", json={})
    assert status(oauth_app, cli).status_code == 200
    assert renew(oauth_app, cli).status_code == 200
    assert token(oauth_app, exchange(pending_cli, **PROFILE)).status_code == 200
    assert owner.get(BASE).json["grants"][0]["ref"] == grant["ref"]
    assert owner.get(BASE).json["grants"][0]["state"] == "revoked"
    owner.post(f"{BASE}/enable", json={})
    assert token(oauth_app, exchange(pending_agent)).status_code == 400
    assert len(owner.get(SESSIONS).json["grants"]) == 2


def test_cli_calls_are_bearer_only_and_do_not_appear_in_mcp_history(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    cli = issue(oauth_app, owner)
    headers = {"Authorization": f"Bearer {cli['access_token']}"}
    path = "/api/owner/v1/routines/list"
    browser = "/api/owner/web/v1/routines/list"
    assert owner.post(path, json={}).status_code == 401
    assert owner.post(path, json={}, headers=headers).status_code == 401
    assert owner.post(browser, json={}, headers=headers).status_code == 401
    assert owner.post(browser, json={}).status_code == 200
    client = oauth_app.test_client()
    assert client.post(browser, json={}, headers=headers).status_code == 401
    assert client.post(path, json={}, headers={**headers, "Origin": ORIGIN}).status_code == 401
    first = client.post(path, json={}, headers=headers)
    assert first.status_code == 200 and first.json["data"]["items"] == []
    assert owner.get(SESSIONS).json["grants"][0]["verified_read_at"] is not None
    assert owner.get(f"{SESSIONS}/history").status_code == 404
    assert owner.get(f"{BASE}/history").json["items"] == []


def test_session_permission_generation_owner_revocation_and_logout(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    stranger, _, _ = sign_in(oauth_app, "other")
    cli = issue(oauth_app, owner)
    url = f"{SESSIONS}/grants/{cli['grant_ref']}"
    assert stranger.post(f"{url}/write-access", json={"write_enabled": True}).status_code == 404
    assert owner.post(f"{url}/write-access", json={"write_enabled": 1}).status_code == 400
    assert owner.post(f"{url}/write-access", json={"write_enabled": True}).status_code == 200
    assert status(oauth_app, cli).json["data"]["write_enabled"] is True
    old = context(cli)
    agent_grants.require_write(db.session, old)
    db.session.rollback()
    for enabled in [False, True]:
        owner.post(f"{url}/write-access", json={"write_enabled": enabled})
    with pytest.raises(agent_grants.AgentAuthError):
        agent_grants.require_write(db.session, old)
    db.session.rollback()
    before_refresh = context(cli)
    renewed = renew(oauth_app, cli).json
    with pytest.raises(agent_grants.AgentAuthError):
        agent_grants.require_write(db.session, before_refresh)
    db.session.rollback()
    assert status(oauth_app, renewed, "logout").json["data"] == {"revoked": True}
    assert status(oauth_app, renewed).status_code == 401
    assert renew(oauth_app, renewed).status_code == 400
    other = issue(oauth_app, owner)
    assert owner.post(f"{SESSIONS}/grants/{other['grant_ref']}/revoke", json={}).status_code == 200
    assert status(oauth_app, other).status_code == 401
    assert renew(oauth_app, other).status_code == 400


def test_cli_sessions_have_no_slots_or_replacements_and_revoke_independently(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    agent = connect(oauth_app, owner)
    for _ in range(4):
        create(owner)
    assert owner.get(BASE).json["limits"]["max_active_grants"] == 5
    assert owner.post(f"{BASE}/grants", json={}).status_code == 409
    sessions = [issue(oauth_app, owner) for _ in range(6)]
    location = start(owner, **PROFILE)
    assert consent(owner, location)["replaceable"] == []
    assert decide(owner, location, replace_ref=sessions[0]["grant_ref"]).status_code == 400
    code = code_from(decide(owner, location))
    issued = token(oauth_app, exchange(code, **PROFILE))
    assert issued.status_code == 200
    sessions.append(issued.json)
    refs = [s["grant_ref"] for s in sessions]
    listing = owner.get(SESSIONS).json
    assert listing.keys() == {"success", "grants"} and listing["success"] is True
    assert [s["ref"] for s in listing["grants"]] == refs[::-1]
    assert all(s["state"] == "active" and not s["write_enabled"] for s in listing["grants"])
    assert owner.post(f"{SESSIONS}/grants/{refs[0]}/write-access", json={"write_enabled": True}).status_code == 200
    assert [status(oauth_app, s).json["data"]["write_enabled"] for s in sessions] == [True] + [False] * 6
    for i, issued in enumerate(sessions):
        response = owner.post(f"{SESSIONS}/grants/{refs[i]}/revoke", json={})
        assert response.json["success"] and response.json["grant"]["state"] == "revoked"
        assert status(oauth_app, issued).status_code == 401
        assert renew(oauth_app, issued).status_code == 400
        assert [s["ref"] for s in owner.get(SESSIONS).json["grants"]] == refs[i + 1:][::-1]
        if i + 1 < len(sessions):
            assert status(oauth_app, sessions[i + 1]).status_code == 200
    assert mcp(oauth_app, agent["access_token"]).status_code == 200
    assert len(owner.get(BASE).json["grants"]) == 5


def test_sessions_do_not_truncate_or_include_expired_or_other_workspaces(oauth_app):
    owner, workspace, _ = sign_in(oauth_app)
    other, _, _ = sign_in(oauth_app, "other")
    expired = issue(oauth_app, owner)
    now = agent_grants.utcnow()
    AgentGrant.query.filter_by(ref=expired["grant_ref"]).one().expires_at = now
    refs = [agent_grants._ref() for _ in range(51)]
    db.session.add_all(AgentGrant(
        ref=ref, workspace_id=workspace, audience="cli", label="Raccoon CLI",
        scope="workspace:read", token_class="oauth", state="active", generation=1,
        created_at=now, expires_at=now + timedelta(days=1),
    ) for ref in refs)
    db.session.commit()
    assert status(oauth_app, expired).status_code == 401
    assert renew(oauth_app, expired).status_code == 400
    assert [s["ref"] for s in owner.get(SESSIONS).json["grants"]] == refs[::-1]
    assert other.get(SESSIONS).json["grants"] == []
    assert oauth_app.test_client().get(SESSIONS).status_code == 401


def test_cli_code_replay_ends_only_the_issued_session(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    first = issue(oauth_app, owner)
    body = exchange(authorize(owner), **PROFILE)
    second = token(oauth_app, body).json
    assert token(oauth_app, body).status_code == 400
    assert status(oauth_app, second).status_code == 401
    assert renew(oauth_app, second).status_code == 400
    assert status(oauth_app, first).status_code == 200
    assert [row["ref"] for row in owner.get(SESSIONS).json["grants"]] == [first["grant_ref"]]


def test_account_closure_ends_both_audiences_and_pending_codes(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    cli, agent = issue(oauth_app, owner), connect(oauth_app, owner)
    pending = authorize(owner)
    assert owner.post("/api/account/close", json={}).status_code == 200
    assert status(oauth_app, cli).status_code == 401
    assert mcp(oauth_app, agent["access_token"]).status_code == 401
    assert token(oauth_app, exchange(pending, **PROFILE)).status_code == 400
    with oauth_app.app_context():
        assert AgentCredential.query.count() == 0
        assert [grant.end_reason for grant in AgentGrant.query] == ["account_closed", "account_closed"]
