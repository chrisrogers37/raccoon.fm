"""Every page, in a real browser, at phone and desktop widths.

Headless Chromium (Playwright) visits each page logged out, then as alice,
signed in through the landing page’s Sign in link, the consent box and button,
the fake Google's account chooser, then, when her workspace has no Spotify
connection yet, Settings, the Spotify app setup form and the fake Spotify's
consent page. Library, Routines and Activity are
visited both before and after a shuffle and a schedule are made. Every visit
must:

- answer with the expected status, at the URL asked for, with no redirect,
  server or script;
- log no console error and throw no uncaught exception (the browser reports
  a CSP violation as a console error);
- have every request it makes succeed, apart from a read that is cancelled
  because the page or the browser moves on;
- at phone widths, not scroll sideways: 360px, the most common Android
  width, and 280px, a folding phone's cover screen.

A full-page screenshot of each visit goes to .harness/screenshots/, which CI
keeps as an artifact.

The browser reaches nothing off this machine. Its resolver refuses every
hostname and every IP address but 127.0.0.1; it has no proxy, and pages
have no WebRTC. Within 127.0.0.1, every request is routed through a handler
that lets only the app and the fakes through and reports anything else; a
page's WebSockets are reported without being opened, and any that open
anyway (a worker's) are reported too; service workers are blocked. Scripts,
styles and fonts come from the production React build on the app origin.
"""

import os
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from tests.e2e.conftest import APP, FAKE, FAKE_GOOGLE, App, greets, person_app, pid
from tests.routine_flow import create_routine

SCREENSHOTS = Path(__file__).resolve().parents[2] / ".harness" / "screenshots"
VIEWPORTS = {
    "phone": {"width": 360, "height": 800},
    # The narrowest screen in common use: a Galaxy Fold's cover screen.
    "fold": {"width": 280, "height": 653},
    "desktop": {"width": 1440, "height": 900},
}
CHROMIUM_ARGS = [
    # No name or address resolves but 127.0.0.1, where the app and fake are.
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
    # No proxy, whatever the environment says.
    "--proxy-server=direct://",
    # WebRTC would send UDP straight to an IP literal, past the resolver.
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
]
# Chromium runs with its sandbox, except on GitHub's runners.
CHROMIUM_SANDBOX = not os.environ.get("GITHUB_ACTIONS")
MISSING = "/no-such-page"  # The React router renders the missing-route state.
LOGGED_OUT = {"landing": "/", "sign-in": "/signin", "terms": "/terms", "privacy": "/privacy", "not-found": MISSING}
# Before anything is made, apart from the log-in entries in the activity.
BEFORE = {"library-before": "/library", "routines-before": "/routines", "activity-before": "/activity"}
LOGGED_IN = {
    "library": "/library",
    "workshop-hub": "/workshop",
    "workshop": f"/workshop/{pid('alice-morning-mix')}",
    "routines": "/routines",
    "settings": "/settings",
    "activity": "/activity",
    "not-found": MISSING,
}


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch(args=CHROMIUM_ARGS, chromium_sandbox=CHROMIUM_SANDBOX)
        yield chromium
        chromium.close()


class Visit:
    """One browser context at one viewport, recording what goes wrong."""

    def __init__(self, browser, viewport: str, allowed=()):
        self.viewport = viewport
        # (path, status) pairs a scenario provokes on purpose; nothing else may fail.
        self.allowed = {(f"{APP}{path}", status) for path, status in allowed}
        self.context = browser.new_context(viewport=VIEWPORTS[viewport], service_workers="block")
        # WebRTC can reach a TURN server over TCP past every other layer; the
        # app has no use for it.
        self.context.add_init_script("delete window.RTCPeerConnection; delete window.webkitRTCPeerConnection;")
        self.context.route("**/*", self._only_the_harness)
        # Not connected: an unhandled WebSocket route stays a mock.
        self.context.route_web_socket("**/*", lambda ws: self._problem(f"opened a WebSocket to {ws.url}"))
        self.page = self.context.new_page()
        # One the route did not catch (a worker's) really opened.
        self.page.on("websocket", lambda ws: self._problem(f"opened a real WebSocket to {ws.url}"))
        self.page.on("console", self._check_console)
        self.page.on("pageerror", lambda error: self._problem(f"uncaught exception: {error}"))
        self.page.on("requestfailed", self._check_failed)
        self.page.on("response", self._check_response)
        self.current = ""
        self.problems = []

    def _problem(self, text: str) -> None:
        self.problems.append(f"{self.current or 'login'} [{self.viewport}]: {text}")

    def _only_the_harness(self, route) -> None:
        url = route.request.url
        if url.startswith((f"{APP}/", f"{FAKE}/", f"{FAKE_GOOGLE}/")):
            route.continue_()
        else:
            self._problem(f"tried to reach {url}")
            route.abort()

    def _check_console(self, msg) -> None:
        own_404 = msg.location.get("url") == f"{APP}{MISSING}" and msg.text.startswith(
            "Failed to load resource: the server responded with a status of 404"
        )
        expected = any(
            msg.location.get("url") == url
            and msg.text.startswith(f"Failed to load resource: the server responded with a status of {status}")
            for url, status in self.allowed
        )
        if msg.type == "error" and not own_404 and not expected:
            self._problem(f"console error: {msg.text}")

    def _check_failed(self, request) -> None:
        # The app cancels its own reads when it leaves a view, and so does the browser when it leaves a page.
        # A cancelled write could be a lost one, so it counts like every other failure.
        if request.method == "GET" and request.failure == "net::ERR_ABORTED":
            return
        self._problem(f"request failed: {request.url} ({request.failure})")

    def _check_response(self, response) -> None:
        if (response.status >= 400 and response.url != f"{APP}{MISSING}"
                and (response.url, response.status) not in self.allowed):
            self._problem(f"{response.status} for {response.url}")

    def log_in(self, user: str = "alice", *, review_setup: bool = False) -> None:
        self.page.goto(f"{APP}/")
        self.page.locator("#access").get_by_role("link", name="Sign in", exact=True).click()
        self.page.wait_for_url(f"{APP}/signin")
        self.page.check("#legal-consent")
        self.page.click("#login-button")
        self.page.wait_for_url(f"{FAKE_GOOGLE}/o/oauth2/v2/auth*")
        self.page.click(f"a.user[data-user={user}]")
        library_url = f"{APP}/library"
        setup_url = f"{APP}/setup/3"
        self.page.wait_for_url(lambda url: url in {library_url, setup_url})
        if review_setup:
            assert self.page.url == setup_url, "the Spotify setup check needs an unconnected workspace"
        # A workspace another session already connected opens the Library at once.
        if self.page.url == setup_url:
            self.save_app(user, review_setup)
            self.page.wait_for_url(f"{FAKE}/authorize*")
            self.page.click(f"a.user[data-user={user}]")
            self.page.wait_for_url(library_url)
        self.page.get_by_role("heading", name="Your playlists", exact=True).wait_for()
        self.page.locator(".sh-library-greeting").wait_for()
        assert greets(self.page.content(), "Alice Harness"), "the Library does not greet the user who logged in"
        # A new Library can record an eligible starter visit as it finishes loading.
        self.page.wait_for_load_state("networkidle")

    def save_app(self, user: str, review_setup: bool) -> None:
        """Register the person's app with the fake and save it in this browser's session, as setup step 3
        does, so Connect goes through it."""
        session = self.page.request.get(f"{APP}/api/session").json()
        client_id = person_app(user)
        registered = self.page.request.post(
            f"{FAKE}/_fake/apps", data={"client_id": client_id, "redirect_uris": [session["setup"]["redirect_url"]]}
        )
        assert registered.status == 201, registered.text()
        self.page.wait_for_url(f"{APP}/setup/3")
        field = self.page.get_by_label("Dashboard app URL")
        if review_setup:
            field.fill("sample-only")
            self.page.get_by_role("button", name="Continue to Spotify").click()
            self.page.get_by_role("alert").wait_for()
            assert field.input_value() == ""
            self.check({"spotify-setup": "/setup/3"})
        field.fill(f"https://developer.spotify.com/dashboard/{client_id}")
        self.page.get_by_role("button", name="Continue to Spotify").click()

    def check(self, pages: dict) -> None:
        for name, path in pages.items():
            self.current = name
            url = f"{APP}{path}"
            response = self.page.goto(url, wait_until="networkidle")
            expected = 200
            if response.status != expected:
                self._problem(f"answered {response.status}, not {expected}")
            if response.request.redirected_from is not None or response.url != url:
                self._problem(f"the server redirected it to {response.url}")
            elif self.page.url != url:
                self._problem(f"a script sent it on to {self.page.url}")
            if path == MISSING:
                self.page.get_by_role("heading", name="That page could not be found.").wait_for()
            if self.viewport != "desktop":
                overflow = self.page.evaluate(
                    "document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                if overflow > 0:
                    self._problem(f"scrolls sideways by {overflow}px")
            SCREENSHOTS.mkdir(parents=True, exist_ok=True)
            self.page.screenshot(path=SCREENSHOTS / f"{name}-{self.viewport}.png", full_page=True,
                                 animations="disabled")

    def close(self) -> None:
        self.context.close()


@pytest.fixture(params=sorted(VIEWPORTS))
def visit(request, browser, fake):
    v = Visit(browser, request.param)
    yield v
    v.close()


@pytest.mark.parametrize("visit", ["desktop"], indirect=True)
def test_only_a_cancelled_read_may_fail(visit):
    page = visit.page
    visit.current = "failed-requests"
    page.goto(f"{APP}/terms", wait_until="networkidle")
    unanswered = []
    # No answer comes, so the request is still running when the page cancels it.
    page.route("**/unanswered", lambda route: unanswered.append(route))
    page.route("**/refused", lambda route: route.abort("connectionrefused"))

    def cancel(method):
        with page.expect_request("**/unanswered"):
            page.evaluate("""method => {
                window.leaving = new AbortController();
                fetch("/unanswered", {method, signal: window.leaving.signal}).catch(() => {});
            }""", method)
        with page.expect_event("requestfailed"):
            page.evaluate("() => window.leaving.abort()")
        unanswered.pop().abort()

    cancel("GET")
    assert visit.problems == []
    cancel("POST")
    assert visit.problems == [f"failed-requests [desktop]: request failed: {APP}/unanswered (net::ERR_ABORTED)"]
    visit.problems.clear()
    with page.expect_event("requestfailed"):
        page.evaluate("() => { fetch('/refused').catch(() => {}); }")
    assert f"failed-requests [desktop]: request failed: {APP}/refused (net::ERR_CONNECTION_REFUSED)" in visit.problems


def test_logged_out_pages(visit):
    visit.check({f"logged-out-{name}": path for name, path in LOGGED_OUT.items()})
    assert visit.problems == []


def test_logged_in_pages(visit, fake):
    visit.log_in(review_setup=True)
    alice = App("alice", fake.display_name("alice"))
    visit.check(BEFORE)
    # Populate Activity and Routines with a shuffle and a saved routine.
    alice.write(f"/shuffle/{pid('alice-morning-mix')}", data={"algorithm": "BasicShuffle"})
    create_routine(alice, pid("alice-long-haul"))
    visit.check(LOGGED_IN)
    assert visit.problems == []


def test_link_to_an_older_activity_returns_after_google_and_checks_the_new_owner(visit, fake):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from config import HarnessConfig
    from raccoon.models.activity_feed import WorkspaceFeedEvent
    from raccoon.models.db import ActivityLog

    alice = App("alice", fake.display_name("alice"))
    bob = App("bob", fake.display_name("bob"))
    workspace_id = alice.ok("get", "/session")["workspace"]["id"]
    HarnessConfig.assert_safe()
    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI)
    try:
        with Session(engine) as storage, storage.begin():
            oldest = ActivityLog(workspace_id=workspace_id, activity_type="shuffle", description="First rehearsal")
            storage.add(oldest)
            storage.flush()
            entry_id = storage.scalar(select(WorkspaceFeedEvent.id).where(WorkspaceFeedEvent.activity_id == oldest.id))
            for _ in range(26):
                storage.add(ActivityLog(
                    workspace_id=workspace_id, activity_type="shuffle", description="Later rehearsal",
                ))
    finally:
        engine.dispose()
    assert entry_id and entry_id not in [entry["id"] for entry in alice.ok("get", "/activity/feed")["entries"]]
    link = f"{APP}/activity#entry-{entry_id}"
    for user, text in [("alice", "First rehearsal"), ("bob", "This activity is unavailable.")]:
        if user == "bob":
            csrf = visit.context.request.get(f"{APP}/api/session").json()["csrf_token"]
            logged_out = visit.context.request.post(f"{APP}/logout", headers={"X-CSRFToken": csrf}, max_redirects=0)
            assert logged_out.status == 302
            visit.page.goto(f"{APP}/signin", wait_until="networkidle")
        visit.page.goto(link)
        visit.page.check("#reconnect-consent")
        visit.page.get_by_role("button", name="Continue with Google").click()
        visit.page.wait_for_url(f"{FAKE_GOOGLE}/o/oauth2/v2/auth*")
        visit.page.click(f"a.user[data-user={user}]")
        visit.page.wait_for_url(link)
        visit.page.get_by_text(text, exact=True).first.wait_for()
    assert visit.page.get_by_text("First rehearsal", exact=True).count() == 0
    assert visit.problems == []
    alice.http.close()
    bob.http.close()
