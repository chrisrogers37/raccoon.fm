"""Bounded Library reviews separate from login writes, including responses that race logout."""

import json
import secrets
from hmac import compare_digest, digest
from pathlib import Path

from cachelib.file import FileSystemCache
from flask import current_app
from flask_session.filesystem import FileSystemSessionInterface
from sqlalchemy import func, select

from raccoon.services import agent_grants, signed_digest
from raccoon.services.live_review_bindings import DIGEST, fingerprint

_MAX_PENDING = 5
# Keys remain 64 lowercase hex characters. Reserve a namespace after the deadline
# so even a missing or mislabeled body cannot consume a review as a legacy form.
_REVIEW_TAG = b"review".hex()


def is_review_key(key):
    return bool(key and DIGEST.fullmatch(key) and key.startswith(_REVIEW_TAG, 16))


def init_library_reviews(app):
    if isinstance(app.session_interface, FileSystemSessionInterface):
        folder = Path(app.config["SESSION_FILE_DIR"])
        app.extensions["library_reviews"] = FileSystemCache(str(folder.with_name(f"{folder.name}_library")))


def _reference(login, playlist_id, key):
    # Authenticate the deadline even after the frozen command has aged out of storage.
    binding = fingerprint([login, playlist_id, key])
    return digest(signed_digest.key("library.shuffle.v1"), binding.encode("ascii"), "sha256").hex()


def _storage(login):
    interface = current_app.session_interface
    return (current_app.extensions.get("library_reviews"), f"library-review:{interface.key_prefix}{login}")


def save(login, command, expires):
    from raccoon.services.agent_reorder import REVIEW_TTL

    # A short-lived pin may shorten one review, never the other entries for this login.
    ttl = int(REVIEW_TTL.total_seconds()) + 1
    if expires <= agent_grants.utcnow():
        raise ValueError("Review already expired")
    key = f"{int(expires.timestamp() * 1000000):016x}" + _REVIEW_TAG + secrets.token_hex(18)
    ref = _reference(login, command.playlist_id, key)
    cache, name = _storage(login)
    entry = json.dumps([ref, command.model_dump(mode="json")])
    if cache is not None:
        pending = [entry, *(cache.get(name) or [])][:_MAX_PENDING]
        if not cache.set(name, pending, timeout=ttl):
            raise OSError("Unable to store review")
    else:
        with current_app.session_interface.client.pipeline() as pipe:
            pipe.lpush(name, entry).ltrim(name, 0, _MAX_PENDING - 1).expire(name, ttl).execute()
    return ref, key


def matches(login, playlist_id, key, ref):
    return bool(key and DIGEST.fullmatch(key) and compare_digest(_reference(login, playlist_id, key), ref))


def expired(storage, key):
    # All API instances use the admission database's clock after acquiring the key lock.
    # A delayed POST cannot resurrect a decision that another instance reported absent.
    postgres = storage.get_bind().dialect.name == "postgresql"
    now = storage.scalar(select(func.clock_timestamp())) if postgres else agent_grants.utcnow()
    return int(key[:16], 16) <= int(now.timestamp() * 1000000)


def load(login, ref):
    cache, name = _storage(login)
    rows = (cache.get(name) or []) if cache is not None else current_app.session_interface.client.lrange(
        name, 0, _MAX_PENDING - 1,
    )
    for entry in rows:
        reference, command = json.loads(entry)
        if reference == ref:
            return command
    return None
