"""Transaction-scoped workspace controls and Spotify dispatch authorization."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import NoResultFound, OperationalError
from sqlalchemy.orm import Session

from raccoon.enums import ConnectionStatus
from raccoon.models.db import JobExecution, Schedule, SpotifyConnection, Workspace, db
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services.activity_mail_fence import cancel_spotify_deliveries, fence_account_mail
from raccoon.services.base import begin_sqlite_write, lock_not_available, lock_workspace_inventory, set_lock_timeout
from raccoon.services.connection_incidents import (
    lock_broken_grant,
    record_enabled_routine,
    record_withdrawal,
    routine_affected,
)
from raccoon.services.starter_provenance import STARTER_OUTCOME_VERSION
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy, check_spotify_under_lock

logger = logging.getLogger(__name__)
# Maximum wait for the workspace row, also sent to the caller as its retry hint on contention.
DISPATCH_LOCK_TIMEOUT_SECONDS = 10
# Maximum wait for a claim. An open read budget uses NOWAIT for the row lock.
CLAIM_LOCK_TIMEOUT_SECONDS = 2
_nonblocking_dispatch = ContextVar("nonblocking_workspace_dispatch", default=False)


@contextmanager
def nonblocking_workspace_dispatch():
    """A worker resuming a read budget defers immediately if its pre-send workspace row is locked."""
    token = _nonblocking_dispatch.set(True)
    try:
        yield
    finally:
        _nonblocking_dispatch.reset(token)


@dataclass(frozen=True)
class ControlStatus:
    state: str = "active"
    generation: int = 0
    changed_at: datetime | None = None
    cancel_queued_before: datetime | None = None

    @property
    def blocks_spotify(self):
        return self.state in {"disconnected", "withdrawn"}

    def to_dict(self):
        return {"state": self.state, "generation": self.generation, "paused": self.state == "paused"}


class WorkspaceAdmissionBlocked(RuntimeError):
    def __init__(self, state):
        self.code = f"workspace_{state}"
        super().__init__(f"This workspace is {state}.")


def read_control(storage, workspace_id):
    row = storage.execute(
        select(
            WorkspaceControl.state, WorkspaceControl.generation, WorkspaceControl.changed_at,
            WorkspaceControl.cancel_queued_before,
        )
        .where(WorkspaceControl.workspace_id == workspace_id)
    ).one_or_none()
    return ControlStatus(*row) if row is not None else ControlStatus()


def lock_control(storage, workspace_id, *, shared=False, nowait=False):
    if storage.get_bind().dialect.name == "sqlite":
        begin_sqlite_write(storage)
    if shared:
        storage.execute(select(Workspace.id).where(Workspace.id == workspace_id)
                        .with_for_update(read=True, nowait=nowait)).one()
    else:
        lock_workspace_inventory(workspace_id, session=storage, nowait=nowait)
    return read_control(storage, workspace_id)


def lock_claim_control(storage, workspace_id, *, nowait=False):
    """Share-lock the workspace row for a claim, or return None when the row lock is unavailable.

    A savepoint keeps the claim's transaction usable after the wait times out. The
    bound stays for the rest of that transaction, whose later statements wait on no
    lock another transaction can have.
    """
    if storage.get_bind().dialect.name != "postgresql":
        return lock_control(storage, workspace_id, shared=True)
    try:
        with storage.begin_nested():
            set_lock_timeout(storage, CLAIM_LOCK_TIMEOUT_SECONDS)
            return lock_control(storage, workspace_id, shared=True, nowait=nowait)
    except OperationalError as error:
        if not lock_not_available(error):
            raise
        return None


def _set_control(storage, workspace_id, state, generation, *, current):
    from raccoon.services.operations.wake import OPERATION_CHANNEL

    postgres = storage.get_bind().dialect.name == "postgresql"
    now = storage.scalar(select(func.clock_timestamp())) if postgres else datetime.now(timezone.utc)
    cutoff = now if state == "paused" else current.cancel_queued_before
    storage.merge(WorkspaceControl(
        workspace_id=workspace_id, state=state, generation=generation, changed_at=now, cancel_queued_before=cutoff,
    ))
    if postgres:
        storage.execute(select(func.pg_notify(OPERATION_CHANNEL, "")))
    return ControlStatus(state, generation, now, cutoff)


def set_workspace_paused(storage, workspace_id, paused):
    from raccoon.services.schedule_notifications import invalidate_on_commit

    current = lock_control(storage, workspace_id)
    state = "paused" if paused else "active"
    if current.blocks_spotify or current.state == state:
        return current
    status = _set_control(storage, workspace_id, state, current.generation, current=current)
    if paused:
        cancel_queued(storage, workspace_id, status.changed_at, pause_cancellation())
    elif routine_affected(storage, workspace_id, status):
        record_enabled_routine(storage, lock_broken_grant(storage, workspace_id, status))
    invalidate_on_commit(storage)
    return status


def _not_written(code, message):
    return {
        "success": False, "category": "error", "retryable": False,
        "error_code": code, "target_status": "not_written", "message": message,
    }


def ended_before_write():
    return _not_written("spotify_access_ended", "Spotify access ended before this operation could write.")


def pause_cancellation():
    return _not_written("workspace_paused", "This operation was canceled when the workspace was paused.")


def withdraw_workspace(storage, workspace_id, *, cause="local_withdrawal"):
    """Fence dispatch, clear the grant and cancel queued work in one transaction."""

    current = lock_control(storage, workspace_id)
    if current.state == "withdrawn":
        return current
    status = _set_control(storage, workspace_id, "withdrawn", current.generation + 1, current=current)
    cancel_spotify_deliveries(storage, workspace_id)
    record_withdrawal(storage, workspace_id, current, status, cause)
    storage.execute(update(SpotifyConnection).where(SpotifyConnection.workspace_id == workspace_id).values(
        client_id=None, encrypted_refresh_token=None, status=ConnectionStatus.UNCHECKED,
        status_changed_at=status.changed_at, broken_reason=None,
        credential_generation=SpotifyConnection.credential_generation + 1,
    ))
    storage.execute(update(Schedule).where(
        Schedule.workspace_id == workspace_id, Schedule.is_enabled.is_(True),
    ).values(is_enabled=False, definition_changed_at=status.changed_at))
    cancel_queued(storage, workspace_id, status.changed_at, ended_before_write())
    if storage.get_bind().dialect.name == "postgresql":
        from raccoon.services.operations.wake import SCHEDULE_CHANNEL

        storage.execute(select(func.pg_notify(SCHEDULE_CHANNEL, "")))
    return status


def cancel_queued(storage, workspace_id, now, result, *, operation_id=None):
    from raccoon.services.operations.wake import COMPLETION_CHANNEL

    # A claim may hold a queue row while waiting for the workspace lock.
    # Skip it here. The claim will apply the durable generation or pause cutoff.
    queued = select(JobExecution.id).where(
        JobExecution.workspace_id == workspace_id, JobExecution.kind.is_not(None), JobExecution.state == "queued",
    ).with_for_update(skip_locked=True)
    if operation_id is not None:
        queued = queued.where(JobExecution.id == operation_id)
    canceled = storage.scalars(update(JobExecution).where(JobExecution.id.in_(queued)).values(
        state="failed", status="failed", completed_at=now, error_message=result["message"],
        lease_owner=None, lease_expires_at=None, heartbeat_at=None, journal={"result": result},
        starter_outcome_version=case((JobExecution.starter_incarnation.is_not(None), STARTER_OUTCOME_VERSION),
                                     else_=JobExecution.starter_outcome_version),
        starter_outcome=case((JobExecution.starter_incarnation.is_not(None), "failed"),
                             else_=JobExecution.starter_outcome),
    ).returning(JobExecution.id)).all()
    if storage.get_bind().dialect.name == "postgresql":
        for canceled_id in canceled:
            storage.execute(select(func.pg_notify(COMPLETION_CHANNEL, str(canceled_id))))


def disconnect_workspace(storage, workspace_id):
    user_id = storage.scalar(select(Workspace.user_id).where(Workspace.id == workspace_id))
    if user_id is not None:
        fence_account_mail(storage, user_id)
    current = lock_control(storage, workspace_id)
    if current.state == "disconnected" and can_start_connect(storage, workspace_id, current):
        # A reconnect can already have started while the workspace is disconnected.
        return _set_control(storage, workspace_id, "disconnected", current.generation + 1, current=current)
    return withdraw_workspace(storage, workspace_id, cause="owner_disconnected")


def withdrawal_is_settled(storage, workspace_id):
    """The worker has locally settled every outstanding operation from this workspace."""
    return read_control(storage, workspace_id).state == "withdrawn" and storage.scalar(
        select(JobExecution.id).where(
            JobExecution.workspace_id == workspace_id, JobExecution.kind.is_not(None),
            JobExecution.state.in_(("queued", "running", "compensating")),
        ).limit(1)
    ) is None


def reopen_workspace(storage, workspace_id):
    current = lock_control(storage, workspace_id)
    if current.state != "withdrawn":
        return current
    if not withdrawal_is_settled(storage, workspace_id) or _has_spotify_identity(storage, workspace_id):
        raise WorkspaceAdmissionBlocked("withdrawn")
    return _set_control(storage, workspace_id, "disconnected", current.generation + 1, current=current)


def _has_spotify_identity(storage, workspace_id):
    return storage.scalar(select(SpotifyConnection.id).where(
        SpotifyConnection.workspace_id == workspace_id, SpotifyConnection.spotify_id.is_not(None),
    )) is not None


def can_start_connect(storage, workspace_id, control):
    return control.state != "withdrawn" and (
        control.state != "disconnected" or not _has_spotify_identity(storage, workspace_id)
    )


def accept_connect(storage, workspace_id, control_generation, *, has_refresh_token):
    """Called under the workspace lock in the credential storage transaction."""
    current = read_control(storage, workspace_id)
    _check_attempt(storage, workspace_id, current, control_generation)
    if current.state == "disconnected":
        if not has_refresh_token:
            raise SpotifyDispatchBlocked()
        current = _set_control(storage, workspace_id, "paused", current.generation + 1, current=current)
    return current


def _check_attempt(storage, workspace_id, current, generation):
    if current.generation != generation or not can_start_connect(storage, workspace_id, current):
        raise SpotifyDispatchBlocked()


def require_current_attempt(workspace_id, generation):
    with Session(db.engine) as storage:
        if storage.get(Workspace, workspace_id) is None:
            raise SpotifyDispatchBlocked()
        _check_attempt(storage, workspace_id, read_control(storage, workspace_id), generation)


def lock_dispatch_control(storage, workspace_id, *, busy_retry_after=None):
    wait_started_at = datetime.now(timezone.utc)
    try:
        # Post-send credential storage must still finish its existing recovery path.
        return lock_control(storage, workspace_id, nowait=busy_retry_after is not None and _nonblocking_dispatch.get())
    except NoResultFound as error:
        raise SpotifyDispatchBlocked() from error
    except OperationalError as error:
        if busy_retry_after is None or not lock_not_available(error):
            raise
        logger.warning("Workspace %s is locked; the Spotify request was deferred before send", workspace_id)
        raise SpotifyDispatchBusy(retry_after=busy_retry_after, wait_started_at=wait_started_at).for_caller() from error


@contextmanager
def _locked_dispatch(engine, workspace_id):
    with Session(engine) as storage, storage.begin():
        if engine.dialect.name == "postgresql":
            set_lock_timeout(storage, DISPATCH_LOCK_TIMEOUT_SECONDS)
        current = lock_dispatch_control(storage, workspace_id, busy_retry_after=DISPATCH_LOCK_TIMEOUT_SECONDS)
        yield storage, current


@contextmanager
def reserve_attempt_dispatch(workspace_id, generation):
    with _locked_dispatch(db.engine, workspace_id) as (storage, current):
        _check_attempt(storage, workspace_id, current, generation)
        check_spotify_under_lock(storage)
        yield


@contextmanager
def reserve_operation_dispatch(engine, workspace_id):
    """Fence an operation's authenticated and public Spotify transport alike."""
    with _locked_dispatch(engine, workspace_id) as (storage, current):
        if current.blocks_spotify:
            raise SpotifyDispatchBlocked()
        check_spotify_under_lock(storage)
        yield


@contextmanager
def reserve_grant_dispatch(workspace_id, connection_id, credential_generation, control_generation=0):
    """Hold the workspace lock through the transport's write to its socket."""
    with _locked_dispatch(db.engine, workspace_id) as (storage, current):
        if current.blocks_spotify:
            raise SpotifyDispatchBlocked()
        require_current_grant(
            connection_id, credential_generation, control_generation, storage=storage, workspace_id=workspace_id,
        )
        check_spotify_under_lock(storage)
        yield


def grant_dispatch_hooks(workspace_id, connection_id, credential_generation, control_generation):
    """Bind both Spotify client dispatch checks to the same grant."""
    grant = (connection_id, credential_generation, control_generation)
    return {
        "reserve_dispatch": partial(reserve_grant_dispatch, workspace_id, *grant),
        "before_dispatch": partial(require_current_grant, *grant, workspace_id=workspace_id),
    }


def require_current_grant(
    connection_id, credential_generation, control_generation=0, *, storage=None, workspace_id=None,
):
    """Authorize one outbound attempt using a fresh read of its bound credential."""
    if storage is None:
        with Session(db.engine) as own_storage:
            return require_current_grant(
                connection_id, credential_generation, control_generation,
                storage=own_storage, workspace_id=workspace_id,
            )
    _require_grant(
        storage, connection_id, credential_generation, control_generation, (ConnectionStatus.OK,),
        workspace_id=workspace_id,
    )


def require_retained_grant_for_probe(connection_id, credential_generation, control_generation, *, storage):
    """Check consent at the token endpoint under the credential writer's lock."""
    require_retained_grant(connection_id, credential_generation, control_generation, storage=storage)


def require_retained_grant(connection_id, credential_generation, control_generation, *, storage, workspace_id=None):
    """Check the exact retained grant, including when Spotify's app cannot currently act."""
    _require_grant(
        storage, connection_id, credential_generation, control_generation,
        (ConnectionStatus.OK, ConnectionStatus.BROKEN), workspace_id=workspace_id,
    )


def _require_grant(storage, connection_id, credential_generation, control_generation, statuses, *, workspace_id=None):
    statement = select(SpotifyConnection.id).join(Workspace, Workspace.id == SpotifyConnection.workspace_id).outerjoin(
        WorkspaceControl, WorkspaceControl.workspace_id == SpotifyConnection.workspace_id,
    ).where(
        SpotifyConnection.id == connection_id,
        SpotifyConnection.credential_generation == credential_generation,
        SpotifyConnection.control_generation == control_generation,
        SpotifyConnection.status.in_(statuses),
        SpotifyConnection.control_generation == func.coalesce(WorkspaceControl.generation, 0),
        (WorkspaceControl.state.is_(None) | WorkspaceControl.state.in_(("active", "paused"))),
    )
    if workspace_id is not None:
        statement = statement.where(SpotifyConnection.workspace_id == workspace_id)
    if storage.scalar(statement) is None:
        raise SpotifyDispatchBlocked()
