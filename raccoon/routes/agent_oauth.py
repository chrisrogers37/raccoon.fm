"""OAuth for agent clients and the CLI: discovery, authorization, consent, decision and token.

Discovery and the token endpoint read no cookie. Authorization, consent and decision belong to the signed-in
owner's browser session, which holds each pending request until it is decided or expires.
Discovery requires a canonical public origin.
"""

import logging
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode

from flask import Response, abort, jsonify, request, session
from oauthlib.oauth2.rfc6749 import errors
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import db
from raccoon.routes import api_bp, get_db_workspace, json_error, no_store, site_bp
from raccoon.routes.agent_auth import INVALID_LIMIT, _hit, _limited
from raccoon.routes.waitlist import public_json
from raccoon.services import agent_grants, agent_oauth

logger = logging.getLogger(__name__)
_REF_KEY = agent_oauth.PENDING_KEY


def _on():
    if not agent_oauth.available():
        abort(404)


@site_bp.get("/.well-known/oauth-protected-resource/mcp")
@no_store
def agent_oauth_resource_metadata():
    _on()
    return jsonify(agent_oauth.protected_resource_metadata())


@site_bp.get("/.well-known/oauth-authorization-server")
@no_store
def agent_oauth_server_metadata():
    _on()
    return jsonify(agent_oauth.authorization_server_metadata())


def _pending(ref):
    """The pending entry for this browser, if it is still within its original lifetime."""
    entry = (session.get(_REF_KEY) or {}).get(ref) if agent_grants.valid_ref(ref) else None
    return entry if entry and entry["expires"] > agent_grants.utcnow().timestamp() else None


def _expired():
    return json_error("This connection request expired. Start it again from your agent.", 404)


def _forget(ref):
    session[_REF_KEY] = {k: v for k, v in (session.get(_REF_KEY) or {}).items() if k != ref}


def _uri(query):
    return f"{agent_oauth.canonical_origin()}/api/agent-oauth/authorize?{query}"


def _validate(query):
    """OAuthLib's verdict on a stored query, plus the S256 and resource checks: the credentials, or an error."""
    info = agent_oauth.server(db.session).validate_authorization_request(_uri(query))[1]
    values = parse_qs(query, keep_blank_values=True)
    client_id = info["client_id"]
    cli = client_id == agent_grants.CLI_CLIENT_ID
    if (values.get("resource") != [agent_oauth.resource_url(client_id)]
            or info.get("code_challenge_method") != "S256" or values.get("code_challenge_method") != ["S256"]
            or (cli and (not info.get("state") or any(len(v) != 1 for v in values.values())))):
        error = errors.InvalidRequestError(
            description="Use S256, state and this client's registered resource.", state=info.get("state"),
        )
        error.redirect_uri = info["redirect_uri"]
        raise error
    return info


def _redirect(url):
    """A 302 with a small JSON body: the API response envelope turns a bodiless redirect into an error."""
    response = jsonify({"redirect_url": url})
    response.status_code = 302
    response.headers["Location"] = url
    return response


def _refusal(error):
    """A client-bound error redirects to the client; a request without a trusted redirect cannot."""
    if isinstance(error, errors.FatalClientError) or not getattr(error, "redirect_uri", None):
        return json_error("This connection request is not valid.", 400)
    return _redirect(error.in_uri(error.redirect_uri))


@api_bp.get("/agent-oauth/authorize")
@no_store
def agent_oauth_authorize():
    _on()
    query = request.query_string.decode("latin-1")
    if len(query) > agent_oauth.MAX_QUERY:
        return json_error("This connection request is not valid.", 400)
    try:
        _validate(query)
    except errors.OAuth2Error as error:
        return _refusal(error)
    except ValueError:  # OAuthLib could not decode the query string.
        return json_error("This connection request is not valid.", 400)
    workspace = get_db_workspace()  # resolving a stale identity can clear the session
    now = agent_grants.utcnow().timestamp()
    pending = {k: v for k, v in (session.get(_REF_KEY) or {}).items() if v["expires"] > now}
    ref = agent_grants._ref()
    pending[ref] = {"query": query, "expires": now + agent_oauth.PENDING_TTL.total_seconds()}
    session[_REF_KEY] = dict(sorted(pending.items(), key=lambda item: item[1]["expires"])[-agent_oauth.MAX_PENDING:])
    return _redirect(
        f"/settings/agent-connections/authorize?request={ref}" if workspace is not None
        else f"/signin?next=agent-{ref}"
    )


def _consent_workspace(ref):
    """The signed-in owner's workspace and the pending request's credentials, or the response to return."""
    workspace = get_db_workspace()
    if workspace is None:
        return None, None, json_error("Please sign in with Google.", 401)
    entry = _pending(ref)
    if entry is None:
        return None, None, _expired()
    try:
        query = entry["query"]
        info = _validate(query)
        if not agent_grants.switch_open(db.session, workspace.id, audience=agent_oauth.audience_for(info["client_id"])):
            return None, None, json_error("Agent access is off for this workspace.", 409)
        expires_at = datetime.fromtimestamp(entry["expires"], timezone.utc)
        return workspace, (query, info, expires_at), None
    except errors.OAuth2Error:
        _forget(ref)
        return None, None, json_error("This connection request is not valid.", 400)


@api_bp.get("/agent-oauth/consent")
@no_store
def agent_oauth_consent():
    _on()
    ref = request.args.get("request")
    workspace, found, error = _consent_workspace(ref)
    if error:
        return error
    _, info, expires_at = found
    try:
        if agent_oauth.decision_recorded(db.session, ref):
            return _expired()
        audience = agent_oauth.audience_for(info["client_id"])
        replaceable = agent_oauth.replaceable(db.session, workspace.id) if audience == agent_grants.MCP else []
    except SQLAlchemyError as error:
        logger.warning("Agent consent read failed (%s)", type(error).__name__)
        return json_error("Agent connections are unavailable. Try again.", 503)
    return jsonify({
        "client_name": agent_oauth.client_name(info["client_id"]),
        "scope": agent_grants.SCOPE_READ,
        "expires_at": expires_at.isoformat(),
        "replaceable": replaceable,
    })


@api_bp.post("/agent-oauth/decision")
@no_store
def agent_oauth_decision():
    _on()
    body = public_json()
    ref, allow, replace_ref = body.get("request"), body.get("allow"), body.get("replace_ref")
    if type(allow) is not bool or (replace_ref is not None and not agent_grants.valid_ref(replace_ref)):
        return json_error("Check the decision.", 400)
    workspace, found, error = _consent_workspace(ref)
    if error:
        return error
    query, info, expires_at = found
    audience = agent_oauth.audience_for(info["client_id"])
    if audience == agent_grants.CLI and body.keys() != {"request", "allow"}:
        return json_error("Check the decision.", 400)
    try:
        if not agent_oauth.lock_open_workspace(db.session, workspace.id, audience=audience):
            db.session.rollback()
            return json_error("Agent access is off for this workspace.", 409)
        now = agent_grants.utcnow()
        if not agent_oauth.claim_decision(db.session, workspace.id, ref, info["client_id"], now, expires_at):
            db.session.rollback()
            return _expired()
        if not allow:
            denied = {"error": "access_denied", **({"state": info["state"]} if info.get("state") else {})}
            redirect_url = f"{info['redirect_uri']}?{urlencode(denied)}"
        else:
            if replace_ref is not None:
                if agent_oauth.replacement_grant(db.session, workspace.id, replace_ref, now) is None:
                    db.session.rollback()
                    return json_error("The selected connection is no longer available. Choose again.", 409)
            elif audience == agent_grants.MCP and not agent_grants.room_for_grant(db.session, workspace.id, now):
                has_replacement = bool(agent_oauth.replaceable(db.session, workspace.id, now))
                db.session.rollback()
                if has_replacement:
                    return json_error("Replace one of the existing connections to continue.", 409)
                return json_error(
                    "This workspace has reached its limit of agent connections. Revoke a token in Agent "
                    "connections, then try again.", 409)
            headers, _, _ = agent_oauth.server(db.session).create_authorization_response(
                _uri(query), scopes=[agent_grants.SCOPE_READ],
                credentials={"agent_workspace_id": workspace.id, "agent_replace_ref": replace_ref},
            )
            redirect_url = headers["Location"]
        db.session.commit()
    except errors.OAuth2Error:
        db.session.rollback()
        return json_error("This connection request is not valid.", 400)
    except SQLAlchemyError as error:
        db.session.rollback()
        logger.warning("Agent consent save failed (%s)", type(error).__name__)
        return json_error("The connection could not be confirmed. Try again.", 503)
    _forget(ref)
    return jsonify({"redirect_url": redirect_url})


@api_bp.post("/agent-oauth/token")
@no_store
def agent_oauth_token():
    """Exchange a code or refresh a token. Public clients; no cookie, session or CSRF token is involved."""
    _on()
    import raccoon

    if not _hit(INVALID_LIMIT, "oauth-token", raccoon._address_key()):
        return _limited()
    form = request.form
    if request.mimetype != "application/x-www-form-urlencoded":
        return _token_response({"error": "invalid_request"}, 400)
    if any(len(values) != 1 for _, values in form.lists()):
        return _token_response({"error": "invalid_request"}, 400)
    client_id = form.get("client_id")
    # Existing MCP clients can omit the resource at token exchange. The CLI must supply it at every exchange.
    if (client_id == agent_grants.CLI_CLIENT_ID or "resource" in form) and (
        form.get("resource") != agent_oauth.resource_url(client_id)
    ):
        return _token_response({"error": "invalid_target"}, 400)
    try:
        headers, body, status = agent_oauth.server(db.session).create_token_response(
            f"{agent_oauth.canonical_origin()}/api/agent-oauth/token", "POST", urlencode(form),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        db.session.commit()  # also keeps a burnt code and a revoked family when the answer is a refusal
    except SQLAlchemyError as error:
        db.session.rollback()
        logger.warning("Agent token exchange failed (%s)", type(error).__name__)
        return _token_response({"error": "temporarily_unavailable"}, 503)
    return _token_response(body, status, headers)


def _token_response(body, status, headers=None):
    response = Response(body if isinstance(body, str) else jsonify(body).get_data(as_text=True), status=status,
                        mimetype="application/json")
    response.headers.update({**(headers or {}), "Cache-Control": "no-store", "Pragma": "no-cache"})
    response.headers["Content-Type"] = "application/json"
    return response
