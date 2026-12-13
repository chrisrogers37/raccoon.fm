"""Bearer authentication for agent requests: the grant context and its request bounds.

``agent_grant_required(scope)`` wraps a view that serves an agent. The view
receives ``grant`` (a ``GrantContext``) as a keyword. It runs only after the
feature is on, the bearer token names a current grant and the grant carries
``scope``. Requests are bounded per grant and per workspace. No Spotify
state is read.

Answers: 404 while the feature is off; 401 with ``WWW-Authenticate: Bearer``
for any credential that does not work, with one message whatever the reason;
403 for a valid grant without the scope; 429 past a bound; 503 when the
database cannot answer.
"""

import functools
import logging

from flask import current_app, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from shuffify.models.db import db
from shuffify.routes import json_error
from shuffify.services import agent_grants, agent_oauth
from shuffify.services.agent_grants import AgentAuthError

logger = logging.getLogger(__name__)
GRANT_LIMIT = "60/minute"
WORKSPACE_LIMIT = "120/minute"
INVALID_LIMIT = "30/minute"


def _hit(spec, *identifiers):
    """Spend one request of a fixed-window bound. True while it is within the bound.

    Without a limiter (development only; production refuses to boot without
    one) there is no bound.
    """
    from limits import parse

    import shuffify

    limiter = shuffify._limiter
    if limiter is None:
        return True
    return limiter.limiter.hit(parse(spec), "agent", *identifiers)


def _unauthorized():
    response = jsonify({
        "success": False, "category": "error", "error": "Invalid credentials.", "error_code": "unauthorized",
    })
    response.status_code = 401
    response.headers["WWW-Authenticate"] = agent_oauth.www_authenticate()
    response.headers["Cache-Control"] = "no-store"
    return response


def _limited():
    response, status = json_error("Too many requests. Try again later.", 429)
    response.headers["Retry-After"] = "60"
    return response, status


def agent_grant_required(scope):
    """Decorate a view that needs an agent grant carrying ``scope``."""

    def decorate(view):
        @functools.wraps(view)
        def authorized(*args, **kwargs):
            if not current_app.config.get("AGENT_ACCESS_ENABLED"):
                return json_error("Not found.", 404)
            try:
                try:
                    grant = agent_grants.authenticate(db.session, request.headers.get("Authorization"))
                except AgentAuthError:
                    import shuffify

                    if not _hit(INVALID_LIMIT, "invalid", shuffify._address_key()):
                        return _limited()
                    return _unauthorized()
                if not _hit(GRANT_LIMIT, "grant", grant.grant_ref) or not _hit(
                    WORKSPACE_LIMIT, "workspace", str(grant.workspace_id),
                ):
                    return _limited()
                try:
                    grant.require(scope)
                except AgentAuthError:
                    return json_error("This credential does not allow this request.", 403)
                agent_grants.touch(db.session, grant)
                db.session.commit()
            except SQLAlchemyError as error:
                db.session.rollback()
                logger.warning("Agent authentication could not reach the database (%s)", type(error).__name__)
                return json_error("Agent access is unavailable. Try again.", 503)
            return view(*args, grant=grant, **kwargs)

        return authorized

    return decorate
