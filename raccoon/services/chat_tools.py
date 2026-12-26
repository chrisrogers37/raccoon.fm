"""What the raccoon can look up, and exactly what of it the language model gets.

Each tool builds the model's answer field by field. Nothing from Spotify is in it: no name, picture, song, count or
position. Playlists, routines and runs are numbered for one turn ("playlist_1"), and the references behind the numbers
stay here. A choice between playlists goes to the page, with names and pictures, and not to the model.
"""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from raccoon.models.db import db
from raccoon.schemas.playlist_setup_requests import is_playlist_id
from raccoon.services import agent_playlist_match as match
from raccoon.services import agent_playlist_targets as targets
from raccoon.services.agent_grants import AgentAuthError
from raccoon.services.agent_read import ToolError
from raccoon.services.owner.dispatch import execute
from raccoon.services.page_context_service import playlist_row
from raccoon.services.schedule_utils import NAMED_WEEKDAYS, operation_label
from raccoon.spotify.api import playlist_item_count
from raccoon.spotify.deadline import fresh_spotify_deadline

THIS_PLAYLIST = "this_playlist"
MAX_CHOICES = 10
LOOK_SECONDS = 20
SEVERAL = (
    "The page shows up to ten of them now, instead of any it showed before, and the person picks one there. "
    "A longer part of the name finds fewer."
)


def clock(zone, when):
    local = when.astimezone(ZoneInfo(zone))
    return f"{local:%A, %B} {local.day}, {local.year}, {local.hour % 12 or 12}:{local:%M %p}"


class Look:
    """One turn's look-ups: the numbers it has given out, and a choice for the page if one came up."""

    def __init__(self, access, zone, here=None):
        """``access`` gives the grant when it is first needed, ``here`` is the playlist open on the page."""
        self._access, self._zone, self._here = access, zone, here
        self._numbered, self._grant, self._library = {}, None, (None, ())
        self.choices = None

    # --- numbers instead of references ------------------------------------------

    def number(self, kind, thing):
        """The number of a playlist (by its ID), a routine or a run (by its reference)."""
        things = self._numbered.setdefault(kind, [])
        if thing not in things:
            things.append(thing)
        return f"{kind}_{things.index(thing) + 1}"

    def _behind(self, kind, number):
        for index, thing in enumerate(self._numbered.get(kind, ()), 1):
            if number == f"{kind}_{index}":
                return thing
        raise ToolError("not_found")

    def _playlist(self, number):
        """The argument that keeps a look-up to one playlist, or none for all."""
        if number is None:
            return {}
        here = self._here if number == THIS_PLAYLIST else None
        playlist_id = here or self._behind("playlist", number)
        _, _, binding = targets.current_binding(self.grant)
        return {"playlist_ref": targets.seal_reference(self.grant, binding, playlist_id)}

    def pick(self, ref):
        """Number the playlist the person chose on the page, or None if that choice is too old."""
        try:
            _, _, binding = targets.current_binding(self.grant)
            return self.number("playlist", targets.open_reference(self.grant, binding, ref))
        except (ToolError, AgentAuthError):
            return None

    @property
    def grant(self):
        """Made when it is first needed. Refused once its owner has ended it."""
        if self._grant is None:
            self._grant = self._access()
            db.session.commit()
            if self._grant is None:
                raise AgentAuthError("invalid")
        return self._grant

    # --- running a tool ---------------------------------------------------------

    def run(self, name, arguments, seconds):
        """Run one tool the model asked for by name. The answer is JSON for the model."""
        tool = TOOLS.get(name)
        try:
            given = json.loads(arguments)
            if tool is None or not isinstance(given, dict) or given.keys() != tool.parameters.keys():
                raise ToolError("invalid_input")
            if any(not isinstance(value, str) and value is not None for value in given.values()):
                raise ToolError("invalid_input")
            with fresh_spotify_deadline(min(LOOK_SECONDS, seconds)):
                answer = tool(self, **given)
        except (ValueError, RecursionError):
            answer = {"error": "invalid_input"}
        except ToolError as error:
            answer = {"error": error.code}
        except AgentAuthError:
            answer = {"error": "not_allowed"}
        return json.dumps(answer, ensure_ascii=False)

    def _call(self, name, arguments, read=None):
        envelope = execute(self.grant, name, arguments, read)
        if not envelope["ok"]:
            raise ToolError(envelope["error"]["code"])
        return envelope["data"]

    def when(self, text):
        return clock(self._zone, datetime.fromisoformat(text)) if text else None

    # --- the tools --------------------------------------------------------------

    def find_playlist(self, name):
        def read():
            workspace, owner, binding = targets.current_binding(self.grant)
            rows = targets.guarded_read(
                self.grant, workspace, binding, lambda api: _own(self._listed(api, binding), owner, name),
            )
            return [
                (row["id"], _choice(row, targets.seal_reference(self.grant, binding, row["id"]))) for row in rows
            ], None

        found = self._call("find_playlist", {}, read)
        if len(found) == 1:
            return {"found": self.number("playlist", found[0][0])}
        self.choices = {"kind": "playlist", "options": [choice for _, choice in found]}
        return {"several": SEVERAL}

    def _listed(self, api, binding):
        """The person's library, read once in a turn. Another connection means another library."""
        if self._library[0] != binding:
            self._library = binding, api.get_current_user_playlists()
        return self._library[1]

    def list_routines(self, playlist, weekday):
        given = {"limit": 50, **self._playlist(playlist), **({"weekday": weekday} if weekday else {})}
        return {"routines": [self._routine(row) for row in self._call("list_routines", given)["items"]]}

    def get_routine(self, routine):
        return self._routine(self._call("get_routine", {"routine_ref": self._behind("routine", routine)}))

    def _routine(self, row):
        timing, parts = row["timing"], ("kind", "weekday", "time", "interval", "expression", "timezone")
        return {
            "routine": self.number("routine", row["routine_ref"]), "does": operation_label(row["job_type"]),
            "state": row["state"], "shuffle": row["algorithm"],
            "every": {part: timing.get(part) for part in parts},
            "next_run": self.when(row["next_run_at"]), "linked": row["graph_role"], "blocked": row["blocked_reason"],
        }

    def latest_runs(self, playlist):
        rows = self._call("list_routine_latest", self._playlist(playlist))["items"]
        return {"latest": [
            {"routine": self.number("routine", row["routine_ref"]), "run": self._run(row["latest"])} for row in rows
        ]}

    def _run(self, row):
        if row is None:
            return None
        skipped = row.get("scheduled_skip")
        return {
            "run": self.number("run", row["run_ref"]) if row["run_ref"] else None,
            "result": row.get("outcome") or row["state"], "started_by": row["trigger"],
            "started": self.when(row["accepted_at"]), "ended": self.when(row["completed_at"]),
            "skipped_because": skipped["reason"] if skipped else None,
        }

    def get_run(self, run):
        row = self._call("get_run", {"run_ref": self._behind("run", run)})
        steps = (row["routine_detail"] or {}).get("steps", ())
        return {
            **self._run(row), "effect": row["effect"], "overdue": row["overdue"],
            "steps": [{"step": step["step"], "status": step["status"]} for step in steps],
            "attention": row["attention_resolution"], "next": row["next_action"],
        }

    def account_state(self):
        row = self._call("get_account_status", {})
        return {
            "spotify": row["spotify_status"], "paused": row["paused"], "setup": row["setup_step"],
            "routines_switched_on": row["enabled_routines"],
            "waiting": row["queued_count"], "running": row["running_count"],
        }


def _own(library, owner, name):
    """The person's own playlists of that name, else those whose name contains it."""
    wanted = match._normalize(name)
    rows = {row["id"]: row for row in library
            if is_playlist_id(row["id"]) and row["owner"]["id"] == owner}.values()
    named = [row for row in rows if match._fold(row["name"]) == wanted]
    named = named or [row for row in rows if wanted in match._fold(row["name"])]
    if not named:
        raise match.MatchError("not_found")
    return named[:MAX_CHOICES]


def _choice(row, ref):
    """What the page shows of one playlist."""
    shown, count = playlist_row(row), playlist_item_count(row, None)
    return {
        "ref": ref, **{key: shown[key] for key in ("name", "image_url", "spotify_url")},
        "detail": None if count is None else f"{count} {'song' if count == 1 else 'songs'}",
    }


class Tool:
    """A look-up as the model sees it. It can ask for nothing that is not in this table."""

    def __init__(self, function, description, **parameters):
        self._function, self.name = function, function.__name__
        self.description, self.parameters = description, parameters

    def __call__(self, look, **given):
        return self._function(look, **given)

    def definition(self):
        return {
            "type": "function", "name": self.name, "description": self.description, "strict": True,
            "parameters": {
                "type": "object", "properties": self.parameters, "required": list(self.parameters),
                "additionalProperties": False,
            },
        }


def _text(description):
    return {"type": "string", "description": description}


_PLAYLIST = {"type": ["string", "null"], "description": "A number such as playlist_1 or this_playlist, or null for all"}
_WEEKDAY = {"type": ["string", "null"], "enum": [*NAMED_WEEKDAYS, None],
            "description": "Only routines on this weekday, or null for all"}
TOOLS = {tool.name: tool for tool in (
    Tool(Look.find_playlist, "Find one of the person's own playlists by the name they said. With several, the page "
         "lets them choose.", name=_text("The name or a part of it, exactly as the person wrote it")),
    Tool(Look.list_routines, "The saved routines: what each does, when, and whether it is on.",
         playlist=_PLAYLIST, weekday=_WEEKDAY),
    Tool(Look.get_routine, "One saved routine.", routine=_text("A number such as routine_1")),
    Tool(Look.latest_runs, "The latest run of each routine: when, how it ended, why it was skipped.",
         playlist=_PLAYLIST),
    Tool(Look.get_run, "One run in detail: its steps, whether it needs a look.", run=_text("A number such as run_1")),
    Tool(Look.account_state, "Whether Spotify is connected, whether all work is paused, how many routines are on."),
)}
DEFINITIONS = [tool.definition() for tool in TOOLS.values()]
