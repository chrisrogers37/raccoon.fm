"""A private local profile index. Only the OS credential store receives tokens."""

import json
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import client, oauth
from .client import Problem

SERVICE = "fm.raccoon.cli"
SESSIONS_URL = client.ORIGIN + "/settings#cli-sessions"
ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}")


def _keyring():
    # An installed plugin or an environment variable must never select a plaintext backend.
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
    elif sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring as Keyring
    else:
        from keyring.backends.SecretService import Keyring
    if Keyring.priority <= 0:
        raise Problem("secure_store_required", 3)
    return Keyring()


def _credentials(method, *args):
    try:
        return getattr(_keyring(), method)(SERVICE, *args)
    except Exception:
        raise Problem("secure_store_required", 3) from None


def _identity(tokens):
    try:
        if (re.fullmatch(r"[A-Za-z0-9_-]{32}", tokens["workspace_ref"])
                and re.fullmatch(r"[A-Za-z0-9_-]{22}", tokens["grant_ref"])):
            return {"workspace_ref": tokens["workspace_ref"], "grant_ref": tokens["grant_ref"]}
    except (TypeError, KeyError):
        pass
    raise Problem("invalid_identity", 3)


def _account(profile):
    refs = _identity(profile)
    return f"{client.ORIGIN}/{refs['workspace_ref']}/{refs['grant_ref']}"


def _validated_tokens(profile, tokens):
    if _identity(tokens) != profile:
        raise Problem("workspace_changed", 3)
    ttl = tokens.get("expires_in")
    if (type(ttl) is not int or not 0 < ttl <= 900 or str(tokens.get("token_type")).lower() != "bearer"
            or tokens.get("scope", "workspace:read") != "workspace:read"
            or not re.fullmatch(r"sfc1_[A-Za-z0-9_-]{43}", str(tokens.get("access_token")))
            or not re.fullmatch(r"sfr1_[A-Za-z0-9_-]{43}", str(tokens.get("refresh_token")))):
        raise Problem("invalid_token_response", 3)
    return {"access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"],
            "expires": time.time() + ttl}


def _save_tokens(profile, tokens):
    saved = _validated_tokens(profile, tokens)
    _credentials("set_password", _account(profile), json.dumps(saved))
    return saved["access_token"]


def _access(profile, margin):
    account = _account(profile)
    raw = _credentials("get_password", account)
    if not raw:
        raise Problem("sign_in_required", 3)
    try:
        tokens = json.loads(raw)
        if tokens["expires"] > time.time() + margin:
            return tokens["access_token"]
        refresh = tokens["refresh_token"]
    except (ValueError, TypeError, KeyError):
        raise Problem("sign_in_required", 3) from None
    # A refresh is single use. Persist the consumed state *before* the request so even a killed
    # process or a lost reply cannot replay it and revoke a newly issued credential.
    _credentials("set_password", account, "{}")
    fresh = client.exchange(grant_type="refresh_token", refresh_token=refresh)
    return _save_tokens(profile, fresh)


def _folder():
    base = os.environ.get("XDG_CONFIG_HOME") or os.environ.get("APPDATA") or Path.home() / ".config"
    return Path(base) / "raccoon"


@contextmanager
def _lock(filename, *, wait=True):
    folder = _folder()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / filename).open("a+b") as lock:
        try:
            if sys.platform == "win32":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except (BlockingIOError, PermissionError):
            if wait:
                raise
            raise Problem("sign_in_in_progress", 4, next_action="Finish or cancel the other sign-in first.") from None
        yield folder


@contextmanager
def _index():
    with _lock(".lock") as folder:
        path = folder / "workspaces.json"
        before = path.read_text(encoding="utf-8") if path.exists() else '{"profiles": {}}'
        try:
            config = json.loads(before)
            accounts = config["profiles"]
            if (not isinstance(accounts, dict) or any(not ALIAS.fullmatch(key) or _identity(row) != row
                                                     for key, row in accounts.items())):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise Problem("invalid_profile_index", 3) from None
        yield config
        after = json.dumps(config)
        if after != before:
            with NamedTemporaryFile(mode="w", dir=folder, delete=False) as temp:
                temp.write(after)
            os.replace(temp.name, path)


def _choose(config, alias):
    profiles = config["profiles"]
    name = alias or config.get("default")
    if name is None and len(profiles) == 1:
        name = next(iter(profiles))
    if name not in profiles:
        raise Problem("select_workspace" if profiles else "sign_in_required", 3)
    return name, profiles[name]


def _finish_login(name, profile, tokens):
    # Older installations lock only the index. One may have claimed the alias
    # while the browser was open. Never replace a workspace behind its owner.
    with _index() as config:
        if name not in config["profiles"]:
            _save_tokens(profile, tokens)
            config["profiles"][name] = profile
            return {"workspace": name, **profile, "status": "signed_in"}
        if profile in config["profiles"].values():
            raise Problem("alias_in_use", 4)

    # This grant was never saved. Release the index before making the request.
    access = _validated_tokens(profile, tokens)["access_token"]
    try:
        revoked = client.operation(access, "/auth/logout", {}).get("revoked") is True
    except Problem:
        revoked = False
    if not revoked:
        raise Problem("revocation_unknown", 8, grant_ref=profile["grant_ref"],
                      next_action="revoke_session_in_settings", management_url=SESSIONS_URL,
                      warning="The alias was already taken. Your existing workspace is unchanged.")
    raise Problem("alias_in_use", 4, next_action="Sign in again with a different workspace alias.")


def connect(alias, *, notify=None):
    name = alias or "home"
    if not ALIAS.fullmatch(name):
        raise Problem("invalid_workspace_alias", 2)
    # Serialize browser prompts without blocking other workspace commands.
    with _lock(".login.lock", wait=False):
        with _index() as config:
            if name in config["profiles"]:
                raise Problem("alias_in_use", 4)
        # Detect a missing or locked credential service before creating a grant.
        _credentials("get_password", "availability")
        if notify:
            notify()
        try:
            tokens = oauth.login()
        except Problem as error:
            if error.details["code"] == "sign_in_expired":
                error.details["next_action"] = f"Close the old tab and run raccoon auth login --workspace {name}"
            raise
        profile = _identity(tokens)
        # Consent has already created a session. Preserve the original failure
        # and identify that session even if the local index cannot be updated.
        cleanup = {"grant_ref": profile["grant_ref"], "management_url": SESSIONS_URL,
                   "next_action": "Check this session in Settings and revoke it if unused."}
        try:
            return _finish_login(name, profile, tokens)
        except KeyboardInterrupt:
            raise Problem("interrupted", 130, **cleanup) from None
        except OSError:
            raise Problem("local_io_error", 8, **cleanup) from None
        except Problem as error:
            if error.details["code"] in ("secure_store_required", "invalid_profile_index"):
                error.details.update(cleanup)
            raise


def select(alias, *, preview=False, expected=None):
    with _index() as config:
        name, profile = _choose(config, alias)
        if expected is not None and profile != expected:
            raise Problem("workspace_changed", 3)
        # Keep a still-valid credential for a decision. Rotation invalidates outstanding previews.
        return name, profile, _access(profile, 660 if preview else 0)


def manage(command, alias, *, notify=None):
    if command == "auth login":
        return connect(alias, notify=notify)
    with _index() as config:
        profiles = config["profiles"]
        if command == "workspace list":
            return {"items": [
                {"workspace": name, **profile, "default": config.get("default") == name}
                for name, profile in profiles.items()
            ]}
        name, profile = _choose(config, alias)
        if command == "workspace use":
            config["default"] = name
            return {"workspace": name, "default": True}
        if command == "auth status":
            result = client.operation(_access(profile, 30), "/auth/status", {})
            if _identity(result) != profile:
                raise Problem("workspace_changed", 3)
            return {
                "workspace": name, **profile, "write_enabled": result.get("write_enabled") is True,
                "access_expires_at": result.get("expires_at"), "session_expires_at": result.get("session_expires_at"),
                "management_url": SESSIONS_URL,
            }
        revoked = False
        if command == "auth logout":
            try:
                revoked = client.operation(_access(profile, 30), "/auth/logout", {}).get("revoked") is True
            except Problem:
                pass  # Clear local access even when offline. Report the uncertain revocation below.
        account = _account(profile)
        if _credentials("get_password", account) is not None:
            _credentials("delete_password", account)
        del profiles[name]
        if name == config.get("default"):
            del config["default"]
    if command == "auth logout" and not revoked:
        raise Problem("revocation_unknown", 8, workspace=name, local_access_removed=True,
                      grant_ref=profile["grant_ref"], next_action="revoke_session_in_settings",
                      management_url=SESSIONS_URL)
    return {"workspace": name, "local_access_removed": True, "revoked": revoked,
            **({} if revoked else {"warning": "The CLI session may still be active.",
                                   "grant_ref": profile["grant_ref"], "management_url": SESSIONS_URL})}
