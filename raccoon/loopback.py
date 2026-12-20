"""The rule for a setting that points a provider's URLs at this machine.

``SPOTIFY_BASE_URL`` and ``GOOGLE_BASE_URL`` move a provider's OAuth (and,
for Spotify, its Web API) to a local fake. Each OAuth token endpoint receives
credentials, so the setting is accepted only as a bare loopback origin.
"""

import ipaddress
from typing import Optional, Type
from urllib.parse import urlsplit


class LocalOriginError(RuntimeError):
    """A provider base URL setting is not a bare loopback origin."""


def is_loopback_host(host: str) -> bool:
    """True for ``localhost`` or a loopback IP literal.

    A name merely starting with ``127.`` is not loopback: ``127.example.com``
    resolves wherever its owner says.
    """
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def local_origin(
    value: Optional[str], setting: str, error: Type[LocalOriginError] = LocalOriginError
) -> Optional[str]:
    """The validated origin a base URL setting names, or None when it is unset.

    Raises ``error``, naming ``setting``, for anything but a bare loopback origin.
    """
    if not value:
        return None
    origin = value.strip().rstrip("/")
    parts = urlsplit(origin)
    host = parts.hostname or ""
    try:
        port = parts.port  # ValueError for a non-numeric or out-of-range port
    except ValueError:
        port = -1
    # The origin must rebuild exactly from its parsed host and port, so
    # nothing else -- credentials, a path, stray characters that would land
    # in the CSP header -- can ride along. An IPv6 zone ID ("%...") is part of
    # the host yet may hold any characters, so it is refused outright.
    netloc = (f"[{host}]" if ":" in host else host) + (f":{port}" if port is not None else "")
    if (
        parts.scheme not in ("http", "https")
        or not is_loopback_host(host)
        or "%" in host
        or port == -1
        or origin != f"{parts.scheme}://{netloc}"
    ):
        raise error(
            f"{setting} must be a bare loopback origin such as http://127.0.0.1:8900 "
            f"(the OAuth token endpoint receives credentials), got {value!r}"
        )
    return origin
