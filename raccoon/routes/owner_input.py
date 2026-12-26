"""Bound the complete owner request before parsing the shared UTF-8 JSON document."""

import json

from flask import request
from werkzeug.exceptions import RequestEntityTooLarge

from raccoon.services.agent_read import MAX_WIRE_BYTES


def read_body(limit=MAX_WIRE_BYTES):
    if (request.content_length or 0) > limit:
        raise RequestEntityTooLarge()
    # For streamed bodies without a length, an extra byte distinguishes a full document from truncation.
    request.max_content_length = limit + 1
    raw = request.get_data(cache=False)
    if len(raw) > limit:
        raise RequestEntityTooLarge()
    return json.loads(raw.decode("utf-8"))
