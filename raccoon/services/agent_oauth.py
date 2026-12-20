"""OAuth for known public clients with authorization code, PKCE and rotating refresh.

OAuthLib validates the protocol; ``Validator`` is its storage side. Nothing is stored for a pending request but
its query string, kept in the browser's session until the owner decides. An approval stores a keyed digest of
a five-minute code. The grant exists only once the code is exchanged, and exchange and refresh prove the
account, workspace and owner's switch again under the lifecycle lock.

An access token is a normal agent credential (15 minutes) on a grant that lasts 30 days from consent. A refresh
token is single-use: presenting a used one, or a used code, revokes the grant it led to.
"""

import re
import secrets
from datetime import timedelta
from types import SimpleNamespace

from oauthlib.oauth2 import RequestValidator, WebApplicationServer
from sqlalchemy import select, update

from raccoon.models.agent_grant import AgentGrant
from raccoon.models.agent_oauth import AgentOAuthArtifact
from raccoon.services import agent_grants
from raccoon.services.agent_grants import CLI, CLI_CLIENT_ID, MCP, SCOPE_READ, AgentAccessConflict, AgentGrantNotFound
from raccoon.services.agent_read import make_ref
from raccoon.services.agent_read import public_origin as canonical_origin

PENDING_KEY = "agent_oauth_requests"
PENDING_TTL = timedelta(minutes=10)
MAX_PENDING = 5
MAX_QUERY = 2048
CODE_TTL = timedelta(minutes=5)
ACCESS_TTL = timedelta(minutes=15)
GRANT_TTL = timedelta(days=30)
REFRESH_PREFIX = "sfr1_"
_PORT = r"([1-9][0-9]{0,4})"
# The Claude account connector returns through Claude's service. Local clients listen on this computer.
# Keep the public client metadata pinned here. Never fetch a client-supplied URL.
_CLAUDE_HOSTED_ID = "https://claude.ai/oauth/mcp-oauth-client-metadata"
_CLAUDE_HOSTED_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
# The pre-cutover web app uses the CLI label to select its consent flow.
_LOOPBACK_CLIENTS = (
    ("Raccoon CLI", re.compile(re.escape(CLI_CLIENT_ID)), re.compile(rf"http://127\.0\.0\.1:{_PORT}/callback")),
    ("Claude Code", re.compile(r"https://claude\.ai/oauth/claude-code-client-metadata"),
     re.compile(rf"http://(?:localhost|127\.0\.0\.1):{_PORT}/callback")),
    ("Codex", re.compile(r"https://chatgpt\.com/oauth/codex/([A-Za-z0-9_-]{12})/client\.json"),
     re.compile(rf"http://127\.0\.0\.1:{_PORT}/callback/([A-Za-z0-9_-]{{12}})")),
)


def available():
    """Browser authorization requires a canonical public resource URL."""
    return bool(canonical_origin())


def audience_for(client_id):
    """The registered client determines the resource. A request cannot choose a different one."""
    return CLI if client_id == CLI_CLIENT_ID else MCP


def resource_url(client_id=None):
    origin = canonical_origin()
    path = "/api/owner/v1" if audience_for(client_id) == CLI else "/mcp"
    return origin + path if origin else None


def client_name(client_id, redirect_uri=None):
    """The fixed label of a known client (and, when given, its exact redirect URI), else None."""
    if client_id == _CLAUDE_HOSTED_ID:
        return "Claude" if redirect_uri in (None, _CLAUDE_HOSTED_CALLBACK) else None
    for name, id_pattern, redirect_pattern in _LOOPBACK_CLIENTS:
        identity = id_pattern.fullmatch(client_id or "")
        if identity is None:
            continue
        if redirect_uri is None:
            return name
        target = redirect_pattern.fullmatch(redirect_uri)
        if target and int(target[1]) <= 65535 and (len(identity.groups()) == 0 or target[2] == identity[1]):
            return name
    return None


def protected_resource_metadata():
    return {
        "resource": resource_url(), "authorization_servers": [canonical_origin()],
        "scopes_supported": [SCOPE_READ], "bearer_methods_supported": ["header"],
    }


def authorization_server_metadata():
    origin = canonical_origin()
    return {
        "issuer": origin,
        "authorization_endpoint": origin + "/api/agent-oauth/authorize",
        "token_endpoint": origin + "/api/agent-oauth/token",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": [SCOPE_READ],
        "client_id_metadata_document_supported": True,
    }


def www_authenticate():
    """The ``WWW-Authenticate`` value for a refused bearer request."""
    if not available():
        return "Bearer"
    return (f'Bearer resource_metadata="{canonical_origin()}/.well-known/oauth-protected-resource/mcp", '
            f'scope="{SCOPE_READ}"')


def _digest(secret):
    return agent_grants.digest_of(secret)


def _find(storage, kind, secret):
    return storage.scalar(select(AgentOAuthArtifact).where(
        AgentOAuthArtifact.kind == kind, AgentOAuthArtifact.digest == _digest(secret),
    ).execution_options(populate_existing=True))


def _decision_digest(ref):
    return _digest(f"decision:{ref}")


def decision_recorded(storage, ref):
    return storage.scalar(select(AgentOAuthArtifact.id).where(
        AgentOAuthArtifact.kind == "decision", AgentOAuthArtifact.digest == _decision_digest(ref),
    )) is not None


def claim_decision(storage, workspace_id, ref, client_id, now, expires_at):
    """Consume one pending request in the caller's transaction under the lifecycle lock."""
    from sqlalchemy.dialects import postgresql, sqlite

    if expires_at <= now:
        return False
    insert = postgresql.insert if storage.get_bind().dialect.name == "postgresql" else sqlite.insert
    claimed = storage.execute(insert(AgentOAuthArtifact.__table__).values(
        kind="decision", digest=_decision_digest(ref), workspace_id=workspace_id, client_id=client_id,
        created_at=now, expires_at=expires_at,
    ).on_conflict_do_nothing(index_elements=["digest"])).rowcount
    # Maintenance can remove an expired marker while this insert is waiting on its digest.
    return claimed == 1 and agent_grants.utcnow() < expires_at


def lock_open_workspace(storage, workspace_id, *, audience=MCP):
    """Take the lifecycle lock, then recheck the account and any required switch."""
    try:
        agent_grants.lock_workspace(storage, workspace_id)
    except AgentAccessConflict:
        return False
    return agent_grants.switch_open(storage, workspace_id, audience=audience)


def replacement_grant(storage, workspace_id, ref, now):
    """Return the selected live OAuth grant under the workspace lifecycle lock, if it still exists."""
    try:
        grant = agent_grants._owned_grant(storage, workspace_id, ref)
    except AgentGrantNotFound:
        return None
    if grant.token_class == agent_grants.OAUTH_CLASS and agent_grants.state_of(grant, now) == "active":
        return grant
    return None


def _new_access(storage, grant, token, client_id, now):
    agent_grants.replace_credential(storage, grant, token["access_token"], now, now + ACCESS_TTL)
    storage.add(AgentOAuthArtifact(
        kind="refresh", digest=_digest(token["refresh_token"]), workspace_id=grant.workspace_id, grant_id=grant.id,
        client_id=client_id, created_at=now, expires_at=grant.expires_at,
    ))


class Validator(RequestValidator):
    """OAuthLib's storage side. Each method that touches the database runs in the caller's transaction."""

    def __init__(self, storage):
        self.storage = storage

    # --- client and request -----------------------------------------------------------------------
    def validate_client_id(self, client_id, request, *args, **kwargs):
        return client_name(client_id) is not None

    def authenticate_client_id(self, client_id, request, *args, **kwargs):
        request.client = SimpleNamespace(client_id=client_id)
        return client_name(client_id) is not None

    def client_authentication_required(self, request, *args, **kwargs):
        return False  # public clients: no secret exists

    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        return client_name(client_id, redirect_uri) is not None

    def get_default_redirect_uri(self, client_id, request, *args, **kwargs):
        return None

    def validate_response_type(self, client_id, response_type, client, request, *args, **kwargs):
        return response_type == "code"

    def validate_grant_type(self, client_id, grant_type, client, request, *args, **kwargs):
        return grant_type in ("authorization_code", "refresh_token")

    def get_default_scopes(self, client_id, request, *args, **kwargs):
        return [SCOPE_READ]

    def validate_scopes(self, client_id, scopes, client, request, *args, **kwargs):
        return list(scopes) == [SCOPE_READ]

    def get_original_scopes(self, refresh_token, request, *args, **kwargs):
        return [SCOPE_READ]

    def is_pkce_required(self, client_id, request):
        return True

    def get_code_challenge(self, code, request):
        return request.agent_code.challenge

    def get_code_challenge_method(self, code, request):
        return "S256"

    def rotate_refresh_token(self, request):
        return True

    # --- authorization code ----------------------------------------------------------------------
    def save_authorization_code(self, client_id, code, request, *args, **kwargs):
        now = agent_grants.utcnow()
        self.storage.add(AgentOAuthArtifact(
            kind="code", digest=_digest(code["code"]), workspace_id=request.agent_workspace_id,
            client_id=client_id, redirect_uri=request.redirect_uri, challenge=request.code_challenge,
            replace_ref=request.agent_replace_ref, created_at=now, expires_at=now + CODE_TTL,
        ))

    def validate_code(self, client_id, code, client, request, *args, **kwargs):
        row = _find(self.storage, "code", code)
        if row is None or row.client_id != client_id:
            return False
        audience = audience_for(client_id)
        if not lock_open_workspace(self.storage, row.workspace_id, audience=audience):
            return False
        row = _find(self.storage, "code", code)
        if row is None:
            return False
        now = agent_grants.utcnow()
        if row.used_at is not None:  # replay: whatever the first exchange issued ends with it
            grant = self.storage.get(AgentGrant, row.grant_id) if row.grant_id else None
            if grant is not None:
                agent_grants.end_grant(self.storage, grant, "reuse", now)
            return False
        if row.expires_at <= now:
            return False
        replaced = None
        if row.replace_ref:
            if audience != MCP:
                return False  # Never exchange an old CLI replacement request.
            replaced = replacement_grant(self.storage, row.workspace_id, row.replace_ref, now)
            if replaced is None:
                return False
        if audience == MCP and not agent_grants.room_for_grant(self.storage, row.workspace_id, now, replacing=replaced):
            return False
        claimed = self.storage.execute(update(AgentOAuthArtifact).where(
            AgentOAuthArtifact.id == row.id, AgentOAuthArtifact.used_at.is_(None),
        ).values(used_at=now)).rowcount
        if claimed != 1:
            return False
        request.agent_code, request.agent_replaced, request.scopes = row, replaced, [SCOPE_READ]
        return True

    def confirm_redirect_uri(self, client_id, code, redirect_uri, client, request, *args, **kwargs):
        return secrets.compare_digest(request.agent_code.redirect_uri, redirect_uri)

    def invalidate_authorization_code(self, client_id, code, request, *args, **kwargs):
        pass  # claimed in validate_code, before anything was issued

    # --- refresh token ---------------------------------------------------------------------------
    def validate_refresh_token(self, refresh_token, client, request, *args, **kwargs):
        row = _find(self.storage, "refresh", refresh_token)
        if row is None or row.client_id != client.client_id or row.grant_id is None:
            return False
        audience = audience_for(client.client_id)
        if not lock_open_workspace(self.storage, row.workspace_id, audience=audience):
            return False
        row = _find(self.storage, "refresh", refresh_token)
        if row is None:
            return False
        grant = self.storage.get(AgentGrant, row.grant_id, populate_existing=True)
        if grant is None or grant.audience != audience or grant.workspace_id != row.workspace_id:
            return False
        now = agent_grants.utcnow()
        if row.used_at is not None:
            agent_grants.end_grant(self.storage, grant, "reuse", now)
            return False
        if row.expires_at <= now or agent_grants.state_of(grant, now) != "active":
            return False
        request.agent_grant, request.agent_refresh = grant, row
        return True

    # --- tokens ----------------------------------------------------------------------------------
    def save_token(self, token, request, *args, **kwargs):
        now = agent_grants.utcnow()
        if request.grant_type == "authorization_code":
            code = request.agent_code
            if request.agent_replaced is not None:
                agent_grants.end_grant(self.storage, request.agent_replaced, "replaced", now)
            grant = AgentGrant(
                ref=agent_grants._ref(), workspace_id=code.workspace_id, label=client_name(request.client_id),
                audience=audience_for(code.client_id),
                scope=SCOPE_READ, token_class=agent_grants.OAUTH_CLASS, state="active", generation=1,
                created_at=now, expires_at=now + GRANT_TTL,
            )
            self.storage.add(grant)
            self.storage.flush()
            code.grant_id = grant.id
            agent_grants._event(self.storage, grant.workspace_id, "grant_created", grant.ref, now,
                                audience=grant.audience)
        else:
            grant = request.agent_grant
            request.agent_refresh.used_at = now
            # Fence reads authenticated with the previous credential, keeping any recorded first read.
            grant.generation += 1
        _new_access(self.storage, grant, token, request.client_id, now)
        if grant.audience == CLI:
            token["workspace_ref"] = make_ref("workspace", grant.workspace_id, grant.workspace_id)
            token["grant_ref"] = grant.ref
        self.storage.flush()


def _expires_in(request):
    """Seconds the new access token lasts: 15 minutes, or what is left of a refreshed grant if shorter."""
    grant = getattr(request, "agent_grant", None)
    seconds = ACCESS_TTL.total_seconds()
    if grant is not None:
        seconds = min(seconds, (grant.expires_at - agent_grants.utcnow()).total_seconds())
    return max(1, int(seconds))


def server(storage):
    return WebApplicationServer(
        Validator(storage), token_generator=lambda request: agent_grants.new_token(audience_for(request.client_id)),
        token_expires_in=_expires_in,
        refresh_token_generator=lambda request: REFRESH_PREFIX + secrets.token_urlsafe(agent_grants.TOKEN_BYTES),
    )


def replaceable(storage, workspace_id, now=None):
    """The workspace's active OAuth grants an owner may replace when reconnecting."""
    now = now or agent_grants.utcnow()
    grants = storage.scalars(select(AgentGrant).where(
        AgentGrant.workspace_id == workspace_id, AgentGrant.state == "active", AgentGrant.audience == MCP,
        AgentGrant.token_class == agent_grants.OAUTH_CLASS, AgentGrant.expires_at > now,
    ).order_by(AgentGrant.id.desc())).all()
    return [{
        "ref": g.ref,
        "label": f"{g.label} (connected {g.created_at:%b} {g.created_at.day}, {g.created_at:%H:%M} UTC, "
                 f"ref {g.ref[:6]})",
    } for g in grants]
