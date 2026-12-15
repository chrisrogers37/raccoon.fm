"""Seal a short-lived instruction for Settings. Only the owner's browser can open it.

A handoff is navigation, never authorization. Existing first-party forms still own
all consent, CSRF checks, revision checks and changes. It cannot be applied as a
preview. Opaque fragments keep instructions out of access logs and referrers.
"""

import json
import secrets
from datetime import datetime, timedelta

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from shuffify.models.agent_grant import AgentGrant
from shuffify.models.db import db
from shuffify.schemas.owner import continuations as schema
from shuffify.services import agent_grants, signed_digest
from shuffify.services.live_review_bindings import fingerprint

LIFETIME = timedelta(minutes=10)
_PURPOSE = "raccoon.owner.settings-navigation.v1"
_FORMS = {}


def operations(operation):
    return tuple(
        operation(command, "/" + command.replace(" ", "/"), tool, "continuations", model, description,
                  schema.OwnerReview)
        for command, (tool, model, description) in _FORMS.items()
    )


def _form(command, tool, model, description):
    _FORMS[command] = (tool, model, description + " Only the owner can finish this in Raccoon.")

    def review(context, args):
        from shuffify.services.agent_read import ToolError
        from shuffify.services.owner.routines import parse

        request = parse(model, args)
        if isinstance(request, schema.ConnectionCreate) and request.label is not None:
            try:
                request = request.model_copy(update={"label": agent_grants.clean_label(request.label)})
            except agent_grants.AgentInputInvalid:
                raise ToolError("invalid_input") from None
        return _issue(context, command, request.model_dump(exclude_none=True))

    return review


manage_email_recipient = _form(
    "email recipient", "manage_email_recipient", schema.RecipientRequest,
    "Open recipient settings privately. Never ask for an address or verification code.",
)
start_spotify_setup = _form(
    "spotify setup", "start_spotify_setup", schema.EmptyRequest,
    "Open Spotify app setup. Enter the dashboard address privately.",
)
start_spotify_connect = _form(
    "spotify connect", "start_spotify_connect", schema.SpotifyIntent,
    "Open the Spotify connection or repair controls. Provider consent is separate.",
)
start_spotify_disconnect = _form(
    "spotify disconnect", "start_spotify_disconnect", schema.EmptyRequest,
    "Review withdrawal and deletion of saved Spotify data. No account is disconnected by this call.",
)
start_account_change = _form(
    "account change", "start_account_change", schema.AccountChange,
    "Review closure. To undo closure, sign in directly to Settings before the deadline. "
    "Closure revokes all connections.",
)
manage_connections = _form(
    "connection list", "manage_connections", schema.EmptyRequest,
    "Inspect grants, access limits and CLI sessions privately. Use get_account_status for this connection.",
)
manage_connection_access = _form(
    "connection set", "manage_connection_access", schema.ConnectionAccess,
    "Review the workspace agent switch. Turning it off revokes all agent connections.",
)
manage_connection_create = _form(
    "connection create", "manage_connection_create", schema.ConnectionCreate,
    "Open manual connection setup. The owner keeps any issued token private.",
)
manage_connection_rotate = _form(
    "connection rotate", "manage_connection_rotate", schema.ConnectionRotate,
    "Review replacing one manual connection. The old token stops working. Check the replacement privately in Settings.",
)
manage_connection_write = _form(
    "connection write", "manage_connection_write", schema.ConnectionPermission,
    "Review confirmed-change permission for an exact connection. This tool cannot grant access.",
)
manage_connection_revoke = _form(
    "connection revoke", "manage_connection_revoke", schema.SelectedConnection,
    "Review withdrawing a connection. Revocation ends its ability to check status.",
)
manage_connection_history = _form(
    "connection history", "manage_connection_history", schema.ConnectionHistory,
    "Open private agent history including retained run links. Tool inputs stay private.",
)
manage_connection_consent = _form(
    "connection consent", "manage_connection_consent", schema.ConnectionConsent,
    "Return to a pending authorization in its original browser. Never supply a code or token.",
)


def _cipher():
    return AESGCM(signed_digest.key(_PURPOSE))


def _target(workspace_id, options):
    if "grant_ref" in options:
        return db.session.scalar(select(AgentGrant).where(
            AgentGrant.workspace_id == workspace_id, AgentGrant.ref == options["grant_ref"],
        ).execution_options(populate_existing=True))
    return None


def _stamp(grant):
    # Keep the same ciphertext length for a missing, foreign or existing target.
    return fingerprint([grant.id, grant.generation, grant.write_version, grant.state,
                        grant.expires_at.isoformat(), grant.audience] if grant is not None else [])


def _issue(context, command, options):
    from shuffify.services import agent_read

    current = agent_grants.lock_current_grant(db.session, context)
    workspace = context.workspace_id
    workspace_ref = agent_read.make_ref("workspace", workspace, workspace)
    if command == "account change" and options["action"] == "restore":
        # Closure revokes all grants. A review tied to the original grant could never survive it.
        return schema.OwnerReview(
            status="owner_review_required", action="account.change.restore", changes_applied=False, expires_at=None,
            workspace_ref=workspace_ref, web_url=agent_read.web_url("/settings"), check_status_with="owner_only",
        ).model_dump()
    url = agent_read.web_url("/settings#owner-review=")
    expires = min(context.expires_at, current.expires_at, agent_grants.utcnow() + LIFETIME)
    details = {
        "command": command, "options": options, "workspace": workspace, "expires": expires.isoformat(),
        "actor": current.ref, "source": _stamp(current), "target": _stamp(_target(workspace, options)),
    }
    nonce = secrets.token_bytes(12)
    payload = json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode()
    value = _cipher().encrypt(nonce, payload, url.encode())
    check = "get_activity_email" if command == "email recipient" else "get_account_status"
    if command == "account change" or (
        command.startswith("connection ") and (command != "connection write" or options["grant_ref"] != current.ref)
    ):
        check = "owner_only"
    action = command.replace(" ", ".")
    for key in ("action", "intent", "enabled"):
        if key in options:
            action += "." + (("enable" if options[key] else "disable") if key == "enabled" else options[key])
    return schema.OwnerReview(
        status="owner_review_required", action=action, changes_applied=False, expires_at=agent_read.utc_text(expires),
        workspace_ref=workspace_ref,
        web_url=url + agent_read._b64(nonce + value), check_status_with=check,
    ).model_dump()


def resolve(workspace, instruction):
    """Revalidate both ends of the handoff. A miss is indistinguishable from a revoked or stale request."""
    from shuffify.services import agent_read

    if not isinstance(instruction, str) or not 32 <= len(instruction) <= 2048:
        return None
    try:
        raw = agent_read._unb64(instruction)
        link = agent_read.web_url("/settings#owner-review=")
        details = json.loads(_cipher().decrypt(raw[:12], raw[12:], link.encode()))
        expires = datetime.fromisoformat(details["expires"])
    except (ValueError, InvalidTag, agent_read.ToolError):
        return None
    if workspace.id != details["workspace"] or not workspace.user.is_active or expires <= agent_grants.utcnow():
        return None
    actor = _target(workspace.id, {"grant_ref": details["actor"]})
    if actor is None or actor.state != "active" or _stamp(actor) != details["source"]:
        return None
    context = agent_grants.GrantContext(
        grant_id=actor.id, grant_ref=actor.ref, workspace_id=workspace.id, audience=actor.audience,
        scopes=frozenset({actor.scope}), generation=actor.generation, token_class=actor.token_class, expires_at=expires,
    )
    try:
        current = agent_grants.lock_current_grant(db.session, context)
    except agent_grants.AgentAuthError:
        return None
    command, options = details["command"], details["options"]
    if command not in _FORMS or _stamp(current) != details["source"]:
        return None
    target = _target(workspace.id, options)
    if "grant_ref" in options:
        if (target is None or _stamp(target) != details["target"]
                or agent_grants.state_of(target) != "active"
                or (command == "connection rotate" and target.token_class != "manual")):
            return None
    return {
        "command": command, "options": options, "audience": target.audience if target is not None else None,
        "source": actor.audience, "expires_at": agent_read.utc_text(expires),
    }
