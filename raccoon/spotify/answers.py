"""What Spotify answers, without the characters that PostgreSQL refuses."""

import re

# A NUL or any half of an emoji pair, as JSON writes them. The cleaning keeps whole pairs.
_UNSTORABLE = re.compile(rb"\\u(?:0000|[dD][89a-fA-F])")


def read_answer(response):
    """The parsed answer. An operation's record keeps its texts.

    PostgreSQL refuses every read inside a saved JSON document that contains one of these characters, whichever part
    of the document is asked for. An answer without these escapes is returned as it was parsed.
    """
    answer = response.json()
    return _storable(answer) if _UNSTORABLE.search(response.content) else answer


def _storable(value):
    if isinstance(value, str):
        return value.encode("utf-8", "ignore").decode().replace("\0", "")
    if isinstance(value, dict):
        return {_storable(key): _storable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_storable(item) for item in value]
    return value
