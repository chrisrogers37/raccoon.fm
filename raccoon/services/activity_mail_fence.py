"""Serialize owner mail with changes that revoke the right to submit it."""

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from sqlalchemy import func, select, update
from sqlalchemy.exc import TimeoutError as SQLTimeout
from sqlalchemy.orm import Session

from raccoon.models.activity_email import UNSUBMITTED, ActivityEmailDelivery
from raccoon.models.activity_feed import WorkspaceFeedEvent
from raccoon.models.db import db
from raccoon.services.base import begin_sqlite_write, lock_not_available, set_lock_timeout

_MAIL_NAMESPACE = 0x4D41494C
_MAIL_WAIT_SECONDS = 10
_memory_mail = Lock()


def _sqlite_busy(error):
    return (getattr(error, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def mail_lock_busy(error):
    return lock_not_available(error) or _sqlite_busy(error.orig)


@contextmanager
def _sqlite_fence(engine, user_id, *, wait):
    # SQLite's writer lock would also stop playlist work during SMTP. File-backed
    # deployments share this mail-only lock across processes. In-memory test
    # databases need only a mutex. Neither holds the application database during I/O.
    database = engine.url.database
    if database in (None, "", ":memory:"):
        acquired = _memory_mail.acquire(timeout=_MAIL_WAIT_SECONDS if wait else 0)
        if wait and not acquired:
            raise SQLTimeout("Owner mail is still in flight")
        try:
            yield acquired
        finally:
            if acquired:
                _memory_mail.release()
        return

    import fcntl

    # The holder unlinks the empty sidecar before releasing its lock. A
    # contender that opened the old inode must retry on the current path.
    path = Path(f"{database}.activity-mail-{user_id}.lock")
    deadline = time.monotonic() + _MAIL_WAIT_SECONDS
    while True:
        with path.open("ab") as fence:
            try:
                fcntl.flock(fence, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                try:
                    current = os.path.samestat(os.fstat(fence.fileno()), path.stat())
                except FileNotFoundError:
                    current = False
                if current:
                    try:
                        yield True
                    finally:
                        path.unlink()
                    return
        if not wait:
            yield False
            return
        if time.monotonic() >= deadline:
            raise SQLTimeout("Owner mail is still in flight")
        time.sleep(0.01)


@contextmanager
def try_mail_submission(user_id):
    """Take the independent account mail fence without waiting inside preparation."""
    if db.engine.dialect.name == "postgresql":
        with Session(db.engine) as fence, fence.begin():
            yield fence.scalar(select(func.pg_try_advisory_xact_lock(_MAIL_NAMESPACE, user_id)))
    else:
        with _sqlite_fence(db.engine, user_id, wait=False) as acquired:
            yield acquired


def fence_account_mail(storage, user_id):
    """Wait before taking application write locks for an explicit owner change or erasure."""
    if storage.get_bind().dialect.name == "postgresql":
        set_lock_timeout(storage, _MAIL_WAIT_SECONDS)
        storage.execute(select(func.pg_advisory_xact_lock(_MAIL_NAMESPACE, user_id)))
    else:
        with _sqlite_fence(storage.get_bind(), user_id, wait=True):
            # New submissions must take this writer before they can prepare.
            begin_sqlite_write(storage)


def cancel_deliveries(storage, workspace_id, *, activity_type=None, event_ids=None):
    """Cancel a workspace's unsubmitted mail in the caller's transaction."""
    query = update(ActivityEmailDelivery).where(ActivityEmailDelivery.workspace_id == workspace_id,
                                                ActivityEmailDelivery.state.in_(UNSUBMITTED))
    if activity_type is not None:
        query = query.where(ActivityEmailDelivery.activity_type == activity_type)
    if event_ids is not None:
        query = query.where(ActivityEmailDelivery.event_id.in_(event_ids))
    return storage.execute(query.values(state="canceled").execution_options(synchronize_session=False)).rowcount


def cancel_spotify_deliveries(storage, workspace_id):
    """The grant writer invalidates pending Spotify mail at the authoritative transition."""
    sensitive = select(WorkspaceFeedEvent.id).where(
        WorkspaceFeedEvent.workspace_id == workspace_id, WorkspaceFeedEvent.local_only.is_(False),
    )
    return cancel_deliveries(storage, workspace_id, event_ids=sensitive)
