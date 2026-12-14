"""Read-only playlist setup proposals. Model output is built from an explicit allowlist."""

from dataclasses import dataclass

from pydantic import TypeAdapter

from shuffify.enums import JOB_STEPS
from shuffify.schemas import playlist_setup_requests as setup
from shuffify.services import agent_playlist_match as match
from shuffify.services import agent_playlist_targets as targets
from shuffify.services import routine_draft, routine_graph
from shuffify.services.routine_draft import object_schema as obj

TOOL = "draft_playlist_setup"
CHANGES_EXAMPLE = (
    '[{"op":"add_playlist_source","playlist_ref":"SOURCE_REF"},'
    '{"op":"link_collection","playlist_ref":"COLLECTION_REF"},{"op":"set_automatic_add","enabled":true}]'
)
DESCRIPTION = (
    "Read-only. Preview changes to one owned playlist's sources, collection, automatic additions or pins, "
    "optionally with a routine (trigger and steps) or graph (trigger and nodes). Use resolve_playlist first "
    "for each owned playlist. For an external source use only the user's playlist URL. "
    "Use op for changes and action for steps. Example changes with two different resolved playlist_ref values: "
    + CHANGES_EXAMPLE + ". Use the actual references. If invalid_input persists, stop and explain the problem. "
    "Include only requested changes. For an existing link use replace_collection only on explicit request. "
    "Other ops are add_search_source (query) and set_source_count (source_ref, count). "
    'Use pin {"action":"keep","position":2} for an existing pinned copy at #2. '
    "Positions start at 1. Ask for missing choices. When add_can_shift_slot is true, warn that Add puts "
    "tracks at the front and the pinned copy can move. Never promise the same position after Add. "
    "Source count limits Collect per source. Automatic addition count is the shared default. "
    "A routine's add step has its own maximum. Sorting applies to movable tracks across the target. "
    "For a source already saved, use the matched ordinal's source_ref in set_source_count if needed. "
    "When requires_limit_update is true, the requested limit needs a separate update after adding the source. "
    "Never claim a draft was saved, scheduled or run."
)
PIN_ACTIONS = ("keep", "pin", "unpin")
MISSING = ("choose_source", "link_collection", "check_collection", "enable_automatic_add",
           "review_pin", "choose_prerequisite_routine", "repair_source", "choose_distinct_source",
           "update_source_limit")
_COUNT = TypeAdapter(setup.RaidCount)
_REF = {"type": "string", "minLength": 1, "maxLength": targets.MAX_REF, "pattern": "^[A-Za-z0-9_-]+$"}
_POSITION = {"type": "integer", "minimum": 1, "maximum": targets.MAX_PIN}
_PIN = obj({"position": _POSITION, "action": {"enum": list(PIN_ACTIONS)}})
_ADD = ("add_playlist_source", "add_search_source")
_COLLECTION = ("link_collection", "replace_collection")
_CHANGE = {
    "oneOf": [
        obj({"op": {"const": "add_playlist_source"}, "playlist_ref": _REF, "count": _COUNT.json_schema()},
            required=("op", "playlist_ref")),
        obj({"op": {"const": "add_playlist_source"}, "url": {
             "type": "string", "minLength": 1, "maxLength": match.MAX_URL_LENGTH},
             "count": _COUNT.json_schema()}, required=("op", "url")),
        obj({"op": {"const": "add_search_source"}, "query": {
             **TypeAdapter(setup.SearchQuery).json_schema(), "pattern": r"\S"},
             "count": _COUNT.json_schema()}, required=("op", "query")),
        obj({"op": {"const": "set_source_count"}, "source_ref": _REF, "count": _COUNT.json_schema()}),
        obj({"op": {"enum": list(_COLLECTION)}, "playlist_ref": _REF}),
        obj({"op": {"const": "set_automatic_add"}, "enabled": {"type": "boolean"},
             "count": TypeAdapter(setup.DripCount).json_schema()}, required=("op", "enabled")),
    ],
}


def _setup_graph_schema(schema):
    """Playlist setup can bind a one-node routine as well as a dependency graph."""
    properties = schema["properties"]
    return {**schema, "properties": {**properties, "nodes": {**properties["nodes"], "minItems": 1}}}


INPUT_SCHEMA = obj({
    "playlist_ref": _REF,
    "changes": {"type": "array", "items": _CHANGE, "maxItems": setup.MAX_CHANGES},
    "pin": _PIN,
    "routine": {"oneOf": [routine_draft.INPUT_SCHEMA, _setup_graph_schema(routine_graph.INPUT_SCHEMA)]},
}, required=("playlist_ref",))


def output_schema(target_schema):
    count = {"type": "integer", "minimum": 0}
    return obj({
        "status": {"const": "draft"},
        "safety": routine_draft.SAFETY_SCHEMA,
        "current": target_schema,
        "proposed": obj({
            "saved_source_count": count, "linked_collection": {"enum": ["missing", "unavailable", "owned"]},
            "automatic_add": {"type": "boolean"}, "automatic_add_count": {"type": ["integer", "null"]},
            "active_pin_count": count,
        }),
        "changes": {"type": "array", "items": obj({
            "op": {"enum": [*_ADD, *_COLLECTION, "set_source_count", "set_automatic_add"]},
            "count": count, "enabled": {"type": "boolean"},
            "already_saved_ordinal": {"type": "integer", "minimum": 1}, "requires_limit_update": {"type": "boolean"},
        }, required=("op",))},
        "saved_sources": {"type": "array", "items": obj({
            "ordinal": count, "source_ref": _REF, "count": count, "proposed_count": count,
        })},
        "saved_routines": {"type": "array", "items": obj({
            "ordinal": count, "routine_ref": _REF, "enabled": {"type": "boolean"}, "affected": {"type": "boolean"},
        })},
        "missing": {"type": "array", "items": {"enum": list(MISSING)}, "uniqueItems": True},
        "pin": obj({**_PIN["properties"], "add_can_shift_slot": {"type": "boolean"}}),
        "routine": {"oneOf": [routine_draft.OUTPUT_SCHEMA, _setup_graph_schema(routine_graph.OUTPUT_SCHEMA)]},
    }, required=("status", "safety", "current", "proposed", "changes", "saved_sources", "saved_routines", "missing"))


def _change(item, target_id, resolve):
    """Translate the agent's selections into the web setup service's typed vocabulary."""
    op = item["op"]
    values = {k: v for k, v in item.items() if k != "op"}
    if op in _ADD:
        if "count" in values:
            _COUNT.validate_python(values.pop("count"))
        if op == "add_search_source" and values.keys() == {"query"}:
            return setup.AddSearchSource(op=op, search_query=values["query"])
        if op == "add_playlist_source":
            if values.keys() == {"url"}:
                # A readable external source never receives an owned playlist handle.
                return setup.AddPlaylistSource(op=op, playlist_id=match.playlist_id_from_url(values["url"]))
            if values.keys() == {"playlist_ref"}:
                return setup.AddPlaylistSource(op=op, playlist_id=resolve(values["playlist_ref"], "playlist"))
    if op == "set_source_count" and values.keys() == {"source_ref", "count"}:
        source_id = int(resolve(values["source_ref"], f"source:{target_id}"))
        return setup.SetSourceCount(op=op, source_id=source_id, raid_count=values["count"])
    if op in _COLLECTION and values.keys() == {"playlist_ref"}:
        kind = setup.LinkCollection if op == "link_collection" else setup.ReplaceCollection
        return kind(op=op, playlist_id=resolve(values["playlist_ref"], "playlist"))
    if op == "set_automatic_add" and values.keys() in ({"enabled"}, {"enabled", "count"}):
        if type(values["enabled"]) is bool and ("count" not in values or type(values["count"]) is int):
            return setup.SetDrip(op="set_drip", drip_enabled=values["enabled"], drip_count=values.get("count"))
    raise ValueError


@dataclass(frozen=True)
class _Proposal:
    items: list
    pin: dict | None
    routine: dict | None

    def resolve(self, state, resolve):
        if not self.items:
            return []
        from shuffify.services.playlist_setup_service import configuration_revision

        changes = [_change(item, state.target_id, resolve) for item in self.items]
        return setup.SetupImpactRequest(
            configuration_revision=configuration_revision(state), changes=changes,
        ).changes

    def evaluate(self, api, workspace, state, changes, linked):
        from shuffify.services.playlist_setup_proposal import propose
        from shuffify.services.playlist_setup_service import PlaylistSetupError

        for change, item in zip(changes, self.items, strict=True):
            if "playlist_ref" in item:
                match.confirm_owned(api, workspace.spotify_connection.spotify_id, change.playlist_id)
        try:
            return propose(api, workspace, state, changes, linked=linked, routine=self.routine)
        except PlaylistSetupError:
            raise match.MatchError("invalid_input") from None

    def result(self, current, state, observed, projection, seal):
        work, affected = projection.work, projection.affected
        link = work["collection"]
        collection = current["linked_collection"]
        if any(item["op"] in _COLLECTION for item in self.items):
            collection = "owned"
        proposed = {
            "saved_source_count": len(work["sources"]), "linked_collection": collection,
            "automatic_add": bool(link and link["drip_enabled"]),
            "automatic_add_count": link["drip_count"] if link else None,
            "active_pin_count": current["active_pin_count"],
        }
        missing = list(projection.missing)
        data = {
            "status": "draft", "safety": dict(routine_draft.SAFETY),
            "current": current, "proposed": proposed, "missing": missing, "changes": [],
            "saved_sources": [
                {"ordinal": n, "source_ref": seal(s.id, f"source:{state.target_id}"), "count": s.raid_count,
                 "proposed_count": work["sources"][n - 1]["raid_count"]}
                for n, s in enumerate(state.sources, 1)
            ],
            "saved_routines": [
                {"ordinal": n, "routine_ref": seal(s.id, f"routine:{state.target_id}"),
                 "enabled": bool(s.is_enabled), "affected": s.id in affected}
                for n, s in enumerate(state.schedules, 1)
            ],
        }
        additions = iter(work["sources"][len(state.sources):])
        for index, item in enumerate(self.items):
            change = {k: item[k] for k in ("op", "enabled", "count") if k in item}
            if ordinal := projection.saved_matches.get(index):
                change["already_saved_ordinal"] = ordinal
                count = work["sources"][ordinal - 1]["raid_count"]
                if change.setdefault("count", count) != count and "update_source_limit" not in missing:
                    missing.append("update_source_limit")
            elif item["op"] in _ADD:
                default = next(additions)["raid_count"]
                change["requires_limit_update"] = change.setdefault("count", default) != default
            data["changes"].append(change)
        if self.pin:
            data["pin"] = {
                **self.pin,
                "add_can_shift_slot": bool(self.routine and "check_drip_enabled" in self.routine["prerequisites"]),
            }
            check, action = current["pin_check"], self.pin["action"]
            if (self.pin["position"] > len(observed.tracks) or check == "needs_review"
                    or (action != "pin" and check != "verified")):
                missing.append("review_pin")
            elif action == "pin" and check == "not_pinned":
                proposed["active_pin_count"] += 1
            elif action == "unpin":
                proposed["active_pin_count"] -= 1
            if proposed["active_pin_count"] != current["active_pin_count"]:
                for row, schedule in zip(data["saved_routines"], state.schedules, strict=True):
                    if "shuffle" in JOB_STEPS.get(schedule.job_type, ()):
                        row["affected"] = True
        if self.routine:
            data["routine"] = self.routine
        return data


def parse_arguments(arguments):
    """Validate the shared draft and confirmed-preview input shape."""
    if not isinstance(arguments, dict) or not arguments.keys() <= INPUT_SCHEMA["properties"].keys():
        raise ValueError
    items = arguments.get("changes", [])
    if not isinstance(items, list) or len(items) > setup.MAX_CHANGES or not all(isinstance(i, dict) for i in items):
        raise ValueError
    pin = arguments.get("pin")
    if "pin" in arguments and (
        not isinstance(pin, dict) or pin.keys() != {"action", "position"} or pin["action"] not in PIN_ACTIONS
        or type(pin["position"]) is not int or not 1 <= pin["position"] <= targets.MAX_PIN
    ):
        raise ValueError
    routine = None
    if "routine" in arguments:
        raw = arguments["routine"]
        if not isinstance(raw, dict):
            raise ValueError
        routine = (routine_graph.draft_routine_graph(raw, allow_single=True) if "nodes" in raw
                   else routine_draft.draft_routine(raw))
        routine_draft.mark_target_selected(routine)
    return arguments["playlist_ref"], _Proposal(items, pin, routine)


def draft(context, arguments):
    from shuffify.services.agent_read import ToolError

    try:
        playlist_ref, proposal = parse_arguments(arguments)
        return targets.inspect_setup(
            context, playlist_ref, proposal.pin and proposal.pin["position"], proposal=proposal,
        )
    except (KeyError, TypeError, ValueError, match.MatchError):
        raise ToolError("invalid_input") from None
