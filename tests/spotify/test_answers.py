"""The entrance of every answer: ordinary ones pass as they are, characters that PostgreSQL refuses stay out."""

import json
from unittest.mock import patch

import pytest
import requests

from raccoon.spotify import answers
from raccoon.spotify.answers import read_answer
from raccoon.spotify.http_client import SpotifyHTTPClient


def response(raw):
    reply = requests.Response()
    reply.status_code, reply._content = 200, raw
    return reply


def large(**options):
    """A page with emojis, accents, line breaks and backslashes, and the answer that carries it."""
    page = {"items": [{"track": {"name": f"Song {n} \U0001f99d é \\d83d", "artists": [{"name": "A\u200d\n"}], "n": n,
                                 "album": None}} for n in range(5000)], "next": None}
    return page, response(json.dumps(page, **options).encode())


def test_an_answer_without_these_escapes_is_not_touched():
    page, reply = large(ensure_ascii=False)
    parsed = reply.json()
    with patch.object(answers, "_storable", side_effect=AssertionError("walked through")), \
            patch.object(reply, "json", return_value=parsed):
        assert read_answer(reply) is parsed == page


def test_whole_emojis_written_as_escapes_stay_as_they_are():
    page, reply = large(ensure_ascii=True)
    assert b"\\ud83e\\udd9d" in reply.content and read_answer(reply) == page


@pytest.mark.parametrize("raw, kept", [
    ("a\0b", "ab"), ("\0", ""), ("a\ud83d", "a"), ("\ude00b", "b"), ("\ud83d\ud83d\ude00", "\U0001f600"),
    ("\ud83d\ude00\ude00", "\U0001f600"), ("\ud83d \ude00", " "), ("\\ud83d\ude00", "\\ud83d"), ("\udbff\udbff", ""),
])
def test_a_nul_and_half_an_emoji_are_left_out_everywhere(raw, kept):
    page = {"name": raw, raw + "k": [{"artists": [raw, None, 1, 1.5, True]}], "whole": "\U0001f99d"}
    assert read_answer(response(json.dumps(page).encode())) == {
        "name": kept, kept + "k": [{"artists": [kept, None, 1, 1.5, True]}], "whole": "\U0001f99d"}


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_the_client_hands_out_only_such_answers(method):
    client = SpotifyHTTPClient("token")
    with patch.object(client._session, "request", return_value=response(b'{"name": "Friday\\u0000 Mix\\ud83d"}')):
        assert getattr(client, method.lower())("/playlists/one") == {"name": "Friday Mix"}
