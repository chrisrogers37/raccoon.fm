"""The raccoon looks things up under a grant of its own: no token, no place among the agents, ended in Settings."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from raccoon.models.agent_grant import AgentCredential, AgentGrant, AgentHistory
from raccoon.models.db import Workspace, db
from raccoon.services import agent_grants, chat
from tests.paths import api_path
from tests.routes.test_agent_connections import create, sign_in
from tests.routes.test_chat import ON

ACCESS = api_path("/chat/access")


@pytest.fixture
def person(db_app):
    client, workspace_id, user_id = sign_in(db_app)
    db_app.config.update(ON, CHAT_SUBJECTS=frozenset({"google-owner-a"}))
    with db_app.app_context():
        yield client, workspace_id, user_id


def look(workspace_id):
    """What a look-up starts with."""
    access = chat.access(db.session.get(Workspace, workspace_id, populate_existing=True))
    db.session.commit()
    return access


def rows():
    query = select(AgentGrant).order_by(AgentGrant.id).execution_options(populate_existing=True)
    return db.session.scalars(query).all()


def test_the_first_look_makes_one_grant_that_no_token_opens(person):
    client, workspace_id, _ = person
    assert client.get(ACCESS).json["allowed"] is True and rows() == []
    first, second = look(workspace_id), look(workspace_id)
    (grant,) = rows()
    assert (first.grant_id, second.grant_id) == (grant.id, grant.id)
    assert (grant.audience, grant.state, grant.write_enabled) == ("raccoon", "active", True)
    assert first.scopes == agent_grants.SCOPES and first.write_enabled is True
    assert db.session.scalar(select(AgentCredential.id)) is None
    assert agent_grants.lock_current_grant(db.session, second).id == grant.id
    assert client.get(ACCESS).json["last_used_at"] == grant.last_used_at.isoformat()


def test_it_takes_no_place_among_the_agents_and_does_not_end_with_them(person):
    client, workspace_id, _ = person
    look(workspace_id)
    for _ in range(agent_grants.MAX_ACTIVE_GRANTS):
        create(client)
    assert client.post("/api/agent-connections/disable", json={}).status_code == 200
    assert [row.audience for row in rows() if row.state == "active"] == ["raccoon"]
    assert look(workspace_id) is not None
    shown = client.get("/api/agent-connections").json["grants"] + client.get("/api/cli-sessions").json["grants"]
    ref = next(row.ref for row in rows() if row.audience == "raccoon")
    assert ref not in [grant["ref"] for grant in shown]
    history = client.get("/api/agent-connections/history?limit=100").json["items"]
    assert ref not in [item["grant_ref"] for item in history]


def test_once_ended_in_settings_it_stays_ended_until_it_is_allowed_again(person):
    client, workspace_id, _ = person
    context = look(workspace_id)
    ended = client.post(ACCESS, json={"allowed": False})
    assert ended.status_code == 200 and ended.json["allowed"] is False
    with pytest.raises(agent_grants.AgentAuthError):
        agent_grants.lock_current_grant(db.session, context)
    db.session.rollback()
    later = agent_grants.utcnow() + agent_grants.HISTORY_RETENTION * 2
    agent_grants.prune(db.session, 100, now=later)
    db.session.commit()
    assert look(workspace_id) is None and client.get(ACCESS).json["allowed"] is False
    again = client.post(ACCESS, json={"allowed": True}).json
    assert again["allowed"] is True and again["last_used_at"] is not None
    assert look(workspace_id).grant_id != context.grant_id
    kinds = db.session.scalars(select(AgentHistory.kind).where(AgentHistory.audience == "raccoon")).all()
    assert kinds == ["grant_created"]  # The two earlier entries are past their time.


@pytest.mark.parametrize("pressed", [(False, True), (False, True, False), (False, True, False, True)])
def test_the_last_press_counts_however_long_nobody_uses_it(person, pressed):
    client, workspace_id, _ = person
    look(workspace_id)
    for allowed in pressed:
        assert client.post(ACCESS, json={"allowed": allowed}).json["allowed"] is allowed
    # The last use goes after 180 days, unless the raccoon is ended.
    agent_grants.prune(db.session, 100, now=agent_grants.utcnow() + timedelta(days=181))
    db.session.commit()
    assert client.get(ACCESS).json["allowed"] is pressed[-1]
    assert len(rows()) == (0 if pressed[-1] else 1)


def test_allowing_it_again_counts_for_every_earlier_end(person):
    client, workspace_id, _ = person
    look(workspace_id)
    for allowed in (False, True, False):
        client.post(ACCESS, json={"allowed": allowed})
    for row in rows():
        row.end_reason = "owner"
    db.session.commit()
    assert client.post(ACCESS, json={"allowed": True}).json["allowed"] is True
    agent_grants.prune(db.session, 100, now=agent_grants.utcnow() + timedelta(days=181))
    db.session.commit()
    assert client.get(ACCESS).json["allowed"] is True and rows() == []


def test_allowing_it_again_changes_no_other_grant(person):
    client, workspace_id, user_id = person
    _, other_workspace, other_user = sign_in(client.application, "owner-b")
    agent, _ = create(client)
    assert client.post(f"/api/agent-connections/grants/{agent['ref']}/revoke", json={}).status_code == 200
    look(workspace_id)
    agent_grants.close_account(db.session, user_id)
    agent_grants.allow_raccoon(db.session, other_user, other_workspace, False)
    db.session.commit()
    for allowed in (False, True):
        assert client.post(ACCESS, json={"allowed": allowed}).json["allowed"] is allowed
    assert [(row.audience, row.end_reason) for row in rows()] == [
        ("mcp", "owner"), ("raccoon", "account_closed"), ("raccoon", "owner"), ("raccoon", "allowed_again"),
        ("raccoon", None),
    ]
    assert agent_grants.raccoon_view(db.session, other_workspace)["allowed"] is False


def test_it_can_be_ended_before_it_was_ever_used(person):
    client, workspace_id, _ = person
    ended = client.post(ACCESS, json={"allowed": False}).json
    assert (ended["allowed"], ended["last_used_at"]) == (False, None)
    assert look(workspace_id) is None


def test_after_a_long_pause_the_same_grant_goes_on(person):
    _, workspace_id, _ = person
    look(workspace_id)
    (grant,) = rows()
    grant.expires_at = agent_grants.utcnow() - timedelta(days=1)
    db.session.commit()
    context = look(workspace_id)
    assert [row.id for row in rows()] == [context.grant_id]
    assert context.expires_at > agent_grants.utcnow() + timedelta(days=89)


def test_closing_the_account_ends_it_and_a_restored_one_starts_anew(person):
    client, workspace_id, user_id = person
    context = look(workspace_id)
    agent_grants.close_account(db.session, user_id)
    db.session.commit()
    assert [row.end_reason for row in rows()] == ["account_closed"]
    assert client.get(ACCESS).json["allowed"] is True
    assert look(workspace_id).grant_id != context.grant_id


def test_somebody_who_is_not_on_the_list_has_neither_a_grant_nor_the_switch(person):
    client, workspace_id, _ = person
    client.application.config["CHAT_SUBJECTS"] = frozenset({"somebody"})
    assert look(workspace_id) is None and rows() == []
    assert client.get(ACCESS).status_code == client.post(ACCESS, json={"allowed": True}).status_code == 404
    assert rows() == []


def test_a_change_that_may_not_be_saved_says_where_to_look(person):
    client, *_ = person
    with patch.object(agent_grants, "allow_raccoon", side_effect=OperationalError("", {}, Exception())):
        response = client.post(ACCESS, json={"allowed": False})
    assert response.status_code == 503
    assert response.json["message"] == "The change could not be confirmed. Reload Settings to see what is saved."


@pytest.mark.parametrize("body", [{}, {"allowed": "no"}, {"allowed": None}, {"allowed": False, "more": 1}])
def test_the_switch_takes_only_yes_or_no(person, body):
    client, *_ = person
    assert client.post(ACCESS, json=body).status_code == 400
    assert rows() == []


def test_the_switch_needs_somebody_signed_in(db_app):
    client = db_app.test_client()
    assert client.get(ACCESS).status_code == client.post(ACCESS, json={"allowed": True}).status_code == 401
