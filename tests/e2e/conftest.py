"""Behaviour tests: the running harness app, driven over HTTP, against the fake Spotify.

``scripts/harness.sh e2e`` runs these as a harness process (empty environment,
network guard on, only the harness's own ports reachable), with
RACCOON_E2E_APP_URL, RACCOON_E2E_FAKE_URL and RACCOON_E2E_FAKE_GOOGLE_URL
naming the harness app, the fake Spotify and the fake Google. A plain
``pytest tests/`` has none of them, so nothing here is collected.

Each test signs in through the fake Google as a seeded person, saves that
person's own Spotify app and connects it through the fake Spotify, acts
through the app's own routes as the browser would, and checks Spotify's side
of the outcome in the fake's own state (``/_fake/playlists/{id}``), not in
what the app reports.
"""

import hashlib
import os
import re
import socket
import time
from contextlib import contextmanager
from urllib.parse import urljoin

import pytest
import redis
import requests
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from config import HarnessConfig
from harness.connection_check import unregistered_apps
from harness.fake_spotify.store import spotify_id
from raccoon.services.worker_control import WorkerControlClient

APP = os.environ.get("RACCOON_E2E_APP_URL", "")
FAKE = os.environ.get("RACCOON_E2E_FAKE_URL", "")
FAKE_GOOGLE = os.environ.get("RACCOON_E2E_FAKE_GOOGLE_URL", "")

if not (APP and FAKE and FAKE_GOOGLE):
    collect_ignore_glob = ["test_*.py"]
else:
    from tests.e2e.owner_clients import connection as connection
    from tests.e2e.owner_clients import owner as owner
    from tests.e2e.owner_clients import owner_cli as owner_cli
    from tests.e2e.owner_clients import terminal_cli as terminal_cli


def pid(key: str) -> str:
    """A seeded playlist's Spotify ID (harness/fake_spotify/seed.json)."""
    return spotify_id("playlist", key)


def greets(html: str, display_name: str) -> bool:
    """Library greets the user by name: "Welcome back, ..." or
    "Welcome to raccoon.fm, ...", whichever it decides they are."""
    return re.search(rf"Welcome[^<]*{re.escape(display_name)}", html) is not None


class Fake:
    """The fake Spotify's control routes: its state, as the tests check it."""

    before_reset = None

    def _get(self, path: str):
        resp = requests.get(f"{FAKE}/_fake/{path}", timeout=10)
        resp.raise_for_status()
        return resp.json()

    def playlist(self, playlist_id: str) -> dict:
        return self._get(f"playlists/{playlist_id}")

    def playlists(self, *, dates: bool = False) -> list:
        """Every playlist, with ``dates`` also when each row was added, which tells copies of a song apart."""
        return self._get("playlists?dates" if dates else "playlists")

    def add_playlists(self, specs: list) -> list:
        """Give seeded users more playlists until the reset (Store.add_collection); their IDs, in order."""
        resp = requests.post(f"{FAKE}/_fake/playlists", json={"playlists": specs}, timeout=10)
        assert resp.status_code == 201, resp.text
        return resp.json()

    def uris(self, playlist_id: str) -> list:
        return self.playlist(playlist_id)["uris"]

    def display_name(self, user: str) -> str:
        return next(u["display_name"] for u in self._get("users") if u["id"] == user)

    def violations(self) -> list:
        return self._get("violations")

    def calls(self) -> list:
        """Each Web API call the fake let in since its reset, with the app its token was issued to."""
        return self._get("calls")

    def wait_for_playlist_mutations(self, *, timeout=10):
        deadline = time.monotonic() + timeout
        while True:
            calls = self.calls()
            if all(call["completed"] for call in calls if "attempt_id" in call):
                return calls
            assert time.monotonic() < deadline, "Fake Spotify still has outstanding playlist mutations"
            time.sleep(.05)

    def arm(self, **spec) -> None:
        """Arm a fault (harness/fake_spotify/faults.py); the reset clears it."""
        resp = requests.post(f"{FAKE}/_fake/faults", json=spec, timeout=10)
        assert resp.status_code == 201, resp.text

    def release(self) -> None:
        """End every armed slow fault's hold, now and for its later firings (faults.py); the reset clears them."""
        resp = requests.post(f"{FAKE}/_fake/faults/release", timeout=10)
        assert resp.status_code == 200, resp.text

    def faults(self) -> list:
        return self._get("faults")


# The app's tables, Alembic's row aside, in the order the reset locks them.
APP_TABLES = (
    "SELECT string_agg(format('%I.%I', schemaname, tablename), ', ' ORDER BY tablename) FROM pg_tables "
    "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
)
DEADLOCK_DETECTED = "40P01"
RESET_ATTEMPTS = 5


def reset_harness() -> None:
    """Back to the seed: the app's tables emptied (Alembic's row aside), the
    worker's routines refreshed from them, the app's Spotify cache and
    rate-limit counters in Redis cleared, then the fakes.

    Only in a process the harness network guard is loaded into (as
    scripts/harness.sh e2e starts it), and only through the URLs
    HarnessConfig.assert_safe() has just checked; the database's is handed to
    libpq exactly as that check read it. First, every Spotify app the
    database holds must be one the fake Spotify registered.
    """
    if not getattr(socket, "RACCOON_NETGUARD_ACTIVE", False):
        raise RuntimeError("the harness is reset only with the network guard loaded: run scripts/harness.sh e2e")
    HarnessConfig.assert_safe()

    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            unregistered = unregistered_apps(conn, FAKE)
        assert unregistered == 0, f"{unregistered} Spotify connection(s) hold an app the fake has not registered"
        # A request the last test's page left in flight can hold a table the
        # TRUNCATE has yet to lock while it waits for one the TRUNCATE holds.
        # PostgreSQL then ends one of them as a deadlock; when it ends the
        # TRUNCATE, the request finishes and the reset runs again.
        for attempt in range(1, RESET_ATTEMPTS + 1):
            try:
                with engine.begin() as conn:
                    conn.execute(text("SET LOCAL lock_timeout = '10s'"))
                    tables = conn.execute(text(APP_TABLES)).scalar_one()
                    assert tables, "the harness database has no tables to reset: has setup run its migrations?"
                    conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
                break
            except OperationalError as error:
                if getattr(error.orig, "pgcode", None) != DEADLOCK_DETECTED or attempt == RESET_ATTEMPTS:
                    raise
                time.sleep(0.2 * attempt)
    finally:
        engine.dispose()

    # The worker keeps the jobs it installed for the last test's routines until it refreshes from the emptied
    # tables, and RESTART IDENTITY gives the next test's routines the same ids.
    # Five seconds is the most that the client and the worker accept.
    worker = WorkerControlClient(
        url=os.environ["WORKER_CONTROL_URL"], token=os.environ["WORKER_CONTROL_TOKEN"], timeout=5,
    )
    assert worker.refresh(wait=5), "the worker did not refresh its routines from the emptied tables"

    # Every test request comes from 127.0.0.1, so a fast suite would trip
    # per-minute limits meant for one person; the limiter itself stays on.
    cache = redis.Redis.from_url(HarnessConfig.REDIS_URL, socket_timeout=10)
    keys = [key for pattern in ("shuffify:cache:*", "LIMITS:LIMITER/*") for key in cache.scan_iter(pattern)]
    if keys:
        cache.delete(*keys)

    requests.post(f"{FAKE}/_fake/reset", timeout=10).raise_for_status()
    requests.post(f"{FAKE_GOOGLE}/_fake/reset", timeout=10).raise_for_status()


def person_app(user: str) -> str:
    """The client ID of the fake Spotify app a seeded person saves: theirs alone, and the same every time."""
    return hashlib.sha256(user.encode()).hexdigest()[:32]


class App:
    """A browser session with the harness app: signed in through the fake Google, then the person's own
    Spotify app saved and connected through the fake Spotify."""

    def __init__(self, user: str, display_name: str, *, connect: bool = True, landing: str = "/"):
        """Sign in as ``user``; then, unless ``connect`` is False, save their app and connect through it."""
        self.http = requests.Session()
        self.user = user
        self.client_id = person_app(user)
        self._round_trip("/login?legal_consent=true", f"{FAKE_GOOGLE}/o/oauth2/v2/auth", user, landing=landing)
        session = self._session()
        assert session["signed_in"] is True
        assert session["user"]["display_name"] == display_name
        self._csrf(session)
        # A person whose workspace is already connected (signed in again, elsewhere) keeps that connection.
        if connect and not session["setup"]["spotify_connected"]:
            saved = self.save_app(session["setup"]["redirect_url"])
            assert saved.status_code == 200, saved.text
            session = self.connect()
        if connect:
            assert session["setup"]["spotify_connected"] is True, session["setup"]

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        """A request to the app (a path) or anywhere the login goes (a URL)."""
        if url.startswith("/"):
            url = f"{APP}{url}"
        return self.http.request(method, url, timeout=120, **kwargs)

    def _round_trip(self, start: str, authorize_url: str, user: str, *, landing: str = "/") -> None:
        """One OAuth hop: the app's start path, the fake's page as ``user``, the app's callback, then home."""
        consent = self.request("GET", start, allow_redirects=False)
        authorize = consent.headers.get("Location", "")
        assert authorize.startswith(f"{authorize_url}?"), f"{start} went to {authorize!r}, not the fake"
        callback = self.request("GET", f"{authorize}&fake_user={user}", allow_redirects=False).headers.get("Location")
        assert callback, f"{authorize_url} did not redirect back to the app"
        landed = self.request("GET", callback, allow_redirects=False)
        home_url = urljoin(callback, landed.headers.get("Location", ""))
        assert home_url == f"{APP}{landing}", f"{callback} sent the browser to {home_url!r}, not the frontend"

    def _session(self) -> dict:
        response = self.request("GET", "/api/session")
        assert response.status_code == 200, response.text
        return response.json()

    def _csrf(self, session: dict) -> None:
        token = session.get("csrf_token")
        assert isinstance(token, str) and token, "the signed-in JSON session carries no CSRF token"
        self.http.headers["X-CSRFToken"] = token

    def save_app(self, redirect_url: str) -> requests.Response:
        """Register the person's app with the fake at the app's redirect URL, as they would on Spotify's
        dashboard, then save it as setup step 3 does."""
        registered = requests.post(
            f"{FAKE}/_fake/apps", json={"client_id": self.client_id, "redirect_uris": [redirect_url]}, timeout=10
        )
        assert registered.status_code == 201, registered.text
        return self.request("PUT", "/api/workspace/spotify-app", json={"dashboard_url": f"https://developer.spotify.com/dashboard/{self.client_id}"})

    def connect(self) -> dict:
        """Connect Spotify as the person, through the app they saved; the JSON session after it."""
        self._round_trip("/spotify/connect", f"{FAKE}/authorize", self.user)
        session = self._session()
        assert session["setup"]["spotify_app"] == "ok", session["setup"]
        self._csrf(session)
        return session

    def get(self, path: str, **kwargs) -> requests.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> requests.Response:
        return self.request("POST", path, **kwargs)

    def ok(self, method: str, path: str, **kwargs) -> dict:
        """A JSON call that must succeed; its body."""
        from tests.paths import api_path

        resp = self.request(method.upper(), api_path(path), **kwargs)
        assert resp.status_code == 200, f"{method.upper()} {path}: {resp.status_code} {resp.text[:500]}"
        body = resp.json()
        assert body.get("success") is not False, f"{method.upper()} {path}: {body}"
        return body

    def wait_operation(self, location: str, operation_id: int, *, timeout=150) -> dict:
        """Poll one accepted receipt through terminal completion without replaying its POST."""
        assert location.endswith(f"/api/operations/{operation_id}"), location
        deadline = time.monotonic() + timeout
        while True:
            response = self.get(location)
            assert response.status_code == 200, f"GET {location}: {response.status_code} {response.text[:500]}"
            body = response.json()
            assert body["success"] is True
            operation = body["operation"]
            assert operation["id"] == operation_id
            if operation["state"] in {"succeeded", "failed", "rolled_back", "needs_attention"}:
                return operation
            assert time.monotonic() < deadline, f"Operation {operation_id} did not finish: {operation}"
            time.sleep(0.05)

    def deletion_review(self, schedule_id: int) -> dict:
        rows = self.ok("get", "/routines")["routines"]
        row, = [row for row in rows if row["schedule_id"] == schedule_id]
        return {"expected_revision": row["schedule_revision"], "intent": row["delete_intent"], "confirmed": True}

    def delete_routine(self, schedule_id: int) -> dict:
        return self.ok("delete", f"/schedules/{schedule_id}", json=self.deletion_review(schedule_id))

    def routine_review(self, schedule_id: int) -> dict:
        """Obtain the review body once, so the test can reuse it on exact retries."""
        payload = self.ok("get", f"/schedules/{schedule_id}/run-context")["context"]
        assert payload["schedule"]["id"] == schedule_id and not payload["run_once"]["changes_schedule"]
        return {"reviewed_scope": payload["review_binding"]["scope"]}

    def queued(self, path: str, **kwargs) -> dict:
        """Accept a writer exactly once, then return its authoritative final operation DTO."""
        from tests.paths import api_path

        response = self.post(api_path(path), **kwargs)
        assert response.status_code == 202, f"POST {path}: {response.status_code} {response.text[:500]}"
        body = response.json()
        assert body["success"] is True
        operation_id = body["operation"]["id"]
        assert body["operation_id"] == operation_id
        assert "Location" in response.headers
        return self.wait_operation(response.headers["Location"], operation_id)

    def write(self, path: str, **kwargs) -> dict:
        """Run a successful queued writer and retain the existing rich service result."""
        operation = self.queued(path, **kwargs)
        assert operation["state"] == "succeeded", operation
        result = operation["result"]
        assert isinstance(result, dict) and result.get("success") is not False, operation
        return result


def wait_for_queued_operations(*, timeout=45):
    """Wait for detached test operations before resetting their database and provider state."""
    HarnessConfig.assert_safe()
    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI, poolclass=NullPool)
    deadline = time.monotonic() + timeout
    try:
        while True:
            with engine.connect() as connection:
                active = connection.execute(text(
                    "SELECT id, state FROM job_executions WHERE state IN ('queued', 'running', 'compensating')"
                )).all()
            if not active:
                return
            assert time.monotonic() < deadline, f"Queued operations still active before harness reset: {active}"
            time.sleep(.05)
    finally:
        engine.dispose()


@pytest.fixture
def fake(request):
    """The fake, with the harness reset to its seed before and after. A test
    fails if the app made any call that departs from Spotify's documentation
    while it ran."""
    f = Fake()
    wait_for_queued_operations()
    reset_harness()
    before = len(f.violations())
    yield f
    # Release any held write before inspecting the attempt log or resetting the seed.
    before_reset = f.before_reset
    try:
        f.release()
        wait_for_queued_operations()
        settled_calls = f.wait_for_playlist_mutations() if before_reset is not None else None
    except Exception:
        if before_reset is not None:
            request.session.shouldfail = "Lost-reply observation incomplete: stop and tear down the harness"
            before_reset(None)
        raise
    try:
        if before_reset is not None:
            before_reset(settled_calls)
    finally:
        try:
            new = f.violations()[before:]
            assert new == [], "the app sent Spotify something it does not document"
        finally:
            reset_harness()


@pytest.fixture
def alice(fake):
    return App("alice", fake.display_name("alice"))


@contextmanager
def hold_playlist_lock(playlist_id):
    """Hold a playlist's advisory lock on a connection of our own, as a routine run or a Workshop save holds it.

    The key is the one raccoon.services.playlist_lock takes; leaving the block releases it and closes the
    connection."""
    from raccoon.services.playlist_lock import _playlist_lock_key

    HarnessConfig.assert_safe()
    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI, poolclass=NullPool)
    key = _playlist_lock_key(playlist_id)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
            try:
                yield
            finally:
                connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
    finally:
        engine.dispose()
