"""Confirmed changes are a separate, owner-managed permission for one connection."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from shuffify.models.agent_grant import AgentGrant
from shuffify.models.db import db
from shuffify.services import agent_grants
from tests.routes.test_agent_connections import BASE, create, sign_in
from tests.routes.test_agent_oauth import ORIGIN, connect, refresh
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository


def write_path(ref):
    return f"{BASE}/grants/{ref}/write-access"


def set_write(client, ref, enabled):
    result = client.post(write_path(ref), json={"write_enabled": enabled})
    assert result.status_code == 200, result.get_data(as_text=True)
    assert result.headers["Cache-Control"] == "no-store"
    assert "token" not in result.json and "write_version" not in result.json["grant"]
    assert result.json["grant"]["write_enabled"] is enabled
    return result.json["grant"]


def context(storage, token):
    return agent_grants.authenticate(storage, f"Bearer {token}")


def denied(storage, grant_context, kind="scope"):
    with pytest.raises(agent_grants.AgentAuthError) as error:
        agent_grants.require_write(storage, grant_context)
    assert error.value.kind == kind
    storage.rollback()


@pytest.mark.parametrize("app_fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_only_a_fresh_context_can_use_the_current_owner_permission(request, app_fixture):
    app = request.getfixturevalue(app_fixture)
    client, *_ = sign_in(app)
    first, token = create(client, write_enabled=True)
    second, other_token = create(client)
    assert first["scope"] == "workspace:read" and first["write_enabled"] is False

    with app.app_context(), Session(db.engine, expire_on_commit=False) as reader:
        before = context(reader, token)
        assert before.scopes == {agent_grants.SCOPE_READ}
        assert before.write_enabled is False and before.write_version == 0
        denied(reader, before)
        reader.commit()

        assert set_write(client, first["ref"], True)["scope"] == "workspace:read"
        denied(reader, before)
        on = context(reader, token)
        assert on.write_enabled is True and on.write_version == 1
        assert agent_grants.require_write(reader, on).ref == first["ref"]
        assert agent_grants.require_write(reader, on).write_version == 1
        reader.commit()
        set_write(client, first["ref"], True)
        assert context(reader, token).write_version == 1
        assert not context(reader, other_token).write_enabled
        reader.commit()

        # Keep the earlier row in the session identity map while the owner changes it elsewhere.
        cached = reader.get(AgentGrant, on.grant_id)
        reader.commit()
        set_write(client, first["ref"], False)
        assert cached.write_enabled is True
        denied(reader, on)
        off = context(reader, token)
        assert off.scopes == {agent_grants.SCOPE_READ} and off.write_enabled is False
        reader.commit()
        set_write(client, first["ref"], True)
        denied(reader, on)
        current = context(reader, token)
        assert current.write_version == 3
        assert agent_grants.require_write(reader, current).ref == first["ref"]
        denied(reader, replace(current, scopes=frozenset()))
        denied(reader, replace(current, token_class="oauth"), "invalid")
        denied(reader, replace(current, expires_at=agent_grants.utcnow()), "invalid")

    overview = {grant["ref"]: grant for grant in client.get(BASE).json["grants"]}
    assert overview[first["ref"]]["write_enabled"] is True
    assert overview[second["ref"]]["write_enabled"] is False
    history = client.get(f"{BASE}/history").json["items"]
    assert [(item["kind"], item["grant_ref"]) for item in history if item["kind"].startswith("grant_write_")] == [
        ("grant_write_enabled", first["ref"]),
        ("grant_write_disabled", first["ref"]),
        ("grant_write_enabled", first["ref"]),
    ]


def test_manual_rotation_revocation_and_workspace_disable_reset_permission(db_app):
    client, *_ = sign_in(db_app)
    grant, token = create(client)
    ref = grant["ref"]
    set_write(client, ref, True)
    with db_app.app_context():
        before = context(db.session, token)
    rotated = client.post(f"{BASE}/grants/{ref}/rotate", json={}).json
    assert rotated["grant"]["write_enabled"] is False
    with db_app.app_context():
        denied(db.session, before, "invalid")
        fresh = context(db.session, rotated["token"])
        assert fresh.generation == before.generation + 1
        assert fresh.write_version > before.write_version
        denied(db.session, fresh)

    set_write(client, ref, True)
    revoked = client.post(f"{BASE}/grants/{ref}/revoke", json={}).json["grant"]
    assert revoked["state"] == "revoked" and revoked["write_enabled"] is False
    assert client.post(write_path(ref), json={"write_enabled": True}).status_code == 409
    with db_app.app_context():
        with pytest.raises(agent_grants.AgentAuthError):
            context(db.session, rotated["token"])

    replacement, replacement_token = create(client)
    assert replacement["write_enabled"] is False
    set_write(client, replacement["ref"], True)
    assert client.post(f"{BASE}/disable", json={}).status_code == 200
    assert client.post(f"{BASE}/enable", json={}).status_code == 200
    assert all(not grant["write_enabled"] for grant in client.get(BASE).json["grants"])
    with db_app.app_context(), pytest.raises(agent_grants.AgentAuthError):
        context(db.session, replacement_token)


def test_oauth_opt_in_survives_refresh_of_the_same_connection_and_starts_off_on_reconnect(db_app, monkeypatch):
    monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", ORIGIN)
    client, *_ = sign_in(db_app)
    issued = connect(db_app, client)
    (grant,) = client.get(BASE).json["grants"]
    ref = grant["ref"]
    assert grant["token_class"] == "oauth" and grant["write_enabled"] is False
    assert issued["scope"] == "workspace:read"
    set_write(client, ref, True)
    with db_app.app_context():
        prior = context(db.session, issued["access_token"])
        assert agent_grants.require_write(db.session, prior).ref == ref

    renewed = refresh(db_app, issued["refresh_token"]).json
    assert renewed["scope"] == "workspace:read"
    with db_app.app_context():
        denied(db.session, prior, "invalid")
        current = context(db.session, renewed["access_token"])
        assert current.generation > prior.generation
        assert agent_grants.require_write(db.session, current).ref == ref

    replaced = connect(db_app, client, replace_ref=ref)
    assert replaced["scope"] == "workspace:read"
    with db_app.app_context():
        denied(db.session, current, "invalid")
        newcomer = context(db.session, replaced["access_token"])
        assert newcomer.grant_ref != ref
        denied(db.session, newcomer)
    grants = client.get(BASE).json["grants"]
    assert all(not grant["write_enabled"] for grant in grants)


def test_only_the_owner_can_change_the_setting_and_the_grant_must_be_active(db_app):
    owner, workspace_id, _ = sign_in(db_app)
    stranger, _, stranger_id = sign_in(db_app, "other-owner")
    grant, token = create(owner)
    path = write_path(grant["ref"])
    body = {"write_enabled": True}
    bearer = db_app.test_client().post(path, json=body, headers={"Authorization": f"Bearer {token}"})
    assert bearer.status_code == 401
    foreign = stranger.post(path, json=body)
    missing = stranger.post(write_path("X" * 22), json=body)
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json == missing.json
    assert owner.post(write_path("invalid-ref"), json=body).status_code == 404

    with db_app.app_context():
        with pytest.raises(agent_grants.AgentGrantNotFound):
            agent_grants.set_write_enabled(db.session, stranger_id, workspace_id, grant["ref"], True)
        row = db.session.scalar(select(AgentGrant).where(AgentGrant.ref == grant["ref"]))
        assert row.write_enabled is False
        row.expires_at = agent_grants.utcnow() - timedelta(seconds=1)
        db.session.commit()
    assert owner.post(path, json=body).status_code == 409


def test_write_setting_requires_valid_same_origin_csrf_and_exact_boolean_json(db_app, csrf_headers):
    client, *_ = sign_in(db_app)
    grant, _ = create(client)
    path = write_path(grant["ref"])
    body = {"write_enabled": True}
    db_app.config.update(WTF_CSRF_ENABLED=True, WTF_CSRF_TIME_LIMIT=60)
    with client.session_transaction() as session:
        session["csrf_token"] = "test-session-csrf"
    headers = csrf_headers("valid")
    for state in ("missing", "expired"):
        assert client.post(path, json=body, headers=csrf_headers(state)).status_code == 400
    assert client.post(path, json=body, headers={**headers, "Origin": "https://evil.example"}).status_code == 403
    assert client.post(path, data="true", content_type="text/plain", headers=headers).status_code == 415
    for invalid in ({}, {**body, "scope": "workspace:read"}, {"write_enabled": None}, {"write_enabled": 0},
                    {"write_enabled": "true"}, [body], True):
        assert client.post(path, json=invalid, headers=headers).status_code == 400
    assert client.post(path, data="{", content_type="application/json", headers=headers).status_code == 400
    assert client.get(BASE).json["grants"][0]["write_enabled"] is False
    assert client.post(path, json=body, headers=headers).json["grant"]["write_enabled"] is True
