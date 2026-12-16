"""Review private creation and linking, then admit the existing web asset commands."""

from contextlib import ExitStack

from sqlalchemy import select

from shuffify.models.db import JobExecution, db
from shuffify.schemas.owner.creation import ArchiveLink, AssetCreate, AssetResult, AssetResultRequest, CollectionLink
from shuffify.schemas.playlist_setup_requests import is_playlist_id
from shuffify.services import agent_playlist_targets as targets
from shuffify.services import playlist_setup_service as setup
from shuffify.services.agent_read import ToolError, make_ref, parse_ref
from shuffify.services.agent_reorder import _connection_scope
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.operations.commands.asset_capture import (
    AssetCaptureRejected,
    capture_asset,
    reviewed_asset_state,
)
from shuffify.services.owner import direct_order, library
from shuffify.services.owner.routines import parse
from shuffify.services.playlist_lock import lock_configuration_targets

_CREATE = "setup_playlist_create"
_COLLECTION = "raid_link_create"
_ARCHIVE = "pair_create"
_REQUESTS = {
    "preview_asset_create": (AssetCreate, _CREATE, "asset.create"),
    "preview_collection_link": (CollectionLink, _COLLECTION, "collection.link"),
    "preview_archive_link": (ArchiveLink, _ARCHIVE, "archive.link"),
}


def _owned_names(api, owner, *ids):
    """Use only live, owned identities. The title backs the worker's generated name and stays encrypted."""
    names = {}
    for ident in ids:
        if ident is None:
            continue
        row = api.get_playlist(ident, skip_cache=True)
        facts = library._facts(row, owner)
        if facts["id"] != ident or not facts["owned"]:
            raise ToolError("not_found")
        name = row.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ToolError("unavailable", retryable=True)
        names[ident] = name[:255]
    return names


def _capture(storage, context, plan):
    try:
        return capture_asset(storage, context.workspace_id, plan["playlist_id"], **plan["choices"])
    except AssetCaptureRejected as error:
        if error.code == "routine_graph_linked":
            raise ToolError(error.code) from None
        raise ToolError("review_changed") from None


def prepare(context, tool, args):
    schema, kind, action = _REQUESTS[tool]
    request = parse(schema, args)
    workspace, owner, binding = targets.current_binding(context)
    target = targets.open_reference(context, binding, request.playlist_ref)
    linking = kind != _CREATE
    purpose = ("collection" if kind == _COLLECTION else "archive") if linking else request.purpose
    asset = targets.open_reference(context, binding, request.asset_ref) if linking and request.asset_ref else None
    if asset == target:
        raise ToolError("invalid_input")
    try:
        state = reviewed_asset_state(
            db.session, workspace.id, target, purpose, kind, request.expected_revision if linking else None,
        )
    except AssetCaptureRejected as error:
        raise ToolError({"already_linked": "setup_prerequisites", "routine_graph_linked": "routine_graph_linked"}
                        .get(error.code, "review_changed")) from None
    other = (state.pair and state.pair.archive_playlist_id) if purpose == "collection" else (
        state.link and state.link.raid_playlist_id
    )
    if asset is not None and asset == other:
        raise ToolError("invalid_input")
    for ident in (target, asset):
        if ident is not None:
            direct_order.check_available(context, ident)
    revision = setup.configuration_revision(state)
    names = targets.guarded_read(
        context, workspace, binding, lambda api: _owned_names(api, owner, target, asset), write=True,
    )
    choices = {
        "kind": kind, "purpose": purpose, "create_new": asset is None,
        "target_playlist_name": names[target] if linking else None,
        "asset_playlist_id": asset, "asset_playlist_name": names.get(asset), "reviewed_revision": revision,
    }
    if kind == _CREATE:
        choices["name"] = request.name
    elif kind == _ARCHIVE:
        choices["archive_name"] = request.name
    else:
        choices.update(drip_enabled=request.drip_enabled, drip_count=request.drip_count)
    plan = {
        "action": action, "playlist_id": target, "revision": revision, "choices": choices,
        "connection": fingerprint(_connection_scope(db.session, workspace.id)),
    }
    command = _capture(db.session, context, plan)
    affected = [
        {"routine_ref": make_ref("routine", workspace.id, row["id"]), "enabled": bool(row["is_enabled"]),
         "steps": list(setup._steps(row))}
        for row in setup._config(state)["routines"] if linking and setup._reads(row, purpose)
    ]
    public = {
        "action": action, "playlist_ref": request.playlist_ref, "revision": revision, "purpose": purpose,
        "asset_ref": request.asset_ref if linking else None, "creates_playlist": command.create_new,
        "requests_private": command.create_new, "links_playlist": linking, "changes_timers": False,
        "changes_tracks": False, "affected_routines": affected,
    }
    if command.create_new:
        supplied = not linking or choices.get("archive_name") is not None
        public.update(
            naming="supplied" if supplied else "target_with_suffix",
            suffix=None if supplied else " [Archive]" if kind == _ARCHIVE else " [Raids]",
            creation_warning="Creation can succeed even if privacy or linking fails. Check the run before retrying.",
        )
    if kind == _COLLECTION:
        public.update(drip_count=command.drip_count, drip_enabled=command.drip_enabled)
    elif kind == _ARCHIVE:
        public.update(auto_archive_on_remove=True, archive_note=setup.AUTO_ARCHIVE_NOTE)
    return plan, public


def apply(context, plan, digest, *, on_admit):
    workspace, owner, binding = targets.current_binding(context)
    choices, target = plan["choices"], plan["playlist_id"]
    asset = choices["asset_playlist_id"]
    names = targets.guarded_read(
        context, workspace, binding, lambda api: _owned_names(api, owner, target, asset), write=True,
    )
    if choices["kind"] != _CREATE and (
        names[target] != choices["target_playlist_name"] or names.get(asset) != choices["asset_playlist_name"]
    ):
        raise ToolError("review_changed")
    with ExitStack() as locks:
        def capture(storage):
            if not lock_configuration_targets(locks, [target], session=storage):
                raise ToolError("playlist_busy", retryable=True)
            return _capture(storage, context, plan), None

        return direct_order.admit(context, plan, digest, action=plan["action"], build=capture, on_admit=on_admit)


def _verified(kind, journal, resources):
    """Check the handler's accepted identity, privacy readback and local association receipt together."""
    runtime = journal["runtime"]
    terminal = runtime["terminal_finalization"]
    command = runtime["prepared"]["asset.binding.v1"]["command"]
    target = command["playlist_id"]
    result = journal["result"]
    created = command["create_new"]
    ident = result["playlist"]["id"]
    boundary, = journal["boundaries"]["accepted"]
    step = boundary["result"]
    if (terminal["done"] is not True or terminal["state"] != "succeeded" or command["kind"] != kind
            or result["success"] is not True or result["creation_unknown"] is not False or result.get("error_code")
            or result["outcome"] != ("created" if created else "existing") or not is_playlist_id(ident)
            or target == ident or type(created) is not bool
            or resources != ([target] if created else sorted([target, ident]))
            or journal["boundaries"]["current"] is not None or boundary["state"] != "accepted"
            or boundary["name"] != "asset" or step["result"] != result
            or runtime["local_steps"]["accept.asset"] != step):
        return False
    if created:
        if (result["privacy_confirmed"] is not True or step["after"][ident]["metadata"]["public"] is not False
                or journal["plans"][0]["kind"] != "create" or journal["plans"][0]["result"]["id"] != ident):
            return False
    elif command["asset_playlist_id"] != ident:
        return False
    association = step["receipt"]["association_id"]
    if kind == _CREATE:
        return created and result["association_status"] == "not_required" and association is None
    if type(association) is not int or association < 1 or result["association_status"] != "complete":
        return False
    if kind == _ARCHIVE:
        pair = result["pair"]
        return (pair["id"] == association and pair["production_playlist_id"] == target
                and pair["archive_playlist_id"] == ident and pair["auto_archive_on_remove"] is True)
    link = result["raid_link"]
    return (kind == _COLLECTION and link["id"] == association and link["target_playlist_id"] == target
            and link["raid_playlist_id"] == ident and link["drip_enabled"] is command["drip_enabled"]
            and link["drip_count"] == command["drip_count"])


def effect(kind, state, journal, resources):
    try:
        if state == "succeeded" and _verified(kind, journal, resources):
            return "target_verified"
    except (TypeError, AttributeError, KeyError, ValueError, IndexError):
        pass
    return "unknown"


def get_asset_result(context, args):
    request = parse(AssetResultRequest, args)
    workspace, owner, binding = targets.current_binding(context)
    ident = parse_ref("run", workspace.id, request.run_ref)
    row = db.session.execute(select(JobExecution.kind, JobExecution.state, JobExecution.journal, JobExecution.targets)
                             .where(JobExecution.workspace_id == workspace.id, JobExecution.id == ident,
                                    JobExecution.kind.in_((_CREATE, _ARCHIVE, _COLLECTION)))).one_or_none()
    if row is None:
        raise ToolError("not_found")
    proof = effect(row.kind, row.state, row.journal, row.targets)
    pending = row.state in ("queued", "running", "compensating")
    next_action = "wait" if pending else "review_activity"
    ref = linked = private = None
    outcome = "pending" if pending else "unknown"
    if proof == "target_verified":
        result = row.journal["result"]
        asset = result["playlist"]["id"]
        targets.guarded_read(context, workspace, binding, lambda api: _owned_names(api, owner, asset))
        ref = targets.seal_reference(context, binding, asset)
        linked = row.kind != _CREATE
        next_action = "none" if linked else "review_selection"
        outcome = result["outcome"]
        private = True if outcome == "created" else None
    return AssetResult(
        run_ref=request.run_ref, state=row.state, effect=proof, outcome=outcome, asset_ref=ref,
        linked=linked, privacy_confirmed=private, next_action=next_action,
    ).model_dump(mode="json")
