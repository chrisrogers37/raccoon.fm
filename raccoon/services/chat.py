"""A conversation with the raccoon: who may have one, what it may cost, and one answer at a time.

The browser keeps the conversation and sends it along. Nothing in it is trusted: it can do no more than typing can.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import db
from raccoon.services import agent_grants, chat_model, chat_spend

logger = logging.getLogger(__name__)

MONTH_FULL = "I'm done talking for this month. Everything on the site still works."
GUIDE = """\
You are the raccoon of raccoon.fm, a site where people look after their own Spotify playlists. You live in the corner \
of the page. You are friendly, curious and brief, with a little dry humor, and you love sorting through things.

What the site does:
- Library: all playlists of the person. "Shuffle options" and "Shuffle now" on a playlist, and \
"Restore previous saved version now" takes a shuffle back. "New finds" opens the songs that were collected and wait \
to be added.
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
- You can't look into the account and can't change anything from here yet. Never claim that you did. Say where on \
the site the person can do it, step by step if they ask.
- If you don't know something about the site, say so. Don't invent pages, buttons or settings.
- Stay with playlists and this site. For anything else, say kindly that this is not your bin.
- Never ask for a password, a key or a code."""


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


def _clock(zone):
    now = utcnow().astimezone(ZoneInfo(zone))
    return f"It is {now:%A, %B} {now.day}, {now.year}, {now.hour % 12 or 12}:{now:%M %p}, {zone}."


def _conversation(messages, zone):
    words = [
        {"role": "user", "content": text} if sender == "person"
        else {"role": "assistant", "content": text, "phase": "final_answer"}
        for sender, text in messages
    ]
    # The guide comes first and the time last, so that the part before it stays the same from turn to turn.
    return [{"role": "developer", "content": GUIDE}, *words[:-1],
            {"role": "developer", "content": _clock(zone)}, words[-1]]


def _settle(booking, micros):
    """Correct a booking. If that fails, or the cost is not known, it keeps its full amount."""
    if micros is None:
        return
    try:
        chat_spend.settle(booking, micros)
    except SQLAlchemyError as error:
        logger.warning("The cost of a conversation could not be corrected (%s)", type(error).__name__)


def reply(setup, workspace_id, messages, zone):
    """Answer the last of ``messages``, pairs of sender and text. Raises ``ModelUnavailable``."""
    body = chat_model.request_body(_conversation(messages, zone))
    # The model can take most of a minute. Give the database connection back first.
    db.session.rollback()
    try:
        booking = chat_spend.book(
            workspace_id, chat_model.most(body), month_cap=setup.month_cap, person_cap=setup.person_cap,
        )
    except chat_spend.CapReached:
        return {"status": "month_full", "text": MONTH_FULL}
    try:
        answer = chat_model.ask(setup.key, body)
    except chat_model.ModelUnavailable as error:
        logger.warning("The model gave no answer (%s)", error)
        _settle(booking, error.micros)
        raise
    _settle(booking, answer.micros)
    return {"status": "answered", "text": answer.text}
