"""
Lightweight HTTP client for the Spotify Web API.

Wraps requests.Session with automatic token management, retry logic,
rate limit handling, and pagination support.
"""

import logging
import os
import re
import threading
import time
from contextlib import nullcontext
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import ConnectionError, RequestException, Timeout

from .answers import read_answer
from .deadline import SpotifyDeadlineError, bounded_sleep, check_deadline, remaining_timeout
from .dispatch_guard import (
    SpotifyDispatchBlocked,
    before_spotify_send,
    check_spotify_dispatch,
    guard_spotify_wire,
    is_dispatch_database_error,
    raised_by_dispatch_guard,
    spotify_wire_is_guarded,
)
from .endpoints import API_BASE_URL
from .exceptions import (
    SpotifyAPIError,
    SpotifyAppRejected,
    SpotifyForbiddenError,
    SpotifyGrantRevoked,
    SpotifyNotFoundError,
    SpotifyQuotaExceededError,
    SpotifyRateLimitError,
    SpotifyReadRejectedError,
    SpotifyReadTransientError,
    SpotifyRefreshUnavailable,
    SpotifyTokenExpiredError,
    SpotifyUserNotAllowed,
    SpotifyWriteRejectedError,
    SpotifyWriteUnverifiedError,
)
from .meter import current_meter
from .observation import current_observer
from .transport import DeadlineHTTPAdapter, UnchangedAuth

logger = logging.getLogger(__name__)

BASE_URL = API_BASE_URL
MAX_RETRIES = 4
BASE_DELAY = 2  # seconds
MAX_DELAY = 16  # seconds
REQUEST_TIMEOUT = 30  # seconds, for each attempt
# Spotify counts calls in a rolling 30-second window
# (https://developer.spotify.com/documentation/web-api/concepts/rate-limits).
# A 429 asking for a longer wait is answered at once rather than slept out:
# no request can wait that long, and retrying sooner is still refused.
MAX_RETRY_AFTER = 30  # seconds

# Connection-pool sizing for the process-wide adapter. One pool is enough --
# every request targets the single Spotify API host -- but it has to hold
# enough sockets for all concurrent workers in the process.
POOL_CONNECTIONS = 10
POOL_MAXSIZE = 20

# How a 403 says the user isn't registered for the app (Spotify's dashboard
# user list): "User not registered in the Developer Dashboard", or "... the
# user may not be registered." A playlist 403 says neither.
_NOT_REGISTERED = re.compile(r"\bnot (?:be )?registered\b", re.IGNORECASE)

_adapter_lock = threading.Lock()
_shared_adapter: Optional[HTTPAdapter] = None
_shared_adapter_pid: Optional[int] = None


def _calculate_backoff_delay(attempt: int) -> float:
    """Calculate exponential backoff delay, capped at MAX_DELAY."""
    return min(BASE_DELAY * (2**attempt), MAX_DELAY)


def _retry_after(response) -> Optional[int]:
    """A 429's Retry-After in seconds, which is how Spotify documents it;
    None when it is missing or anything else."""
    try:
        return max(0, int(response.headers.get("Retry-After")))
    except (TypeError, ValueError):
        return None


def _quota_exceeded(response) -> bool:
    """Whether a 429 is Spotify's quota one:
    ``{"error": {"status": 429, "message": ..., "reason": "QUOTA_EXCEEDED"}}``."""
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return False
    return isinstance(error, dict) and error.get("reason") == "QUOTA_EXCEEDED"


def get_shared_adapter() -> HTTPAdapter:
    """Return this process's shared connection-pool adapter.

    The bearer token lives on the ``Session``, so sessions cannot be shared
    between users without serving one user's token on another's request. The
    connection pool underneath is user-agnostic, so that is what gets shared:
    every client keeps its own ``Session`` (and therefore its own auth), and
    they all draw sockets from one pool.

    The pool is rebuilt whenever the owning PID changes. Sockets do not
    survive ``fork()`` safely -- two processes drawing from one inherited pool
    can interleave writes on the same connection -- so a pool inherited from a
    parent process, as under a preloading Gunicorn, is precisely what a worker
    must not keep.
    """
    global _shared_adapter, _shared_adapter_pid

    pid = os.getpid()
    with _adapter_lock:
        if _shared_adapter is None or _shared_adapter_pid != pid:
            _shared_adapter = DeadlineHTTPAdapter(
                pool_connections=POOL_CONNECTIONS,
                pool_maxsize=POOL_MAXSIZE,
            )
            _shared_adapter_pid = pid
        return _shared_adapter


class SpotifyHTTPClient:
    """
    HTTP client for Spotify Web API requests.

    Handles authorization headers, token refresh on 401, rate limit
    backoff on 429, and read retries on transient errors (5xx, network).
    Writes with uncertain outcomes are never automatically replayed.
    """

    def __init__(
        self,
        access_token: str,
        on_token_refresh: Optional[Callable[[], str]] = None,
        on_typed_failure: Optional[Callable[[Exception], None]] = None,
        before_dispatch: Optional[Callable[[], None]] = None,
        reserve_dispatch=None,
    ):
        """
        Initialize the HTTP client.

        Args:
            access_token: Bearer token for API requests.
            on_token_refresh: Optional callback that returns a fresh
                access token. Called on 401 responses.
            on_typed_failure: Optional callback called once with a
                ``SpotifyUserNotAllowed`` just before it is raised, so the
                failure is seen even when a caller catches it. A callback
                that raises is logged and ignored.
        """
        self._access_token = access_token
        self._on_token_refresh = on_token_refresh
        self._on_typed_failure = on_typed_failure
        self._before_dispatch = before_dispatch
        self._reserve_dispatch = reserve_dispatch
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            }
        )
        # The Bearer header goes as set, whatever a .netrc file holds.
        self._session.auth = UnchangedAuth()
        self._session.max_redirects = 0
        adapter = get_shared_adapter()
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

    def update_token(self, access_token: str) -> None:
        """Update the bearer token for future requests."""
        self._access_token = access_token
        self._session.headers["Authorization"] = f"Bearer {access_token}"

    def _report_typed_failure(self, failure: Exception) -> None:
        """Hand a typed failure about to be raised to the hook, which can't change it."""
        if self._on_typed_failure is None:
            return
        try:
            self._on_typed_failure(failure)
        except Exception as error:
            logger.warning("The typed failure hook failed: %s", type(error).__name__)

    def close(self) -> None:
        """Release this client's session, leaving the shared pool intact.

        ``Session.close()`` closes every adapter mounted on it, so the shared
        adapter is detached first -- otherwise one client going away would
        drop the connection pool out from under every other client in the
        process.
        """
        self._session.adapters.clear()
        self._session.close()

    # -----------------------------------------------------------------
    # Public HTTP methods
    # -----------------------------------------------------------------

    def get(self, path: str, params: Optional[Dict] = None) -> Any:
        """Send a GET request."""
        return self._request("GET", path, params=params)

    def post(self, path: str, json: Any = None) -> Any:
        """Send a POST request."""
        return self._request("POST", path, json=json)

    def put(self, path: str, json: Any = None) -> Any:
        """Send a PUT request."""
        return self._request("PUT", path, json=json)

    def delete(self, path: str, json: Any = None) -> Any:
        """Send a DELETE request."""
        return self._request("DELETE", path, json=json)

    def get_all_pages(
        self,
        path: str,
        params: Optional[Dict] = None,
        items_key: str = "items",
        require_complete: bool = False,
    ) -> List[Dict]:
        """
        Fetch all pages of a paginated endpoint.

        By default, follows each ``next`` URL until exhausted.

        Args:
            path: Initial API path (e.g. ``/me/playlists``).
            params: Optional query parameters for the first request.
            items_key: Key containing the list items (default ``items``).
            require_complete: For ``/me/playlists``, require all Spotify
                page windows. A window may contain fewer visible playlists
                than its limit. Preserve repeated IDs for the caller. Check
                the offset in ``next`` but always request the original path.

        Returns:
            Concatenated list of all items across pages.
        """
        if require_complete and (path != "/me/playlists" or (params or {}).get("offset")):
            raise SpotifyAPIError("Spotify page check needs /me/playlists from offset zero.")

        all_items: List[Dict] = []
        url: Optional[str] = f"{BASE_URL}{path}"

        is_first = True
        total: Optional[int] = None
        limit: Optional[int] = None
        window = 0  # Advance by the requested page size even when Spotify omits rows.

        while url:
            if is_first:
                data = self._request("GET", path, params=params)
                is_first = False
            elif require_complete:
                data = self._request("GET", path, params={**(params or {}), "limit": limit, "offset": window})
            else:
                data = self._request_url("GET", url)
            current_meter().pages += 1

            if require_complete:
                if not isinstance(data, dict) or not isinstance(data.get(items_key), list) or "next" not in data:
                    raise SpotifyAPIError("Spotify returned a malformed page.")
                page, next_url, page_total = data[items_key], data["next"], data.get("total")
                if next_url is not None and not (isinstance(next_url, str) and next_url.strip()):
                    raise SpotifyAPIError("Spotify returned a malformed page.")
                if type(page_total) is not int or page_total < 0 or total not in (None, page_total):
                    raise SpotifyReadTransientError("Spotify returned an inconsistent page list.")
                total = page_total
                page_limit = data.get("limit")
                if type(page_limit) is not int or not 1 <= page_limit <= 50 or limit not in (None, page_limit):
                    raise SpotifyReadTransientError("Spotify returned an inconsistent page list.")
                limit = page_limit
                if type(data.get("offset")) is not int or data["offset"] != window:
                    raise SpotifyReadTransientError("Spotify returned an inconsistent page list.")
                for item in page:
                    item_id = item.get("id") if isinstance(item, dict) else None
                    if not isinstance(item_id, str) or not item_id:
                        raise SpotifyReadTransientError("Spotify returned an inconsistent page list.")
                if len(page) > limit or window + len(page) > total:
                    raise SpotifyReadTransientError("Spotify returned an inconsistent page list.")
                window += limit
                if next_url:
                    next_offset = parse_qs(urlsplit(next_url).query).get("offset")
                    if window >= total or next_offset != [str(window)]:
                        raise SpotifyReadTransientError("Spotify returned an inconsistent page list.")
                elif window < total:
                    raise SpotifyReadTransientError("Spotify returned an incomplete page list.")

            if data and items_key in data:
                all_items.extend(data[items_key])

            url = data.get("next") if data else None

        return all_items

    # -----------------------------------------------------------------
    # Internal request handling
    # -----------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict] = None,
        json: Any = None,
    ) -> Any:
        """Make a request to a relative API path."""
        url = f"{BASE_URL}{path}"
        return self._request_url(method, url, params=params, json=json)

    def _perform_request(self, method, url, **kwargs):
        """Fence and observe each actual mutation attempt without observing reads."""
        wire_scope = (
            nullcontext() if self._reserve_dispatch is None else guard_spotify_wire(self._reserve_dispatch)
        )

        # The reservation asks the same under the workspace lock, right before the bytes leave. A read needs no question
        # before that. A write is asked here as well, so that a refused one never enters the journal as an attempt.
        reserved = self._reserve_dispatch is not None or self._before_dispatch is None and spotify_wire_is_guarded()
        if method != "GET" or not reserved:
            with before_spotify_send():
                check_spotify_dispatch(self._before_dispatch)
        observer = current_observer() if method != "GET" else None
        if observer is None:
            with wire_scope, current_meter().request():
                response = self._session.request(method, url, **kwargs)
            if method == "GET":
                check_spotify_dispatch(self._before_dispatch)
            return response
        path = urlsplit(url).path.removeprefix(urlsplit(BASE_URL).path.rstrip("/"))
        with before_spotify_send():
            ticket = observer.before_http(method, path, kwargs.get("json"))
        try:
            if not reserved:
                with before_spotify_send():
                    check_spotify_dispatch(self._before_dispatch)
            with wire_scope, current_meter().request():
                response = self._session.request(method, url, **kwargs)
        except Exception as error:
            # What the guard raised came before the write: the journal restores the attempt, no transport failure.
            if not raised_by_dispatch_guard(error):
                observer.http_failed(ticket, error)
            raise
        observer.after_http(ticket, response)
        return response

    def _request_url(
        self,
        method: str,
        url: str,
        params: Optional[Dict] = None,
        json: Any = None,
    ) -> Any:
        """
        Execute an HTTP request with retry and error handling.

        Retries on 429 (rate limit), and on 5xx/network errors for reads.
        On 401, attempts a single token refresh before failing.
        Uncertain write outcomes require the caller to reconcile state.
        """
        token_refreshed = False
        attempt = 0

        while attempt <= MAX_RETRIES:
            with before_spotify_send():
                timeout = remaining_timeout(REQUEST_TIMEOUT)
            try:
                response = self._perform_request(
                    method,
                    url,
                    params=params,
                    json=json,
                    timeout=timeout,
                )

                status = response.status_code
                if method == "GET" and status != 429:
                    check_deadline()

                # --- Success ---
                if 200 <= status < 300:
                    # Nothing to parse: a 204, or a write Spotify documents
                    # without a body (Change Playlist Details answers 200).
                    if status == 204 or (method != "GET" and not response.content):
                        return None
                    try:
                        data = read_answer(response)
                        if method == "GET":
                            check_deadline()
                        return data
                    except ValueError:
                        # Empty or not JSON where data was due. A write is
                        # not retried: Spotify may already have applied it.
                        # A read is, like a 5xx -- never returned as None,
                        # which would end paging early and hand a shuffle a
                        # truncated playlist to write back.
                        if method != "GET":
                            raise SpotifyWriteUnverifiedError(
                                f"Spotify answered {status} with a body that is not JSON"
                            )
                        if attempt >= MAX_RETRIES:
                            raise SpotifyReadTransientError(
                                f"Spotify answered {status} with an unreadable body "
                                f"after {MAX_RETRIES + 1} attempts"
                            )
                        delay = _calculate_backoff_delay(attempt)
                        logger.warning(
                            "Unreadable %d body, retry %d/%d in %ss",
                            status,
                            attempt + 1,
                            MAX_RETRIES + 1,
                            delay,
                        )
                        bounded_sleep(delay, sleep=time.sleep)
                        attempt += 1
                        continue

                # --- 401 Unauthorized: try token refresh once ---
                if response.status_code == 401:
                    if not token_refreshed and self._on_token_refresh:
                        logger.info("401 received, attempting token refresh")
                        try:
                            new_token = self._on_token_refresh()
                            self.update_token(new_token)
                            token_refreshed = True
                            attempt = 0  # refresh restarts attempts, never the shared deadline
                            continue
                        except (
                            SpotifyDeadlineError,
                            SpotifyDispatchBlocked,
                            SpotifyRateLimitError,
                            SpotifyReadTransientError,
                            SpotifyRefreshUnavailable,
                            SpotifyAppRejected,
                            SpotifyGrantRevoked,
                        ):
                            raise
                        except Exception as e:
                            if is_dispatch_database_error(e):
                                raise
                            check_deadline()
                            logger.error("Token refresh failed (%s)", type(e).__name__)
                    raise SpotifyTokenExpiredError("Token expired or invalid")

                # --- 404 Not Found ---
                if response.status_code == 404:
                    raise SpotifyNotFoundError(f"Resource not found: {url}")

                # --- 429 Rate Limited ---
                if response.status_code == 429:
                    retry_after = _retry_after(response)
                    if _quota_exceeded(response):
                        raise SpotifyQuotaExceededError(
                            "Spotify quota exceeded", retry_after=retry_after
                        )
                    if retry_after is not None and retry_after > MAX_RETRY_AFTER:
                        raise SpotifyRateLimitError(
                            f"Rate limited for {retry_after}s",
                            retry_after=retry_after,
                        )
                    if attempt >= MAX_RETRIES:
                        raise SpotifyRateLimitError(
                            f"Rate limited after {MAX_RETRIES + 1} attempts",
                            retry_after=60 if retry_after is None else retry_after,
                        )
                    delay = max(
                        retry_after or 0,
                        _calculate_backoff_delay(attempt),
                    )
                    logger.warning(
                        "Rate limited (429), retry %d/%d in %ss",
                        attempt + 1,
                        MAX_RETRIES + 1,
                        delay,
                    )
                    try:
                        bounded_sleep(delay, sleep=time.sleep)
                    except SpotifyDeadlineError as error:
                        raise SpotifyRateLimitError(
                            "Spotify rate limit exceeds the remaining request deadline.",
                            retry_after=retry_after,
                        ) from error
                    attempt += 1
                    continue

                # --- 5xx Server Error ---
                if response.status_code >= 500:
                    if method != "GET":
                        raise SpotifyWriteUnverifiedError(
                            f"Spotify write returned {response.status_code}; "
                            "its outcome is unverified"
                        )
                    if attempt >= MAX_RETRIES:
                        raise SpotifyReadTransientError(
                            f"Server error {response.status_code} "
                            f"after {MAX_RETRIES + 1} attempts"
                        )
                    delay = _calculate_backoff_delay(attempt)
                    logger.warning(
                        "Server error %d, retry %d/%d in %ss",
                        response.status_code,
                        attempt + 1,
                        MAX_RETRIES + 1,
                        delay,
                    )
                    bounded_sleep(delay, sleep=time.sleep)
                    attempt += 1
                    continue

                # --- Other client errors (400, 403, etc.) ---
                try:
                    body = response.json()
                    msg = body.get("error", {}).get("message", response.text)
                except Exception:
                    msg = response.text
                if response.status_code == 403:
                    if isinstance(msg, str) and _NOT_REGISTERED.search(msg):
                        failure = SpotifyUserNotAllowed(f"API error 403: {msg}", error_description=msg)
                        self._report_typed_failure(failure)
                        raise failure
                    error = SpotifyForbiddenError
                elif method != "GET" and 400 <= response.status_code < 500:
                    error = SpotifyWriteRejectedError
                elif method != "GET":
                    error = SpotifyWriteUnverifiedError
                elif 400 <= response.status_code < 500:
                    error = SpotifyReadRejectedError
                else:
                    error = SpotifyAPIError
                raise error(f"API error {response.status_code}: {msg}")

            except (ConnectionError, Timeout, RequestException) as e:
                if method != "GET":
                    raise SpotifyWriteUnverifiedError(
                        "Spotify write lost its response; its outcome is unverified"
                    ) from e
                if attempt >= MAX_RETRIES:
                    raise SpotifyReadTransientError(
                        f"Network error after {MAX_RETRIES + 1} attempts."
                    ) from e
                delay = _calculate_backoff_delay(attempt)
                logger.warning(
                    "Network error, retry %d/%d in %ss (%s)",
                    attempt + 1,
                    MAX_RETRIES + 1,
                    delay,
                    type(e).__name__,
                )
                bounded_sleep(delay, sleep=time.sleep)
                attempt += 1

            except (
                SpotifyNotFoundError,
                SpotifyTokenExpiredError,
                SpotifyRateLimitError,
                SpotifyAPIError,
            ):
                raise

        # Should not reach here
        raise SpotifyAPIError(f"Request failed after {MAX_RETRIES + 1} attempts")
