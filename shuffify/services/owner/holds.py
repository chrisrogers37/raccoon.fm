"""Keep one freshly observed playlist. Recheck editor access and every reviewed field on confirmation."""

import hmac
import secrets
import struct
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from shuffify.models.db import db
from shuffify.schemas.owner.recovery import HoldGet, HoldKeep, HoldView
from shuffify.schemas.playlist_setup_requests import is_playlist_id
from shuffify.services import agent_playlist_targets as targets
from shuffify.services import agent_read, signed_digest
from shuffify.services.agent_read import ToolError
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.operations.repository import OperationRepository
from shuffify.services.owner import library
from shuffify.services.owner.routines import parse


def playlist_revision(data):
    """Snapshot IDs alone need not change on a name, visibility, membership or description edit."""
    return fingerprint({key: data.get(key) for key in ("id", "snapshot_id", "name", "description", "public",
                                                       "collaborative")} | {"owner": data["owner"]["id"]})


def editor(api, target, owner):
    """As in read_editor_playlist, the collaborative flag alone cannot prove editor access."""
    data = api.get_playlist(target, skip_cache=True)
    if not isinstance(data, dict) or data.get("id") != target or not (data.get("owner") or {}).get("id"):
        raise ToolError("unavailable")
    if data["owner"]["id"] != owner:
        if data.get("collaborative") is not True:
            raise ToolError("not_found")
        page = api.get_playlist_items_raw(target, fields="total", limit=1)
        if not isinstance(page, dict) or type(page.get("total")) is not int or page["total"] < 0:
            raise ToolError("not_found")
    return data


def _metadata_fields(plans, target):
    known = {"replace", "move", "add", "remove", "details"}
    if not plans or any(not isinstance(plan.get("kind"), str) or plan["kind"] not in known for plan in plans):
        return None
    fields = set()
    for plan in plans:
        if plan["kind"] != "details":
            continue
        batches = plan.get("batches")
        if not isinstance(batches, list) or not batches:
            return None
        for batch in batches:
            body = batch.get("body") if isinstance(batch, dict) else None
            if (not isinstance(body, dict) or not body or not body.keys() <= {"public", "name", "description"}
                    or batch.get("method") != "PUT" or batch.get("path") != f"/playlists/{target}"):
                return None
            fields.update(body)
    return sorted(fields)


def _link_cipher():
    return AESGCM(signed_digest.key("raccoon.owner.hold-navigation.v1"))


def _link_key(workspace):
    connection = workspace.spotify_connection
    return fingerprint([workspace.id, connection.id, connection.credential_generation,
                        connection.control_generation]).encode()


def _review_url(workspace, target):
    """A first-party link is navigation only. Never send a provider ID in a tool response."""
    nonce = secrets.token_bytes(12)
    body = struct.pack(">Q", int(time.time()) + 600) + target.encode("ascii")
    ticket = agent_read._b64(nonce + _link_cipher().encrypt(nonce, body, _link_key(workspace)))
    return agent_read.web_url("/workshop#hold=" + ticket)


def workshop_target(workspace, ticket):
    if not isinstance(ticket, str) or not 1 <= len(ticket) <= targets.MAX_REF:
        return None
    try:
        raw = agent_read._unb64(ticket)
        body = _link_cipher().decrypt(raw[:12], raw[12:], _link_key(workspace))
        if len(body) < 9 or struct.unpack(">Q", body[:8])[0] <= time.time():
            return None
        target = body[8:].decode("ascii")
        return target if is_playlist_id(target) else None
    except (InvalidTag, ValueError, TypeError, struct.error):
        return None


def _observe(context, request, *, write):
    workspace, owner, binding = targets.current_binding(context)
    target, was_owned = library._local_target(context, binding, request.playlist_ref)

    def read(api):
        data = editor(api, target, owner)
        if was_owned != (data["owner"]["id"] == owner):
            raise ToolError("not_found")
        snapshot = data.get("snapshot_id")
        count = (data.get("items") or data.get("tracks") or {}).get("total")
        if not isinstance(snapshot, str) or not snapshot or type(count) is not int or count < 0:
            raise ToolError("unavailable")
        return snapshot, count, data

    snapshot, count, data = targets.guarded_read(context, workspace, binding, read, write=write)
    repository = OperationRepository()
    row = repository._unresolved_attention(db.session, workspace.id, [target], lock=write)
    journal = row.journal if row and isinstance(row.journal, dict) else {}
    raw = journal.get("plans")
    plans = [item for item in raw if item.get("resource") == target] if (
        isinstance(raw, list) and all(isinstance(item, dict) for item in raw)
    ) else []
    fields = _metadata_fields(plans, target)
    revision = None
    visibility = None
    if row:
        if fields and "public" in fields:
            visibility = data.get("public")
            if type(visibility) is not bool:
                raise ToolError("unavailable")
        facts = fingerprint([targets.binding_bytes(context, binding, "hold").hex(), target, snapshot, count, row.id,
                             playlist_revision(data), fields, fingerprint(raw) if fields is None else None])
        revision = hmac.digest(signed_digest.key("raccoon.owner.hold.v1"), facts.encode(), "sha256").hex()
    view = HoldView(
        playlist_ref=request.playlist_ref, held=row is not None, order_only=fields == [],
        access="owner" if was_owned else "collaborator", metadata_fields=fields or [],
        requires_owner_review=bool(row and (fields is None or set(fields) - {"public"})),
        current_public=visibility, revision=revision, track_count=count,
    )
    return view.model_dump(), target, snapshot


def get_playlist_hold(context, args):
    return _observe(context, parse(HoldGet, args), write=False)[0]


def prepare(context, tool, args):
    request = parse(HoldKeep, args)
    view, target, snapshot = _observe(context, request, write=True)
    if request.expected_revision != view["revision"]:
        raise ToolError("review_changed")
    if view["requires_owner_review"]:
        return None, {
            "status": "owner_review_required",
            "reason": "private_metadata" if view["metadata_fields"] else "unknown_scope",
            "playlist_ref": request.playlist_ref,
            "web_url": _review_url(agent_read._workspace(context.workspace_id), target),
        }
    proof = OperationRepository().attention_review(context.workspace_id, target, snapshot, storage=db.session,
                                                    playlist_revision=view["revision"])
    if not proof:
        raise ToolError("review_changed")
    return {"request": args, "proof": proof}, {
        **view, "action": "hold.keep", "changes_spotify": False, "releases_one_hold": True,
        "consequence": "Keep this playlist and release one hold. Other holds and restore choices stay separate.",
    }


def apply(context, plan, *, prior_receipt):
    request = parse(HoldKeep, plan["request"])
    view, target, snapshot = _observe(context, request, write=True)
    if prior := prior_receipt():
        return prior
    if view["requires_owner_review"] or request.expected_revision != view["revision"]:
        raise ToolError("review_changed")
    if not OperationRepository().attention_review(
        context.workspace_id, target, snapshot, confirmation=plan["proof"], storage=db.session,
        playlist_revision=view["revision"],
    ):
        raise ToolError("review_changed")
    return {"action": "hold.keep", "status": "applied", "released_holds": 1, "changes_spotify": False}
