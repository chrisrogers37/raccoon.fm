from unittest.mock import Mock

import pytest
import requests

from raccoon.services import waitlist_telegram


def test_notification_retries_an_explicit_temporary_rate_limit(monkeypatch):
    limited = Mock(status_code=429)
    limited.json.return_value = {"parameters": {"retry_after": 2}}
    sent = Mock(status_code=200)
    sent.json.return_value = {"ok": True}
    post = Mock(side_effect=[limited, sent])
    sleep = Mock()
    monkeypatch.setattr(waitlist_telegram.requests, "post", post)
    monkeypatch.setattr(waitlist_telegram.time, "sleep", sleep)
    waitlist_telegram._call("test", "sendMessage", {"chat_id": "42"})
    assert post.call_count == 2
    sleep.assert_called_once_with(2)


@pytest.mark.parametrize("refusal", [requests.Timeout(), Mock(status_code=500), Mock(status_code=429)])
def test_does_not_repeat_ambiguous_or_unbounded_sends(monkeypatch, refusal):
    if isinstance(refusal, Mock):
        refusal.json.return_value = {"parameters": {"retry_after": 999999}}
    post = Mock(side_effect=[refusal])
    monkeypatch.setattr(waitlist_telegram.requests, "post", post)
    waitlist_telegram._call("test", "sendMessage", {"chat_id": "42"})
    assert post.call_count == 1
