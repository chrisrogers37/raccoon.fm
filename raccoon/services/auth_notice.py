"""Notices exchanged through the session after the sign-in and connect redirects.

An authored notice carries a text, and each flow has its own text for a code:
Google sign-in's texts never mention Spotify. A callback stores the code with
its flow; the session API returns the notice once, with the bare code.

A connect notice is the outcome of the Spotify connect callback, kept with
the session's Spotify authorization flow as a bare code from its own list.
"""

GOOGLE_SIGN_IN = "google"
SPOTIFY_CONNECT = "spotify"

_LOGIN_FAILED = "An error occurred during login. Please try again."

AUTH_NOTICE_MESSAGES = {
    GOOGLE_SIGN_IN: {
        "access_denied": "Google sign-in was cancelled, so you haven't been signed in.",
        "invalid_state": "That sign-in attempt expired. Start again.",
        "missing_code": "Google didn't finish signing you in. Try again.",
        "oauth_failed": "Google sign-in did not complete. Try again.",
        "authentication_failed": "We couldn't sign you in. Try again.",
        "invitation_required": "Creating a raccoon.fm account requires an invitation. Contact the site owner.",
        "consent_required": "You must agree to the Terms of Service and Privacy Policy to use raccoon.fm.",
        "login_failed": _LOGIN_FAILED,
    },
    # A connect that couldn't start; how a connect ended is a connect notice.
    SPOTIFY_CONNECT: {"login_failed": _LOGIN_FAILED},
}

# Every code either flow stores, the closed list the web accepts.
AUTH_NOTICE_CODES = frozenset(
    code for messages in AUTH_NOTICE_MESSAGES.values() for code in messages
)

# The field in the Spotify authorization flow that keeps the connect notice.
CONNECT_NOTICE = "connect_notice"

# Every way a connect callback can end short of connecting, the closed list
# the web accepts.
CONNECT_NOTICE_CODES = frozenset(
    {
        "access_denied",
        "invalid_state",
        "missing_code",
        "oauth_failed",
        "spotify_error",
        "spotify_app_rejected",
        "spotify_user_not_allowed",
        "wrong_spotify_account",
        "spotify_account_in_use_elsewhere",
        "app_in_use_elsewhere",
        "authentication_failed",
    }
)


def stored_notice(code, flow):
    """What a callback stores in the session for a notice, or None for an unknown code or flow."""
    if flow not in AUTH_NOTICE_MESSAGES or code not in AUTH_NOTICE_MESSAGES[flow]:
        return None
    return {"code": code, "flow": flow}


def auth_notice(stored):
    """Resolve a stored notice without accepting arbitrary session or query text."""
    if not isinstance(stored, dict):
        return None
    code, flow = stored.get("code"), stored.get("flow")
    # Strings only: anything else in the session is not a notice, and could not be a key.
    if not (isinstance(code, str) and isinstance(flow, str)):
        return None
    message = AUTH_NOTICE_MESSAGES.get(flow, {}).get(code)
    if message is None:
        return None
    return {"code": code, "message": message, "category": "error"}


def connect_notice(stored):
    """The kept connect notice's code, or None for anything else in the session."""
    return (
        stored if isinstance(stored, str) and stored in CONNECT_NOTICE_CODES else None
    )
