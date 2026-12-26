"""The language model behind the raccoon: one request, its answer and what both cost.

A request carries what people typed. Nothing here logs it, and no error raised here contains it or the key.
"""

import json
from dataclasses import dataclass

import requests

from raccoon.schemas.chat_requests import MAX_ANSWER
from raccoon.spotify.transport import UnchangedAuth

URL = "https://api.openai.com/v1/responses"
MODEL = "gpt-6.2-sol"
# Billionths of a dollar for one token of MODEL at the standard tier, in requests of up to 272,000 tokens.
PLAIN, CACHED, NEWLY_CACHED, WRITTEN = 2_000, 100, 2_500, 10_000
MAX_WRITTEN_TOKENS = 2_000
# What the provider may add to a request around its own text.
EXTRA_TOKENS = 2_000
TIMEOUT = (5, 50)
DECLINED = "I can't help with that one."


class ModelUnavailable(Exception):
    """No answer to show. ``micros`` is what it cost, or None when that is not known."""

    def __init__(self, reason, micros=None):
        super().__init__(reason)
        self.micros = micros


@dataclass(frozen=True)
class Answer:
    text: str
    micros: int | None


def _micros(billionths):
    return -(-billionths // 1_000)


def request_body(messages):
    """The request as it goes over the wire. Its own tier and no storage, whatever the provider's project says."""
    return json.dumps({
        "model": MODEL, "input": messages, "max_output_tokens": MAX_WRITTEN_TOKENS, "reasoning": {"effort": "low"},
        "store": False, "service_tier": "default",
    }).encode()


def most(body):
    """The most this request can cost. A token stands for at least one byte."""
    return _micros((len(body) + EXTRA_TOKENS) * NEWLY_CACHED + MAX_WRITTEN_TOKENS * WRITTEN)


def _cost(usage):
    """What the provider counted, or None if that cannot be read."""
    try:
        details = usage.get("input_tokens_details") or {}
        cached, new = details.get("cached_tokens", 0), details.get("cache_write_tokens", 0)
        total, written = usage["input_tokens"], usage["output_tokens"]
    except (AttributeError, KeyError, TypeError):
        return None
    if any(type(count) is not int or count < 0 for count in (total, cached, new, written)) or cached + new > total:
        return None
    return _micros((total - cached - new) * PLAIN + cached * CACHED + new * NEWLY_CACHED + written * WRITTEN)


def _text(output):
    """The words of an answer, a fixed sentence for a declined one, or nothing."""
    messages = [item for item in output if isinstance(item, dict) and item.get("type") == "message"]
    # The model can put a remark beside its answer. Only the answer is shown.
    messages = [item for item in messages if item.get("phase") == "final_answer"] or messages
    parts = [part for item in messages for part in item.get("content") or [] if isinstance(part, dict)]
    text = "".join(part["text"] for part in parts if part.get("type") == "output_text").strip()
    if not text and any(part.get("type") == "refusal" for part in parts):
        return DECLINED
    return text if len(text) <= MAX_ANSWER else text[:MAX_ANSWER - 1].rstrip() + "…"


def ask(key, body):
    """Send one request, once. A repeated one could be billed twice."""
    failure = None
    try:
        response = requests.post(
            URL, data=body, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            auth=UnchangedAuth(), timeout=TIMEOUT, allow_redirects=False,
        )
    except requests.RequestException as error:
        # Raised after the handler: the caught exception carries the request with its key.
        failure = type(error).__name__
    if failure is not None:
        raise ModelUnavailable(failure)
    if response.status_code != 200:
        # A 4xx is turned away before the model runs.
        raise ModelUnavailable(f"HTTP {response.status_code}", 0 if 400 <= response.status_code < 500 else None)
    try:
        answer = response.json()
        micros, text = _cost(answer.get("usage")), _text(answer["output"])
    except (ValueError, AttributeError, KeyError, TypeError):
        raise ModelUnavailable("unreadable answer") from None
    if not text:
        raise ModelUnavailable("empty answer", micros)
    return Answer(text, micros)
