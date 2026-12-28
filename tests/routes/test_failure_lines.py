"""A failure that a page answers with "try again" leaves one warning: its place and the kind of the error."""

import logging
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy.exc import OperationalError

from raccoon.services.chat_model import ModelUnavailable
from tests.paths import api_path
from tests.routes import test_activity_email, test_chat, test_workshop_request_status
from tests.routes.test_agent_connections import BASE
from tests.routes.test_agent_oauth import ORIGIN, decide, exchange, start, token
from tests.routes.test_owner_continuations import RESOLVE
from tests.workspaces import workspace_of


@pytest.fixture
def person(auth_client):
    """Signed in, may talk with the raccoon, and lets agents connect."""
    auth_client.application.config.update(
        test_chat.ON, CHAT_SUBJECTS=frozenset({test_chat.subject(auth_client)}), PUBLIC_ORIGIN=ORIGIN)
    auth_client.post(f"{BASE}/enable", json={})
    return auth_client


def consent(client, location):
    ref = parse_qs(urlsplit(location).query)["request"][0]
    return client.get("/api/agent-oauth/consent", query_string={"request": ref})


def change_email(client):
    return test_activity_email.choose(client, workspace_of("user123").id, "replace", address="a@example.test")


# What fails, the request that meets it, and the place the line names.
FAILURES = [
    ("raccoon.routes.activity_email.fence_account_mail", change_email, "Activity email change"),
    ("raccoon.services.agent_grants.overview", lambda client: client.get(BASE), "Agent connections read"),
    ("raccoon.services.agent_grants.cli_sessions", lambda client: client.get("/api/cli-sessions"),
     "CLI sessions read"),
    ("raccoon.services.agent_grants.history", lambda client: client.get(f"{BASE}/history"), "Agent history read"),
    ("raccoon.services.agent_oauth.decision_recorded", lambda client: consent(client, start(client)),
     "Agent consent read"),
    ("raccoon.services.agent_oauth.claim_decision", lambda client: decide(client, start(client)),
     "Agent consent save"),
    ("raccoon.services.agent_oauth.server", lambda client: token(client.application, exchange("code")),
     "Agent token exchange"),
    ("raccoon.services.chat.reply", test_chat.say, "Chat answer"),
    ("raccoon.services.chat.decide", lambda client: client.post(api_path("/chat/confirm"), json={"ref": "a" * 32}),
     "Chat decision"),
    ("raccoon.routes.owner._cli_call",
     lambda client: client.application.test_client().post("/api/owner/v1/routines/list", json={}), "Owner command"),
    ("raccoon.routes.owner.read_history",
     lambda client: client.post("/api/owner/web/v1/routines/list", json={}), "Owner read"),
    ("raccoon.services.owner.continuations.resolve", lambda client: client.post(RESOLVE, json={"instruction": "a"}),
     "Settings request read"),
    ("raccoon.routes.workshop.lookup_request_status",
     lambda client: test_workshop_request_status._status(client, b"{}"), "Workshop save lookup"),
]


def lines(logs):
    return [record.getMessage() for record in logs.records
            if record.levelno == logging.WARNING and " failed (" in record.getMessage()]


@pytest.mark.parametrize("target, ask, place", FAILURES, ids=[place for *_, place in FAILURES])
def test_a_failure_leaves_its_place_and_its_kind(person, raccoon_logs, target, ask, place):
    error = OperationalError("private statement", {"address": "private@example.test"}, Exception("private detail"))
    with patch(target, side_effect=error):
        response = ask(person)
    assert response.status_code == 503 and "private" not in response.get_data(as_text=True)
    assert lines(raccoon_logs) == [f"{place} failed (OperationalError)"]
    assert "private" not in raccoon_logs.text


def test_a_model_without_an_answer_is_not_reported_as_a_failed_chat(person, raccoon_logs):
    with patch("raccoon.services.chat.reply", side_effect=ModelUnavailable("empty answer")):
        assert test_chat.say(person).status_code == 503
    assert lines(raccoon_logs) == []
