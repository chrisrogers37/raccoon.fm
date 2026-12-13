"""Workspace agent grants: owner lifecycle, bearer authentication, isolation and bounds."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from shuffify.models.agent_grant import AgentCredential, AgentGrant, AgentHistory, AgentWorkspaceAccess
from shuffify.models.db import db
from shuffify.routes.agent_auth import agent_grant_required
from shuffify.services import account_closure, account_maintenance, agent_grants
from shuffify.services.workspace_control import set_workspace_paused, withdraw_workspace
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import make_workspace, session_values

BASE = "/api/agent-connections"


@pytest.fixture
def agent_app(db_app):
    """Agent access on, with two throwaway views: one that reads and one that needs a scope no grant has."""
    db_app.config["AGENT_ACCESS_ENABLED"] = True

    @db_app.get("/_probe/read")
    @agent_grant_required(agent_grants.SCOPE_READ)
    def probe_read(grant):
        return {"workspace_id": grant.workspace_id, "ref": grant.grant_ref, "scopes": sorted(grant.scopes)}

    @db_app.get("/_probe/write")
    @agent_grant_required("reorder:confirm")
    def probe_write(grant):
        raise AssertionError("A read grant must never reach a write view")

    return db_app


def sign_in(app, spotify_id="owner-a", **fields):
    """A client signed in as a new person and workspace, with or without Spotify."""
    with app.app_context():
        workspace = make_workspace(spotify_id, "Owner", **fields)
        db.session.commit()
        values = session_values(workspace, access_token=None)
        ids = (workspace.id, workspace.user_id)
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(values)
    return client, *ids


@pytest.fixture
def owner(agent_app):
    return sign_in(agent_app)


def create(client, **body):
    client.post(f"{BASE}/enable", json={})
    response = client.post(f"{BASE}/grants", json=body)
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.json["grant"], response.json["token"]


def probe(app, token, path="/_probe/read"):
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return app.test_client().get(path, headers=headers)


def stored_text():
    """Every stored value of every agent table, as one string."""
    out = []
    for table in ("agent_workspace_access", "agent_grants", "agent_credentials", "agent_history"):
        out += [str(value) for row in db.session.execute(text(f"SELECT * FROM {table}")) for value in row]
    return "\n".join(out)


# --- default off -------------------------------------------------------------


def test_the_feature_is_off_by_default(db_app, auth_client):
    assert db_app.config["AGENT_ACCESS_ENABLED"] is False
    from config import Config

    assert Config.AGENT_ACCESS_ENABLED is False
    assert auth_client.get(BASE).status_code == 404
    assert auth_client.post(f"{BASE}/enable", json={}).status_code == 404
    assert auth_client.post(f"{BASE}/grants", json={}).status_code == 404
    with db_app.app_context():
        assert db.session.query(AgentWorkspaceAccess).count() == 0


def test_a_bearer_view_does_not_exist_while_the_feature_is_off(agent_app):
    agent_app.config["AGENT_ACCESS_ENABLED"] = False
    assert probe(agent_app, "sfa1_" + "A" * 43).status_code == 404


# --- owner lifecycle -----------------------------------------------------------


def test_the_owner_enables_creates_lists_and_sees_the_token_once(agent_app, owner):
    client, workspace_id, _ = owner
    assert client.get(BASE).json["enabled"] is False
    assert client.post(f"{BASE}/grants", json={"label": "Laptop"}).status_code == 409

    assert client.post(f"{BASE}/enable", json={}).json["enabled"] is True
    created = client.post(f"{BASE}/grants", json={"label": "  Laptop   agent ", "expires_in_days": 7})
    assert created.status_code == 201
    token = created.json["token"]
    grant = created.json["grant"]
    assert token.startswith("sfa1_") and len(token) == 48
    assert grant["label"] == "Laptop agent"
    assert grant["scope"] == "workspace:read" and grant["token_class"] == "manual" and grant["state"] == "active"
    assert "id" not in grant and len(grant["ref"]) == 22
    assert created.headers["Cache-Control"] == "no-store"

    listing = client.get(BASE)
    assert listing.json["grants"] == [grant] and token not in listing.get_data(as_text=True)
    assert client.get(f"{BASE}/history").json["items"][0]["kind"] == "grant_created"
    assert token not in client.get(f"{BASE}/history").get_data(as_text=True)
    with agent_app.app_context():
        assert token not in stored_text()
        credential = db.session.query(AgentCredential).one()
        assert credential.digest == agent_grants.digest_of(token) and len(credential.digest) == 64
        assert db.session.query(AgentGrant).one().workspace_id == workspace_id


@pytest.mark.parametrize("body", [
    {"label": ""}, {"label": "x" * 41}, {"label": 5}, {"label": "tab\there"},
    {"expires_in_days": 0}, {"expires_in_days": 91}, {"expires_in_days": "30"}, {"expires_in_days": True},
])
def test_create_rejects_out_of_range_input(agent_app, owner, body):
    client, *_ = owner
    client.post(f"{BASE}/enable", json={})
    assert client.post(f"{BASE}/grants", json=body).status_code == 400
    assert client.get(BASE).json["grants"] == []


def test_grants_per_workspace_are_bounded(agent_app, owner):
    client, *_ = owner
    for _ in range(agent_grants.MAX_ACTIVE_GRANTS):
        create(client)
    assert client.post(f"{BASE}/grants", json={}).status_code == 409


def test_rotate_ends_the_earlier_token_before_the_new_one_exists(agent_app, owner):
    client, *_ = owner
    grant, old = create(client)
    assert probe(agent_app, old).status_code == 200
    rotated = client.post(f"{BASE}/grants/{grant['ref']}/rotate", json={})
    assert rotated.status_code == 200 and rotated.json["grant"]["ref"] == grant["ref"]
    new = rotated.json["token"]
    assert new != old
    assert probe(agent_app, old).status_code == 401
    assert probe(agent_app, new).status_code == 200
    with agent_app.app_context():
        assert db.session.query(AgentCredential).count() == 1
        assert old not in stored_text() and new not in stored_text()
    assert [item["kind"] for item in client.get(f"{BASE}/history").json["items"]][:2] == [
        "grant_rotated", "grant_created",
    ]


def test_revoke_is_final_and_idempotent(agent_app, owner):
    client, *_ = owner
    grant, token = create(client)
    assert client.post(f"{BASE}/grants/{grant['ref']}/revoke", json={}).json["grant"]["state"] == "revoked"
    assert probe(agent_app, token).status_code == 401
    assert client.post(f"{BASE}/grants/{grant['ref']}/revoke", json={}).status_code == 200
    assert client.post(f"{BASE}/grants/{grant['ref']}/rotate", json={}).status_code == 409
    assert probe(agent_app, token).status_code == 401
    with agent_app.app_context():
        assert db.session.query(AgentCredential).count() == 0


def test_disabling_revokes_every_grant_and_enabling_again_revives_none(agent_app, owner):
    client, *_ = owner
    first, first_token = create(client)
    _, second_token = create(client)
    assert client.post(f"{BASE}/disable", json={}).json["enabled"] is False
    assert probe(agent_app, first_token).status_code == 401 and probe(agent_app, second_token).status_code == 401
    assert client.post(f"{BASE}/grants", json={}).status_code == 409
    client.post(f"{BASE}/enable", json={})
    assert probe(agent_app, first_token).status_code == 401
    assert {g["state"] for g in client.get(BASE).json["grants"]} == {"revoked"}
    _, fresh = create(client)
    assert probe(agent_app, fresh).status_code == 200
    kinds = {item["kind"] for item in client.get(f"{BASE}/history").json["items"]}
    assert {"access_enabled", "access_disabled", "grant_revoked", "grant_created"} <= kinds


def test_an_expired_grant_stops_working_and_can_be_rotated(agent_app, owner):
    client, *_ = owner
    grant, token = create(client, expires_in_days=1)
    with agent_app.app_context():
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.session.query(AgentGrant).update({"expires_at": past})
        db.session.query(AgentCredential).update({"expires_at": past})
        db.session.commit()
    assert probe(agent_app, token).status_code == 401
    assert client.get(BASE).json["grants"][0]["state"] == "expired"
    renewed = client.post(f"{BASE}/grants/{grant['ref']}/rotate", json={}).json["token"]
    assert probe(agent_app, renewed).status_code == 200


# --- owner isolation -------------------------------------------------------------


def test_owners_cannot_see_or_change_each_others_grants(agent_app):
    a, a_workspace, _ = sign_in(agent_app, "owner-a")
    b, b_workspace, _ = sign_in(agent_app, "owner-b")
    a_grant, a_token = create(a)
    b_grant, b_token = create(b)
    assert [g["ref"] for g in a.get(BASE).json["grants"]] == [a_grant["ref"]]
    assert [g["ref"] for g in b.get(BASE).json["grants"]] == [b_grant["ref"]]
    missing = b.post(f"{BASE}/grants/{'A' * 22}/revoke", json={})
    foreign = b.post(f"{BASE}/grants/{a_grant['ref']}/revoke", json={})
    assert foreign.status_code == missing.status_code == 404 and foreign.json == missing.json
    assert b.post(f"{BASE}/grants/{a_grant['ref']}/rotate", json={}).status_code == 404
    assert probe(agent_app, a_token).status_code == 200
    assert probe(agent_app, a_token).json["workspace_id"] == a_workspace
    assert probe(agent_app, b_token).json["workspace_id"] == b_workspace
    b.post(f"{BASE}/disable", json={})
    assert probe(agent_app, a_token).status_code == 200
    assert all(item["grant_ref"] != a_grant["ref"] for item in b.get(f"{BASE}/history").json["items"])


def test_management_needs_a_google_session(agent_app):
    client = agent_app.test_client()
    assert client.get(BASE).status_code == 401
    assert client.post(f"{BASE}/enable", json={}).status_code == 401
    assert client.get(f"{BASE}/history").status_code == 401


def test_a_bearer_token_does_not_manage_grants(agent_app, owner):
    client, *_ = owner
    _, token = create(client)
    anonymous = agent_app.test_client()
    assert anonymous.get(BASE, headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert anonymous.post(
        f"{BASE}/grants", json={}, headers={"Authorization": f"Bearer {token}"},
    ).status_code == 401


# --- request authentication --------------------------------------------------------


def test_invalid_credentials_get_one_answer_and_a_denied_scope_gets_another(agent_app, owner):
    client, *_ = owner
    grant, token = create(client)
    client.post(f"{BASE}/grants/{grant['ref']}/revoke", json={})
    _, live = create(client)
    bodies = []
    for header in (
        None, "Bearer", "Bearer nope", f"Basic {live}", f"Bearer {live}x", "Bearer sfa1_" + "A" * 43, f"Bearer {token}",
    ):
        response = agent_app.test_client().get("/_probe/read", headers={"Authorization": header} if header else {})
        assert response.status_code == 401, header
        assert response.headers["WWW-Authenticate"] == "Bearer"
        bodies.append(response.json)
    assert all(body == bodies[0] for body in bodies)
    denied = probe(agent_app, live, "/_probe/write")
    assert denied.status_code == 403 and "WWW-Authenticate" not in denied.headers
    assert probe(agent_app, live).json["scopes"] == ["workspace:read"]
    assert probe(agent_app, token, "/_probe/write").status_code == 401


def test_a_client_name_or_header_cannot_widen_a_grant(agent_app, owner):
    client, *_ = owner
    _, token = create(client)
    response = agent_app.test_client().get("/_probe/write?scope=reorder:confirm", headers={
        "Authorization": f"Bearer {token}", "User-Agent": "Claude Code", "X-Workspace-Id": "999",
        "X-Scope": "reorder:confirm", "Mcp-Client-Name": "claude-code",
    })
    assert response.status_code == 403


def test_authentication_failure_to_reach_the_database_is_a_retryable_503(agent_app):
    error = OperationalError("select", {}, Exception("secret detail"))
    with patch("shuffify.routes.agent_auth.agent_grants.authenticate", side_effect=error):
        response = probe(agent_app, "sfa1_" + "A" * 43)
    assert response.status_code == 503 and "secret" not in response.get_data(as_text=True)


def test_last_use_is_recorded_without_a_write_per_request(agent_app, owner):
    client, *_ = owner
    grant, token = create(client)
    assert client.get(BASE).json["grants"][0]["last_used_at"] is None
    probe(agent_app, token)
    used = client.get(BASE).json["grants"][0]["last_used_at"]
    assert used is not None
    probe(agent_app, token)
    assert client.get(BASE).json["grants"][0]["last_used_at"] == used


def test_an_expired_grant_hides_its_verified_read(agent_app, owner):
    client, *_ = owner
    grant, _ = create(client)
    with agent_app.app_context():
        row = db.session.query(AgentGrant).filter_by(ref=grant["ref"]).one()
        row.verified_read_at = agent_grants.utcnow()
        db.session.commit()
    assert client.get(BASE).json["grants"][0]["verified_read_at"] is not None
    with agent_app.app_context():
        db.session.query(AgentGrant).update({"expires_at": agent_grants.utcnow() - timedelta(seconds=1)})
        db.session.commit()
    assert client.get(BASE).json["grants"][0]["verified_read_at"] is None


# --- independence from Spotify and the workspace and account lifecycles ---------------


def test_grants_work_without_a_spotify_connection(agent_app):
    client, workspace_id, _ = sign_in(agent_app, spotify_id=None, encrypted_refresh_token=None)
    _, token = create(client)
    with patch("shuffify.spotify.SpotifyAPI", autospec=True, side_effect=AssertionError("no Spotify")), patch(
        "shuffify.routes.require_auth", autospec=True, side_effect=AssertionError("no Spotify"),
    ):
        assert probe(agent_app, token).json["workspace_id"] == workspace_id


def test_spotify_withdrawal_and_workspace_pause_do_not_touch_grants(agent_app, owner):
    client, workspace_id, _ = owner
    grant, token = create(client)
    with agent_app.app_context():
        set_workspace_paused(db.session, workspace_id, True)
        db.session.commit()
    assert probe(agent_app, token).status_code == 200
    with agent_app.app_context():
        withdraw_workspace(db.session, workspace_id)
        db.session.commit()
    assert probe(agent_app, token).status_code == 200
    assert client.get(BASE).json["grants"][0]["state"] == "active"
    # And revoking an agent grant leaves the Spotify grant and workspace controls alone.
    client.post(f"{BASE}/grants/{grant['ref']}/revoke", json={})
    with agent_app.app_context():
        from shuffify.services.workspace_control import read_control

        assert read_control(db.session, workspace_id).state == "withdrawn"


def test_revoking_leaves_the_spotify_credential_and_controls_alone(agent_app, owner):
    client, workspace_id, _ = owner
    grant, _ = create(client)
    with agent_app.app_context():
        from shuffify.models.db import Workspace

        connection = db.session.get(Workspace, workspace_id).spotify_connection
        before = (connection.status, connection.credential_generation, connection.encrypted_refresh_token)
    client.post(f"{BASE}/grants/{grant['ref']}/revoke", json={})
    client.post(f"{BASE}/disable", json={})
    with agent_app.app_context():
        connection = db.session.get(Workspace, workspace_id).spotify_connection
        assert (connection.status, connection.credential_generation, connection.encrypted_refresh_token) == before


def test_closing_the_account_ends_agent_access_and_restoring_revives_nothing(agent_app, owner):
    client, workspace_id, user_id = owner
    grant, token = create(client)
    assert client.post("/api/account/close", json={}).status_code == 200
    assert probe(agent_app, token).status_code == 401
    with agent_app.app_context():
        assert db.session.get(AgentWorkspaceAccess, workspace_id).enabled is False
        assert db.session.query(AgentCredential).count() == 0
        assert db.session.query(AgentGrant).one().end_reason == "account_closed"
    # A closed account cannot manage grants.
    assert client.get(BASE).status_code == 401
    with agent_app.app_context():
        assert account_closure.maintain_page(db.session)["settled"] == 1
    assert client.post("/api/account/restore", json={}).status_code == 200
    assert probe(agent_app, token).status_code == 401
    assert client.get(BASE).json["enabled"] is False
    assert client.get(BASE).json["grants"][0]["state"] == "revoked"
    assert client.post(f"{BASE}/grants/{grant['ref']}/rotate", json={}).status_code == 409
    client.post(f"{BASE}/enable", json={})
    _, fresh = create(client)
    assert probe(agent_app, fresh).status_code == 200


def test_a_closing_account_with_a_live_grant_refuses_a_racing_create(agent_app, owner):
    client, workspace_id, user_id = owner
    client.post(f"{BASE}/enable", json={})
    with agent_app.app_context():
        user = db.session.get(__import__("shuffify.models.db", fromlist=["User"]).User, user_id)
        user.is_active = False
        db.session.commit()
        with pytest.raises(agent_grants.AgentAccessConflict):
            agent_grants.create_grant(db.session, user_id, workspace_id)


# --- browser protections ------------------------------------------------------------


def test_mutations_need_a_csrf_token_and_a_same_origin_request(agent_app, owner, csrf_headers):
    client, *_ = owner
    agent_app.config.update(WTF_CSRF_ENABLED=True, WTF_CSRF_TIME_LIMIT=60)
    with client.session_transaction() as session:
        session["csrf_token"] = "test-session-csrf"
    assert client.post(f"{BASE}/enable", json={}).status_code == 400
    assert client.post(f"{BASE}/enable", json={}, headers=csrf_headers("expired")).status_code == 400
    cross = client.post(f"{BASE}/enable", json={}, headers={**csrf_headers("valid"), "Origin": "https://evil.example"})
    assert cross.status_code == 403
    assert client.post(
        f"{BASE}/enable", data="x", content_type="text/plain", headers=csrf_headers("valid"),
    ).status_code == 415
    assert client.get(BASE).json["enabled"] is False
    assert client.post(f"{BASE}/enable", json={}, headers=csrf_headers("valid")).json["enabled"] is True


# --- secrets, history and retention ---------------------------------------------------


def test_no_secret_reaches_logs_or_storage(agent_app, owner, shuffify_logs):
    client, *_ = owner
    grant, token = create(client)
    rotated = client.post(f"{BASE}/grants/{grant['ref']}/rotate", json={}).json["token"]
    probe(agent_app, token)
    probe(agent_app, rotated)
    with agent_app.app_context():
        text_ = stored_text()
        for secret in (token, rotated):
            assert secret not in text_ and secret not in shuffify_logs.text
            assert agent_grants.digest_of(secret) not in client.get(f"{BASE}/history").get_data(as_text=True)


def test_digests_are_keyed_and_not_the_plain_hash(agent_app):
    import hashlib

    with agent_app.app_context():
        assert agent_grants.digest_of("sfa1_x") != hashlib.sha256(b"sfa1_x").hexdigest()


def test_call_history_keeps_only_sanitized_fields(agent_app, owner):
    client, workspace_id, _ = owner
    _, token = create(client)
    with agent_app.app_context():
        context = agent_grants.authenticate(db.session, f"Bearer {token}")
        agent_grants.record_call(db.session, context, "get_setup_status", "ok", 12, "R" * 32)
        db.session.commit()
        for tool, result, duration, run_ref in (
            ("Get Setup", "ok", 1, None), ("get_setup_status", "boom", 1, None),
            ("get_setup_status", "ok", -1, None), ("get_setup_status", "ok", 1, "short"),
            ("get_setup_status", "ok", 1, "R" * 22),
            ("get_setup_status", "ok", 1, "spotify:playlist:abc"),
        ):
            with pytest.raises(agent_grants.AgentInputInvalid):
                agent_grants.record_call(db.session, context, tool, result, duration, run_ref)
    call = client.get(f"{BASE}/history").json["items"][0]
    assert call == {
        "kind": "call", "grant_ref": context.grant_ref, "occurred_at": call["occurred_at"],
        "tool": "get_setup_status", "result_class": "ok", "duration_ms": 12, "run_ref": "R" * 32,
    }


def test_owner_history_survives_revocation_and_pages(agent_app, owner):
    client, *_ = owner
    grant, _ = create(client)
    client.post(f"{BASE}/grants/{grant['ref']}/revoke", json={})
    client.post(f"{BASE}/disable", json={})
    client.post(f"{BASE}/enable", json={})
    first = client.get(f"{BASE}/history?limit=2").json
    assert len(first["items"]) == 2 and first["next_cursor"]
    rest = client.get(f"{BASE}/history?limit=50&before={first['next_cursor']}").json
    assert [i["kind"] for i in first["items"] + rest["items"]] == [
        "access_enabled", "access_disabled", "grant_revoked", "grant_created", "access_enabled",
    ]
    assert rest["next_cursor"] is None
    for query in ("limit=0", "limit=101", "limit=x", "before=0", "before=x"):
        assert client.get(f"{BASE}/history?{query}").status_code == 400


def test_retention_prunes_old_history_and_ended_grants_by_page(agent_app, owner):
    client, workspace_id, _ = owner
    grant, _ = create(client)
    ended, _ = create(client)
    client.post(f"{BASE}/grants/{ended['ref']}/revoke", json={})
    old = datetime.now(timezone.utc) - agent_grants.HISTORY_RETENTION - timedelta(days=1)
    with agent_app.app_context():
        db.session.query(AgentHistory).update({"occurred_at": old})
        db.session.query(AgentGrant).filter(AgentGrant.ref == ended["ref"]).update({"ended_at": old})
        db.session.commit()
        total = db.session.query(AgentHistory).count()
        assert agent_grants.prune(db.session, 2) == 3
        db.session.commit()
        assert agent_grants.prune(db.session, 100) == total - 2 + 0
        db.session.commit()
        assert db.session.query(AgentHistory).count() == 0
        assert [g.ref for g in db.session.query(AgentGrant)] == [grant["ref"]]
        assert db.session.query(AgentCredential).count() == 1
        assert account_closure.maintain_page(db.session)["expired_agent_rows"] == 0


@pytest.mark.parametrize("app_fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_maintenance_tick_has_a_separate_bounded_agent_history_page(app_fixture, request):
    app = request.getfixturevalue(app_fixture)
    _, workspace_id, _ = sign_in(app)
    now = agent_grants.utcnow()
    old = now - agent_grants.HISTORY_RETENTION - timedelta(days=1)
    with app.app_context():
        count = account_maintenance.AGENT_HISTORY_BATCH_SIZE + 25 + 1
        db.session.execute(insert(AgentHistory), [
            {"workspace_id": workspace_id, "kind": "call", "occurred_at": old} for _ in range(count)
        ])
        db.session.add(AgentHistory(workspace_id=workspace_id, kind="call", occurred_at=now))
        db.session.commit()

        assert account_maintenance.advance() == (0, 0)

    with app.app_context():
        assert db.session.scalars(select(AgentHistory.occurred_at).order_by(AgentHistory.id)).all() == [old, now]


# --- request bounds --------------------------------------------------------------------


@pytest.fixture
def limited_app(limiter_app):
    limiter_app.config["AGENT_ACCESS_ENABLED"] = True

    @limiter_app.get("/_probe/read")
    @agent_grant_required(agent_grants.SCOPE_READ)
    def probe_read(grant):
        return {"ok": True}

    with limiter_app.app_context():
        db.create_all()
    return limiter_app


def test_requests_are_bounded_per_grant_and_per_workspace(limited_app, monkeypatch):
    monkeypatch.setattr("shuffify.routes.agent_auth.GRANT_LIMIT", "2/minute")
    monkeypatch.setattr("shuffify.routes.agent_auth.WORKSPACE_LIMIT", "3/minute")
    client, *_ = sign_in(limited_app, "owner-a")
    other, *_ = sign_in(limited_app, "owner-b")
    _, first = create(client)
    _, second = create(client)
    _, outsider = create(other)
    assert [probe(limited_app, first).status_code for _ in range(3)] == [200, 200, 429]
    limited = probe(limited_app, first)
    assert limited.status_code == 429 and limited.headers["Retry-After"] == "60"
    assert limited.json["success"] is False
    # The same workspace's other grant shares the workspace bound of 3, 2 already spent.
    assert [probe(limited_app, second).status_code for _ in range(2)] == [200, 429]
    # Another workspace is unaffected.
    assert probe(limited_app, outsider).status_code == 200


def test_invalid_credentials_are_bounded_by_address(limited_app, monkeypatch):
    monkeypatch.setattr("shuffify.routes.agent_auth.INVALID_LIMIT", "2/minute")
    codes = [probe(limited_app, "sfa1_" + "A" * 43).status_code for _ in range(4)]
    assert codes == [401, 401, 429, 429]


def probe_from(app, address, token="sfa1_" + "A" * 43):
    return app.test_client().get(
        "/_probe/read",
        headers={"Authorization": f"Bearer {token}"},
        environ_overrides={"REMOTE_ADDR": address},
    ).status_code


def test_invalid_credentials_share_one_bucket_per_public_ipv6_64_and_mapped_ipv4(limited_app, monkeypatch):
    monkeypatch.setattr("shuffify.routes.agent_auth.INVALID_LIMIT", "2/minute")
    # Three addresses in one /64 spend one bucket; the next /64 and an IPv4 user are untouched.
    same_network = ["2001:db8:1:2::1", "2001:db8:1:2:ffff::9", "2001:db8:1:2:abcd:ef01:2345:6789"]
    assert [probe_from(limited_app, a) for a in same_network] == [401, 401, 429]
    assert probe_from(limited_app, "2001:db8:1:3::1") == 401
    # An IPv4-mapped IPv6 address counts as its IPv4 address.
    assert [probe_from(limited_app, a) for a in ("203.0.113.7", "::ffff:203.0.113.7", "203.0.113.7")] == [401, 401, 429]
    # Separate IPv4 users keep separate buckets.
    assert probe_from(limited_app, "203.0.113.8") == 401


def test_invalid_credential_bucket_key_is_the_shared_address_key(limited_app):
    import shuffify

    with limited_app.test_request_context("/", environ_overrides={"REMOTE_ADDR": "2001:db8:1:2::77"}):
        assert shuffify._address_key() == "2001:db8:1:2::/64"
    with limited_app.test_request_context("/", environ_overrides={"REMOTE_ADDR": "::ffff:203.0.113.7"}):
        assert shuffify._address_key() == "203.0.113.7"
    with limited_app.test_request_context("/", environ_overrides={"REMOTE_ADDR": "198.51.100.1"}):
        assert shuffify._address_key() == "198.51.100.1"


# --- feature discovery for the owner web app -------------------------------------


def test_session_hides_agent_connections_by_default_and_offers_no_endpoint(db_app, auth_client):
    features = auth_client.get("/api/session").json["features"]
    assert features == {"agent_connections": False, "mcp_url": None}


def test_session_offers_the_endpoint_from_the_public_origin_only_when_enabled(agent_app, owner):
    client, _, _ = owner
    agent_app.config["PUBLIC_ORIGIN"] = "https://raccoon.example.test"
    features = client.get("/api/session").json["features"]
    assert features == {"agent_connections": True, "mcp_url": "https://raccoon.example.test/mcp"}
    agent_app.config["PUBLIC_ORIGIN"] = ""
    assert client.get("/api/session").json["features"] == {"agent_connections": True, "mcp_url": None}


def test_session_features_carry_no_credential_and_signed_out_has_none(agent_app, owner):
    client, _, _ = owner
    token = create(client, label="Laptop")[1]
    body = client.get("/api/session").get_data(as_text=True)
    assert token not in body
    assert "features" not in agent_app.test_client().get("/api/session").json


# --- rotation at the cap, and credentials under retention and erasure -----------------------


def expire(app, ref):
    with app.app_context():
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        grant = db.session.query(AgentGrant).filter_by(ref=ref).one()
        grant.expires_at = past
        db.session.query(AgentCredential).filter_by(grant_id=grant.id).update({"expires_at": past})
        db.session.commit()


def grant_snapshot():
    grants = db.session.query(AgentGrant).order_by(AgentGrant.id)
    return (
        [(g.ref, g.state, g.generation, g.expires_at) for g in grants],
        sorted(c.digest for c in db.session.query(AgentCredential)), db.session.query(AgentHistory).count(),
    )


def test_rotating_an_expired_grant_counts_against_the_active_cap(agent_app, owner):
    client, workspace_id, _ = owner
    expired, old_token = create(client)
    expire(agent_app, expired["ref"])
    for _ in range(agent_grants.MAX_ACTIVE_GRANTS):
        create(client)
    with agent_app.app_context():
        before = grant_snapshot()
    assert client.post(f"{BASE}/grants/{expired['ref']}/rotate", json={}).status_code == 409
    with agent_app.app_context():
        assert before == grant_snapshot()
    assert probe(agent_app, old_token).status_code == 401


def test_rotating_an_active_grant_still_works_at_the_cap_and_an_expired_one_when_there_is_room(agent_app, owner):
    client, *_ = owner
    grants = [create(client) for _ in range(agent_grants.MAX_ACTIVE_GRANTS)]
    first, old = grants[0]
    rotated = client.post(f"{BASE}/grants/{first['ref']}/rotate", json={})
    assert rotated.status_code == 200 and probe(agent_app, old).status_code == 401
    assert probe(agent_app, rotated.json["token"]).status_code == 200
    expire(agent_app, grants[1][0]["ref"])
    # Four others are active, so the expired grant may come back as the fifth.
    revived = client.post(f"{BASE}/grants/{grants[1][0]['ref']}/rotate", json={})
    assert revived.status_code == 200 and probe(agent_app, revived.json["token"]).status_code == 200
    assert client.post(f"{BASE}/grants", json={}).status_code == 409


@pytest.mark.integration
def test_postgres_prune_skips_a_grant_being_rotated_and_removes_the_next_candidate(postgres_app):
    postgres_app.config["AGENT_ACCESS_ENABLED"] = True
    client, workspace_id, user_id = sign_in(postgres_app)
    rotating, _ = create(client)
    create(client)
    now = agent_grants.utcnow()
    old = now - agent_grants.HISTORY_RETENTION - timedelta(days=1)
    with postgres_app.app_context():
        db.session.query(AgentGrant).update({"expires_at": old})
        db.session.query(AgentCredential).update({"expires_at": old})
        db.session.commit()

        with Session(db.engine) as owner_storage, Session(db.engine) as maintenance:
            grant, token = agent_grants.rotate_grant(owner_storage, user_id, workspace_id, rotating["ref"])
            generation = grant.generation
            maintenance.execute(text("SET LOCAL lock_timeout = '500ms'"))
            assert agent_grants.prune(maintenance, 1, now=now) == 1
            maintenance.commit()
            owner_storage.commit()

        assert agent_grants.prune(db.session, 1, now=now) == 0
        assert db.session.scalars(select(AgentGrant.ref)).all() == [rotating["ref"]]
        context = agent_grants.authenticate(db.session, f"Bearer {token}", now=now)
        assert context.generation == generation


def test_pruning_expired_grants_deletes_their_credentials_even_without_foreign_keys(agent_app, owner):
    client, workspace_id, _ = owner
    keep, _ = create(client)
    gone, _ = create(client)
    ended, _ = create(client)
    client.post(f"{BASE}/grants/{ended['ref']}/revoke", json={})
    long_ago = datetime.now(timezone.utc) - agent_grants.HISTORY_RETENTION - timedelta(days=1)
    with agent_app.app_context():
        assert db.session.execute(text("PRAGMA foreign_keys")).scalar() == 0
        grant = db.session.query(AgentGrant).filter_by(ref=gone["ref"]).one()
        grant.expires_at = long_ago
        db.session.query(AgentCredential).filter_by(grant_id=grant.id).update({"expires_at": long_ago})
        db.session.query(AgentGrant).filter_by(ref=ended["ref"]).update({"ended_at": long_ago})
        db.session.commit()
        removed_id = grant.id
        assert agent_grants.prune(db.session, 100) == 2
        db.session.commit()
        assert [g.ref for g in db.session.query(AgentGrant)] == [keep["ref"]]
        remaining = db.session.query(AgentCredential).all()
        assert len(remaining) == 1 and remaining[0].grant_id != removed_id
        assert db.session.query(AgentCredential).filter(
            ~AgentCredential.grant_id.in_(db.session.query(AgentGrant.id))).count() == 0


def test_account_erasure_deletes_that_accounts_credentials_and_keeps_another_workspace(agent_app):
    from shuffify.models.db import Workspace

    a_client, a_workspace, a_user = sign_in(agent_app, "owner-a")
    b_client, b_workspace, _ = sign_in(agent_app, "owner-b")
    _, a_token = create(a_client)
    _, b_token = create(b_client)
    with agent_app.app_context():
        assert db.session.execute(text("PRAGMA foreign_keys")).scalar() == 0
        # A credential left behind for a grant that closure did not reach (an expired one that was never revoked).
        grant = db.session.query(AgentGrant).filter_by(workspace_id=a_workspace).one()
        db.session.add(AgentCredential(
            grant_id=grant.id, generation=grant.generation, token_class="manual", digest="f" * 64,
            created_at=grant.created_at, expires_at=grant.expires_at,
        ))
        db.session.commit()
        user = db.session.get(__import__("shuffify.models.db", fromlist=["User"]).User, a_user)
        account_closure._erase(db.session, user, account_closure.lifecycle_for(db.session, a_user)
                               or account_closure.AccountClosure(user_id=a_user))
        db.session.commit()
        assert db.session.get(Workspace, a_workspace) is None
        assert db.session.query(AgentGrant).filter_by(workspace_id=a_workspace).count() == 0
        assert db.session.query(AgentCredential).count() == 1
        assert db.session.query(AgentGrant).filter_by(workspace_id=b_workspace).count() == 1
    assert probe(agent_app, a_token).status_code == 401
    assert probe(agent_app, b_token).status_code == 200


# --- production rollout allowlist ---------------------------------------------


def allow(app, ids):
    app.config["AGENT_ACCESS_WORKSPACE_IDS"] = ids


def status(app, token):
    return probe(app, token).status_code


def test_an_allowlisted_workspace_is_discoverable_manageable_and_served(agent_app):
    client, workspace_id, _ = sign_in(agent_app)
    allow(agent_app, frozenset({workspace_id}))
    _, token = create(client)
    assert client.get("/api/session").json["features"]["agent_connections"] is True
    assert client.get(BASE).status_code == 200
    assert status(agent_app, token) == 200


@pytest.mark.parametrize("ids", [frozenset(), frozenset({999999})])
def test_an_excluded_workspace_has_no_feature_management_or_bearer_access(agent_app, ids):
    client, _, _ = sign_in(agent_app)
    _, token = create(client)
    assert status(agent_app, token) == 200
    allow(agent_app, ids)
    session = client.get("/api/session").json
    assert session["features"] == {"agent_connections": False, "mcp_url": None}
    assert client.get(BASE).status_code == 404
    assert client.post(f"{BASE}/grants", json={}).status_code == 404
    assert status(agent_app, token) == 401


def test_removal_denies_existing_grants_and_re_adding_restores_them_unless_revoked(agent_app):
    client, workspace_id, _ = sign_in(agent_app)
    kept, kept_token = create(client)
    revoked, revoked_token = create(client)
    client.post(f"{BASE}/grants/{revoked['ref']}/revoke", json={})
    allow(agent_app, frozenset({workspace_id}))
    assert status(agent_app, kept_token) == 200
    allow(agent_app, frozenset())
    assert status(agent_app, kept_token) == 401
    allow(agent_app, frozenset({workspace_id}))
    assert status(agent_app, kept_token) == 200
    assert status(agent_app, revoked_token) == 401


def test_another_workspace_in_the_list_does_not_admit_this_one(agent_app):
    client, _, _ = sign_in(agent_app, "owner-a")
    other, other_id, _ = sign_in(agent_app, "owner-b")
    _, token = create(client)
    allow(agent_app, frozenset({other_id}))
    assert status(agent_app, token) == 401
    assert client.get(BASE).status_code == 404
    assert other.get(BASE).status_code == 200


def test_production_config_reads_only_a_clean_list_of_positive_ids(monkeypatch):
    from config import _agent_workspace_ids

    assert _agent_workspace_ids("3, 7,12") == frozenset({3, 7, 12})
    assert _agent_workspace_ids("2147483647") == frozenset({2147483647})
    for raw in (None, "", " ", "*", "3,*", "3,,7", "0", "-1", "abc", "1.5", "３", "2147483648", "3,2147483648",
                "9" * 5000, "0" * 5000 + "1", "3," + "9" * 5000):
        assert _agent_workspace_ids(raw) == frozenset(), raw


def test_overview_keeps_active_grants_after_fifty_later_revocations(agent_app, owner):
    client, workspace_id, _ = owner
    active, _ = create(client)
    now = datetime.now(timezone.utc)
    with agent_app.app_context():
        for index in range(55):
            db.session.add(AgentGrant(
                ref=agent_grants._ref(), workspace_id=workspace_id, label=f"old {index}", scope="workspace:read",
                token_class="manual", state="revoked", generation=2, created_at=now, expires_at=now + timedelta(days=1),
                ended_at=now, end_reason="owner",
            ))
        db.session.commit()
    grants = client.get(BASE).json["grants"]
    assert len(grants) == 50
    assert [g["ref"] for g in grants if g["state"] == "active"] == [active["ref"]]
    others = grants[:-1] if grants[-1]["ref"] == active["ref"] else grants
    assert grants[-1]["ref"] == active["ref"] and all(g["state"] == "revoked" for g in others)
