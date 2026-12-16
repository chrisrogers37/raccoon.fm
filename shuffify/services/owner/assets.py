"""Inspect and review existing playlist assets using the shared setup simulator and transactional writer."""

import secrets

from pydantic import ValidationError
from sqlalchemy import select

from shuffify.models.db import db
from shuffify.models.routine_graph import RoutineGraphMember
from shuffify.schemas.owner.assets import Archive, Collection, SetupGet, SetupSave, SetupView, Source, SourceWatch
from shuffify.schemas.playlist_setup_requests import SetupImpactRequest, is_playlist_id
from shuffify.services import agent_playlist_targets as targets
from shuffify.services import agent_setup_apply as writer
from shuffify.services import playlist_setup_service as setup
from shuffify.services.agent_playlist_match import MatchError, confirm_owned, playlist_id_from_url
from shuffify.services.agent_read import ToolError, make_ref
from shuffify.services.owner.activation import preview_digest
from shuffify.services.owner.routines import parse
from shuffify.services.routine_policy import RoutinePolicyError, check_routine_write
from shuffify.spotify.exceptions import SpotifyForbiddenError, SpotifyNotFoundError
from shuffify.spotify.url_parser import parse_spotify_playlist_url

SAVE = "preview_setup"
WATCH = "preview_source_watch"


def _routine_refs(workspace_id, ids):
    return [make_ref("routine", workspace_id, ident) for ident in ids]


def _inspect(api, owner, state):
    confirm_owned(api, owner, state.target_id)
    assets = {}
    for role, ident in (
        ("collection", state.link and state.link.raid_playlist_id),
        ("archive", state.pair and state.pair.archive_playlist_id),
    ):
        if not is_playlist_id(ident):
            continue
        try:
            confirm_owned(api, owner, ident)
        except (MatchError, SpotifyForbiddenError, SpotifyNotFoundError):
            # A stale link can still be removed. Do not mint a reusable asset reference for it.
            continue
        assets[role] = ident
    return assets


def _routine_source_role(target, revision):
    # Legacy playlist IDs can be malformed. Use their exact ordinal within this reviewed revision.
    return f"routine-source:{target}:{revision}"


def get_setup(context, args):
    query = parse(SetupGet, args)
    workspace, owner, binding = targets.current_binding(context)
    target = targets.open_reference(context, binding, query.playlist_ref)
    state = setup.read_state(workspace.id, target)
    revision = setup.configuration_revision(state)
    assets = targets.guarded_read(context, workspace, binding, lambda api: _inspect(api, owner, state))
    state = setup.read_state(workspace.id, target)
    if setup.configuration_revision(state) != revision:
        raise ToolError("unavailable", retryable=True)

    def asset_ref(role):
        return targets.seal_reference(context, binding, assets[role]) if role in assets else None

    config = setup._config(state)
    collectors = _routine_refs(workspace.id, [row["id"] for row in config["routines"] if setup._reads(row, "sources")])
    sources = [Source(
        ordinal=index, source_ref=targets.seal_reference(context, binding, str(row.id), role=f"source:{target}"),
        kind=row.source_type, count=row.raid_count, complete=setup.source_is_complete(row), routine_refs=collectors,
    ) for index, row in enumerate(state.sources, 1)]
    legacy = setup._routine_only_sources(config)
    for index, row in enumerate(legacy, 1):
        sources.append(Source(
            ordinal=len(sources) + 1, kind="routine_only", count=None,
            source_ref=targets.seal_reference(
                context, binding, str(index), role=_routine_source_role(target, revision),
            ),
            complete=is_playlist_id(row["playlist_id"]), routine_refs=_routine_refs(workspace.id, row["routine_ids"]),
        ))
    return SetupView(
        playlist_ref=query.playlist_ref, revision=revision, section_digests=setup.section_digests(state),
        sources=sources, max_saved_sources=setup.LIMITS["max_sources"],
        saved_source_count=len(state.sources), routine_only_source_count=len(legacy),
        collection=Collection(asset_ref=asset_ref("collection"), drip_enabled=state.link.drip_enabled,
                              drip_count=state.link.drip_count) if state.link else None,
        archive=Archive(asset_ref=asset_ref("archive"), auto_archive_on_remove=state.pair.auto_archive_on_remove)
        if state.pair else None,
        routine_refs=_routine_refs(workspace.id, [row.id for row in state.schedules]),
    ).model_dump(mode="json")


def _translate(context, binding, request, state):
    """Open selectors, then validate the whole list with the web change union and duplicate-subject rule."""
    target = state.target_id
    resolved, owned = [], set()
    for item in request.changes:
        change = item.model_dump(exclude_unset=True)
        if "source_ref" in change:
            ref = change.pop("source_ref")
            if item.op == "remove_routine_source":
                role = _routine_source_role(target, request.expected_revision)
                index = int(targets.open_reference(context, binding, ref, role=role))
                legacy = setup._routine_only_sources(setup._config(state))
                if not 1 <= index <= len(legacy):
                    raise ToolError("not_found")
                change["playlist_id"] = legacy[index - 1]["playlist_id"]
            else:
                change["source_id"] = int(targets.open_reference(context, binding, ref, role=f"source:{target}"))
                if not any(source.id == change["source_id"] for source in state.sources):
                    raise ToolError("not_found")
                if item.op == "set_source_count":
                    change["raid_count"] = change.pop("count")
        elif "asset_ref" in change:
            change["playlist_id"] = targets.open_reference(context, binding, change.pop("asset_ref"))
            owned.add(change["playlist_id"])
        elif "url" in change:
            change["playlist_id"] = playlist_id_from_url(change.pop("url"))
        elif item.op == "add_search_source":
            change["search_query"] = change.pop("query")
        elif item.op == "set_auto_archive":
            change["value"] = change.pop("auto_archive_on_remove")
        resolved.append(change)
    if (any(item.op == "set_auto_archive" and item.auto_archive_on_remove for item in request.changes)
            and not any(item.op in ("pair_archive", "replace_archive") for item in request.changes) and state.pair):
        if not is_playlist_id(state.pair.archive_playlist_id):
            raise ToolError("setup_prerequisites")
        owned.add(state.pair.archive_playlist_id)
    validated = SetupImpactRequest.model_validate({
        "configuration_revision": request.expected_revision, "changes": resolved,
    })
    return [item.model_dump(mode="json") for item in validated.changes], sorted(owned)


def _settings(config):
    collection, archive = config["collection"], config["archive"]
    return {
        "saved_source_count": len(config["sources"]),
        "routine_only_source_count": len(setup._routine_only_sources(config)),
        "collection_linked": collection is not None, "drip_enabled": collection and collection["drip_enabled"],
        "drip_count": collection and collection["drip_count"],
        "archive_paired": archive is not None, "auto_archive_on_remove": archive and archive["auto_archive_on_remove"],
    }


def _public(context, request, observation, resolved):
    review = observation.setup_review
    affected = [
        {**detail, "routine_ref": make_ref("routine", context.workspace_id, ident)}
        for ident, detail in zip(observation.affected_ids, observation.affected_routines, strict=True)
    ]
    stranded = [{
        "routine_ref": make_ref("routine", context.workspace_id, row["id"]),
        "enabled": bool(row["is_enabled"]), "other_steps": [step for step in setup._steps(row) if step != "raid"],
    } for row in setup._stranded(review)]
    sources = {row["id"]: (index, row) for index, row in enumerate(review.before["sources"], 1)}
    legacy = setup._routine_only_sources(review.before)
    legacy_ordinals = {row["playlist_id"]: i for i, row in enumerate(legacy, len(sources) + 1)}
    changes = []
    for index, (item, change) in enumerate(zip(request.changes, resolved, strict=True), 1):
        safe = item.model_dump(exclude_unset=True, exclude={"query", "url"})
        if item.op in ("add_playlist_source", "add_search_source"):
            safe.update(count=setup.NEW_SOURCE_RAID_COUNT)
        elif item.op in ("remove_source", "set_source_count"):
            position, source = sources[change["source_id"]]
            safe.update(ordinal=position, before_count=source["raid_count"], kind=source["source_type"])
        elif item.op == "remove_routine_source":
            safe.update(ordinal=legacy_ordinals[change["playlist_id"]], kind="routine_only")
        changes.append({"index": index, **safe})
    ops = {change["op"] for change in changes}
    notes = []
    if stranded:
        notes.append("Routines without sources retain their timers. Other steps in a combined routine can still run.")
    if "unlink_collection" in ops:
        notes.append("Saved runs skip adding tracks until a collection is linked.")
    if "unpair_archive" in ops:
        notes.append("Rotation loses its archive. Collect no longer filters discoveries against that archive.")
    if ops & {"set_auto_archive", "pair_archive", "replace_archive"}:
        notes.append(setup.AUTO_ARCHIVE_NOTE)
    if ops & {"remove_source", "remove_routine_source"}:
        notes.append("Unused source links are removed from collecting routines. Existing playlist tracks remain.")
    return {
        "action": "setup.save", "playlist_ref": request.playlist_ref, "revision": request.expected_revision,
        "changes": changes, "before": _settings(review.before), "after": _settings(review.work),
        "affected_routines": affected, "stranded_routines": stranded, "consequences": notes,
        "changes_timers": False, "spotify_write_now": False, "deletes_playlists": False,
    }


def prepare(context, tool, args):
    writer._require_write_context(context)
    if tool not in (SAVE, WATCH):
        raise ToolError("invalid_input")
    watch = parse(SourceWatch, args) if tool == WATCH else None
    if watch:
        playlist = parse_spotify_playlist_url(watch.url)
        if not playlist:
            raise ToolError("invalid_input")
        args = {
            "playlist_ref": watch.playlist_ref, "expected_revision": watch.expected_revision,
            "changes": [{"op": "add_playlist_source", "url": f"https://open.spotify.com/playlist/{playlist}"}],
        }
    request = parse(SetupSave, args)
    workspace, owner, binding = targets.current_binding(context)
    target = targets.open_reference(context, binding, request.playlist_ref)
    state = setup.read_state(workspace.id, target)
    if (setup.configuration_revision(state) != request.expected_revision
            or request.section_digests and request.section_digests.model_dump() != setup.section_digests(state)):
        raise ToolError("review_changed")
    try:
        changes, owned = _translate(context, binding, request, state)
    except (ValidationError, ValueError, MatchError):
        raise ToolError("invalid_input") from None
    plan = {
        "version": 1, "grant": writer._grant_binding(context), "connection": writer._connection_binding(owner, binding),
        "target_id": target, "revision": request.expected_revision, "routine": None, "keep_position": None,
        "changes": changes, "owned_inputs": owned,
    }
    if watch:
        plan.update(watch=True, auto_schedule=watch.auto_schedule)
        if watch.auto_schedule:
            existing = any(setup._reads(row, "sources") for row in setup._config(state)["routines"])
            if existing and watch.timing:
                raise ToolError("existing_routine")
            if not existing:
                timing = (watch.timing.model_dump(mode="json", exclude_unset=True) if watch.timing else
                          {"kind": "interval", "interval": "daily"})
                timing.setdefault("timezone", "UTC")
                ref = secrets.token_urlsafe(24)
                plan.update(watch_timing=timing, _activation_preview_ref=ref, request_key=preview_digest(ref))
        if any(source.source_playlist_id == playlist for source in state.sources):
            plan["changes"] = []
            request = request.model_copy(update={"changes": []})
            changes = []
    observation = writer._guarded(context, workspace, owner, binding, state, [], plan)
    current = writer._check_local(context, plan, writer._pin_revision([]))
    review = observation.setup_review
    if (current.schedules and setup._graph_setup_inputs(review.before) != setup._graph_setup_inputs(review.work)
            and db.session.scalar(select(RoutineGraphMember.schedule_id).where(
                RoutineGraphMember.schedule_id.in_([row.id for row in current.schedules]),
            ).limit(1)) is not None):
        raise ToolError("routine_graph_linked")
    public = _public(context, request, observation, changes)
    if watch:
        public.update(
            action="source.watch", auto_schedule=watch.auto_schedule, changes_timers=bool(observation.definition),
            runs_now=False, timing=plan.get("watch_timing"),
        )
        if observation.definition:
            saved = observation.definition
            try:
                check_routine_write(workspace.id, target, saved["schedule_type"], saved["schedule_value"])
            except RoutinePolicyError:
                raise ToolError("setup_prerequisites") from None
            public.update(job_type=saved["job_type"], desired_enabled=True)
        elif watch.auto_schedule:
            public["consequences"].append("Existing Collect routines keep their timing and enabled state.")
    if (observation.definition is None
            and setup._revision_sections(review.before) == setup._revision_sections(review.work)):
        return None, {**public, "status": "no_changes", "changes": [], "affected_routines": [], "consequences": []}
    return {**plan, "digest": observation.digest}, public


def apply(context, plan, *, prior_receipt):
    if plan.get("routine") is not None or plan.get("keep_position") is not None:
        raise ToolError("review_changed")
    receipt = writer.apply(context, plan, plan.get("request_key", plan["digest"]), prior_receipt=prior_receipt)
    action = "source.watch" if plan.get("watch") else "setup.save"
    if receipt.get("action") == action:
        return receipt
    state = setup.read_state(context.workspace_id, plan["target_id"])
    return {**receipt, "action": action, "revision": setup.configuration_revision(state)}
