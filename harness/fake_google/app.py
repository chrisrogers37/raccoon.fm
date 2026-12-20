"""The fake Google: the authorization-code flow of Google's OpenID Connect sign-in.

One origin stands in for both Google hosts the app uses, which is what
GOOGLE_BASE_URL does on the app side, with their paths unchanged:

  accounts.google.com    /o/oauth2/v2/auth  (a page to pick a seeded person)
  oauth2.googleapis.com  /token

and /_fake/... lets tests and the harness read and reset its state.

How each step behaves comes from Google's OpenID Connect documentation, never
from what raccoon.fm expects. It also refuses a sign-in that comes without a
state or a nonce: Google accepts one, but the app sends both every time. Every
refused request is recorded in ``violations`` (GET /_fake/violations), as is a
call to a path the fake does not serve: the harness fails on a non-empty list.

The ID token is unsigned (``"alg": "none"``). The app checks its claims
(raccoon/services/google_oidc.py), so the fake needs no keys.
"""

import base64
import json
import secrets
import threading
import time
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import Flask, current_app, jsonify, redirect, render_template_string, request
from markupsafe import escape

# The app's harness credentials (config.py). Google never issued these, so
# nothing signed in here opens anything real.
CLIENT_ID = "harness-fake-google-client-id"
CLIENT_SECRET = "harness-fake-google-client-secret"
ISSUER = "https://accounts.google.com"
CODE_LIFETIME = 600
TOKEN_LIFETIME = 3600
SEED = Path(__file__).with_name("seed.json")


def load_people() -> dict:
    """The seeded people, by the id a test signs in as."""
    return {person["id"]: person for person in json.loads(SEED.read_text())["people"]}


def create_app(redirect_uris: Iterable[str] = ()) -> Flask:
    """``redirect_uris`` are the ones registered with the OAuth client; any other is refused."""
    app = Flask(__name__)
    app.config.update(PEOPLE=load_people(), REDIRECT_URIS=frozenset(redirect_uris), CODES={},
                      CODES_LOCK=threading.Lock(), VIOLATIONS=[])
    app.register_error_handler(404, _not_served)
    _register_accounts(app)
    _register_token(app)
    _register_control(app)
    return app


def _record(problem: str) -> None:
    current_app.logger.warning("fake Google contract: %s", problem)
    current_app.config["VIOLATIONS"].append(problem)


def _not_served(error):
    if request.path != "/favicon.ico":
        _record(f"{request.method} {request.path}: not an endpoint the fake serves")
    return jsonify(error="not_found"), 404


def _with_query(url: str, **params) -> str:
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True) + list(params.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


# ---------------------------------------------------------------------------
# accounts.google.com
# ---------------------------------------------------------------------------

_CHOOSER_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Fake Google: choose an account</title>
<style>body{font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem}
a.user{display:block;padding:.75rem 1rem;margin:.5rem 0;border:1px solid #ccc;border-radius:.5rem;text-decoration:none}
</style></head><body>
<h1>Fake Google</h1>
<p>The local test harness's stand-in for Google's account chooser. Pick a seeded
person; nothing here is a real account.</p>
{% for person in people %}<a class="user" data-user="{{ person.id }}" href="{{ choose(person.id) }}">{{ person.name }}
<small>({{ person.email }})</small></a>{% endfor %}
<p><a href="{{ cancel }}">Cancel</a></p>
</body></html>"""


def _refuse_authorization(error: str, status: int):
    """Google shows these on its own error page rather than redirecting."""
    _record(f"GET /o/oauth2/v2/auth: {error}")
    return f"Error {status}: {error}", status


def _register_accounts(app: Flask) -> None:
    @app.get("/o/oauth2/v2/auth")
    def authorize():
        args = request.args
        if args.get("client_id") != CLIENT_ID:
            return _refuse_authorization("invalid_client", 401)
        redirect_uri = args.get("redirect_uri", "")
        if redirect_uri not in app.config["REDIRECT_URIS"]:
            return _refuse_authorization("redirect_uri_mismatch", 400)
        if args.get("response_type") != "code":
            return _refuse_authorization("unsupported_response_type", 400)
        scope = args.get("scope", "")
        if "openid" not in scope.split():
            return _refuse_authorization("invalid_scope", 400)
        if not args.get("state") or not args.get("nonce"):
            return _refuse_authorization("invalid_request", 400)
        state = args["state"]

        if args.get("deny"):
            return redirect(_with_query(redirect_uri, error="access_denied", state=state))
        person_id = args.get("fake_user")
        if person_id is None:
            # Relative links: the page is served from the origin they go to.
            here = request.full_path
            return render_template_string(
                _CHOOSER_PAGE,
                people=app.config["PEOPLE"].values(),
                choose=lambda pid: _with_query(here, fake_user=pid),
                cancel=_with_query(here, deny="1"),
            )
        if person_id not in app.config["PEOPLE"]:
            return f"Unknown fake person {escape(person_id)}", 400
        code = secrets.token_urlsafe(32)
        with app.config["CODES_LOCK"]:
            app.config["CODES"][code] = {
                "person": person_id, "redirect_uri": redirect_uri, "nonce": args["nonce"], "scope": scope,
                "expires_at": time.time() + CODE_LIFETIME,
            }
        # Google's redirect carries the granted scope and the account index too.
        return redirect(_with_query(redirect_uri, state=state, code=code, scope=scope, authuser="0"))


# ---------------------------------------------------------------------------
# oauth2.googleapis.com
# ---------------------------------------------------------------------------

def _refuse_token(error: str, status: int):
    _record(f"POST /token: {error}")
    return jsonify(error=error, error_description="Bad Request"), status


def _register_token(app: Flask) -> None:
    @app.post("/token")
    def token():
        form = request.form
        # Google takes the client's credentials in the form or as Basic.
        auth = request.authorization
        if auth is not None and auth.type == "basic":
            client = (auth.username, auth.password)
        else:
            client = (form.get("client_id"), form.get("client_secret"))
        if client != (CLIENT_ID, CLIENT_SECRET):
            return _refuse_token("invalid_client", 401)
        if form.get("grant_type") != "authorization_code":
            return _refuse_token("unsupported_grant_type", 400)
        with app.config["CODES_LOCK"]:
            # A code works once: a second exchange finds nothing.
            grant = app.config["CODES"].pop(form.get("code", ""), None)
        if grant is None or grant["expires_at"] < time.time():
            return _refuse_token("invalid_grant", 400)
        if grant["redirect_uri"] != form.get("redirect_uri"):
            return _refuse_token("redirect_uri_mismatch", 400)
        return jsonify(
            access_token=secrets.token_urlsafe(32),
            expires_in=TOKEN_LIFETIME - 1,
            token_type="Bearer",
            scope=grant["scope"],
            id_token=id_token(_claims(app.config["PEOPLE"][grant["person"]], grant)),
        )


def _claims(person: dict, grant: dict) -> dict:
    """The ID token's claims, each scope adding what Google's documentation says it adds."""
    now = int(time.time())
    scopes = grant["scope"].split()
    claims = {"iss": ISSUER, "azp": CLIENT_ID, "aud": CLIENT_ID, "sub": person["sub"], "iat": now,
              "exp": now + TOKEN_LIFETIME, "nonce": grant["nonce"]}
    if "email" in scopes:
        claims.update(email=person["email"], email_verified=person["email_verified"])
        if person.get("hd"):
            claims["hd"] = person["hd"]
    if "profile" in scopes:
        claims["name"] = person["name"]
        if person.get("picture"):
            claims["picture"] = person["picture"]
    return claims


def _segment(value: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).rstrip(b"=").decode()


def id_token(claims: dict) -> str:
    """An unsigned JWT: header, claims and an empty signature segment."""
    return f"{_segment({'alg': 'none', 'typ': 'JWT'})}.{_segment(claims)}."


# ---------------------------------------------------------------------------
# Control
# ---------------------------------------------------------------------------

def _register_control(app: Flask) -> None:
    @app.get("/_fake/health")
    def health():
        return jsonify(status="ok")

    @app.post("/_fake/reset")
    def reset():
        with app.config["CODES_LOCK"]:
            app.config["CODES"].clear()
        return jsonify(status="reset")

    @app.get("/_fake/violations")
    def violations():
        return jsonify(app.config["VIOLATIONS"])

    @app.get("/_fake/people")
    def people():
        return jsonify([{key: person[key] for key in ("id", "sub", "name", "email", "email_verified")}
                        for person in app.config["PEOPLE"].values()])
