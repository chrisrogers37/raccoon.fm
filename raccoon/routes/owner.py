"""Owner transport. A bearer can never fall back to a browser session or vice versa."""

import logging
from dataclasses import dataclass

from flask import jsonify, make_response, request
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import RequestEntityTooLarge

from raccoon.models.db import db
from raccoon.routes import api_bp, get_db_workspace, no_store
from raccoon.routes.agent_auth import agent_grant_required
from raccoon.routes.owner_input import read_body
from raccoon.routes.proof_scope import read_history
from raccoon.services import agent_grants, agent_read
from raccoon.services.owner.bindings import BINDINGS
from raccoon.services.owner.dispatch import execute

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BrowserRead:
    workspace_id: int
    grant_id: str = "browser"
    generation: int = 0
    scopes: frozenset = agent_grants.SCOPES
    write_enabled: bool = False


_ERRORS = {
    "authentication_required": 401, "scope_denied": 403, "not_found": 404, "invalid_input": 400,
    "invalid_cursor": 400, "review_expired": 410, "rate_limited": 429, "unavailable": 503,
}


def _response(envelope):
    response = jsonify(v=1, **envelope)
    if envelope["ok"]:
        if envelope["data"].get("status") == "accepted":
            response.status_code = 202
    else:
        error = envelope["error"]
        response.status_code = _ERRORS.get(error["code"], 409)
        if error.get("retry_after_s"):
            response.headers["Retry-After"] = str(error["retry_after_s"])
    return response


def _refuse(code):
    db.session.rollback()
    return _response(agent_read.error_envelope(agent_read.ToolError(code, retryable=code in ("unavailable",
                                                                                           "rate_limited"))))


def _arguments():
    if request.args or not request.is_json:
        return None
    try:
        body = read_body()
    except (RequestEntityTooLarge, ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


@agent_grant_required(agent_grants.SCOPE_READ, audience="cli")
def _cli_call(name, *, grant):
    body = _arguments()
    if body is None:
        return _refuse("invalid_input")
    if name in ("status", "logout"):
        if body:
            return _refuse("invalid_input")
        if name == "logout":
            agent_grants.revoke_cli_session(db.session, grant)
            data = {"revoked": True}
        else:
            current = agent_grants.lock_current_grant(db.session, grant)
            data = {
                "workspace_ref": agent_read.make_ref("workspace", grant.workspace_id, grant.workspace_id),
                "grant_ref": current.ref, "write_enabled": current.write_enabled,
                "expires_at": agent_read.utc_text(grant.expires_at),
                "session_expires_at": agent_read.utc_text(current.expires_at),
            }
        db.session.commit()
        return _response({"ok": True, "data": data})
    if name not in agent_read.available_tools(grant):
        return _refuse("scope_denied")
    return _response(execute(grant, name, body))


@no_store
def cli_operation(name):
    if request.headers.get("Origin") or request.headers.get("Cookie"):
        return _refuse("authentication_required")
    try:
        response = make_response(_cli_call(name))
    except agent_grants.AgentAuthError:
        return _refuse("authentication_required")
    except SQLAlchemyError as error:
        logger.warning("Owner command failed (%s)", type(error).__name__)
        return _refuse("unavailable")
    if response.status_code in (401, 403, 429, 503) and "v" not in (response.get_json(silent=True) or {}):
        failure = _refuse({401: "authentication_required", 403: "scope_denied",
                           429: "rate_limited", 503: "unavailable"}[response.status_code])
        if "Retry-After" in response.headers:
            failure.headers["Retry-After"] = response.headers["Retry-After"]
        return failure
    return response


@no_store
def browser_read(name):
    if "Authorization" in request.headers:
        return _refuse("authentication_required")
    workspace = get_db_workspace()
    if workspace is None:
        return _refuse("authentication_required")
    body = _arguments()
    if body is None:
        return _refuse("invalid_input")

    def read(access):
        data, _ = agent_read.run_tool(name, BrowserRead(access.id), body)
        return _response({"ok": True, "data": data})

    try:
        return read_history(workspace.id, read)
    except agent_read.ToolError as error:
        return _response(agent_read.error_envelope(error))
    except SQLAlchemyError as error:
        logger.warning("Owner read failed (%s)", type(error).__name__)
        return _refuse("unavailable")


for _binding in BINDINGS:
    api_bp.add_url_rule("/owner/v1" + _binding.path, defaults={"name": _binding.tool},
                        view_func=cli_operation, methods=["POST"])
    if _binding.tool in agent_read.OWNER_READS:
        api_bp.add_url_rule("/owner/web/v1" + _binding.path, defaults={"name": _binding.tool},
                            view_func=browser_read, methods=["POST"])

for _action in ("status", "logout"):
    api_bp.add_url_rule("/owner/v1/auth/" + _action, defaults={"name": _action},
                        view_func=cli_operation, methods=["POST"])
