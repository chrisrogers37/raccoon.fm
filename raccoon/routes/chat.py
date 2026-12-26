"""Talk with the raccoon. Browser session only, and only for the people the settings name."""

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
from raccoon.schemas.chat_requests import MAX_BODY, ChatRequest
from raccoon.services import agent_grants, chat
from raccoon.services.chat_model import ModelUnavailable


def _read():
    """The request within its limits, or None."""
    if not request.is_json:
        return None
    try:
        return ChatRequest.model_validate(read_body(MAX_BODY))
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
    said = _read()
    if said is None:
        return json_error_response("That was too much for me. Try a shorter message.", 400, error_code="invalid_input")
    try:
        answer = chat.reply(setup, workspace, said, _still_there)
    except (ModelUnavailable, SQLAlchemyError):
        return json_error_response(
            "I can't think right now. Try again in a minute.", 503, error_code="chat_unavailable", retryable=True,
        )
    return json_success("The raccoon answered.", **answer, review=None)
