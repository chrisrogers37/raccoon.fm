"""Workspace agent grants: owner lifecycle, bearer authentication and sanitized history.

A grant belongs to one workspace and carries one scope (only ``workspace:read``
exists). The owner can separately allow confirmed changes on a connection.
A manual grant's bearer token is 32 random bytes shown once. Only its
HMAC digest under a key derived from ``SECRET_KEY`` is stored, so there is no
value to read back or decrypt. A credential is current only while its
generation is the grant's, so rotation and revocation end the earlier token in
the same transaction that makes the new one visible.

Grants do not depend on Spotify. Spotify disconnect, withdrawal and workspace
pause leave them alone. Account closure revokes them and turns the switch off,
and a restored account starts with none.

Lock order is account, then workspace, as in ``account_closure``.
"""

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, func, not_, select, update

from raccoon.models.agent_grant import AgentCredential, AgentGrant, AgentHistory, AgentWorkspaceAccess
from raccoon.models.agent_oauth import AgentOAuthArtifact
from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import User, Workspace
from raccoon.services import signed_digest
from raccoon.services.base import begin_sqlite_write, lock_workspace_inventory

SCOPE_READ = "workspace:read"
SCOPES = frozenset({SCOPE_READ})
TOKEN_CLASS = "manual"
OAUTH_CLASS = "oauth"
MCP = "mcp"
CLI = "cli"
RACCOON = "raccoon"
CLI_CLIENT_ID = "raccoon-cli"
TOKEN_PREFIX = "sfa1_"
CLI_TOKEN_PREFIX = "sfc1_"
TOKEN_BYTES = 32
DIGEST_PURPOSE = "shuffify.agent.token.v1"
DEFAULT_LIFETIME_DAYS = 30
MAX_LIFETIME_DAYS = 90
MAX_ACTIVE_GRANTS = 5
HISTORY_RETENTION = timedelta(days=90)
LAST_USED_GRANULARITY = timedelta(minutes=1)
MAX_LABEL = 40
WRITE_ERRORS = (
    "review_changed", "review_expired", "pin_unresolved", "missing_date", "playlist_busy", "too_many_moves",
    "unsupported_order", "empty_snapshot", "check_playlist", "ambiguous_copy", "setup_prerequisites",
    "unsupported_change", "existing_routine", "routine_graph_linked", "workspace_paused",
)
RESULT_CLASSES = frozenset({
    *WRITE_ERRORS,
    "ok", "invalid_input", "invalid_cursor", "scope_denied", "not_found", "rate_limited", "unavailable",
})
_TOOL = re.compile(r"[a-z][a-z0-9_]{0,39}")
_REF = re.compile(r"[A-Za-z0-9_-]{22}")
_TOKENS = {
    audience: re.compile(re.escape(prefix) + r"[A-Za-z0-9_-]{43}")
    for audience, prefix in ((MCP, TOKEN_PREFIX), (CLI, CLI_TOKEN_PREFIX))
}


class AgentAccessConflict(Exception):
    """The account, switch or grant no longer allows this change."""


class AgentGrantNotFound(Exception):
    """No grant of this workspace has that reference. Foreign and missing are the same."""


class AgentInputInvalid(ValueError):
    """The label or lifetime is out of range."""


class AgentAuthError(Exception):
    """A request was refused. ``kind`` is ``invalid`` (401) or ``scope`` (403)."""

    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


@dataclass(frozen=True)
class GrantContext:
    """What a request's credential proved. It holds no token, digest or workspace data."""

    grant_id: int
    grant_ref: str
    workspace_id: int
    scopes: frozenset
    token_class: str
    generation: int
    expires_at: datetime  # the earlier of the grant's and its credential's end
    write_enabled: bool = False
    write_version: int = 0
    audience: str = MCP

    def require(self, scope):
        """Raise ``AgentAuthError("scope")`` unless the grant carries ``scope``."""
        if scope not in self.scopes or scope not in SCOPES:
            raise AgentAuthError("scope")
        return self


def _context(grant, expires_at):
    return GrantContext(
        grant_id=grant.id, grant_ref=grant.ref, workspace_id=grant.workspace_id, scopes=frozenset({grant.scope}),
        token_class=grant.token_class, generation=grant.generation, expires_at=expires_at,
        write_enabled=grant.write_enabled, write_version=grant.write_version, audience=grant.audience,
    )


def _oauth_unavailable(token_class):
    """OAuth grants work only while OAuth itself is available; manual grants do not depend on it."""
    from raccoon.services import agent_oauth

    return token_class == OAUTH_CLASS and not agent_oauth.available()


def utcnow():
    return datetime.now(timezone.utc)


def _ref():
    return secrets.token_urlsafe(16)


def new_token(audience=MCP):
    prefix = CLI_TOKEN_PREFIX if audience == CLI else TOKEN_PREFIX
    return prefix + secrets.token_urlsafe(TOKEN_BYTES)


def digest_of(token):
    return hmac.new(signed_digest.key(DIGEST_PURPOSE), token.encode("ascii"), hashlib.sha256).hexdigest()


def valid_ref(ref):
    return isinstance(ref, str) and _REF.fullmatch(ref) is not None


def clean_label(value):
    if value is None:
        return "Agent"
    if not isinstance(value, str) or not value.isprintable():
        raise AgentInputInvalid()
    label = " ".join(value.split())
    if not 1 <= len(label) <= MAX_LABEL:
        raise AgentInputInvalid()
    return label


def lifetime_days(value):
    if value is None:
        return DEFAULT_LIFETIME_DAYS
    if type(value) is not int or not 1 <= value <= MAX_LIFETIME_DAYS:
        raise AgentInputInvalid()
    return value


# --- owner lifecycle ----------------------------------------------------------


def _lock(storage, user_id, workspace_id):
    """Lock the active account, then its workspace. Raise when the account cannot change grants."""
    from raccoon.services.account_closure import lock_account

    if storage.get_bind().dialect.name == "sqlite":
        begin_sqlite_write(storage)
    user = lock_account(storage, user_id)
    if user is None or not user.is_active:
        raise AgentAccessConflict()
    lock_workspace_inventory(workspace_id, session=storage)


def _event(storage, workspace_id, kind, grant_ref=None, now=None, *, audience=MCP):
    storage.add(AgentHistory(
        workspace_id=workspace_id, grant_ref=grant_ref, occurred_at=now or utcnow(), kind=kind, audience=audience,
    ))


def _enabled(storage, workspace_id):
    return bool(storage.scalar(select(AgentWorkspaceAccess.enabled).where(
        AgentWorkspaceAccess.workspace_id == workspace_id,
    )))


def _end_grants(storage, workspace_id, reason, now, *, agents_only=False):
    """The agent switch ends agent connections only. Account closure revokes every audience."""
    active = select(AgentGrant.id, AgentGrant.ref, AgentGrant.audience).where(
        AgentGrant.workspace_id == workspace_id, AgentGrant.state == "active",
    )
    # An approved code nobody has exchanged must not come back to life when the switch is turned on again.
    codes = delete(AgentOAuthArtifact).where(
        AgentOAuthArtifact.workspace_id == workspace_id, AgentOAuthArtifact.kind == "code",
        AgentOAuthArtifact.used_at.is_(None),
    )
    if agents_only:
        active = active.where(AgentGrant.audience == MCP)
        codes = codes.where(AgentOAuthArtifact.client_id != CLI_CLIENT_ID)
    grants = storage.execute(active.order_by(AgentGrant.id).with_for_update()).all()
    if grants:
        ids = [grant.id for grant in grants]
        storage.execute(delete(AgentCredential).where(AgentCredential.grant_id.in_(ids)))
        storage.execute(update(AgentGrant).where(AgentGrant.id.in_(ids)).values(
            state="revoked", generation=AgentGrant.generation + 1, ended_at=now, end_reason=reason,
            write_enabled=False, write_version=AgentGrant.write_version + 1,
        ))
    storage.execute(codes)
    for grant in grants:
        _event(storage, workspace_id, "grant_revoked", grant.ref, now, audience=grant.audience)


def set_enabled(storage, user_id, workspace_id, enabled):
    """Turn the owner's switch on or off. Turning it off revokes every active agent grant."""
    _lock(storage, user_id, workspace_id)
    now = utcnow()
    row = storage.get(AgentWorkspaceAccess, workspace_id, populate_existing=True)
    if (row is not None and row.enabled) == enabled:
        return enabled
    if row is None:
        storage.add(AgentWorkspaceAccess(workspace_id=workspace_id, enabled=enabled, changed_at=now))
    else:
        row.enabled, row.changed_at = enabled, now
    if enabled:
        _event(storage, workspace_id, "access_enabled", now=now)
    else:
        _end_grants(storage, workspace_id, "disabled", now, agents_only=True)
        _event(storage, workspace_id, "access_disabled", now=now)
    storage.flush()
    return enabled


def _issue(storage, grant, days, now):
    """Replace the grant's credentials with one for its current generation. Returns the token, once."""
    token = new_token()
    grant.expires_at = now + timedelta(days=days)
    grant.verified_read_at = None  # a new credential has not read anything yet
    replace_credential(storage, grant, token, now, grant.expires_at)
    return token


def replace_credential(storage, grant, token, now, expires_at):
    """Make ``token`` the grant's only credential, at its current generation, ending no later than the grant."""
    storage.execute(delete(AgentCredential).where(AgentCredential.grant_id == grant.id))
    storage.add(AgentCredential(
        grant_id=grant.id, generation=grant.generation, token_class=grant.token_class,
        digest=digest_of(token), created_at=now, expires_at=min(expires_at, grant.expires_at),
    ))


def create_grant(storage, user_id, workspace_id, label=None, days=None):
    """A new read grant and its token. The token is returned here and is not recoverable."""
    label, days = clean_label(label), lifetime_days(days)
    _lock(storage, user_id, workspace_id)
    now = utcnow()
    if not _enabled(storage, workspace_id) or not room_for_grant(storage, workspace_id, now):
        raise AgentAccessConflict()
    grant = AgentGrant(
        ref=_ref(), workspace_id=workspace_id, label=label, scope=SCOPE_READ, token_class=TOKEN_CLASS,
        state="active", generation=1, created_at=now, expires_at=now,
    )
    storage.add(grant)
    storage.flush()
    token = _issue(storage, grant, days, now)
    _event(storage, workspace_id, "grant_created", grant.ref, now)
    storage.flush()
    return grant, token


def _owned_grant(storage, workspace_id, ref, *, audience=MCP):
    grant = None
    if valid_ref(ref):
        grant = storage.scalar(select(AgentGrant).where(
            AgentGrant.workspace_id == workspace_id, AgentGrant.ref == ref, AgentGrant.audience == audience,
        ).with_for_update().execution_options(populate_existing=True))
    if grant is None:
        raise AgentGrantNotFound()
    return grant


def set_write_enabled(storage, user_id, workspace_id, ref, enabled, *, audience=MCP):
    """Set confirmed-change permission for one owned, active connection. The caller commits."""
    if type(enabled) is not bool:
        raise AgentInputInvalid()
    if storage.scalar(select(Workspace.user_id).where(Workspace.id == workspace_id)) != user_id:
        raise AgentGrantNotFound()
    _lock(storage, user_id, workspace_id)
    grant = _owned_grant(storage, workspace_id, ref, audience=audience)
    now = utcnow()
    if state_of(grant, now) != "active" or not switch_open(storage, workspace_id, audience=audience):
        raise AgentAccessConflict()
    if grant.write_enabled != enabled:
        grant.write_enabled = enabled
        grant.write_version += 1
        _event(storage, workspace_id, "grant_write_enabled" if enabled else "grant_write_disabled", ref, now,
               audience=audience)
        storage.flush()
    return grant


def rotate_grant(storage, user_id, workspace_id, ref, days=None):
    """Make the grant's earlier token stop working and return a new one, once."""
    days = lifetime_days(days)
    _lock(storage, user_id, workspace_id)
    now = utcnow()
    grant = _owned_grant(storage, workspace_id, ref)
    if grant.state != "active" or grant.token_class != TOKEN_CLASS or not _enabled(storage, workspace_id):
        raise AgentAccessConflict()  # OAuth grants renew through their refresh token, never by manual rotation
    # Rotating an expired grant consumes a slot under the same lifecycle lock as creation.
    if grant.expires_at <= now and not room_for_grant(storage, workspace_id, now):
        raise AgentAccessConflict()
    grant.generation += 1
    grant.write_enabled = False
    grant.write_version += 1
    token = _issue(storage, grant, days, now)
    _event(storage, workspace_id, "grant_rotated", grant.ref, now)
    storage.flush()
    return grant, token


def end_grant(storage, grant, reason, now):
    """Revoke one active grant: its credentials go, its generation moves on and the revocation is logged."""
    changed = storage.execute(update(AgentGrant).where(
        AgentGrant.id == grant.id, AgentGrant.state == "active",
    ).values(
        state="revoked", generation=AgentGrant.generation + 1, ended_at=now, end_reason=reason,
        write_enabled=False, write_version=AgentGrant.write_version + 1,
    )).rowcount
    if changed:
        storage.execute(delete(AgentCredential).where(AgentCredential.grant_id == grant.id))
        _event(storage, grant.workspace_id, "grant_revoked", grant.ref, now, audience=grant.audience)
        storage.flush()


def revoke_grant(storage, user_id, workspace_id, ref, *, audience=MCP):
    _lock(storage, user_id, workspace_id)
    grant = _owned_grant(storage, workspace_id, ref, audience=audience)
    end_grant(storage, grant, "owner", utcnow())
    return grant


def revoke_cli_session(storage, context):
    """Log out only this authenticated CLI session. The caller commits."""
    if context.audience != CLI:
        raise AgentAuthError("invalid")
    end_grant(storage, lock_current_grant(storage, context), "logout", utcnow())


def lock_workspace(storage, workspace_id):
    """Lock the workspace's account, then the workspace. Raise ``AgentAccessConflict`` unless the account is active."""
    owner = storage.scalar(select(Workspace.user_id).where(Workspace.id == workspace_id))
    if owner is None:
        raise AgentAccessConflict()
    _lock(storage, owner, workspace_id)


def switch_open(storage, workspace_id, *, audience=MCP):
    """Agent connections require an enabled switch. CLI sessions and the raccoon have their own consent."""
    return audience in (CLI, RACCOON) or (audience == MCP and _enabled(storage, workspace_id))


def room_for_grant(storage, workspace_id, now, *, replacing=None):
    """The connection limit applies to MCP, including manual grants. CLI sessions and the raccoon are independent."""
    query = select(func.count(AgentGrant.id)).where(
        AgentGrant.workspace_id == workspace_id, AgentGrant.state == "active", AgentGrant.expires_at > now,
        AgentGrant.audience == MCP,
    )
    if replacing is not None:
        query = query.where(AgentGrant.id != replacing.id)
    return storage.scalar(query) < MAX_ACTIVE_GRANTS


def _raccoon_row(storage, workspace_id):
    """The raccoon's newest grant. The raccoon is allowed unless its owner has ended this one."""
    return storage.scalar(select(AgentGrant).where(
        AgentGrant.workspace_id == workspace_id, AgentGrant.audience == RACCOON,
    ).order_by(AgentGrant.id.desc()).limit(1).execution_options(populate_existing=True))


def _ended_by_owner(grant):
    return grant is not None and grant.state == "revoked" and grant.end_reason == "owner"


def raccoon_view(storage, workspace_id):
    """What Settings shows of the raccoon."""
    grant = _raccoon_row(storage, workspace_id)
    used = grant.last_used_at if grant is not None else None
    return {"allowed": not _ended_by_owner(grant), "last_used_at": used.isoformat() if used else None}


def _raccoon_grant(storage, workspace_id, grant, now):
    """The newest ``grant`` if it is active, renewed for 90 days, or a new one. No credential, so no token opens it."""
    if grant is None or grant.state != "active":
        used = grant.last_used_at if grant is not None else None
        grant = AgentGrant(
            ref=_ref(), workspace_id=workspace_id, label="The raccoon", scope=SCOPE_READ, token_class=TOKEN_CLASS,
            audience=RACCOON, state="active", generation=1, created_at=now, expires_at=now, last_used_at=used,
            write_enabled=True, write_version=1,
        )
        storage.add(grant)
        _event(storage, workspace_id, "grant_created", grant.ref, now, audience=RACCOON)
    elif not grant.write_enabled:
        # A grant from before the raccoon could prepare changes.
        grant.write_enabled = True
        grant.write_version += 1
        _event(storage, workspace_id, "grant_write_enabled", grant.ref, now, audience=RACCOON)
    grant.expires_at = now + timedelta(days=MAX_LIFETIME_DAYS)
    storage.flush()
    return grant


def raccoon_access(storage, user_id, workspace_id):
    """The context the raccoon looks things up with, or None once its owner has ended it. The caller commits."""
    _lock(storage, user_id, workspace_id)
    newest = _raccoon_row(storage, workspace_id)
    if _ended_by_owner(newest):
        return None
    now = utcnow()
    grant = _raccoon_grant(storage, workspace_id, newest, now)
    grant.last_used_at = now
    storage.flush()
    return _context(grant, grant.expires_at)


def allow_raccoon(storage, user_id, workspace_id, allowed):
    """End the raccoon's grant, or start a new one after that. The caller commits."""
    if type(allowed) is not bool:
        raise AgentInputInvalid()
    _lock(storage, user_id, workspace_id)
    newest = _raccoon_row(storage, workspace_id)
    if allowed != _ended_by_owner(newest):
        return
    now = utcnow()
    if allowed:
        # Or an ended grant would count again once every newer one is pruned.
        storage.execute(update(AgentGrant).where(
            AgentGrant.workspace_id == workspace_id, AgentGrant.audience == RACCOON, AgentGrant.end_reason == "owner",
        ).values(end_reason="allowed_again"))
    grant = _raccoon_grant(storage, workspace_id, newest, now)
    if not allowed:
        end_grant(storage, grant, "owner", now)


def close_account(storage, user_id):
    """Turn agent access off for every workspace of an account being closed, within its closure transaction."""
    now = utcnow()
    owned = select(Workspace.id).where(Workspace.user_id == user_id).order_by(Workspace.id)
    for workspace_id in storage.scalars(owned):
        row = storage.get(AgentWorkspaceAccess, workspace_id, populate_existing=True)
        _end_grants(storage, workspace_id, "account_closed", now)
        if row is not None and row.enabled:
            row.enabled, row.changed_at = False, now
            _event(storage, workspace_id, "access_disabled", now=now)


def state_of(grant, now=None):
    now = now or utcnow()
    if grant.state == "revoked":
        return "revoked"
    return "expired" if grant.expires_at <= now else "active"


def grant_view(grant, now=None):
    """The owner-facing fields of a grant. No digest, token or database ID."""
    state = state_of(grant, now)
    return {
        "ref": grant.ref,
        "label": grant.label,
        "scope": grant.scope,
        "token_class": grant.token_class,
        "state": state,
        "write_enabled": state == "active" and grant.write_enabled,
        "created_at": grant.created_at.isoformat(),
        "expires_at": grant.expires_at.isoformat(),
        "last_used_at": grant.last_used_at.isoformat() if grant.last_used_at else None,
        "verified_read_at": (
            grant.verified_read_at.isoformat()
            if grant.verified_read_at and state == "active" else None
        ),
        "ended_at": grant.ended_at.isoformat() if grant.ended_at else None,
        "end_reason": grant.end_reason,
    }


def cli_sessions(storage, workspace_id):
    """Show every CLI session the owner can still revoke, newest first."""
    now = utcnow()
    grants = storage.scalars(select(AgentGrant).where(
        AgentGrant.workspace_id == workspace_id, AgentGrant.audience == CLI,
        AgentGrant.state == "active", AgentGrant.expires_at > now,
    ).order_by(AgentGrant.id.desc()))
    return [grant_view(grant, now) for grant in grants]


def overview(storage, workspace_id):
    """The owner's switch and grants for one workspace, newest first."""
    from raccoon.services import agent_oauth

    now = utcnow()
    # Every currently active grant is listed however many later ones ended; the newest others fill the rest.
    live = and_(AgentGrant.state == "active", AgentGrant.expires_at > now)
    grants = storage.scalars(select(AgentGrant).where(
        AgentGrant.workspace_id == workspace_id, AgentGrant.audience == MCP,
    ).order_by(live.desc(), AgentGrant.id.desc()).limit(50)).all()
    grants.sort(key=lambda grant: grant.id, reverse=True)
    return {
        "enabled": _enabled(storage, workspace_id),
        "oauth_enabled": agent_oauth.available(),
        "scopes": sorted(SCOPES),
        "limits": {
            "max_active_grants": MAX_ACTIVE_GRANTS,
            "default_lifetime_days": DEFAULT_LIFETIME_DAYS,
            "max_lifetime_days": MAX_LIFETIME_DAYS,
            "history_retention_days": HISTORY_RETENTION.days,
        },
        "grants": [grant_view(grant, now) for grant in grants],
    }


def history(storage, workspace_id, *, limit=50, before=None):
    """Sanitized lifecycle events and calls for the owner, newest first, with the next cursor or None."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise AgentInputInvalid()
    if before is not None and (type(before) is not int or before < 1):
        raise AgentInputInvalid()
    query = select(AgentHistory).where(AgentHistory.workspace_id == workspace_id, AgentHistory.audience == MCP)
    if before is not None:
        query = query.where(AgentHistory.id < before)
    rows = storage.scalars(query.order_by(AgentHistory.id.desc()).limit(limit + 1)).all()
    page = rows[:limit]
    return {
        "items": [{
            "kind": row.kind,
            "grant_ref": row.grant_ref,
            "occurred_at": row.occurred_at.isoformat(),
            "tool": row.tool,
            "result_class": row.result_class,
            "duration_ms": row.duration_ms,
            "run_ref": row.run_ref,
        } for row in page],
        "next_cursor": str(page[-1].id) if len(rows) > limit else None,
    }


def record_call(storage, context, tool, result_class, duration_ms, run_ref=None):
    """Add one sanitized call to the owner's history. The caller commits.

    Only a registered tool name, a result class from ``RESULT_CLASSES``, a
    duration and an opaque run reference are kept; any other value is refused.
    """
    from raccoon.services.agent_read import valid_opaque_ref

    if (
        not isinstance(tool, str) or not _TOOL.fullmatch(tool)
        or result_class not in RESULT_CLASSES
        or type(duration_ms) is not int or duration_ms < 0
        or (run_ref is not None and not valid_opaque_ref(run_ref))
    ):
        raise AgentInputInvalid()
    storage.add(AgentHistory(
        workspace_id=context.workspace_id, grant_ref=context.grant_ref, occurred_at=utcnow(), kind="call",
        audience=context.audience,
        tool=tool, result_class=result_class, duration_ms=min(duration_ms, 2_147_483_647), run_ref=run_ref,
    ))


def prune_history(storage, limit, now=None):
    """Delete one page of history past retention. The caller commits."""
    cutoff = (now or utcnow()) - HISTORY_RETENTION
    ids = select(AgentHistory.id).where(AgentHistory.occurred_at <= cutoff).order_by(AgentHistory.id)
    ids = ids.limit(limit).with_for_update(skip_locked=True)
    return storage.execute(delete(AgentHistory).where(AgentHistory.id.in_(ids))).rowcount


def prune(storage, limit, now=None):
    """Delete one page of history and ended grants past retention. Returns how many rows went."""
    now = now or utcnow()
    cutoff = now - HISTORY_RETENTION
    gone = prune_history(storage, limit, now)
    expired = select(AgentPreview.digest).where(AgentPreview.expires_at <= now).order_by(AgentPreview.expires_at)
    page = expired.limit(limit).with_for_update(skip_locked=True)
    gone += storage.execute(delete(AgentPreview).where(AgentPreview.digest.in_(page))).rowcount
    # Without the row, the raccoon would count as never ended.
    keeps_ended = and_(AgentGrant.audience == RACCOON, AgentGrant.end_reason == "owner")
    revoked = and_(AgentGrant.state == "revoked", AgentGrant.ended_at <= cutoff, not_(keeps_ended))
    unrevoked_expired = and_(AgentGrant.state == "active", AgentGrant.expires_at <= cutoff)
    for condition in (revoked, unrevoked_expired):
        # Rotation can revive an expired grant. Claim still-eligible rows before deleting their children.
        candidates = select(AgentGrant.id).where(condition).order_by(AgentGrant.id).limit(limit)
        page = storage.scalars(candidates.with_for_update(skip_locked=True)).all()
        if page:
            # Delete credentials explicitly for SQLite databases with foreign keys disabled.
            storage.execute(delete(AgentPreview).where(AgentPreview.grant_id.in_(page)))
            storage.execute(delete(AgentCredential).where(AgentCredential.grant_id.in_(page)))
            storage.execute(delete(AgentOAuthArtifact).where(AgentOAuthArtifact.grant_id.in_(page)))
            gone += storage.execute(delete(AgentGrant).where(AgentGrant.id.in_(page))).rowcount
    # Unexchanged codes and decision markers have no grant to cascade from.
    unbound_kinds = ["code", "decision"]
    abandoned = select(AgentOAuthArtifact.id).where(
        AgentOAuthArtifact.kind.in_(unbound_kinds), AgentOAuthArtifact.grant_id.is_(None),
        AgentOAuthArtifact.expires_at <= now,
    ).order_by(AgentOAuthArtifact.id).limit(limit).with_for_update(skip_locked=True)
    gone += storage.execute(delete(AgentOAuthArtifact).where(AgentOAuthArtifact.id.in_(abandoned))).rowcount
    return gone


def erase_workspaces(storage, workspace_ids):
    """Delete every credential of these workspaces' grants even where foreign keys are off. Others keep theirs."""
    grants = select(AgentGrant.id).where(AgentGrant.workspace_id.in_(workspace_ids))
    # Match retention's grant-before-credential lock order before the workspace sweep deletes the grants.
    storage.scalars(grants.order_by(AgentGrant.id).with_for_update()).all()
    storage.execute(delete(AgentPreview).where(AgentPreview.grant_id.in_(grants)))
    storage.execute(delete(AgentCredential).where(AgentCredential.grant_id.in_(grants)))
    storage.execute(delete(AgentOAuthArtifact).where(AgentOAuthArtifact.workspace_id.in_(workspace_ids)))


# --- request authentication ---------------------------------------------------


def bearer_token(header, *, audience=MCP):
    """The token in an ``Authorization: Bearer`` header, or None when it is not one of ours."""
    if not isinstance(header, str):
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or audience not in _TOKENS or _TOKENS[audience].fullmatch(value) is None:
        return None
    return value


def authenticate(storage, header, *, now=None, audience=MCP):
    """The ``GrantContext`` for a bearer header, or ``AgentAuthError("invalid")``.

    Every reason a credential does not work (unknown, rotated, revoked, expired,
    switch off, account closed) gives the same refusal. Spotify state is not read.
    """
    token = bearer_token(header, audience=audience)
    if token is None:
        raise AgentAuthError("invalid")
    now = now or utcnow()
    digest = digest_of(token)
    query = (
        select(AgentGrant, AgentCredential)
        .join(AgentCredential, AgentCredential.grant_id == AgentGrant.id)
        .join(Workspace, Workspace.id == AgentGrant.workspace_id)
        .join(User, User.id == Workspace.user_id)
        .where(
            AgentCredential.digest == digest,
            AgentGrant.audience == audience,
            AgentCredential.token_class == AgentGrant.token_class,
            AgentCredential.generation == AgentGrant.generation,
            AgentCredential.expires_at > now,
            AgentGrant.state == "active",
            AgentGrant.expires_at > now,
            User.is_active.is_(True),
        )
        .execution_options(populate_existing=True)
    )
    if audience == MCP:
        query = query.join(AgentWorkspaceAccess, AgentWorkspaceAccess.workspace_id == AgentGrant.workspace_id).where(
            AgentWorkspaceAccess.enabled.is_(True),
        )
    row = storage.execute(query).first()
    if row is None:
        raise AgentAuthError("invalid")
    grant, credential = row
    if (audience == CLI and grant.token_class != OAUTH_CLASS) or _oauth_unavailable(grant.token_class):
        raise AgentAuthError("invalid")
    if not hmac.compare_digest(credential.digest, digest):
        raise AgentAuthError("invalid")
    return _context(grant, min(grant.expires_at, credential.expires_at))


def playlist_access_current(storage, context):
    """Fresh check under the Spotify dispatch workspace lock. Do not reacquire the account lock here."""
    now = utcnow()
    if (context.expires_at <= now or SCOPE_READ not in context.scopes
            or _oauth_unavailable(context.token_class)):
        return False
    return storage.scalar(select(AgentGrant.id).where(
        AgentGrant.id == context.grant_id, AgentGrant.workspace_id == context.workspace_id,
        AgentGrant.audience == context.audience,
        AgentGrant.state == "active", AgentGrant.generation == context.generation,
        AgentGrant.scope == SCOPE_READ, AgentGrant.expires_at > now,
    )) is not None


def lock_current_grant(storage, context, now=None):
    """Check the original credential after waiting for the workspace and grant locks."""
    owner = storage.scalar(select(Workspace.user_id).where(Workspace.id == context.workspace_id))
    try:
        if owner is None:
            raise AgentAccessConflict()
        _lock(storage, owner, context.workspace_id)
        grant = _owned_grant(storage, context.workspace_id, context.grant_ref, audience=context.audience)
    except (AgentAccessConflict, AgentGrantNotFound):
        raise AgentAuthError("invalid") from None
    now = now or utcnow()
    if (
        grant.id != context.grant_id or grant.state != "active" or grant.generation != context.generation
        or grant.expires_at <= now or context.expires_at <= now
        or not switch_open(storage, context.workspace_id, audience=context.audience)
        or _oauth_unavailable(grant.token_class)
    ):
        raise AgentAuthError("invalid")
    return grant


def require_write(storage, context):
    """Return the locked grant if its permission still matches the authenticated request.

    The caller keeps the transaction open through preview or admission. A pending
    preview must also be bound to the grant, generation and write version.
    """
    grant = lock_current_grant(storage, context)
    if grant.token_class != context.token_class:
        raise AgentAuthError("invalid")
    context.require(SCOPE_READ)
    if (grant.scope != SCOPE_READ or not context.write_enabled or not grant.write_enabled
            or grant.write_version != context.write_version):
        raise AgentAuthError("scope")
    return grant


def mark_verified_read(storage, context, now=None):
    """Note the first successful workspace read of the current credential. The caller commits.

    Proves the grant is still current under the lifecycle lock, so a read that raced a rotation or
    revocation raises ``AgentAuthError("invalid")`` and marks nothing.
    """
    grant = lock_current_grant(storage, context, now)
    if grant.verified_read_at is None:
        grant.verified_read_at = now or utcnow()


def touch(storage, context, now=None):
    """Record use at one-minute granularity. The caller commits."""
    now = now or utcnow()
    storage.execute(update(AgentGrant).where(
        AgentGrant.id == context.grant_id,
        AgentGrant.generation == context.generation,
        (AgentGrant.last_used_at.is_(None)) | (AgentGrant.last_used_at <= now - LAST_USED_GRANULARITY),
    ).values(last_used_at=now))
