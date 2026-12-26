"""Local Google account closure, restoration and erasure."""

import logging
from datetime import datetime, timedelta, timezone
from secrets import token_hex

from flask import current_app
from redis.exceptions import RedisError
from sqlalchemy import and_, delete, or_, select, text, tuple_, update
from sqlalchemy.exc import DBAPIError

from raccoon.models.agent_grant import AgentGrant
from raccoon.models.agent_preview import AgentPreview
from raccoon.models.chat_spend import ChatSpend
from raccoon.models.db import (
    AccountClosure,
    AccountErasureFence,
    DeferredScheduleFire,
    RaidPlaylistLink,
    Schedule,
    ScrapedPlaylistCache,
    SpotifyConnection,
    SpotifyGrantErasure,
    User,
    Workspace,
    WorkspaceSettings,
    db,
)
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember, RoutineGraphNodeRun, RoutineGraphRun
from raccoon.services import agent_grants
from raccoon.services.activity_mail_fence import fence_account_mail
from raccoon.services.base import lock_workspace_inventory
from raccoon.services.credential_refresher import bound_lock_wait
from raccoon.services.user_settings_service import UserSettingsService
from raccoon.services.withdrawal_status import withdrawal_outcome_unknown

logger = logging.getLogger(__name__)
GRACE_PERIOD = timedelta(days=14)
GRANT_ERASURE_LIMIT = timedelta(days=5)
GOOGLE_RETURN_TTL = timedelta(minutes=10)
MAX_PAGE = 100
SESSION_EPOCH_KEY = "account_epoch"
_SIGN_IN_LOCK = 0x5368756666696679
# Deleting these histories leaves the workspace, preferences and disabled definitions.
_SPOTIFY_HISTORY = {
    "playlist_snapshots", "job_executions", "workshop_sessions", "workshop_draft_writes",
    "activity_log", "workspace_feed_events",
    "pending_raid_tracks", "track_locks", "routine_activation_receipts", "routine_slot_facts",
    "activity_email_deliveries", "routine_graphs",
    "playlist_pairs", "playlist_preferences", "playlist_shuffle_methods", "raid_playlist_links", "upstream_sources",
    "routine_starter_visits",
}


class AccountConflict(Exception):
    """The account lifecycle no longer allows this request."""


def utcnow():
    return datetime.now(timezone.utc)


def new_epoch():
    return token_hex(16)


def lock_sign_in(storage):
    """Serialize signup with erasure so a returning callback cannot recreate a user."""
    bound_lock_wait(storage)
    if storage.get_bind().dialect.name == "postgresql":
        storage.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _SIGN_IN_LOCK})


def google_return_is_current(storage, started_at, *, lifecycle=None, creating=False):
    """Apply the account's lifecycle cutoff or the erasure cutoff for new accounts."""
    cutoff = lifecycle.changed_at if lifecycle is not None else None
    if creating:
        fence = storage.get(AccountErasureFence, 1)
        cutoff = fence.purged_at if fence is not None else None
    if started_at is None:
        return cutoff is None
    now = utcnow()
    return now - GOOGLE_RETURN_TTL <= started_at <= now and (cutoff is None or started_at > cutoff)


def lock_account(storage, user_id):
    bound_lock_wait(storage)
    return storage.scalar(
        select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)
    )


def lifecycle_for(storage, user_id):
    return storage.get(AccountClosure, user_id, populate_existing=True)


def epoch_of(lifecycle):
    return lifecycle.session_epoch if lifecycle is not None else None


def status(storage, workspace, lifecycle, now=None):
    now = now or utcnow()
    account_paused = not workspace.user.is_active
    settled = lifecycle.settled_at if account_paused and lifecycle else None
    deadline = lifecycle.purge_at if account_paused and lifecycle else None
    requested = lifecycle.requested_at if account_paused and lifecycle else None
    state = "active"
    if account_paused:
        state = "closing"
        if settled:
            state = "purge_due" if now >= deadline else "closed"
    controls = _controls()
    control = controls.read_control(storage, workspace.id)
    control_state = control.state
    connection = workspace.spotify_connection
    kept = None if account_paused or control_state in {"withdrawn", "disconnected"} else connection
    return {
        "state": state,
        "reconnect_ready": bool(not account_paused and controls.can_start_connect(storage, workspace.id, control)),
        "paused": account_paused or control_state == "paused",
        "connected": bool(kept and kept.status == "ok"),
        # Spotify refused it. A reconnect keeps everything saved under it.
        "broken": bool(kept and kept.status == "broken"),
        "requested_at": requested.isoformat() if requested else None,
        "settled_at": settled.isoformat() if settled else None,
        "purge_at": deadline.isoformat() if deadline else None,
    }


def _workspaces(user_id):
    return select(Workspace.id).where(Workspace.user_id == user_id)


def _controls():
    from raccoon.services import workspace_control

    return workspace_control


def _delete_deferred_fires(storage, schedules):
    storage.execute(delete(DeferredScheduleFire).where(DeferredScheduleFire.schedule_id.in_(schedules)))


def request_close(storage, user_id, epoch):
    fence_account_mail(storage, user_id)
    user, lifecycle = _authorize_write(storage, user_id, epoch)
    if lifecycle is not None and lifecycle.requested_at is not None:
        return lifecycle
    controls = _controls()
    for workspace_id in storage.scalars(_workspaces(user_id).order_by(Workspace.id)):
        control = controls.read_control(storage, workspace_id)
        withdrawal = controls.withdraw_workspace(storage, workspace_id, cause="account_closed")
        if control.state == "disconnected" and withdrawal.generation != control.generation:
            # A legacy disconnect can predate the closure and its new fence.
            connection = storage.scalar(select(SpotifyConnection).where(
                SpotifyConnection.workspace_id == workspace_id,
            ))
            if connection is not None and connection.spotify_id:
                _record_withdrawal(storage, workspace_id, withdrawal.generation, control.changed_at)
    # A restored account starts with no agent access.
    agent_grants.close_account(storage, user_id)
    now = utcnow()
    if lifecycle is None:
        lifecycle = AccountClosure(user_id=user_id)
        storage.add(lifecycle)
    lifecycle.requested_at = lifecycle.changed_at = now
    lifecycle.session_epoch = new_epoch()
    from raccoon.services.activity_email import close_enrollment

    close_enrollment(storage, user_id, now)
    user.activity_email_claim_current = False
    user.is_active = False
    schedules = select(Schedule.id).where(Schedule.workspace_id.in_(_workspaces(user_id)))
    _delete_deferred_fires(storage, schedules)
    storage.execute(update(Schedule).where(Schedule.id.in_(schedules)).values(is_enabled=False))
    storage.execute(update(RaidPlaylistLink).where(
        RaidPlaylistLink.workspace_id.in_(_workspaces(user_id)),
    ).values(drip_enabled=False))
    storage.flush()
    return lifecycle


def lock_active_session(storage, user_id, epoch):
    """Lock the account and verify that this session can still act for it."""
    user = lock_account(storage, user_id)
    return bool(user and user.is_active and epoch == epoch_of(lifecycle_for(storage, user_id)))


def _authorize_write(storage, user_id, epoch):
    user = lock_account(storage, user_id)
    lifecycle = lifecycle_for(storage, user_id) if user else None
    if user is None or epoch != epoch_of(lifecycle):
        raise AccountConflict()
    return user, lifecycle


def restore(storage, user_id, epoch):
    user, lifecycle = _authorize_write(storage, user_id, epoch)
    if lifecycle is None or lifecycle.requested_at is None:
        return lifecycle
    now = utcnow()
    if lifecycle.purge_at is None or now >= lifecycle.purge_at:
        raise AccountConflict()
    controls = _controls()
    for workspace_id in storage.scalars(_workspaces(user_id).order_by(Workspace.id)):
        control = controls.read_control(storage, workspace_id)
        if control.state == "withdrawn":
            record = storage.get(SpotifyGrantErasure, (workspace_id, control.generation), populate_existing=True)
            if record is not None and record.local_erased_at is not None:
                controls.reopen_workspace(storage, workspace_id)
    lifecycle.requested_at = lifecycle.settled_at = lifecycle.purge_at = None
    lifecycle.changed_at = now
    lifecycle.session_epoch = new_epoch()
    # A paused Google return authorizes recovery without refreshing the saved profile.
    # Older closures may still carry a verified claim from before the closure.
    user.activity_email_claim_current = False
    user.is_active = True
    storage.flush()
    return lifecycle


def _delete_page(storage, table, criterion, limit):
    columns = list(table.primary_key.columns)
    key = columns[0] if len(columns) == 1 else tuple_(*columns)
    ids = select(*columns).where(criterion).order_by(*columns).limit(limit)
    return storage.execute(delete(table).where(key.in_(ids))).rowcount


def _graph_children(workspaces):
    """Workspace-scoped child rows in deletion order, including on SQLite without cascades."""
    members, runs, outcomes = (model.__table__ for model in (RoutineGraphMember, RoutineGraphRun, RoutineGraphNodeRun))
    graph_ids = select(RoutineGraph.id).where(RoutineGraph.workspace_id.in_(workspaces))
    run_ids = select(runs.c.id).where(runs.c.graph_id.in_(graph_ids))
    return (
        (outcomes, outcomes.c.run_id.in_(run_ids)),
        (runs, runs.c.graph_id.in_(graph_ids)),
        (members, members.c.graph_id.in_(graph_ids)),
    )


def _spotify_derived(feed):
    """Feed rows that hold or cite Spotify history. Standalone local evidence is excluded."""
    return or_(feed.c.local_only.is_(False), feed.c.activity_id.is_not(None), feed.c.execution_id.is_not(None))


def _delete_feed_page(storage, table, workspace_id, limit):
    # Children of an erased opening share its retention, including locally authored
    # review transitions. Drain them first so the root FK cannot delete an unbounded
    # episode in one page. Standalone local repair evidence survives withdrawal.
    owned = table.c.workspace_id == workspace_id
    sensitive = _spotify_derived(table)
    roots = select(table.c.id).where(owned, table.c.root_id.is_(None), sensitive)
    children = owned & table.c.root_id.is_not(None) & or_(sensitive, table.c.root_id.in_(roots))
    deleted = _delete_page(storage, table, children, limit)
    if deleted < limit:
        deleted += _delete_page(storage, table, owned & table.c.root_id.is_(None) & sensitive, limit - deleted)
    return deleted


def grant_erasure_complete(storage, workspace_id, generation):
    record = storage.get(SpotifyGrantErasure, (workspace_id, generation), populate_existing=True)
    return bool(record and record.erased_at is not None)


def _record_withdrawal(storage, workspace_id, generation, observed_at):
    record = storage.get(SpotifyGrantErasure, (workspace_id, generation), populate_existing=True)
    if record is None:
        record = SpotifyGrantErasure(workspace_id=workspace_id, generation=generation, observed_at=observed_at)
        storage.add(record)
    else:
        record.observed_at = min(record.observed_at, observed_at)
    return record


def _scrub_connection(record, connection):
    if connection is None:
        return
    # Keep just the address of the retired cache. Subsequent retries never
    # consult the mutable connection, which can hold a new grant by then.
    record.cache_scope = connection.cache_scope
    if record.cache_scope is None:
        record.legacy_cache_account = connection.spotify_id
    # Clear the provider identity while keeping the monotonically increasing
    # credential generation and the row a stale client might still name.
    connection.status = "unchecked"
    connection.broken_reason = None
    connection.status_changed_at = utcnow()
    connection.client_id = connection.encrypted_refresh_token = None
    connection.spotify_id = connection.spotify_display_name = connection.spotify_uri = None
    connection.country = connection.spotify_product = None
    connection.cache_scope = None


def _grant_details(record, identifiers):
    return {
        "workspace_id": record.workspace_id,
        "generation": record.generation,
        "withdrawn_at": record.observed_at.isoformat(),
        "overdue": utcnow() >= record.observed_at + GRANT_ERASURE_LIMIT,
        "retained_identifiers": identifiers,
    }


def _erase_grant_page(storage, workspace_id, user_id, limit):
    controls = _controls()
    control = controls.read_control(storage, workspace_id)
    if control.state not in {"withdrawn", "disconnected"}:
        return None
    if control.state == "disconnected" and storage.scalar(select(SpotifyConnection.spotify_id).where(
        SpotifyConnection.workspace_id == workspace_id,
    )) is None:
        return None
    if control.state == "withdrawn":
        record = storage.get(SpotifyGrantErasure, (workspace_id, control.generation), populate_existing=True)
        if record is not None and record.local_erased_at is not None:
            return None

    fence_account_mail(storage, user_id)
    # Close and restore take these locks in the same order. Recheck after
    # waiting for them because the worker's candidate may already be stale.
    user = lock_account(storage, user_id)
    if user is None or storage.get(Workspace, workspace_id) is None:
        return None
    # Block new workspace FK references across this bounded scrub (including children
    # appended to an incident after draining its history). No external I/O holds this lock.
    storage.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    control = controls.read_control(storage, workspace_id)
    withdrawn_at = control.changed_at
    connection = storage.scalar(select(SpotifyConnection).where(SpotifyConnection.workspace_id == workspace_id))
    if control.state == "disconnected" and connection is not None and connection.spotify_id:
        # Older disconnects can still own provider data. Take the normal
        # withdrawal fence first so the same settlement and generation checks apply.
        control = controls.withdraw_workspace(storage, workspace_id)
    if control.state != "withdrawn":
        return None
    record = _record_withdrawal(storage, workspace_id, control.generation, withdrawn_at)
    if record.local_erased_at is not None:
        return None
    identifiers = (
        [name for name in ("spotify_id", "client_id", "spotify_uri") if getattr(connection, name)]
        if connection else []
    )
    pending = _grant_details(record, identifiers)
    if not controls.withdrawal_is_settled(storage, workspace_id):
        return pending

    # A bounded page can delete the last evidence before the SQL scrub is
    # complete. The receipt keeps only the durable outcome bit.
    if not record.outcome_unknown and storage.scalar(select(
        withdrawal_outcome_unknown(workspace_id, record.generation)
    )):
        record.outcome_unknown = True
        storage.flush()

    remaining = limit
    # Agent grants survive Spotify withdrawal. Their private previews must not.
    grant_ids = select(AgentGrant.id).where(AgentGrant.workspace_id == workspace_id)
    remaining -= _delete_page(storage, AgentPreview.__table__, and_(
        AgentPreview.grant_id.in_(grant_ids), AgentPreview.plan.is_not(None),
    ), remaining)
    if remaining == 0:
        return pending
    for table, criterion in _graph_children([workspace_id]):
        remaining -= _delete_page(storage, table, criterion, remaining)
        if remaining == 0:
            return pending
    for table in reversed(db.metadata.sorted_tables):
        if table.name not in _SPOTIFY_HISTORY:
            continue
        if table.name == "activity_email_deliveries":
            feed = db.metadata.tables["workspace_feed_events"]
            sensitive = select(feed.c.id).where(feed.c.workspace_id == workspace_id, _spotify_derived(feed))
            remaining -= _delete_page(storage, table, and_(table.c.workspace_id == workspace_id,
                                                          table.c.event_id.in_(sensitive)), remaining)
        elif table.name == "workspace_feed_events":
            remaining -= _delete_feed_page(storage, table, workspace_id, remaining)
        else:
            remaining -= _delete_page(storage, table, table.c.workspace_id == workspace_id, remaining)
        if remaining == 0:
            return pending
    schedules = select(Schedule.id).where(Schedule.workspace_id == workspace_id)
    _delete_deferred_fires(storage, schedules)
    storage.execute(update(Schedule).where(Schedule.workspace_id == workspace_id).values(
        is_enabled=False, last_run_at=None, last_status=None, last_error=None,
        target_playlist_id="", target_playlist_name=None, source_playlist_ids=[], algorithm_params={},
        starter_policy_version=None, starter_first_due_at=None,
        updated_at=Schedule.updated_at,
    ))
    settings = storage.scalar(select(WorkspaceSettings).where(WorkspaceSettings.workspace_id == workspace_id))
    if settings is not None:
        safe_defaults = UserSettingsService.valid_default_shuffle_settings(settings)
        settings.default_algorithm = safe_defaults["algorithm"]
        settings.default_algorithm_params = safe_defaults["params"]
        settings.extra = None
    _scrub_connection(record, connection)
    record.local_erased_at = utcnow()
    storage.flush()
    if user.is_active:
        controls.reopen_workspace(storage, workspace_id)
    return None


def _sweep_retired_cache(storage, workspace_id, limit):
    from raccoon import get_spotify_cache

    # Once the SQL scrub commits, lock only the retired record during Redis
    # I/O. OAuth and workspace writes can proceed while the sweep is stalled.
    bound_lock_wait(storage)
    record = storage.scalar(select(SpotifyGrantErasure).where(
        SpotifyGrantErasure.workspace_id == workspace_id,
        SpotifyGrantErasure.local_erased_at.is_not(None),
        SpotifyGrantErasure.erased_at.is_(None),
    ).order_by(SpotifyGrantErasure.generation).limit(1).with_for_update())
    if record is None:
        return None, None
    scope, legacy = record.cache_scope, record.legacy_cache_account
    cache = get_spotify_cache()
    if cache is not None and (scope or legacy):
        pending = _grant_details(record, ["cache_scope"] if scope else ["spotify_id"])
        # An already dispatched web read may still populate its retired cache.
        config = current_app.config
        buffer = config.get("SPOTIFY_READ_BUDGET_SECONDS", 20) + max(
            config.get("CACHE_DEFAULT_TTL", 300), config.get("CACHE_PLAYLIST_TTL", 60),
            config.get("CACHE_USER_TTL", 600), 120,
        )
        if utcnow() < record.observed_at + timedelta(seconds=buffer):
            return "pending", pending
        try:
            purge = cache.purge_grant_page if scope else cache.purge_account_page
            cursor, done = purge(scope or legacy, int(record.cache_cursor or 0), limit)
        except RedisError:
            return "pending", pending
        record.cache_cursor = str(cursor) if cursor else None
        if not done:
            return "pending", pending
    record.erased_at = utcnow()
    record.cache_scope = record.legacy_cache_account = record.cache_cursor = None
    return "erased", _grant_details(record, [])


def _settle(storage, lifecycle):
    controls = _controls()
    if not all(controls.withdrawal_is_settled(storage, ws) for ws in storage.scalars(_workspaces(lifecycle.user_id))):
        return False
    lifecycle.settled_at = utcnow()
    lifecycle.purge_at = lifecycle.settled_at + GRACE_PERIOD
    return True


def _account_grants_erased(storage, user_id):
    pending = storage.scalar(select(SpotifyGrantErasure.workspace_id).where(
        SpotifyGrantErasure.workspace_id.in_(_workspaces(user_id)),
        SpotifyGrantErasure.erased_at.is_(None),
    ).limit(1))
    if pending is not None:
        return False
    controls = _controls()
    for workspace_id in storage.scalars(_workspaces(user_id)):
        control = controls.read_control(storage, workspace_id)
        if not grant_erasure_complete(storage, workspace_id, control.generation):
            return False
    return True


def _erase_admissions(storage, user):
    from raccoon.services.invitations import erase_waitlist_data

    erase_waitlist_data(storage, user.id, user.email if user.email_verified else None)


def _erase(storage, user, lifecycle):
    workspaces = _workspaces(user.id)
    for workspace_id in storage.scalars(workspaces.order_by(Workspace.id)):
        lock_workspace_inventory(workspace_id, session=storage)
    _erase_admissions(storage, user)
    # Credentials reference only their grant, so the workspace sweep below cannot reach them.
    agent_grants.erase_workspaces(storage, workspaces)
    schedules = select(Schedule.id).where(Schedule.workspace_id.in_(workspaces))
    _delete_deferred_fires(storage, schedules)
    for table, criterion in _graph_children(workspaces):
        storage.execute(delete(table).where(criterion))
    # Explicit child deletes also work with SQLite configurations without FK
    # cascades. Delete in dependency order (snapshots before their executions).
    for table in reversed(db.metadata.sorted_tables):
        if table is Workspace.__table__ or table is AccountClosure.__table__:
            continue
        if table is ChatSpend.__table__:
            # The month's total stays. The row no longer names anybody.
            storage.execute(update(ChatSpend).where(ChatSpend.workspace_id.in_(workspaces)).values(workspace_id=None))
        elif "workspace_id" in table.c:
            storage.execute(delete(table).where(table.c.workspace_id.in_(workspaces)))
        elif "user_id" in table.c:
            storage.execute(delete(table).where(table.c.user_id == user.id))
    storage.execute(delete(Workspace).where(Workspace.user_id == user.id))
    storage.execute(delete(AccountClosure).where(AccountClosure.user_id == lifecycle.user_id))
    storage.execute(delete(User).where(User.id == user.id))
    # Cut off Google returns opened during the erasure transaction as well as
    # before it. The global sign-in lock remains held until commit.
    storage.merge(AccountErasureFence(id=1, purged_at=utcnow()))


def _grant_candidates(storage, after_id, limit):
    from raccoon.models.workspace_control import WorkspaceControl

    local_erased = select(SpotifyGrantErasure.workspace_id).where(
        SpotifyGrantErasure.workspace_id == Workspace.id,
        SpotifyGrantErasure.generation == WorkspaceControl.generation,
        SpotifyGrantErasure.local_erased_at.is_not(None),
    ).exists()
    cache_pending = select(SpotifyGrantErasure.workspace_id).where(
        SpotifyGrantErasure.workspace_id == Workspace.id,
        SpotifyGrantErasure.local_erased_at.is_not(None),
        SpotifyGrantErasure.erased_at.is_(None),
    ).exists()
    return list(storage.execute(select(Workspace.id, Workspace.user_id).join(
        WorkspaceControl, WorkspaceControl.workspace_id == Workspace.id,
    ).outerjoin(SpotifyConnection).where(
        Workspace.id > after_id,
        or_(
            and_(WorkspaceControl.state == "withdrawn", ~local_erased),
            and_(WorkspaceControl.state == "disconnected", SpotifyConnection.spotify_id.is_not(None)),
            cache_pending,
        ),
    ).order_by(Workspace.id).limit(limit)))


def _report_overdue_grants():
    from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident

    report_blocking_incident(BlockingIncident.OPERATION_UNAVAILABLE)


def _report_failed_maintenance():
    from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident

    report_blocking_incident(BlockingIncident.SERVER_FAILURE)


def _retryable_maintenance_conflict(error):
    # A busy account must not keep later accounts behind the same page cursor.
    return isinstance(error, DBAPIError) and getattr(error.orig, "pgcode", None) in {"55P03", "40P01", "40001"}


def _log_failed_maintenance(kind, key, error):
    # A failing account must not keep later accounts behind the page cursor either. Provider and
    # SQL exception messages can contain personal information, so the log names the ID and type only.
    logger.warning("Account maintenance step failed for %s %s (%s)", kind, key, type(error).__name__)


def _maintain_grants(storage, after_id, limit):
    candidates = _grant_candidates(storage, after_id, limit)
    storage.rollback()
    result = {
        "grants_erased": 0, "grants_pending": 0, "grants_overdue": 0, "grants_contended": 0, "grants_failed": 0,
        "retained_identifiers": [], "next_grant_after_id": None,
    }

    def report(outcome, details):
        result[f"grants_{outcome}"] += 1
        if details["overdue"]:
            result["grants_overdue"] += 1
        if details["retained_identifiers"]:
            result["retained_identifiers"].append(details)

    for workspace_id, user_id in candidates:
        try:
            pending = _erase_grant_page(storage, workspace_id, user_id, limit)
            storage.commit()
            if pending is not None:
                report("pending", pending)
            outcome, details = _sweep_retired_cache(storage, workspace_id, limit)
            storage.commit()
            if outcome is not None:
                report(outcome, details)
        except Exception as error:
            storage.rollback()
            if _retryable_maintenance_conflict(error):
                result["grants_contended"] += 1
            else:
                _log_failed_maintenance("workspace", workspace_id, error)
                result["grants_failed"] += 1
    if result["grants_overdue"]:
        _report_overdue_grants()
    if len(candidates) == limit:
        result["next_grant_after_id"] = candidates[-1].id
    return result


def maintain_page(storage, *, after_id=0, grant_after_id=0, limit=MAX_PAGE):
    """Advance one page, each account in its own transaction.

    An account or workspace whose step fails is rolled back, logged by ID and
    counted, and the page continues past it.
    """
    if not 1 <= limit <= MAX_PAGE:
        raise ValueError("Maintenance limit is out of range")
    candidates = list(storage.execute(select(AccountClosure.user_id, AccountClosure.purge_at).where(
        AccountClosure.user_id > after_id,
        AccountClosure.requested_at.is_not(None),
        or_(AccountClosure.purge_at.is_(None), AccountClosure.purge_at <= utcnow()),
    ).order_by(AccountClosure.user_id).limit(limit)))
    storage.rollback()
    result = dict(settled=0, purged=0, pending=0, failed=0, next_after_id=None, purged_without_grant_receipt=0)
    for user_id, purge_at in candidates:
        outcome = None
        missing_grant_receipt = False
        try:
            # Purge takes the signup lock before the account lock. Settlement
            # needs only the per-account lock and cannot erase an identity.
            if purge_at is not None:
                fence_account_mail(storage, user_id)
                lock_sign_in(storage)
            user = lock_account(storage, user_id)
            lifecycle = lifecycle_for(storage, user_id) if user else None
            if lifecycle is not None and lifecycle.requested_at is not None:
                now = utcnow()
                if lifecycle.purge_at is None:
                    outcome = "settled" if _settle(storage, lifecycle) else "pending"
                elif purge_at is not None and now >= lifecycle.purge_at:
                    missing_grant_receipt = not _account_grants_erased(storage, user_id)
                    # Closure starts the clock only after writes have settled.
                    # At expiry delete live SQL data even if the separate cache
                    # sweep has no receipt. App-written Redis cache keys have
                    # finite TTLs. An incomplete sweep still needs reporting.
                    _erase(storage, user, lifecycle)
                    outcome = "purged"
            storage.commit()
            if outcome is not None:
                result[outcome] += 1
            if missing_grant_receipt:
                result["purged_without_grant_receipt"] += 1
        except Exception as error:
            storage.rollback()
            if _retryable_maintenance_conflict(error):
                result["pending"] += 1
            else:
                _log_failed_maintenance("account", user_id, error)
                result["failed"] += 1
    if result["purged_without_grant_receipt"]:
        _report_overdue_grants()
    result["next_after_id"] = candidates[-1].user_id if len(candidates) == limit else None
    result.update(_maintain_grants(storage, grant_after_id, limit))
    if result["failed"] or result["grants_failed"]:
        _report_failed_maintenance()
    result["expired_public_cache"] = _delete_page(
        storage, ScrapedPlaylistCache.__table__, ScrapedPlaylistCache.expires_at <= utcnow(), limit,
    )
    result["expired_agent_rows"] = agent_grants.prune(storage, limit)
    storage.commit()
    return result
