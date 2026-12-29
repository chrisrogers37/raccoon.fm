"""Talk with the raccoon. Browser session only, and only for the people the settings name."""

import logging
import select
import socket

from flask import abort, make_response, request
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import RequestEntityTooLarge

from raccoon.error_handlers import json_error_response
from raccoon.models.db import db
from raccoon.routes import api_bp, get_db_workspace, json_error, json_success, no_store
from raccoon.routes.agent_connections import mutate
from raccoon.routes.owner_input import read_body
from raccoon.schemas.chat_requests import MAX_BODY, ChatDecision, ChatRequest
from raccoon.services import agent_grants, chat
from raccoon.services.agent_grants import AgentAuthError
from raccoon.services.agent_read import ToolError
from raccoon.services.chat_model import ModelUnavailable

logger = logging.getLogger(__name__)

# Why a change did not start. Without a line of its own, a reason counts as "review_changed".
NOT_STARTED = {
    "review_changed": "This isn't up to date any more. Ask me again.",
    "review_expired": "This is too old. Ask me again.",
    "playlist_busy": "Something else is still running on this playlist. Ask me again when it's done.",
    "workspace_paused": "All work is paused. Resume it in Settings, then ask me again.",
    "check_playlist": "Something on this playlist needs a look first. "
                      "Open it in the Workshop, then open Playlist tools and select Review playlist hold.",
    "switched_off": "You've turned off that I look into your account. You can change that in Settings.",
    "not_connected": "Spotify isn't connected right now, so I changed nothing. Look in Settings, then ask me again.",
    "not_started": "That didn't work, and nothing was changed. Ask me again in a moment.",
}


def _read(schema):
    """The request within its limits, or None."""
    if not request.is_json:
        return None
    try:
        return schema.model_validate(read_body(MAX_BODY))
    except (RequestEntityTooLarge, ValueError, RecursionError):
        return None


def _person():
    """The signed-in person's workspace and setup, or 401. Without the raccoon there is no such path."""
    workspace = get_db_workspace()
    if workspace is None:
        abort(make_response(*json_error("Please sign in with Google.", 401)))
    setup = chat.setup_for(workspace.user)
    if setup is None:
        abort(404)
    return workspace, setup


@api_bp.get("/chat/access")
@no_store
def chat_access():
    workspace, _ = _person()
    return json_success("Settings loaded.", **agent_grants.raccoon_view(db.session, workspace.id))


@api_bp.post("/chat/access")
@no_store
def set_chat_access():
    """Allow the raccoon to look things up, or end it."""
    _person()

    def change(workspace, body):
        if body.keys() != {"allowed"}:
            raise agent_grants.AgentInputInvalid()
        agent_grants.allow_raccoon(db.session, workspace.user_id, workspace.id, body["allowed"])
        return agent_grants.raccoon_view(db.session, workspace.id)

    return mutate(
        change, "Saved.", invalid_message="Choose whether the raccoon may look things up.",
        check="Reload Settings to see what is saved.",
    )


def _still_there():
    """Whether the browser is still connected. Where the server can't tell, it counts as there."""
    connection = request.environ.get("gunicorn.socket")
    if connection is None:
        return True
    try:
        readable, _, _ = select.select([connection], [], [], 0)
        return not readable or connection.recv(1, socket.MSG_PEEK) != b""
    except (OSError, ValueError):
        return False


@api_bp.post("/chat")
@no_store
def chat_message():
    workspace, setup = _person()
    said = _read(ChatRequest)
    if said is None:
        return json_error_response("That was too much for me. Try a shorter message.", 400, error_code="invalid_input")
    try:
        answer = chat.reply(setup, workspace, said, _still_there)
    except (ModelUnavailable, SQLAlchemyError) as error:
        if isinstance(error, SQLAlchemyError):
            logger.warning("Chat answer failed (%s)", type(error).__name__)
        return json_error_response(
            "I can't think right now. Try again in a minute.", 503, error_code="chat_unavailable", retryable=True,
        )
    return json_success("The raccoon answered.", **answer)


def _not_started(code):
    return json_error_response(
        NOT_STARTED.get(code, NOT_STARTED["review_changed"]), 409,
        error_code="review_expired" if code == "review_expired" else "review_changed",
    )


def _decide(start):
    workspace, _ = _person()
    decision = _read(ChatDecision)
    if decision is None:
        return json_error_response("Name one prepared change.", 400, error_code="invalid_input")
    unclear = "I can't tell whether that went through. Look in Activity before you ask me again."
    try:
        envelope = chat.decide(workspace, decision.ref, start)
    except AgentAuthError:
        return _not_started("switched_off")
    except ToolError as error:
        return _not_started(error.code)
    except SQLAlchemyError as error:
        db.session.rollback()
        logger.warning("Chat decision failed (%s)", type(error).__name__)
        return json_error_response(unclear, 503, error_code="unavailable")
    if envelope["ok"]:
        return json_success("Done.", **chat.outcome(envelope["data"]))
    error = envelope["error"]
    if error["code"] == "unavailable":
        return json_error_response(unclear, 503, error_code="unavailable")
    if error["code"] == "rate_limited":
        # Refused before anything was queued.
        response, status = json_error_response(
            "That was a lot at once. Try again in a moment.", 429, error_code="rate_limited", retryable=True,
        )
        response.headers["Retry-After"] = str(error.get("retry_after_s", 60))
        return response, status
    return _not_started(error["code"])


@api_bp.post("/chat/confirm")
@no_store
def chat_confirm():
    """The person's click on a prepared change. The language model has no way to it."""
    return _decide(start=True)


@api_bp.post("/chat/cancel")
@no_store
def chat_cancel():
    return _decide(start=False)
