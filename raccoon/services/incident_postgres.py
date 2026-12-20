"""Run one PostgreSQL alert transaction at a time, within the caller's wall-clock budget."""

import os
import socket
from concurrent.futures import Future
from contextvars import ContextVar
from threading import Lock, Thread
from time import monotonic

from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError

_attempt = ContextVar("incident_postgres_attempt", default=None)


class _Attempt:
    def __init__(self, deadline):
        self.deadline = deadline
        self.lock = Lock()
        self.socket = None
        self.expired = False

    def check(self):
        if monotonic() >= self.deadline:
            raise TimeoutError("Incident reporting deadline expired")

    def watch(self, connection):
        with self.lock:
            # Own a duplicate so closing or recycling the driver connection cannot reuse our descriptor.
            if self.socket is not None:
                self.socket.close()
            self.socket = socket.socket(fileno=os.dup(connection.fileno()))
            if self.expired:
                self._shutdown()
                connection.close()
                raise TimeoutError("Incident reporting deadline expired")

    def expire(self):
        with self.lock:
            self.expired = True
            self._shutdown()

    def _shutdown(self):
        if self.socket is not None:
            try:
                # Interrupt libpq even when PostgreSQL already executed the statement or COMMIT.
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        with self.lock:
            if self.socket is not None:
                self.socket.close()
                self.socket = None
            return self.expired


def watch_postgres_io(engine, *, pre_ping):
    """Attach the current report's deadline before driver initialization, stale checks and transaction I/O."""
    @event.listens_for(engine, "do_connect")
    def before_connect(dialect, record, args, kwargs):
        if attempt := _attempt.get():
            attempt.check()

    @event.listens_for(engine, "connect", insert=True)
    def connected(connection, record):
        if attempt := _attempt.get():
            attempt.watch(connection)
        record.info["new_incident_connection"] = True

    @event.listens_for(engine, "checkout")
    def checkout(connection, record, proxy):
        if attempt := _attempt.get():
            attempt.watch(connection)
            attempt.check()
        # SQLAlchemy's built-in pre-ping runs before checkout listeners. Ping here so
        # a lost reply can be interrupted, and let the pool replace a disconnected entry.
        if record.info.pop("new_incident_connection", False) or not pre_ping:
            return
        try:
            if not engine.dialect.do_ping(connection):
                raise DisconnectionError()
        except engine.dialect.dbapi.Error as error:
            if engine.dialect.is_disconnect(error, connection, None):
                raise DisconnectionError() from error
            raise


class PostgresReports:
    def __init__(self):
        self.slot = Lock()

    def run(self, timeout, enqueue_incident, incident, engine):
        deadline = monotonic() + timeout
        if not self.slot.acquire(timeout=timeout):
            raise TimeoutError("Incident reporter is busy")
        result = Future()
        attempt = _Attempt(deadline)

        def work():
            _attempt.set(attempt)
            try:
                attempt.check()
                queued = enqueue_incident(incident, engine)
            except BaseException as error:
                result.set_exception(error)
            else:
                result.set_result(queued)
            finally:
                try:
                    if attempt.close():
                        # A timeout just after COMMIT may have shut down an otherwise idle pool entry.
                        engine.dispose()
                finally:
                    self.slot.release()

        try:
            thread = Thread(target=work, name="incident-postgres", daemon=True)
            thread.start()
        except BaseException:
            self.slot.release()
            raise
        try:
            return result.result(timeout=max(0, deadline - monotonic()))
        except TimeoutError:
            # The slot stays with this worker until libpq and the pool release the connection.
            attempt.expire()
            raise
