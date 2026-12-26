"""What the raccoon can look up and prepare, and exactly what of it the language model gets.

Each tool builds the model's answer field by field. Nothing from Spotify is in it: no name, picture, song, count or
position. Playlists, routines and runs are numbered for one turn ("playlist_1"), and the references behind the numbers
stay here. A choice between playlists goes to the page, with names and pictures, and not to the model.

A change is only prepared here. The page shows it with a button, and nothing in this table can press it.
"""

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from raccoon.enums import JobType
from raccoon.models.db import Schedule, db
from raccoon.schemas.playlist_setup_requests import is_playlist_id
from raccoon.services import agent_playlist_match as match
from raccoon.services import agent_playlist_targets as targets
from raccoon.services import chat_said
from raccoon.services.agent_grants import AgentAuthError
from raccoon.services.agent_read import ToolError
from raccoon.services.owner import undo
from raccoon.services.owner.dispatch import execute
from raccoon.services.page_context_service import playlist_row
from raccoon.services.playlist_preference_service import PlaylistPreferenceService
from raccoon.services.routine_draft import ALGORITHM_NAME
from raccoon.services.schedule_utils import INTERVALS, NAMED_WEEKDAYS, TIME_RE, WEEKDAYS, operation_label
from raccoon.services.shuffle_service import ShuffleService
from raccoon.services.user_settings_service import UserSettingsService
from raccoon.services.workspace_control import read_control
from raccoon.spotify.api import playlist_item_count
from raccoon.spotify.deadline import fresh_spotify_deadline

THIS_PLAYLIST = "this_playlist"
MAX_CHOICES = 10
LOOK_SECONDS = 20
SEVERAL = (
    "The page shows up to ten of them now, instead of any it showed before, and the person picks one there. "
    "A longer part of the name finds fewer."
)
PREPARED = {"prepared": "The page shows it now, with a button. Nothing starts before the person clicks on it."}
# What the model may hear when a change can't be prepared. Any other reason could be about the songs.
REASONS = {"playlist_busy", "workspace_paused", "check_playlist", "routine_graph_linked", "existing_routine",
           "not_found", "invalid_input", "rate_limited", "unavailable"}
METHODS = {method["name"]: method for method in ShuffleService.list_algorithms()}
# Saving a routine. What refuses it here is a limit of the site, told in the words of the Routines page.
CREATE, EDIT = "preview_routine_create", "preview_routine_edit"
SPANS = ("every_6h", "every_12h", "every_3d")
AFTER = "It runs after the routine it is linked to"
NO_TIME_OF_DAY = "An interval has no time of day. It counts from when the routine was first activated"
NEW_DATES = "Spotify will set Date Added to today for all songs each time it runs"


def clock(zone, when):
    local = when.astimezone(ZoneInfo(zone))
    return f"{local:%A, %B} {local.day}, {local.year}, {_time(local.hour, local.minute)}"


def _time(hour, minute):
    return f"{hour % 12 or 12}:{minute:02} {'AM' if hour < 12 else 'PM'}"


class Look:
    """One turn's look-ups: the numbers it has given out, and what came up for the page: a choice or a change."""

    def __init__(self, access, zone, here=None, wrote=(), said=(), before=None):
        """``access`` gives the grant when it is first needed, ``here`` is the playlist open on the page.

        ``wrote`` is what the person typed, the newest first, and ``said`` the part of it since a routine was last
        saved. ``before`` is what the raccoon said right before their newest message.
        """
        self._access, self._zone, self._here, self._wrote = access, zone, here, [_plain(text) for text in wrote]
        self._numbered, self._grant, self._library = {}, None, (None, ())
        # Whether a name was not found in this turn, and the playlists found for something else than what was written.
        self._missed, self._unsure = False, {}
        self.choices = self.review = None
        self._said, self._before = [chat_said.plain(text) for text in said], before
        # A question the server asks itself, in fixed words, so that it is never asked twice in a row.
        self.question = self.path = None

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

    def _playlist_id(self, number):
        here = self._here if number == THIS_PLAYLIST else None
        return here or self._behind("playlist", number)

    def _playlist(self, number):
        """The argument that keeps a look-up to one playlist, or none for all.

        The answer to a look-up can't name its playlist. So one whose name is not what the person wrote goes to the
        page first, and they say whether it is the right one.
        """
        if number is None:
            return {}
        playlist_id = self._playlist_id(number)
        if playlist_id in self._unsure:
            if self.review is not None:
                raise ToolError("one_at_a_time")
            self.choices = {"kind": "playlist", "options": [self._unsure[playlist_id]]}
            raise ToolError("ask_first")
        return self._sealed(playlist_id)

    def _sealed(self, playlist_id):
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
            code = error.code
            if code == "unavailable" and read_control(db.session, self.grant.workspace_id).state == "paused":
                # Then the site asks Spotify nothing.
                code = "workspace_paused"
            answer = {"error": code, **({"tell": error.next_action} if error.next_action else {})}
        except AgentAuthError:
            answer = {"error": "not_allowed"}
        return json.dumps(answer, ensure_ascii=False)

    def _call(self, name, arguments, read=None):
        envelope = execute(self.grant, name, arguments, read)
        if not envelope["ok"]:
            tell = envelope["error"].get("next_action") if name in (CREATE, EDIT) else None
            raise ToolError(envelope["error"]["code"], next_action=tell)
        return envelope["data"]

    def when(self, text):
        return clock(self._zone, datetime.fromisoformat(text)) if text else None

    # --- the tools --------------------------------------------------------------

    def find_playlist(self, name):
        def read():
            workspace, owner, binding = targets.current_binding(self.grant)
            rows, as_written = targets.guarded_read(
                self.grant, workspace, binding, lambda api: _own(self._listed(api, binding), owner, name, self._wrote),
            )
            return ([
                (row["id"], _choice(row, targets.seal_reference(self.grant, binding, row["id"]))) for row in rows
            ], as_written), None

        try:
            found, as_written = self._call("find_playlist", {}, read)
        except ToolError as error:
            self._missed = self._missed or error.code == "not_found"
            raise
        if len(found) == 1:
            (playlist_id, choice), = found
            if as_written and not self._missed:
                self._unsure.pop(playlist_id, None)
            elif playlist_id not in self._numbered.get("playlist", ()):
                self._unsure[playlist_id] = choice
            return {"found": self.number("playlist", playlist_id)}
        if self.review is not None:
            return {"error": "one_at_a_time"}
        self.choices = {"kind": "playlist", "options": [choice for _, choice in found]}
        return {"several": SEVERAL}

    def _listed(self, api, binding):
        """The person's library, read once in a turn. Another connection means another library."""
        if self._library[0] != binding:
            self._library = binding, api.get_current_user_playlists()
        return self._library[1]

    def list_routines(self, playlist, weekday):
        given = {"limit": 50, **self._playlist(playlist), **({"weekday": weekday} if weekday else {})}
        page = self._call("list_routines", given)
        return {"routines": [{**self._routine(row), **({
            "on_that_day": "unclear" if row["schedule_id"] in page["weekday_unclear"] else "yes",
        } if weekday else {})} for row in page["items"]]}

    def get_routine(self, routine):
        return self._routine(self._call("get_routine", {"routine_ref": self._behind("routine", routine)}))

    def _routine(self, row):
        timing, parts = row["timing"], ("kind", "weekday", "time", "interval", "expression", "timezone")
        return {
            "routine": self.number("routine", row["routine_ref"]), "does": operation_label(row["job_type"]),
            "on": row["enabled"], "state": row["state"], "shuffle": row["algorithm"],
            # A linked routine has a timing of its own, too, but nothing runs by it.
            "every": AFTER if row["graph_role"] == "linked" else {part: timing.get(part) for part in parts},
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

    # --- preparing a change -----------------------------------------------------

    def _shown(self, playlist_id):
        """A playlist for the page. If this turn has not read the library, one small request, without the picture."""
        workspace, _, binding = targets.current_binding(self.grant)
        library = self._library[1] if self._library[0] == binding else ()
        row = next((row for row in library if row["id"] == playlist_id), None) or targets.guarded_read(
            self.grant, workspace, binding, lambda api: api.get_playlist_summary(playlist_id),
        )
        return _row(row)

    def _plan(self, tool, given, otherwise):
        """A change as it was reviewed. What else is in its way reaches the model only as ``otherwise``."""
        try:
            plan = self._call(tool, given)
        except ToolError as error:
            code = error.code if error.code in REASONS else otherwise
            raise ToolError(code, next_action=error.next_action) from None
        if plan["status"] == "no_changes":
            raise ToolError(otherwise)
        return plan

    def prepare_shuffle(self, playlist, method):
        if self.review is not None:
            return {"error": "one_at_a_time"}
        playlist_id = self._playlist_id(playlist)
        given = {**self._sealed(playlist_id), **self._how(playlist_id, method)}
        plan = self._plan("preview_playlist_shuffle", given, "cannot_shuffle")
        shown = self._shown(playlist_id)
        title = f"Shuffle {shown['name']}"
        return self._prepared(plan, shown, title, _shuffle_lines(plan), confirm=title)

    def _how(self, playlist_id, method):
        """The shuffle the person named, else the playlist's usual one, else the default in Settings."""
        if method is not None and method not in METHODS:
            raise ToolError("invalid_input")
        usual = PlaylistPreferenceService.get_shuffle_methods(self.grant.workspace_id).get(playlist_id)
        usual = usual or UserSettingsService.get_default_shuffle_settings(self.grant.workspace_id)
        chosen = METHODS[method]["class_name"] if method else usual["algorithm"]
        # Saved options belong to the saved method.
        options = usual["params"] if chosen == usual["algorithm"] else {}
        return {"algorithm_name": chosen, "algorithm_params": options} if chosen else {}

    def prepare_take_back(self, playlist):
        if self.review is not None:
            return {"error": "one_at_a_time"}
        playlist_id = undo.last_changed(self.grant) if playlist is None else self._playlist_id(playlist)
        if playlist_id is None:
            return {"error": "cannot_take_back"}
        given = {**self._sealed(playlist_id), "expected_revision": undo.current_revision(self.grant, playlist_id)}
        plan = self._plan("preview_playlist_undo", given, "cannot_take_back")
        shown = self._shown(playlist_id)
        return self._prepared(plan, shown, f"Take back the shuffle of {shown['name']}", [
            f"The same {_songs(plan['track_count'])}, in the order from before the shuffle",
            "Spotify will set Date Added to today for all of them, and the old dates can't be brought back"
            if plan["resets_add_dates"] else "Date Added stays the same",
            *(["This can take a few minutes"] if plan.get("takes_minutes") else []),
            "If the playlist changes before you press the button, nothing happens",
        ], confirm="Put the old order back")

    def _of_routine(self, tool, routine, otherwise, **given):
        """A routine's change as it was reviewed, what the routine does, and its playlist for the page."""
        row = self._call("get_routine", {"routine_ref": self._behind("routine", routine)})
        plan = self._plan(
            tool, {"routine_ref": row["routine_ref"], "expected_revision": row["revision"], **given}, otherwise,
        )
        shown = self._shown(db.session.get(Schedule, plan["schedule_id"]).target_playlist_id)
        return plan, shown, f"{operation_label(plan['job_type'])} for {shown['name']}"

    def prepare_run(self, routine):
        if self.review is not None:
            return {"error": "one_at_a_time"}
        plan, shown, what = self._of_routine("preview_routine_run", routine, "cannot_run")
        return self._prepared(plan, shown, f"Run now: {what}", _run_lines(plan), confirm="Run it now")

    def prepare_pause(self, routine):
        return self._switch(routine, False, "Pause", "It doesn't run until you resume it",
                            "The routines linked with it don't run until then either")

    def prepare_resume(self, routine):
        return self._switch(routine, True, "Resume", "It runs again at its next time, not right now",
                            "The routines linked with it run again too, unless something else has stopped one of them")

    def _switch(self, routine, on, verb, then, linked):
        if self.review is not None:
            return {"error": "one_at_a_time"}
        plan, shown, what = self._of_routine("preview_routine_state", routine, "cannot_switch", desired_enabled=on)
        lines = [_every(plan), then, *([linked] if plan["graph_role"] else [])]
        return self._prepared(plan, shown, f"{verb}: {what}", lines, confirm=f"{verb} it")

    def _timing(self, playlist_id, when, time, path, by_hand, saved=None):
        """When a routine is to run. A change keeps what the person left out.

        Anything else missing is asked for once. If the answer isn't clear either, the person gets the page (``path``)
        where they can set it by hand.
        """
        if when not in (None, *chat_said.DAYS) or (time and not TIME_RE.fullmatch(time)):
            raise ToolError("invalid_input")
        saved, zone = _known(saved or {}), (saved or {}).get("timezone") or self._zone
        if not saved.get("time"):
            saved = {}
        # The name is known if this turn has read the library.
        name = next((row["name"] for row in self._library[1] if row["id"] == playlist_id), None)
        texts = chat_said.without(name, self._said) if name else self._said
        said_day = chat_said.day(when, texts) if when else bool(saved)
        if when in SPANS and said_day:
            if time:
                raise ToolError("no_time_of_day")
            return {"kind": "interval", "interval": when, "timezone": zone}
        said_time = chat_said.time(time, texts) if time else bool(saved)
        if missing := [part for part, said in (("day", said_day), ("time", said_time)) if not said]:
            self.question = chat_said.question(missing, texts)
            if self.question == self._before:
                what = " and ".join(f"the {part}" for part in missing)
                self.question, self.path = f"I can't make out {what}. {by_hand}", path
            raise ToolError("asked")
        when, time = when or saved.get("weekday") or "every_day", time or saved["time"]
        if when == "weekdays":
            hour, minute = map(int, time.split(":"))
            return {"kind": "advanced", "expression": f"{minute} {hour} * * mon-fri", "timezone": zone}
        day = {"kind": "daily"} if when == "every_day" else {"kind": "weekly", "weekday": when}
        return {**day, "time": time, "timezone": zone}

    def prepare_routine(self, playlist, when, time, method, another):
        if self.review is not None:
            return {"error": "one_at_a_time"}
        playlist_id = self._playlist_id(playlist)
        timing = self._timing(playlist_id, when, time, f"/playlist/{playlist_id}/routines/new?origin=routines",
                              'You can set it yourself with "Create routine" on the Routines page.')
        rows = self._call("list_routines", {"limit": 50, **self._sealed(playlist_id)})["items"]
        there = [row for row in rows if row["job_type"] in (JobType.SHUFFLE, JobType.RAID_AND_SHUFFLE)]
        if there and another != "yes":
            # What a playlist has is told only once the person has said that it is the right one.
            self._playlist(playlist)
            return {"error": "existing_routine", "routines": [self._routine(row) for row in there]}
        plan = self._plan(CREATE, {
            **self._sealed(playlist_id), "job_type": JobType.SHUFFLE.value, "timing": timing,
            **(self._how(playlist_id, method) or {"algorithm_name": ALGORITHM_NAME}), "create_another": bool(there),
        }, "cannot_save")
        shown = self._shown(playlist_id)
        return self._prepared(plan, shown, f"Shuffle {shown['name']} {_day(plan['timing'])}", [
            *_when_lines(plan), *_method_lines(plan), _date_line(plan),
            *(f"It comes on top of the one that is there: {_every(row)}" for row in there),
            "It starts on its own from then on, until you pause it",
        ], confirm="Save this routine")

    def prepare_change(self, routine, when, time, method):
        if self.review is not None:
            return {"error": "one_at_a_time"}
        row = self._call("get_routine", {"routine_ref": self._behind("routine", routine)})
        if row["graph_role"]:
            raise ToolError("routine_graph_linked")
        if row["job_type"] != JobType.SHUFFLE:
            raise ToolError("does_more")
        given, page = {}, f"/routines?routine_id={row['schedule_id']}"
        if not (when or time or method):
            raise ToolError("invalid_input")
        saved = db.session.get(Schedule, row["schedule_id"])
        playlist_id = saved.target_playlist_id
        if when or time:
            by_hand = "You can change it yourself on the Routines page."
            given["timing"] = self._timing(playlist_id, when, time, page, by_hand, row["timing"])
        if method:
            how = self._how(playlist_id, method)
            # The same shuffle keeps the options it was saved with.
            if how["algorithm_name"] != saved.algorithm_name:
                given.update(how)
        if not given:
            raise ToolError("cannot_save")
        plan = self._plan(EDIT, {
            "routine_ref": row["routine_ref"], "expected_revision": row["revision"], **given,
        }, "cannot_save")
        shown = self._shown(playlist_id)
        was, (now, *options) = _method_name(saved.algorithm_name) or "a shuffle that is gone", _method_lines(plan)
        return self._prepared(plan, shown, f"Change: Shuffle for {shown['name']}", [
            f"Until now: {_every(row)}, {was}", f"From then on: {_every(plan)}, {now}", *_when_lines(plan)[1:],
            *(options if now != was else []), _date_line(plan),
            *([] if plan["desired_enabled"] else ["It stays paused"]),
        ], confirm="Save this routine")

    def _prepared(self, plan, shown, title, lines, confirm):
        self.choices = None
        self.review = {
            "ref": plan["preview_ref"], "expires_at": plan["expires_at"], "title": title, "playlist": shown,
            "lines": lines, "wrote": [], "confirm": confirm, "path": None,
        }
        return PREPARED


def _plain(text):
    return " ".join(match._fold(text).split())


def _own(library, owner, name, wrote):
    """The person's own playlists for a name, and whether they wrote exactly that.

    What they wrote comes first: a playlist whose whole name is in it, the longest one if they overlap ("my finds" is
    My Finds, not Finds). Then a playlist of the name asked for, then those whose name contains it.
    """
    wanted = _plain(match._normalize(name))
    rows = {row["id"]: row for row in library if is_playlist_id(row["id"]) and row["owner"]["id"] == owner}
    named = [(title, row) for title, row in ((_plain(row["name"]), row) for row in rows.values()) if wanted in title]
    if not named:
        raise match.MatchError("not_found")
    for text in wrote:
        whole = [(title, row) for title, row in named if re.search(rf"(?<!\w){re.escape(title)}(?!\w)", text)]
        if whole:
            longest = max(len(title) for title, _ in whole)
            return [row for title, row in whole if len(title) == longest][:MAX_CHOICES], True
        if wanted in text:
            # The newest message that speaks of it decides, not an older one.
            break
    same = [row for title, row in named if title == wanted]
    return (same or [row for _, row in named])[:MAX_CHOICES], False


def _songs(count):
    return f"{count} {'song' if count == 1 else 'songs'}"


def _shuffle_lines(plan):
    """What the page says about a shuffle: how, with which options, and what stays."""
    name, *options = _method_lines(plan)
    return [f"{name}, {_songs(plan['track_count'])}", *options, *_locked(plan["pinned_count"])]


def _method_name(class_name):
    return next((name for name, method in METHODS.items() if method["class_name"] == class_name), None)


def _method_lines(plan):
    """A shuffle's name, and its options that are not the usual ones."""
    name = _method_name(plan["algorithm_name"])
    method = METHODS[name]
    return [name] + [
        f"{method['parameters'][key]['description']}: {value}" for key, value in plan["algorithm_params"].items()
        if value != method["parameters"][key]["default"]
    ]


def _when_lines(plan):
    return [_every(plan), *([NO_TIME_OF_DAY] if plan["timing"]["kind"] == "interval" else [])]


def _date_line(plan):
    return plan.get("date_warning") or NEW_DATES


def _locked(count, where="in place"):
    return [f"{_songs(count)} with a track lock {'stays' if count == 1 else 'stay'} {where}"] if count else []


def _known(timing):
    """A timing with Monday to Friday as a day of its own. The site saves that as custom timing."""
    found = re.fullmatch(r"(\d{1,2}) (\d{1,2}) \* \* mon-fri", timing.get("expression") or "")
    if not found:
        return timing
    return {**timing, "kind": "weekly", "weekday": "weekdays", "time": f"{int(found[2]):02}:{int(found[1]):02}"}


def _every(row):
    """When a routine runs, in words."""
    timing = _known(row["timing"])
    if row.get("graph_role") == "linked":
        return AFTER
    if timing["kind"] == "interval":
        return INTERVALS[timing["interval"]]
    zone = timing.get("timezone") or "unknown"
    zone = zone if zone == "UTC" else f"{zone.rsplit('/', 1)[-1].replace('_', ' ')} time"
    if timing["kind"] == "advanced":
        return f"Custom timing ({timing.get('expression', 'not readable')}), {zone}"
    return f"E{_day(timing)[1:]} at {_time(*map(int, timing['time'].split(':')))}, {zone}"


def _day(timing):
    """On which days a routine runs, inside a sentence."""
    timing = _known(timing)
    if timing["kind"] == "interval":
        return INTERVALS[timing["interval"]].lower()
    if timing.get("weekday") == "weekdays":
        return "every weekday"
    return f"every {WEEKDAYS[NAMED_WEEKDAYS.index(timing['weekday'])]}" if timing.get("weekday") else "every day"


def _run_lines(plan):
    """What the page says about one run of a routine: which songs come or go, in which order, what stays."""
    method = _method_name(plan["algorithm"])
    lines, add, swap = [], plan["drip"], plan["rotation"]
    if "raid" in plan["steps"]:
        lines.append("Collects new songs from its sources")
    if add:
        lines.append("Adds no songs: adding is switched off" if add["gate"] == "closed" else
                     f"Adds up to {add['count']} collected {'song' if add['count'] == 1 else 'songs'}")
    if swap:
        lines += [f"Swaps up to {_songs(swap['count'])} with the archive",
                  f"If the playlist has more than {_songs(swap['cap'])}, the extra ones move to the archive instead"]
    lines += [f"Order: {method}"] if method else []
    # A swap leaves a locked song in the playlist, but songs before it may go.
    lines += _locked(len(plan["pinned_positions"]), "in the playlist" if swap else "in place")
    lines += [plan[key] for key in ("date_warning", "recovery_warning") if plan.get(key)]
    if "shuffle" in plan["steps"] and "order_method" not in plan:
        # Only an exact Newest First moves the songs. Every other order is written anew.
        lines.append("Spotify will set Date Added to today for all songs, as with each of its runs")
    lines.append(f"Its schedule stays as it is: {_every(plan)}" if plan["enabled"] else "It stays paused")
    return lines + (["The routines linked with it don't run this time"] if plan["graph_role"] else [])


def _row(row):
    shown = playlist_row(row)
    return {key: shown[key] for key in ("name", "image_url", "spotify_url")}


def _choice(row, ref):
    """What the page shows of one playlist to choose."""
    count = playlist_item_count(row, None)
    return {"ref": ref, **_row(row), "detail": None if count is None else _songs(count)}


class Tool:
    """A tool as the model sees it. It can ask for nothing that is not in this table."""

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
            "description": "Only routines that run on this weekday, the daily ones too, or null for all"}
_ROUTINE = _text("A number such as routine_1")
_METHOD = {"type": ["string", "null"], "enum": [*METHODS, None],
           "description": "The shuffle the person named, or null for the usual one"}
_WHEN = {"type": ["string", "null"], "enum": [*chat_said.DAYS, None],
         "description": "The day or the interval the person said, or null if they said none (tomorrow is none). "
                        "weekdays is Monday to Friday"}
_TIME = {"type": ["string", "null"],
         "description": "The time the person said, as 19:00, or null if they said none or only half of it (at 7)"}
NOTHING_YET = "It starts nothing: the page shows it with a button for the person."
TOOLS = {tool.name: tool for tool in (
    Tool(Look.find_playlist, "Find one of the person's own playlists by the name they said. With several, the page "
         "lets them choose.",
         name=_text("The playlist's name or a part of it, first as the person wrote it")),
    Tool(Look.list_routines, "The saved routines: what each does, when, and whether it is on.",
         playlist=_PLAYLIST, weekday=_WEEKDAY),
    Tool(Look.get_routine, "One saved routine.", routine=_ROUTINE),
    Tool(Look.latest_runs, "The latest run of each routine: when, how it ended, why it was skipped.",
         playlist=_PLAYLIST),
    Tool(Look.get_run, "One run in detail: its steps, whether it needs a look.", run=_text("A number such as run_1")),
    Tool(Look.account_state, "Whether Spotify is connected, whether all work is paused, how many routines are on."),
    Tool(Look.prepare_shuffle, f"Prepare a shuffle of one playlist now. {NOTHING_YET}",
         playlist=_text("A number such as playlist_1, or this_playlist"), method=_METHOD),
    Tool(Look.prepare_take_back, "Prepare to take back the last shuffle that the person started with your button. "
         f"{NOTHING_YET}",
         playlist={"type": ["string", "null"],
                   "description": "A number such as playlist_1, or this_playlist, or null for the last one"}),
    Tool(Look.prepare_routine, f"Prepare a new routine that shuffles one playlist. {NOTHING_YET}",
         playlist=_text("A number such as playlist_1, or this_playlist"), when=_WHEN, time=_TIME, method=_METHOD,
         another={"type": ["string", "null"], "enum": ["yes", None],
                  "description": "yes only if the person wants a second routine beside the one that is there"}),
    Tool(Look.prepare_change, "Prepare another day, time or shuffle for a saved routine that only shuffles. What is "
         f"null stays as it is. {NOTHING_YET}", routine=_ROUTINE, when=_WHEN, time=_TIME, method=_METHOD),
    Tool(Look.prepare_run, f"Prepare one run of a saved routine now, besides its schedule. {NOTHING_YET}",
         routine=_ROUTINE),
    Tool(Look.prepare_pause, f"Prepare to pause one saved routine. {NOTHING_YET}", routine=_ROUTINE),
    Tool(Look.prepare_resume, f"Prepare to resume one paused routine. {NOTHING_YET}", routine=_ROUTINE),
)}
DEFINITIONS = [tool.definition() for tool in TOOLS.values()]
