"""Local connection facts, recorded under the workspace writer's lock with their cause."""

from datetime import datetime, timezone

from sqlalchemy import select, update

from raccoon.enums import BrokenReason, ConnectionStatus
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.activity_feed import insert_feed_event
from raccoon.models.db import Schedule, SpotifyConnection


def _break_key(connection, reason):
    return f"{connection.control_generation}:{connection.credential_generation}:{reason.value}"


def opening_reason(event):
    """Read back the reason kept in an opening's source key."""
    return event.source_id.rsplit(":", 1)[-1]


def _lock_connection(storage, workspace_id, *conditions):
    return storage.scalar(select(SpotifyConnection).where(
        SpotifyConnection.workspace_id == workspace_id, *conditions,
    ).with_for_update(key_share=True).execution_options(populate_existing=True))


def _open_root(storage, workspace_id):
    return storage.scalar(select(Event).where(
        Event.workspace_id == workspace_id, Event.source_kind == "connection",
        Event.type == "connection_paused", Event.transition == "opened", Event.state == "open",
    ))


def routine_affected(storage, workspace_id, control):
    return control.state == "active" and storage.scalar(select(Schedule.id).where(
        Schedule.workspace_id == workspace_id, Schedule.is_enabled.is_(True),
    ).limit(1)) is not None


def record_break(storage, connection, reason, now, *, activity_id=None):
    """One opening for a paused workspace, even when several routines lose access."""
    owner = connection.workspace_id
    key = _break_key(connection, reason)
    fact = dict(workspace_id=owner, source_kind="connection", source_id=key, type="connection_paused",
                local_only=True, occurred_at=now)
    root = _open_root(storage, owner)
    if root is None:
        insert_feed_event(storage.connection(), **fact, transition="opened", state="open")
        root = _open_root(storage, owner)
    elif key != root.source_id:
        insert_feed_event(storage.connection(), **fact, transition=f"reason_{reason.value}", root_id=root.id)
    if activity_id is not None:
        # The original health log remains the source of its historical link. Its
        # sparse incident survives the grant scrub, which deletes the raw log.
        storage.execute(update(Event).where(
            Event.workspace_id == owner, Event.source_kind == "activity", Event.activity_id == activity_id,
        ).values(root_id=root.id))


def lock_broken_grant(storage, workspace_id, control):
    """Check under the connection lock before an enabled routine takes its row lock.

    Connects replacing an existing token can serialize on the connection alone.
    Only a broken grant needs to hold up a routine write for this check.
    """
    if control.state != "active":
        return None
    return _lock_connection(
        storage, workspace_id, SpotifyConnection.status == ConnectionStatus.BROKEN,
        SpotifyConnection.control_generation == control.generation,
        SpotifyConnection.broken_reason.in_(tuple(BrokenReason)),
    )


def record_enabled_routine(storage, broken_grant):
    if broken_grant is not None:
        record_break(storage, broken_grant, BrokenReason(broken_grant.broken_reason), datetime.now(timezone.utc))


def record_withdrawal(storage, workspace_id, control, status, cause):
    """Capture the grant and enabled-routine evidence before either is cleared.

    The scrub worker fills the corresponding erasure receipt. Its existing
    projection coalesces with this local root by workspace and withdrawal generation.
    """
    connection = _lock_connection(storage, workspace_id)
    affected = routine_affected(storage, workspace_id, control)
    fact = dict(workspace_id=workspace_id, local_only=True, occurred_at=status.changed_at)
    insert_feed_event(storage.connection(), **fact, source_kind="withdrawal", source_id=str(status.generation),
                      transition="recorded", type="grant_withdrawal")
    receipt_id = storage.scalar(select(Event.id).where(
        Event.workspace_id == workspace_id, Event.source_kind == "withdrawal",
        Event.source_id == str(status.generation), Event.transition == "recorded",
    ))
    generation = connection.credential_generation if connection is not None else 0
    insert_feed_event(storage.connection(), **fact, source_kind="withdrawal_fact",
                      source_id=f"{control.generation}:{generation}:{cause}", type="grant_withdrawal",
                      transition="routine_affected" if affected else "routine_unaffected", root_id=receipt_id)
    if cause == "provider_revoked" and affected and connection is not None:
        record_break(storage, connection, BrokenReason.ACCESS_REVOKED, status.changed_at)
    root = _open_root(storage, workspace_id)
    if root is not None:
        # Withdrawal clears the targets of *all* routines, even when a prior
        # app refusal already paused the enabled ones.
        insert_feed_event(storage.connection(), **fact, source_kind="connection",
                          source_id=f"withdrawal:{status.generation}", transition="grant_ended",
                          type=root.type, root_id=root.id)


def resolve_connection(storage, connection, now):
    """Only the verified connect transaction can settle a connection incident."""
    root = _open_root(storage, connection.workspace_id)
    if root is None:
        return
    insert_feed_event(storage.connection(), workspace_id=connection.workspace_id, source_kind="connection",
                      source_id=root.source_id, transition="resolved", type=root.type, root_id=root.id,
                      local_only=True, occurred_at=now)
    root.state = "resolved"
