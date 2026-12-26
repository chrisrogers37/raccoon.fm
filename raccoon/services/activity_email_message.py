"""Plain-text email for authorized Activity entries, with first-party destinations only."""

import re
import unicodedata
from datetime import datetime, timezone

from raccoon.services.activity_feed import FEED_TYPES
from raccoon.services.email_delivery import EmailMessage
from raccoon.services.schedule_utils import OPERATIONS
from raccoon.services.waitlist import normalize_email

# Mail clients linkify even plain text. Only include a display name when it
# cannot introduce another link, address, markup or invisible direction change.
_LINK = re.compile(r"[:/@<>\\]|(?:[\w-]+\.)+[\w-]+", re.UNICODE)
# A run that went well keeps the plain title.
_RUN_ENDINGS = {"failed": "failed", "failed_rolled_back": "failed", "skipped": "skipped"}


def _display_name(value):
    if not isinstance(value, str) or not 0 < len(value) <= 160:
        return None
    value = unicodedata.normalize("NFKC", value)
    if _LINK.search(value) or any(unicodedata.category(char).startswith("C") for char in value):
        return None
    return " ".join(value.split()) or None


def _routine_name(run):
    """A routine has no name of its own. The Routines page shows its number and what it does."""
    if not run.get("schedule_id"):
        return None
    does = OPERATIONS.get(run.get("job_type"))
    return f"Routine #{run['schedule_id']}" + (f" · {does}" if does else "")


def render_activity_message(entry, recipient, delivery_id, *, stops_others=False, zone=timezone.utc):
    """Render the permitted subset of the same owner DTO used on the Activity page. Times are in ``zone``."""
    title = FEED_TYPES[entry["type"]]
    if entry["type"] == "schedule_run":
        ending = _RUN_ENDINGS.get((entry.get("run") or {}).get("status"))
        title = f"{title} {ending}" if ending else title
    entry_id = entry["id"]
    if type(entry_id) is not int or entry_id <= 0 or normalize_email(recipient) != recipient:
        raise ValueError("Invalid Activity email destination")
    occurred = datetime.fromisoformat(entry["occurred_at"])
    if occurred.tzinfo is None:
        raise ValueError("Missing Activity event timezone")
    stamp = occurred.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
    lines = [title, stamp]
    if entry["type"] == "connection_paused":
        # The current repair reason may change after enrollment.
        lines.append("Check your workspace’s Spotify connection in Activity.")
    elif entry.get("activity"):
        # Legacy ActivityLog descriptions are free text. Use its structured
        # playlist name instead of forwarding an old error or a pasted URL.
        name = _display_name(entry["activity"].get("playlist_name"))
        if name:
            lines.append(f"Playlist: {name}")
    else:
        # Run, withdrawal and incident descriptions are authored by the feed renderer.
        description = _display_name(entry.get("description"))
        if description and description != title:
            lines.append(description)
        if entry.get("run"):
            routine = _routine_name(entry["run"])
            if routine:
                lines.append(routine)
            playlist = _display_name(entry["run"].get("schedule_name"))
            if playlist:
                lines.append(f"Playlist: {playlist}")
            if stops_others:
                lines.append("The routines linked after it did not start either.")
    lines.extend(("", f"Open Activity: https://raccoon.fm/activity#entry-{entry_id}",
                  "Change email preferences: https://raccoon.fm/settings"))
    return EmailMessage(recipient, title, "\n".join(lines), delivery_id)
