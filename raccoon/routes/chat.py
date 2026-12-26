"""Talk with the raccoon. Browser session only, and only for the people the settings name."""

from flask import abort, request
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import RequestEntityTooLarge

from raccoon.error_handlers import json_error_response
from raccoon.routes import api_bp, get_db_workspace, json_error, json_success, no_store
from raccoon.routes.owner_input import read_body
from raccoon.schemas.chat_requests import MAX_BODY, ChatRequest
from raccoon.services import chat
from raccoon.services.chat_model import ModelUnavailable


def _read():
    """The request within its limits, or None."""
    if not request.is_json:
        return None
    try:
        return ChatRequest.model_validate(read_body(MAX_BODY))
    except (RequestEntityTooLarge, ValueError, RecursionError):
        return None


@api_bp.post("/chat")
@no_store
def chat_message():
    workspace = get_db_workspace()
    if workspace is None:
        return json_error("Please sign in with Google.", 401)
    setup = chat.setup_for(workspace.user)
    if setup is None:
        abort(404)
    said = _read()
    if said is None:
        return json_error_response("That was too much for me. Try a shorter message.", 400, error_code="invalid_input")
    try:
        messages = [(message.sender, message.text) for message in said.messages]
        answer = chat.reply(setup, workspace.id, messages, said.time_zone)
    except (ModelUnavailable, SQLAlchemyError):
        return json_error_response(
            "I can't think right now. Try again in a minute.", 503, error_code="chat_unavailable", retryable=True,
        )
    return json_success("The raccoon answered.", **answer, choices=None, review=None)
