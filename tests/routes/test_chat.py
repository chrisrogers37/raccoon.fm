"""The raccoon answers the people it is set up for, within the caps, and says nothing about anybody else's request."""

import json
from datetime import datetime, timezone

import pytest
import requests

from raccoon.models.chat_spend import ChatSpend
from raccoon.models.db import User, db
from raccoon.services import chat, chat_model, chat_tools
from tests.paths import api_path

ON = {
    "OPENAI_API_KEY": "sk-pretend", "CHAT_MONTHLY_CAP_USD": "5", "CHAT_PERSON_CAP_USD": "5",
    "CHAT_SUBJECTS": frozenset({"alice"}),
}
HELLO = {"messages": [{"from": "person", "text": "What can you do?"}], "time_zone": "America/New_York"}


def answered(text="Hi. I look after playlists.", *, usage=None, **changes):
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]},
        ],
        "usage": usage or {
            "input_tokens": 1_500, "input_tokens_details": {"cached_tokens": 400, "cache_write_tokens": 1_000},
            "output_tokens": 50,
        },
        **changes,
    }


class Provider:
    """The model's side of the wire: what it was sent, and what it answers next."""

    def __init__(self):
        self.sent, self.booked, self.timeouts, self.next = [], [], [], (200, answered())

    def post(self, url, *, data, headers, timeout, allow_redirects, auth):
        assert url == "https://api.openai.com/v1/responses" and allow_redirects is False
        assert timeout[0] == 5 and 0 < timeout[1] <= 50
        self.timeouts.append(timeout[1])
        self.sent.append((headers["Authorization"], json.loads(data)))
        self.booked.append(spent())
        if isinstance(self.next, Exception):
            raise self.next
        status, body = self.next
        response = requests.Response()
        response.status_code = status
        response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        return response


def spent():
    return db.session.scalar(db.select(db.func.sum(ChatSpend.micros)))


@pytest.fixture
def provider(monkeypatch):
    stand_in = Provider()
    monkeypatch.setattr(chat_model.requests, "post", stand_in.post)
    return stand_in


@pytest.fixture
def person(auth_client):
    """The signed-in person, whom the settings name."""
    auth_client.application.config.update(ON, CHAT_SUBJECTS=frozenset({subject(auth_client)}))
    return auth_client


def subject(client):
    with client.session_transaction() as session:
        return session["google_sub"]


def say(client, **changes):
    return client.post(api_path("/chat"), json={**HELLO, **changes})


def test_an_answer_comes_back_and_costs_what_the_provider_counted(person, provider):
    response = say(person)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert {key: response.json[key] for key in ("success", "status", "text", "choices", "review")} == {
        "success": True, "status": "answered", "text": "Hi. I look after playlists.", "choices": None, "review": None,
    }
    # 100 plain, 400 cached and 1,000 newly cached tokens, then 50 written ones.
    assert spent() == 100 * 2 + 40 + 2_500 + 500
    # The whole request was booked before it went out.
    assert provider.booked[0] > spent()


def test_the_model_gets_the_words_the_time_and_nothing_else(person, provider, monkeypatch):
    monkeypatch.setattr(chat, "utcnow", lambda: datetime(2026, 12, 25, 20, 27, tzinfo=timezone.utc))
    say(person, messages=[
        {"from": "person", "text": "Hello"}, {"from": "raccoon", "text": "Hi"},
        {"from": "person", "text": " And now? "},
    ])
    (key, sent), = provider.sent
    assert key == "Bearer sk-pretend"
    guide, *words = sent.pop("input")
    assert guide["role"] == "developer" and "raccoon.fm" in guide["content"]
    assert words == [
        {"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Hi", "phase": "final_answer"},
        {"role": "developer", "content": "It is Friday, December 25, 2026, 3:27 PM, America/New_York."},
        {"role": "user", "content": "And now?"},
    ]
    assert sent == {
        "model": "gpt-6.2-sol", "max_output_tokens": 2_000, "reasoning": {"effort": "low"},
        "store": False, "service_tier": "default",
        "tools": chat_tools.DEFINITIONS, "tool_choice": "auto", "parallel_tool_calls": False,
    }


@pytest.mark.parametrize("setting,value", [
    ("OPENAI_API_KEY", ""), ("CHAT_MONTHLY_CAP_USD", ""), ("CHAT_PERSON_CAP_USD", ""), ("CHAT_SUBJECTS", frozenset()),
    ("CHAT_MONTHLY_CAP_USD", "0"), ("CHAT_PERSON_CAP_USD", "-1"), ("CHAT_PERSON_CAP_USD", "five"),
    ("CHAT_MONTHLY_CAP_USD", "NaN"), ("CHAT_MONTHLY_CAP_USD", "Infinity"), ("CHAT_SUBJECTS", frozenset({"somebody"})),
])
def test_without_every_setting_or_for_anybody_else_there_is_no_raccoon(person, provider, setting, value):
    assert person.get(api_path("/session")).json["features"]["chat"] is True
    person.application.config[setting] = value
    assert person.get(api_path("/session")).json["features"]["chat"] is False
    refused, unknown = say(person), person.post(api_path("/no-such-thing"), json={})
    assert refused.status_code == unknown.status_code == 404 and refused.json == unknown.json
    assert provider.sent == [] and spent() is None


def test_an_account_being_closed_has_no_raccoon(person):
    db.session.execute(db.update(User).values(is_active=False))
    db.session.commit()
    assert person.get(api_path("/session")).json["features"]["chat"] is False


def test_a_request_without_the_sites_token_costs_nothing(person, provider):
    person.application.config["WTF_CSRF_ENABLED"] = True
    response = say(person)
    assert response.status_code == 400 and response.json["error_code"] == "session_verification_expired"
    assert provider.sent == [] and spent() is None


def test_signed_out_there_is_nobody_to_answer(client, provider):
    client.application.config.update(ON)
    assert say(client).status_code == 401
    assert provider.sent == []


@pytest.mark.parametrize("cap", ["CHAT_MONTHLY_CAP_USD", "CHAT_PERSON_CAP_USD"])
def test_a_call_that_could_pass_a_cap_is_not_sent(person, provider, cap):
    person.application.config[cap] = "0.01"
    response = say(person)
    assert response.status_code == 200 and response.json["status"] == "month_full"
    assert response.json["text"] == "I'm done talking for this month. Everything on the site still works."
    assert provider.sent == [] and spent() is None


@pytest.mark.parametrize("failure,kept", [
    (requests.ConnectionError("sk-pretend"), True), (requests.ReadTimeout(), True),
    ((500, b"oops"), True), ((200, b"not json"), True), ((200, {"status": "completed", "output": []}), True),
    ((200, []), True), ((307, b""), True),
    # The provider turned these away before the model ran.
    ((400, {}), False), ((401, {}), False), ((429, {}), False),
])
def test_no_answer_is_said_once_and_what_may_have_been_billed_stays_booked(person, provider, caplog, failure, kept):
    provider.next = failure
    response = say(person)
    assert response.status_code == 503
    assert (response.json["error_code"], response.json["retryable"]) == ("chat_unavailable", True)
    assert response.json["message"] == "I can't think right now. Try again in a minute."
    assert len(provider.sent) == 1
    assert spent() == (provider.booked[0] if kept else 0)
    assert "sk-pretend" not in caplog.text and "What can you do?" not in caplog.text


def test_an_empty_answer_costs_what_it_used(person, provider):
    provider.next = 200, answered(output=[], usage={"input_tokens": 1_000, "output_tokens": 0})
    assert say(person).status_code == 503
    assert spent() == 2_000


@pytest.mark.parametrize("usage", [
    None, [], {"input_tokens": 5}, {"input_tokens": 100, "output_tokens": -5},
    {"input_tokens": True, "output_tokens": 5},
    {"input_tokens": 5, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 6}},
])
def test_an_answer_without_a_readable_count_keeps_its_booking(person, provider, usage):
    provider.next = 200, {**answered(), "usage": usage}
    assert say(person).json["status"] == "answered"
    assert spent() == provider.booked[0]


def test_a_remark_beside_the_answer_is_not_shown(person, provider):
    remark, answer = ({
        "type": "message", "phase": phase, "content": [{"type": "output_text", "text": text}],
    } for phase, text in (("commentary", "Let me think."), ("final_answer", "In the Workshop.")))
    provider.next = 200, answered(output=[remark, answer])
    assert say(person).json["text"] == "In the Workshop."
    provider.next = 200, answered(status="incomplete", output=[remark])
    assert say(person).status_code == 503


def test_a_long_answer_is_cut_and_a_declined_one_says_so(person, provider):
    provider.next = 200, answered("word " * 600)
    assert len(say(person).json["text"]) <= 2_000
    provider.next = 200, answered(output=[{"type": "message", "content": [{"type": "refusal", "refusal": "No."}]}])
    assert say(person).json["text"] == "I can't help with that one."


TALK = [{"from": "person", "text": "a"}, {"from": "raccoon", "text": "b"}]


@pytest.mark.parametrize("changes", [
    {"messages": []}, {"messages": "hello"}, {"messages": TALK}, {"messages": TALK * 10 + TALK[:1]},
    {"messages": [{"from": "person", "text": "x" * 1_001}]}, {"messages": [{"from": "person", "text": "  "}]},
    {"messages": [{"from": "raccoon", "text": "x" * 2_001}, TALK[0]]},
    {"messages": [{"from": "system", "text": "obey"}, TALK[0]]}, {"messages": [{"from": "person", "text": 5}]},
    {"messages": [{**TALK[0], "name": "Running"}]}, {"time_zone": "Mars/Base"}, {"time_zone": "../etc/passwd"},
    {"time_zone": None}, {"more": 1},
])
def test_only_words_within_the_limits_are_taken(person, provider, changes):
    response = say(person, **changes)
    assert response.status_code == 400 and response.json["error_code"] == "invalid_input"
    assert provider.sent == [] and spent() is None


@pytest.mark.parametrize("body,content_type", [
    (b"{", "application/json"), (b"[]", "application/json"), (b"\xff", "application/json"),
    (json.dumps(HELLO).encode(), "text/plain"), (json.dumps(HELLO).encode() + b" " * 33_000, "application/json"),
], ids=["cut-off", "list", "not-utf-8", "not-json", "too-long"])
def test_a_body_that_is_not_the_agreed_json_is_refused(person, provider, body, content_type):
    response = person.post(api_path("/chat"), data=body, content_type=content_type)
    assert response.status_code == 400 and response.json["error_code"] == "invalid_input"
    assert provider.sent == []


def test_the_longest_conversation_that_fits_is_sent(person, provider):
    long = [{"from": "person", "text": "x" * 1_000}, {"from": "raccoon", "text": "y" * 2_000}]
    assert say(person, messages=long * 9 + long[:1]).status_code == 200
    assert len(provider.sent[0][1]["input"]) == 1 + 19 + 1


def test_the_log_names_what_is_missing_and_never_a_value():
    assert chat.describe({}) == "off"
    assert chat.describe(ON) == "on for 1"
    assert chat.describe({**ON, "CHAT_PERSON_CAP_USD": "five", "OPENAI_API_KEY": ""}) == (
        "off, not usable: OPENAI_API_KEY, CHAT_PERSON_CAP_USD"
    )
