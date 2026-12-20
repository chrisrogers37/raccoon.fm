"""
Shared service utilities to reduce CRUD boilerplate.

Provides common patterns for database commit safety, workspace lookup,
and entity ownership verification. Used across all service modules.
"""

import logging
from typing import Optional, Type

from sqlalchemy import text

from raccoon.models.db import Workspace, db

logger = logging.getLogger(__name__)


def begin_sqlite_write(storage) -> None:
    """Reserve SQLite's writer before checking values used by the write."""
    connection = storage.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def set_lock_timeout(storage, seconds) -> None:
    """Bound how long the current PostgreSQL transaction waits for any lock.

    The setting ends with the transaction. Production connects through a
    transaction-mode pooler, where a session-level setting would stay on the
    server connection and reach whichever client gets it next. The bound is at
    least 1 ms: PostgreSQL reads 0 as no limit.
    """
    storage.execute(text("SELECT set_config('lock_timeout', :timeout, true)"),
                    {"timeout": f"{max(1, int(seconds * 1000))}ms"})


def lock_not_available(error) -> bool:
    """Whether a database error is PostgreSQL's lock_not_available (55P03), as when lock_timeout runs out."""
    return getattr(getattr(error, "orig", None), "pgcode", None) == "55P03"


def lock_workspace_inventory(workspace_id: int, *, session=None, nowait=False) -> None:
    """Serialize writes to one workspace's inventory through commit on PostgreSQL.

    NO KEY UPDATE permits unrelated inserts with foreign keys to this workspace.

    A caller commits or rolls back before it calls Spotify, so no other
    write to this inventory waits on a Spotify call.
    """
    storage = session if session is not None else db.session
    storage.query(Workspace.id).filter_by(id=workspace_id).with_for_update(key_share=True, nowait=nowait).one()


def commit_failure(exception_class: Type[Exception], operation_name: str) -> Exception:
    """
    Build the exception for a failed commit, marked as one.

    The text names only the operation. The driver's message (SQL, bound
    values, host and port) stays in the log and the ``__cause__`` chain, so
    nothing that echoes ``str(error)`` can pass it to a client. Routes tell
    a failed commit from the same class's deliberate messages with
    ``is_commit_failure``.
    """
    error = exception_class(f"Failed to {operation_name}")
    error.commit_failed = True
    return error


def is_commit_failure(error: BaseException) -> bool:
    """Whether ``error`` was built by ``commit_failure``."""
    return getattr(error, "commit_failed", False) is True


def public_error(exception_class: Type[Exception], message: str) -> Exception:
    """
    Build an exception whose message is written for the user.

    Error handlers answer with a fixed message for each class, because an
    exception's text can carry an upstream cause. An exception built here
    carries its message as ``public_message``, which they answer with instead.
    """
    error = exception_class(message)
    error.public_message = message
    return error


def public_message(error: BaseException, default: str) -> str:
    """The message a handler answers ``error`` with: its public one, else ``default``."""
    return getattr(error, "public_message", None) or default


def safe_commit(
    operation_name: str,
    exception_class: Type[Exception] = Exception,
) -> None:
    """
    Commit the current database session with rollback on failure.

    Wraps db.session.commit() in a try/except. On success, logs an
    info message. On failure, rolls back, logs the error with
    exc_info, and raises the specified exception class.

    Args:
        operation_name: Human-readable description of the operation
            (used in log messages and exception text; the driver's
            message goes to the log only).
        exception_class: The exception class to raise on failure.
            Defaults to Exception.

    Raises:
        The specified exception_class with a message describing
        the failure.
    """
    try:
        db.session.commit()
        logger.info("Success: %s", operation_name)
    except Exception as e:
        db.session.rollback()
        logger.error(
            "Failed to %s: %s",
            operation_name,
            e,
            exc_info=True,
        )
        raise commit_failure(exception_class, operation_name) from e


def commit_or_stage(
    commit: bool,
    operation_name: str,
    exception_class: Type[Exception] = Exception,
) -> None:
    """
    Commit as ``safe_commit`` does, or stage the pending change.

    A mutator's keyword-only ``commit`` comes here. ``commit=False``
    flushes and lets any error propagate: nothing is committed or
    rolled back, and the caller owns the transaction (the playlist
    setup Save stages every write, then commits once).
    """
    if commit:
        safe_commit(operation_name, exception_class)
    else:
        db.session.flush()


def get_workspace_or_raise(
    workspace_id: int,
    exception_class: Optional[Type[Exception]] = None,
) -> Optional[Workspace]:
    """
    Look up a Workspace by its id.

    If exception_class is provided, raises it when the workspace is not
    found. If exception_class is None, returns None when not found.

    Args:
        workspace_id: The workspace's internal database ID.
        exception_class: Optional exception class to raise if the
            workspace is not found. If None, returns None instead of
            raising.

    Returns:
        The Workspace instance, or None if not found and no
        exception_class was specified.

    Raises:
        The specified exception_class if the workspace is not found and
        exception_class is not None.
    """
    workspace = db.session.get(Workspace, workspace_id)
    if not workspace and exception_class is not None:
        raise exception_class(f"Workspace {workspace_id} not found")
    return workspace


def get_owned_entity(
    entity_class,
    entity_id: int,
    workspace_id: int,
    exception_class: Type[Exception],
):
    """
    Fetch an entity by primary key and verify ownership.

    Uses db.session.get() to fetch the entity, then checks that
    entity.workspace_id matches the provided workspace_id.

    Args:
        entity_class: The SQLAlchemy model class to query.
        entity_id: The primary key ID of the entity.
        workspace_id: The expected owner's internal database workspace ID.
        exception_class: The exception class to raise if the entity
            is not found or ownership does not match.

    Returns:
        The entity instance.

    Raises:
        The specified exception_class if entity is not found or
        workspace_id does not match.
    """
    entity = db.session.get(entity_class, entity_id)
    if not entity or entity.workspace_id != workspace_id:
        raise exception_class(
            f"{entity_class.__name__} {entity_id} not found"
        )
    return entity


def ensure_private(api, playlist_id: str) -> bool:
    """
    Make a just-created playlist private; whether Spotify confirmed it.

    Spotify may ignore ``public=False`` on create when the account
    defaults to public, so a follow-up PUT forces private visibility.
    A failure is logged, never raised: the playlist exists either way.
    """
    try:
        api.update_playlist_details(playlist_id, public=False)
    except Exception:
        logger.warning(
            "Could not make playlist %s private",
            playlist_id,
            exc_info=True,
        )
        return False
    return True
