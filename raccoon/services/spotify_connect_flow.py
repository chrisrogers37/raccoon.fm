"""Short-lived Spotify authorization state, separate from the login session."""

import json
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from cachelib.file import FileSystemCache
from flask import current_app, request, session
from flask_session.filesystem import FileSystemSessionInterface

from raccoon.models.db import db
from raccoon.services.auth_notice import CONNECT_NOTICE
from raccoon.services.base import lock_workspace_inventory
from raccoon.services.credential_refresher import bound_lock_wait

ATTEMPT_TTL_SECONDS = 15 * 60


def init_spotify_flow_store(app):
    if isinstance(app.session_interface, FileSystemSessionInterface):
        login_dir = Path(app.config["SESSION_FILE_DIR"])
        # The login cache prunes entries with the earliest expiry at its
        # capacity limit. It must not immediately evict a fresh OAuth flow.
        cache_dir = login_dir.with_name(f"{login_dir.name}_spotify_oauth")
        app.extensions["spotify_flow_cache"] = FileSystemCache(str(cache_dir))


class SpotifyConnectFlow:
    """Use the configured Redis or filesystem session store under a separate key.

    Flask saves the login session as a whole at the end of the request. Keeping
    OAuth state outside that record lets a callback safely release its lock
    for the provider calls. A new stage or start can replace its state meanwhile.
    """

    def __init__(self, workspace_id: int):
        self.workspace_id = workspace_id
        self.interface = current_app.session_interface
        self.cache = current_app.extensions.get("spotify_flow_cache")
        self.sid = session.sid
        digest = sha256(f"{workspace_id}:{self.sid}".encode()).hexdigest()
        self.key = f"spotify-oauth:{self.interface.key_prefix}{digest}"
        self.notice_key = f"{self.key}:notice"

    def read(self):
        flow = self._read(self.key)
        notice = self._read(self.notice_key)
        if flow is None:
            return notice or {}
        if notice and notice.get("version") == flow.get("version"):
            flow[CONNECT_NOTICE] = notice[CONNECT_NOTICE]
        return flow

    def _read(self, key):
        if self.cache is not None:
            return self.cache.get(key)
        value = self.interface.client.get(key)
        return json.loads(value) if value is not None else None

    def write(self, flow):
        notice = flow.get(CONNECT_NOTICE)
        active = {key: value for key, value in flow.items() if key != CONNECT_NOTICE}
        deadline = flow.get("expires_at", flow.get("candidate", {}).get("expires_at", 0))
        self._write(self.key, active, int(deadline - time.time()))
        # A notice can outlive the candidate and verifier.
        self._write(
            self.notice_key,
            {"version": flow.get("version"), CONNECT_NOTICE: notice} if notice is not None else {},
            int(current_app.permanent_session_lifetime.total_seconds()),
        )

    def _write(self, key, value, ttl):
        if self.cache is not None:
            saved = self.cache.set(key, value, timeout=ttl) if value and ttl > 0 else self.cache.delete(key)
            if not saved:
                raise OSError("Unable to save Spotify authorization")
        elif not value or ttl <= 0:
            self.interface.client.delete(key)
        elif not self.interface.client.set(key, json.dumps(value), ex=ttl):
            raise OSError("Unable to save Spotify authorization")

    @contextmanager
    def locked(self):
        try:
            bound_lock_wait(db.session)
            lock_workspace_inventory(self.workspace_id)
            yield self.read()
        finally:
            # The flow store is independent. This transaction only held its lock.
            db.session.rollback()

    def is_current(self, state):
        """Called under the same workspace lock immediately before the grant write."""
        flow = self._read(self.key) or {}
        if flow.get("version") != state or flow.get("expires_at", 0) <= time.time():
            return False
        login = self.interface.open_session(current_app, request)
        return login is not None and login.sid == self.sid and login.get("workspace_id") == self.workspace_id

    def lock_and_check(self, storage, state):
        """Check the flow in the transaction that records a provider refusal."""
        lock_workspace_inventory(self.workspace_id, session=storage)
        return self.is_current(state)


def staged_app(flow):
    candidate = flow.get("candidate")
    if candidate and candidate["expires_at"] > time.time():
        return candidate
    return None
