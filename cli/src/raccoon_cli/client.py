"""Send a single request to a fixed origin. All owner operations execute on the server."""

import http.client
import json
import re
from urllib.parse import urlencode

HOST = "raccoon.fm"
ORIGIN = f"https://{HOST}"
API_PATH = "/api/owner/v1"
OAUTH_PATH = "/api/agent-oauth"
CLIENT = {"client_id": "raccoon-cli", "resource": ORIGIN + API_PATH}
MAX_BYTES = 1 << 20


class Problem(Exception):
    def __init__(self, code, exit_code, **details):
        super().__init__(code)
        self.exit_code = exit_code
        self.details = {"code": code, "retryable": exit_code == 5, **details}


def encode_arguments(body):
    """Measure and send exactly the same compact bytes the owner service budgets."""
    try:
        return json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise Problem("invalid_input", 2) from None


def post(path, body, *, token=None, timeout=30):
    """Use a fresh HTTPS connection, with no cookies, automatic redirects or automatic retries."""
    if token is None:
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        payload = urlencode(body).encode("ascii")
    else:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        payload = encode_arguments(body)
    conn = http.client.HTTPSConnection(HOST, timeout=timeout)
    try:
        conn.request("POST", path, payload, headers)
        response = conn.getresponse()
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES or response.headers.get_content_type() != "application/json":
            raise Problem("invalid_response", 8)
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise Problem("invalid_response", 8)
        return response.status, result
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise Problem("transport_unknown", 8) from None
    finally:
        conn.close()


def exchange(**fields):
    status, data = post(OAUTH_PATH + "/token", {**CLIENT, **fields})
    if status in (400, 401, 403):
        raise Problem("sign_in_required", 3)
    if status != 200:
        raise Problem("token_exchange_unknown", 8)
    return data


def operation(token, path, arguments, *, timeout=30):
    status, reply = post(API_PATH + path, arguments, token=token, timeout=timeout)
    if reply.get("v") != 1 or type(reply["v"]) is not int:
        raise Problem("invalid_response", 8)
    if reply.get("ok") is True and 200 <= status < 300 and isinstance(reply.get("data"), dict):
        return reply["data"]
    error = reply.get("error")
    if reply.get("ok") is not False or not isinstance(error, dict):
        raise Problem("invalid_response", 8)
    code = error.get("code")
    if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code):
        raise Problem("invalid_response", 8)
    if status in (401, 403) or code in ("authentication_required", "scope_denied"):
        exit_code = 3
    elif code in ("invalid_input", "invalid_definition", "invalid_cursor"):
        exit_code = 2
    elif code == "write_completion_unknown":
        exit_code = 8
    elif status == 429 or error.get("retryable") is True:
        exit_code = 5
    else:
        exit_code = 4
    raise Problem(code, exit_code, **{k: error[k] for k in (
        "retryable", "retry_after_s", "next_action", "field", "web_url",
    ) if k in error})
