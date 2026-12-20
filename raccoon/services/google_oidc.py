"""Google sign-in: the OpenID Connect authorization-code flow.

Three legs, one function each, and none of them touches the database or the
session: the authorization URL the browser is sent to, the server-side code
exchange, and the checks on the ID token that comes back. The sign-in routes
keep the state in the session and sign the person in afterwards.

## The ID token is checked by its claims, not by a signature

The token arrives in the response to the app's own request to Google's token
endpoint, over TLS. OpenID Connect Core 3.1.3.7, step 6, covers exactly this
case: a token received directly from the token endpoint may rely on the TLS
server validation in place of checking the token signature. What must still be
checked is checked here, each refused by name: ``iss``, ``aud`` (this client
alone), ``azp`` when present, ``exp`` and ``iat``, the nonce,
and the presence of ``sub``. Identity keys on ``sub``, never on the email
address, which is kept with whether Google verified it.

The nonce binds the token to the browser that started the flow: it is the
SHA-256 of the state, recomputed from the state the callback takes out of the
session.

## GOOGLE_BASE_URL

The override points both Google hosts at one local origin, the test harness's
fake Google, with their paths unchanged. It is accepted only as a bare loopback
origin (the token endpoint receives the client secret), resolved once, at
import; production refuses it at boot. The accepted issuers never change with
it.
"""

import base64
import hashlib
import hmac
import json
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import requests

from raccoon.loopback import LocalOriginError, local_origin
from raccoon.spotify.deadline import remaining_timeout
from raccoon.spotify.transport import UnchangedAuth, request_with_deadline


class GoogleBaseURLError(LocalOriginError):
    """GOOGLE_BASE_URL is not a bare loopback origin."""


_origin = local_origin(os.environ.get("GOOGLE_BASE_URL"), "GOOGLE_BASE_URL", GoogleBaseURLError)

AUTHORIZE_URL = f"{_origin or 'https://accounts.google.com'}/o/oauth2/v2/auth"
TOKEN_URL = f"{_origin}/token" if _origin else "https://oauth2.googleapis.com/token"

# Google issues under both spellings, and the spec lists both.
ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})
SCOPE = "openid email profile"
# Tolerated clock skew on exp and iat.
CLOCK_SKEW_SECONDS = 60


class GoogleSignInRefused(Exception):
    """A Google sign-in the flow will not complete.

    ``reason`` is one of a closed set, so a route maps it without parsing the
    text: exchange_failed, no_id_token, malformed_id_token, issuer, audience,
    authorized_party, expired, issued_at, future, nonce or subject. Neither the reason nor
    the message ever carries a token or a code.
    """

    def __init__(self, reason: str, detail: str = "", *, provider_unavailable: bool = False):
        self.reason = reason
        self.provider_unavailable = provider_unavailable
        super().__init__(f"Google sign-in refused: {reason}" + (f" ({detail})" if detail else ""))


@dataclass(frozen=True)
class GoogleIdentity:
    """What a checked ID token says about the person.

    ``sub`` alone identifies them. ``email`` is kept with whether Google
    verified it and never finds a person. The repr leaves out every value that
    could name the person, so a log line that prints one names no one.
    """

    sub: str = field(repr=False)
    email: Optional[str] = field(repr=False)
    email_verified: bool
    name: Optional[str] = field(repr=False)
    picture: Optional[str] = field(repr=False)
    hosted_domain: Optional[str] = field(default=None, repr=False)


def nonce_for(state: str) -> str:
    """The OIDC nonce for a state value: derived, never stored."""
    return hashlib.sha256(state.encode()).hexdigest()


def authorization_url(*, client_id: str, redirect_uri: str, state: str) -> str:
    """Where the browser is sent.

    ``prompt=select_account`` lets a person with several Google accounts
    choose, instead of signing them in as whichever one the browser last used.
    """
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": SCOPE,
        "state": state,
        "nonce": nonce_for(state),
        "prompt": "select_account",
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def exchange_code(*, code: str, redirect_uri: str, client_id: str, client_secret: str) -> str:
    """Trade the authorization code for the ID token, and return the token.

    Nothing else in the token response is read: no refresh token is asked
    for, and the access token is never used. Redirects are not followed: a 307
    or 308 would resend the form, the client secret and the code included,
    wherever it pointed. The client authenticates by the form alone: no
    Authorization header goes with it, not even one from a .netrc file.
    """
    failure = None
    try:
        response = request_with_deadline(
            requests.post, "POST", TOKEN_URL,
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            auth=UnchangedAuth(),
            timeout=remaining_timeout(10),
            allow_redirects=False,
        )
    except requests.RequestException as error:
        # Raised after the handler: the caught exception holds the request,
        # whose form carries the client secret and the code.
        failure = type(error).__name__
    if failure is not None:
        raise GoogleSignInRefused(
            "exchange_failed", f"the token request failed: {failure}", provider_unavailable=True,
        )
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code != 200:
        error = body.get("error") if isinstance(body, dict) else None
        raise GoogleSignInRefused(
            "exchange_failed", f"the token endpoint answered {response.status_code}",
            provider_unavailable=(
                response.status_code >= 500 or response.status_code == 429 or error == "invalid_client"
            ),
        )
    if body is None:
        raise GoogleSignInRefused("exchange_failed", "the token endpoint's body is not JSON", provider_unavailable=True)
    id_token = body.get("id_token") if isinstance(body, dict) else None
    if not isinstance(id_token, str) or not id_token:
        raise GoogleSignInRefused("no_id_token", provider_unavailable=True)
    return id_token


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(padded.encode())


def decode_id_token(id_token: str) -> Dict[str, Any]:
    """The token's claims. Structure only: ``verify_id_token`` checks them."""
    parts = id_token.split(".")
    if len(parts) != 3:
        raise GoogleSignInRefused("malformed_id_token", "not three segments")
    try:
        payload = json.loads(_b64url_decode(parts[1]))
    except (ValueError, UnicodeDecodeError):
        payload = None
    if payload is None:
        raise GoogleSignInRefused("malformed_id_token", "the payload is not JSON")
    if not isinstance(payload, dict):
        raise GoogleSignInRefused("malformed_id_token", "the payload is not an object")
    return payload


def _finite_numeric_date(value: Any) -> bool:
    # JSON booleans are Python integers. Large JSON integers are finite but
    # may overflow when converted to a float by math.isfinite.
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


def verify_id_token(
    payload: Dict[str, Any], *, client_id: str, nonce: str, now: Optional[float] = None
) -> GoogleIdentity:
    """OpenID Connect Core 3.1.3.7's claim checks, each refused by name."""
    now = time.time() if now is None else now

    issuer = payload.get("iss")
    if not isinstance(issuer, str) or issuer not in ISSUERS:
        raise GoogleSignInRefused("issuer")

    # Every audience must be this client: a token that also names another one
    # is refused, and so is one authorized for another party.
    aud = payload.get("aud")
    audiences = aud if isinstance(aud, list) else [aud]
    if not audiences or any(audience != client_id for audience in audiences):
        raise GoogleSignInRefused("audience")
    if "azp" in payload and payload["azp"] != client_id:
        raise GoogleSignInRefused("authorized_party")

    exp = payload.get("exp")
    if not _finite_numeric_date(exp) or exp < now - CLOCK_SKEW_SECONDS:
        raise GoogleSignInRefused("expired")
    iat = payload.get("iat")
    if not _finite_numeric_date(iat):
        raise GoogleSignInRefused("issued_at")
    if iat > now + CLOCK_SKEW_SECONDS:
        raise GoogleSignInRefused("future", "issued-at is ahead of this clock")

    # The expected nonce is a hexadecimal digest.
    presented = payload.get("nonce")
    if not isinstance(presented, str) or not presented.isascii() or not hmac.compare_digest(presented, nonce):
        raise GoogleSignInRefused("nonce")

    sub = payload.get("sub")
    if not isinstance(sub, str) or not 1 <= len(sub) <= 255 or not sub.isascii() or not sub.isprintable():
        raise GoogleSignInRefused("subject")

    email = payload.get("email")
    email = (email.strip() or None) if isinstance(email, str) else None
    # The waitlist accepts ASCII addresses. Preserve non-ASCII claims so
    # lowercasing cannot turn them into a different, admissible address.
    if email is not None and email.isascii():
        email = email.lower()
    verified = payload.get("email_verified")
    name = payload.get("name")
    picture = payload.get("picture")
    return GoogleIdentity(
        sub=sub,
        email=email,
        email_verified=email is not None and (verified is True or verified == "true"),
        hosted_domain=payload["hd"] if isinstance(payload.get("hd"), str) else None,
        name=name if isinstance(name, str) and name.strip() else None,
        picture=picture if isinstance(picture, str) and picture.strip() else None,
    )
