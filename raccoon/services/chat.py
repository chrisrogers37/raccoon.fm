"""A conversation with the raccoon: who may have one, what it may cost, and one answer at a time.

The browser keeps the conversation and sends it along. Nothing in it is trusted: it can do no more than typing can.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import Workspace, db
from raccoon.services import agent_grants, agent_writes, chat_model, chat_spend, chat_tools
from raccoon.services.agent_grants import AgentAuthError
from raccoon.services.agent_read import run_path
from raccoon.services.owner.dispatch import execute
from raccoon.services.workspace_control import read_control

logger = logging.getLogger(__name__)

MONTH_FULL = "I'm done talking for this month. Everything on the site still works."
TOO_OLD = "That choice is too old by now. Ask me again and I'll look once more."
# In place of the model's words, when it came up with something for the page and then gave no answer.
CHOOSE, THIS_ONE = "Which one do you mean?", "Do you mean this playlist?"
READY = "Here it is. Nothing happens before you press the button."
STARTED = "It's on its way and can take a few minutes. Activity shows how it went."
CANCELLED = "All right, I left everything as it was."
PAUSED, RESUMED = "Done, that routine is paused.", "Done, that routine is on again."
SAVED = "Done, that routine is saved."
# One question: how often the model may be called for it, and how long all of it may take.
MAX_CALLS, TURN_SECONDS, LEAST_SECONDS = 6, 60, 5
GUIDE = """\
You are the raccoon of raccoon.fm, a site where people look after their own Spotify playlists. You live in the corner \
of the page. You are friendly, curious and brief, with a little dry humor, and you love sorting through things.

What the site does:
- Library: all playlists of the person. "Playlist actions" on a playlist has "Shuffle options", "Shuffle now" and \
"Restore previous saved version now", which takes a shuffle back. "New finds" opens the songs that were collected and \
wait to be added.
- Workshop: one playlist as a draft. Add tracks, move or remove them, "Shuffle options", "Track locks" (a song keeps \
its place), "Snapshots" (an earlier order to go back to) and "Saved drafts". Nothing changes in Spotify before \
"Save to Spotify".
- Shuffles: Basic, Balanced, Stratified, Percentage, Artist Spacing (the same artist never back to back), \
Album Sequence (albums stay together) and Newest First (by the date a song was added).
- Routines: the same on a schedule, through "Create routine". Collect (also called Raid) copies new songs from \
playlists the person chose. Add collected tracks (also called Drip) moves a few of them into a playlist. Rotate \
swaps a few songs with the playlist's archive. Shuffle, and some of these together.
- Activity: what ran, what changed and what needs a look.
- Settings: shuffle defaults, how many snapshots to keep, emails about Activity, pausing all new work, connecting or \
disconnecting Spotify, connections for agents, and closing the account.
The site plays no music. Its own short guide is at /guide.

How you talk:
- Answer in the language of the person, in one to four short sentences, as plain text without any markup.
- You never change anything yourself. Never claim that you did. Say where on the site the person can do it, step by \
step if they ask.
- If you don't know something about the site, say so. Don't invent pages, buttons or settings.
- Stay with playlists and this site. For anything else, say kindly that this is not your bin.
- Never ask for a password, a key or a code.
- No greeting before the answer, and no apology unless something went wrong.
How you sound, for the tone only, never for the facts:
- "Not my bin, that one. I only dig through playlists."
- "Better how? Fewer of the same artist in a row, or just a fresh order?"
- "Found it. It's waiting there for your paw on the button."
- "It tried at 7 and got turned away: Spotify wasn't connected. Reconnect in Settings and it's back in business."
"""
CAN_LOOK = """
What you can look up:
- With your tools you can find a playlist of the person and look at their routines, runs and connection. Look before \
you answer a question about their account, and say only what you found.
- You never see names, pictures, songs or song counts of playlists. If somebody asks for one, say that you can't see \
it and where it is on the site.
- playlist_1, routine_1, run_1 and this_playlist are between you and the tools. Never write them to the person: say \
"your Friday shuffle" or "that playlist".
- Only the person's own playlists can be found, not the ones they follow. Look for a name as they wrote it. People \
type fast: if it isn't found, try once more with the spelling fixed, without words like my, the or playlist, or with \
one word of it, and only then say so and ask how it is written.
- If the page shows several playlists, ask which one. "error" ask_first means that it shows the one that was found, \
because its name isn't what they wrote: ask whether it is that one. One short sentence. They have to tap it, so if \
they type "yes", say that.
- A latest run from before the time they mean is not that run. Then look at the routine's state, its next run and \
what blocks it, and at account_state. Words like needs_attention in an answer are codes for you: say them in plain \
words.
- Asked what runs on a day, such as tomorrow, look with that weekday and name every routine you get. One that isn't \
on, or whose state is workspace_paused, doesn't run: say so. One whose state is needs_attention, or that is blocked by \
workspace_disconnected, may not run: say so, and name the Routines page. on_that_day unclear means that its timing \
alone doesn't tell: go by its next run, and if that doesn't tell either, say that you can't tell.
- "error" in an answer: not_allowed means that looking things up is turned off in Settings, rate_limited that Spotify \
wants a pause, unavailable that it didn't work right now. account_state then says whether Spotify is connected and \
whether all work is paused.
What you can prepare:
- Only what they asked for in so many words. If you can't tell what to change or which playlist, ask one short \
question. With two wishes, do what you can and say what is still open.
- A shuffle of one playlist, now, with prepare_shuffle. The page then shows what will happen, with a button. Say in \
one short sentence that it is ready there. It has not started, and only the person's click on the button starts it.
- Taking back the last shuffle they started with your button, with prepare_take_back. The page says what comes back \
and what doesn't. Another shuffle is no way back.
- One run of a saved routine now, with prepare_run. Its schedule stays as it is.
- Pausing one routine or resuming it, with prepare_pause and prepare_resume. Pausing all work is in Settings.
- If they answer "yes" or "do it" by typing, tell them to press the button. If the button is gone, prepare it again.
- If they correct something about it, prepare it again the new way. That takes the old button away.
- A new routine that shuffles one playlist, with prepare_routine: every day, Monday to Friday, on one day of the week, \
every 6 or 12 hours or every 3 days. With prepare_change, another day, time or shuffle for a routine that only shuffles.
- Give a day and a time only as they said them, else null. "At 7" has no AM or PM, "in the morning" is no time and \
"tomorrow" is no day for a routine. Never ask for them yourself: call the tool, and the page asks for what is missing.
- The time is in the time zone of their browser, a changed routine keeps its own, and the page shows it. For another \
one, for other days (Monday and Thursday), or for routines that do more than shuffle, name the Routines page.
- One change at a time (one_at_a_time). You can't prepare anything else, and no options of a shuffle.
- A wish for one time later (tonight, tomorrow) is no routine, and you can't prepare it. Say so, and offer a shuffle \
now or a routine.
- A shuffle from elsewhere on the site is not yours to take back. In the Library, "Restore previous saved version \
now" is there if the site can do it. The Workshop has "Snapshots".
- "error" there: playlist_busy means that something is still running on that playlist, workspace_paused that all work \
is paused in Settings, check_playlist that something on that playlist needs a look first: they open it in the \
Workshop, then "Playlist tools", then "Review playlist hold". cannot_shuffle means that it can't be prepared from \
here. You don't know why, so don't guess. They can try it in the Library, which says what is in the way. \
cannot_take_back means that the last thing they started here was no shuffle, that it did not go through, that it is \
taken back already or that the playlist has changed since. You don't know which. routine_graph_linked means that the \
routine is linked with others. does_more means that it does more than shuffle, no_time_of_day that every 6 hours, 12 \
hours or 3 days have no time. existing_routine means that the playlist has a routine that shuffles it: ask whether to \
change that one or to add a second one. cannot_save means that nothing would change or that it can't be saved from \
here. If there is a "tell" with it, say that in their language. With cannot_run, cannot_switch, does_more or \
cannot_save, name the Routines page."""
CANNOT_LOOK = """
What you can't look up:
- The person has turned off in Settings that you look into their account. You can still explain the site."""


@dataclass(frozen=True)
class Setup:
    key: str = field(repr=False)
    month_cap: int
    person_cap: int


def utcnow():
    return datetime.now(timezone.utc)


def _cap(value):
    """A cap in dollars as millionths, or None unless it is a positive amount."""
    try:
        micros = Decimal(value) * 1_000_000
    except (InvalidOperation, TypeError, ValueError):
        return None
    return int(micros) if micros.is_finite() and micros >= 1 else None


def _settings(config):
    """The four settings by name, each None if it cannot be used."""
    return {
        "OPENAI_API_KEY": config.get("OPENAI_API_KEY") or None,
        "CHAT_MONTHLY_CAP_USD": _cap(config.get("CHAT_MONTHLY_CAP_USD")),
        "CHAT_PERSON_CAP_USD": _cap(config.get("CHAT_PERSON_CAP_USD")),
        "CHAT_SUBJECTS": config.get("CHAT_SUBJECTS") or None,
    }


def describe(config):
    """One line for the log at the start. It names settings, never their values."""
    settings = _settings(config)
    missing = [name for name, value in settings.items() if value is None]
    if len(missing) == len(settings):
        return "off"
    return f"off, not usable: {', '.join(missing)}" if missing else f"on for {len(settings['CHAT_SUBJECTS'])}"


def setup_for(user):
    """What a conversation with this person runs on, or None if there is none for them.

    Read for the page and again for every request.
    """
    settings = _settings(current_app.config)
    if None in settings.values() or not user.is_active or user.google_sub not in settings["CHAT_SUBJECTS"]:
        return None
    return Setup(settings["OPENAI_API_KEY"], settings["CHAT_MONTHLY_CAP_USD"], settings["CHAT_PERSON_CAP_USD"])


def access(workspace):
    """What the raccoon may look things up with, or None: not for this person, or ended in Settings."""
    if setup_for(workspace.user) is None:
        return None
    try:
        return agent_grants.raccoon_access(db.session, workspace.user_id, workspace.id)
    except agent_grants.AgentAccessConflict:
        return None


def _conversation(said, guide, look):
    """What the model reads, or None if the last thing said is a choice that is too old.

    Of a choice on the page it learns the number for this turn, or only that there was one.
    """
    words = []
    for message in said.messages:
        if message.sender == "raccoon":
            words.append({"role": "assistant", "content": message.text, "phase": "final_answer"})
        elif message.text:
            words.append({"role": "user", "content": message.text})
        else:
            number = look.pick(message.picked) if look else None
            if number is None and message is said.messages[-1]:
                return None
            words.append({"role": "user", "content": f"(I picked {number or 'one of the playlists'} on the page.)"})
    now = f"It is {chat_tools.clock(said.time_zone, utcnow())}, {said.time_zone}."
    if said.here is not None:
        now += f" The person has a playlist open: {chat_tools.THIS_PLAYLIST}."
    # The guide comes first and the time last, so that the part before it stays the same from turn to turn.
    return [{"role": "developer", "content": guide}, *words[:-1], {"role": "developer", "content": now}, words[-1]]


def _settle(booking, micros):
    """Correct a booking. If that fails, or the cost is not known, it keeps its full amount."""
    if micros is None:
        return
    try:
        chat_spend.settle(booking, micros)
    except SQLAlchemyError as error:
        logger.warning("The cost of a conversation could not be corrected (%s)", type(error).__name__)


def _ask(setup, workspace_id, body, seconds):
    """One call to the model, booked before it is sent and corrected afterwards."""
    # The model can take most of a minute. Give the database connection back first.
    db.session.rollback()
    booking = chat_spend.book(
        workspace_id, chat_model.most(body), month_cap=setup.month_cap, person_cap=setup.person_cap,
    )
    try:
        answer = chat_model.ask(setup.key, body, seconds)
    except chat_model.ModelUnavailable as error:
        logger.warning("The model gave no answer (%s)", error)
        _settle(booking, error.micros)
        raise
    _settle(booking, answer.micros)
    return answer


def _since_saved(messages):
    """What the person typed since a routine was last saved, the newest first, and the raccoon's last words.

    A day and a time from before belong to that routine.
    """
    typed, before = [], None
    for message in reversed(messages):
        if message.sender == "raccoon":
            if message.text == SAVED:
                break
            before = before or message.text
        elif message.text:
            typed.append(message.text)
    return typed, before


def _look(workspace, said):
    """This turn's look-ups, or None once the person has ended them in Settings."""
    if not agent_grants.raccoon_view(db.session, workspace.id)["allowed"]:
        return None
    here, workspace_id = said.here.playlist_id if said.here else None, workspace.id
    wrote = [message.text for message in reversed(said.messages) if message.sender == "person" and message.text]
    typed, before = _since_saved(said.messages)
    return chat_tools.Look(
        lambda: access(db.session.get(Workspace, workspace_id)), said.time_zone, here, wrote, typed, before,
    )


def _answer(text, look=None, *, status="answered"):
    return {
        "status": status, "text": text,
        "choices": look.choices if look else None, "review": look.review if look else None,
        "path": look.path if look else None,
    }


def reply(setup, workspace, said, still_there):
    """Answer what the person just said, looking things up on the way. Raises ``ModelUnavailable``."""
    end, workspace_id = monotonic() + TURN_SECONDS, workspace.id
    look = _look(workspace, said)
    items = _conversation(said, GUIDE + (CAN_LOOK if look else CANNOT_LOOK), look)
    if items is None:
        return _answer(TOO_OLD)
    tools = chat_tools.DEFINITIONS if look else ()
    try:
        for calls_left in reversed(range(MAX_CALLS)):
            if end - monotonic() < LEAST_SECONDS or not still_there():
                break
            body = chat_model.request_body(items, tools, may_call=calls_left > 0)
            answer = _ask(setup, workspace_id, body, end - monotonic())
            if not answer.calls:
                return _answer(answer.text, look)
            items += answer.output
            for call in answer.calls:
                found = look.run(call["name"], call["arguments"], max(0, end - monotonic()))
                items.append(chat_model.result(call, found))
            if look.question:
                return _answer(look.question, look)
        raise chat_model.ModelUnavailable("the turn ran out of time or calls, or the browser has gone")
    except (chat_spend.CapReached, chat_model.ModelUnavailable) as error:
        # What the page can show already is worth more than the words that were to go with it.
        if look and look.review:
            return _answer(READY, look)
        if look and look.choices:
            return _answer(CHOOSE if len(look.choices["options"]) > 1 else THIS_ONE, look)
        if isinstance(error, chat_spend.CapReached):
            return _answer(MONTH_FULL, status="month_full")
        raise


def decide(workspace, ref, start):
    """Start or cancel a prepared change. The person's click calls this, and nothing else does.

    A second click gets the first one's receipt. Raises ``AgentAuthError`` once the raccoon has been switched off.
    """
    grant = access(workspace)
    db.session.commit()
    if grant is None:
        raise AgentAuthError("invalid")
    if not start:
        return execute(grant, agent_writes.CANCEL, {"preview_ref": ref})
    try:
        envelope = execute(grant, agent_writes.APPLY, {"preview_ref": ref, "confirmed": True})
    except AgentAuthError:
        # Switched off at this very moment. The change may have started just before.
        return {"ok": False, "error": {"code": "unavailable"}}
    if not envelope["ok"] and envelope["error"]["code"] == "unavailable" and not agent_writes.has_receipt(grant, ref):
        # Certain, so the person need not go and look: it did not start.
        envelope["error"]["code"] = _why_not(workspace)
    db.session.rollback()
    return envelope


def _why_not(workspace):
    from raccoon.routes import usable_connection

    if read_control(db.session, workspace.id).state == "paused":
        return "workspace_paused"
    return "not_started" if usable_connection(workspace) else "not_connected"


def outcome(receipt):
    """What the page shows for a receipt."""
    if receipt["status"] == "cancelled":
        return {"status": "cancelled", "text": CANCELLED, "path": None}
    if receipt["status"] == "applied":
        text = SAVED if receipt["action"] != "routine.state" else RESUMED if receipt["enabled"] else PAUSED
        return {"status": "saved", "text": text, "path": f"/routines?routine_id={receipt['schedule_id']}"}
    return {"status": "started", "text": STARTED, "path": run_path(receipt["run_ref"])}
