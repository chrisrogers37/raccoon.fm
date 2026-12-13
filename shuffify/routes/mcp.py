"""Streamable HTTP MCP endpoint for read-only workspace agents: ``POST /mcp``.

Stateless JSON-RPC 2.0 over single JSON responses: ``initialize``, ``ping``,
``tools/list``, ``tools/call`` and notifications. A bearer grant with
``workspace:read`` is the only credential; cookies are never read. Browser CSRF
does not apply here (the route is exempt in ``create_app``), so a request that
carries a browser ``Origin`` other than the public one is refused instead.
"""

import json
import logging
import time

from flask import Response, current_app, make_response, request
from jinja2.utils import htmlsafe_json_dumps
from sqlalchemy.exc import SQLAlchemyError

from shuffify.models.db import db
from shuffify.routes import json_error, site_bp
from shuffify.routes.agent_auth import _unauthorized, agent_grant_required
from shuffify.services import agent_grants, agent_read
from shuffify.services.agent_grants import AgentAuthError
from shuffify.services.agent_read import ToolError

logger = logging.getLogger(__name__)
SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
ASSUMED_VERSION = "2025-03-26"  # what a request without MCP-Protocol-Version is taken to speak
MAX_BODY = 8192
SERVER_INFO = {"name": "raccoon", "version": "1"}
INSTRUCTIONS = "Read-only access to one Raccoon workspace's setup and recent activity."


def _rpc(id_, *, result=None, error=None, status=200):
    """One JSON-RPC reply. ``<``, ``>``, ``&`` and ``'`` leave as \\uXXXX escapes, which parse back to the same
    values (the echoed id included), so the body can never be read as markup even by a sniffing client."""
    body = {"jsonrpc": "2.0", "id": id_}
    body.update({"error": error} if error is not None else {"result": result})
    data = htmlsafe_json_dumps(body, separators=(",", ":"))
    response = Response(str(data), status=status, mimetype="application/json")
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _fail(id_, code, message, status=200):
    return _rpc(id_, error={"code": code, "message": message}, status=status)


def _browser_origin_refused():
    expected = agent_read.public_origin() if current_app.config.get("PUBLIC_ORIGIN") else request.host_url.rstrip("/")
    origin = request.headers.get("Origin")
    return request.headers.get("Sec-Fetch-Site") == "cross-site" or (origin is not None and origin != expected)


def _body():
    """The parsed JSON body, or the response that refuses it."""
    if request.mimetype != "application/json":
        return None, json_error("Send application/json.", 415)
    accept = request.headers.get("Accept", "*/*").lower()
    if "application/json" not in accept and "*/*" not in accept and "application/*" not in accept:
        return None, json_error("This endpoint answers application/json.", 406)
    if request.content_length is not None and request.content_length > MAX_BODY:
        return None, _fail(None, -32600, "Request too large.", 413)
    request.max_content_length = MAX_BODY + 1
    data = request.get_data(cache=False)
    if len(data) > MAX_BODY:
        return None, _fail(None, -32600, "Request too large.", 413)
    try:
        return json.loads(data.decode("utf-8")), None
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, _fail(None, -32700, "Parse error.", 400)


def _call(grant, params):
    """Run one tool and return its MCP result, recording the call for the owner."""
    name = params.get("name") if isinstance(params, dict) else None
    arguments = params.get("arguments", {}) if isinstance(params, dict) else None
    if (
        not isinstance(name, str) or name not in agent_read.TOOLS or set(params) - {"name", "arguments", "_meta"}
        or not isinstance(arguments, dict)
    ):
        return None
    started = time.monotonic()
    run_ref = None
    try:
        data, run_ref = agent_read.run_tool(name, grant, arguments)
        envelope = {"ok": True, "data": data}
        result_class = "ok"
    except ToolError as error:
        envelope, result_class = agent_read.error_envelope(error), error.code
    except SQLAlchemyError as error:
        db.session.rollback()
        logger.warning("An agent read could not reach the database (%s)", type(error).__name__)
        envelope, result_class = agent_read.error_envelope(ToolError("unavailable", retryable=True)), "unavailable"
    text = json.dumps(envelope, ensure_ascii=True, separators=(",", ":"))
    if len(text.encode("ascii")) > agent_read.MAX_RESPONSE_BYTES:
        envelope, result_class, run_ref = (
            agent_read.error_envelope(ToolError("unavailable", retryable=True)), "unavailable", None,
        )
        text = None
    try:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if envelope["ok"]:
            agent_grants.mark_verified_read(db.session, grant)
        agent_grants.record_call(db.session, grant, name, result_class, elapsed_ms, run_ref)
        db.session.commit()
    except AgentAuthError:  # rotated, revoked or ended during the read: nothing is delivered or recorded
        db.session.rollback()
        return _unauthorized()
    except SQLAlchemyError as error:
        db.session.rollback()
        logger.warning("An agent call could not be recorded (%s)", type(error).__name__)
        envelope, result_class = agent_read.error_envelope(ToolError("unavailable", retryable=True)), "unavailable"
        text = None
    if text is None:
        text = json.dumps(envelope, ensure_ascii=True, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}], "structuredContent": envelope,
            "isError": not envelope["ok"]}


def _dispatch(message, grant):

    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _fail(None, -32600, "Invalid Request.", 400)
    id_, method, params = message.get("id"), message.get("method"), message.get("params")
    has_id = "id" in message
    if has_id and (type(id_) not in (int, str)):
        return _fail(None, -32600, "Invalid Request.", 400)
    if not isinstance(method, str):
        # A response from the client: nothing is waiting for one.
        if has_id and ("result" in message or "error" in message):
            return Response(status=202)
        return _fail(id_ if has_id else None, -32600, "Invalid Request.", 400)
    if not has_id:
        return Response(status=202)
    if params is not None and not isinstance(params, dict):
        return _fail(id_, -32602, "Invalid params.")
    if method == "initialize":
        asked = (params or {}).get("protocolVersion")
        version = asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        return _rpc(id_, result={
            "protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return _rpc(id_, result={})
    if method == "tools/list":
        if (params or {}).get("cursor") is not None:
            return _fail(id_, -32602, "Invalid params.")
        return _rpc(id_, result={"tools": agent_read.tool_definitions()})
    if method == "tools/call":
        result = _call(grant, params or {})
        if result is None:
            return _fail(id_, -32602, "Unknown tool or invalid params.")
        if isinstance(result, Response):  # the grant stopped being current during the call
            return result
        return _rpc(id_, result=result)
    return _fail(id_, -32601, "Method not found.")


@agent_grant_required(agent_grants.SCOPE_READ)
def _post(grant):
    version = request.headers.get("MCP-Protocol-Version", ASSUMED_VERSION)
    if version not in SUPPORTED_VERSIONS:
        return json_error("Unsupported MCP protocol version.", 400)
    message, refusal = _body()
    if refusal is not None:
        return refusal
    return _dispatch(message, grant)


@site_bp.route("/mcp", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], strict_slashes=False)
def mcp():
    if not current_app.config.get("AGENT_ACCESS_ENABLED"):
        return json_error("Not found.", 404)
    if _browser_origin_refused():
        return json_error("Cross-origin requests are not allowed.", 403)
    if request.method != "POST":
        response, _ = json_error("Use POST.", 405)
        response.headers["Allow"] = "POST"
        return response, 405
    return make_response(_post())


@site_bp.after_request
def _private(response):
    if request.endpoint == "site.mcp":
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Authorization, Origin"
    return response
