"""Read an owner-only settings handoff. Opening it performs no account or provider change."""

from flask import request
from sqlalchemy.exc import SQLAlchemyError

from shuffify.models.db import db
from shuffify.routes import api_bp, get_db_workspace, json_error, json_success, no_store
from shuffify.routes.agent_oauth import _pending
from shuffify.routes.proof_scope import proof_read_scope_changed, proof_read_scope_error
from shuffify.routes.waitlist import public_json
from shuffify.services import agent_oauth
from shuffify.services.owner import continuations


@api_bp.post("/owner/web/v1/continuations/resolve")
@no_store
def resolve_owner_continuation():
    if "Authorization" in request.headers:
        return json_error("Open this review in your signed-in browser.", 401)
    workspace = get_db_workspace()
    if workspace is None:
        return json_error("Sign in to review this request.", 401)
    if proof_read_scope_changed(workspace):
        return proof_read_scope_error()
    body = public_json()
    try:
        review = continuations.resolve(workspace, body["instruction"]) if body.keys() == {"instruction"} else None
        if review is not None and review["command"] == "connection consent":
            ref = review["options"]["request_ref"]
            if not _pending(ref) or agent_oauth.decision_recorded(db.session, ref):
                review = None
    except SQLAlchemyError:
        db.session.rollback()
        return json_error("Settings are unavailable. Try again later.", 503)
    if review is None:
        return json_error("This review is unavailable. Start again from the original connection.", 404)
    return json_success("Review ready.", review=review)
