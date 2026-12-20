"""ID tokens for tests: claims only, as the sign-in reads them."""

import base64
import json
import time

from config import TestConfig
from raccoon.services import google_oidc

CLIENT_ID = TestConfig.GOOGLE_CLIENT_ID


def unsigned_id_token(state: str, **over) -> str:
    """An ID token as Google would issue it for ``state``, with an empty signature.

    Keyword overrides replace or add claims; ``None`` becomes JSON null, so a
    missing claim is expressible.
    """
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "exp": now + 300,
        "iat": now,
        "nonce": google_oidc.nonce_for(state),
        "sub": "google-sub-1",
        "email": "person@example.com",
        "email_verified": True,
        "name": "Person",
        "picture": "https://example.com/person.png",
    }
    claims.update(over)

    def segment(value) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{segment({'alg': 'none'})}.{segment(claims)}."
