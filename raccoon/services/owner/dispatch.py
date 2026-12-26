"""Bound every delegated response and record the final decision in the same transaction."""

import json
import logging
import time

from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import db
from raccoon.services import agent_grants, agent_read
from raccoon.services.agent_grants import AgentAuthError
from raccoon.services.agent_read import ToolError
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS

logger = logging.getLogger(__name__)


def _unavailable():
    error = ToolError("unavailable", retryable=True)
    return agent_read.error_envelope(error), error.code


def _response_limit(name, envelope):
    """Budget only the bounded additions to otherwise size-limited responses."""
    limit = agent_read.MAX_RESPONSE_BYTES
    review = envelope.get("data")
    if name == "list_routine_latest" and isinstance(review, dict):
        # Workspaces predating the routine cap may have many retained results.
        # Preserve the original limit. Credit only the encoded additions,
        # bounded individually and together, including explicit nulls.
        from raccoon.services.owner.routines import LatestPage

        extra = review.projection_growth if isinstance(review, LatestPage) else 0
        for row in review["items"]:
            latest = row["latest"]
            for key, cap in (("scheduled_skip", 192), ("outcome", 32)):
                if latest and key in latest:
                    value = json.dumps(latest[key], ensure_ascii=True, separators=(",", ":"))
                    extra += min(cap, len(f',"{key}":') + len(value))
        return limit + min(limit, extra)
    if (name in ("preview_routine_run", "preview_reorder", "preview_playlist_shuffle",
                 "preview_workshop_commit", "get_preview")
            and isinstance(review, dict) and isinstance(review.get("position_mapping"), list)):
        # Each one-based position needs at most five digits and a comma, even for 10,000 rows.
        for field in ("position_mapping", "pinned_positions"):
            positions = review.get(field)
            if isinstance(positions, list) and len(positions) <= MAX_PLAYLIST_TRACKS:
                limit += 6 * len(positions)
    return limit


def execute(grant, name, arguments, read=None):
    """Run a tool by name, or ``read`` under that name, and record the call."""
    started = time.monotonic()
    run_ref = None
    try:
        data, run_ref = read() if read else agent_read.run_tool(name, grant, arguments)
        envelope = {"ok": True, "data": data}
        result_class = "ok"
    except ToolError as error:
        # A rejected apply may have staged local work. Only its sanitized history should commit.
        db.session.rollback()
        envelope, result_class = agent_read.error_envelope(error), error.code
    except SQLAlchemyError as error:
        db.session.rollback()
        logger.warning("An agent tool could not reach the database (%s)", type(error).__name__)
        envelope, result_class = _unavailable()
    text = json.dumps(envelope, ensure_ascii=True, separators=(",", ":"))
    if len(text.encode("ascii")) > _response_limit(name, envelope):
        db.session.rollback()
        envelope, result_class = _unavailable()
        run_ref = None
    try:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if name in agent_read.READ_TOOLS and envelope["ok"]:
            agent_grants.mark_verified_read(db.session, grant)
        else:
            agent_grants.lock_current_grant(db.session, grant)
        agent_grants.record_call(db.session, grant, name, result_class, elapsed_ms, run_ref)
        db.session.commit()
    except AgentAuthError:  # rotated, revoked or ended during the read: nothing is delivered or recorded
        db.session.rollback()
        raise
    except SQLAlchemyError as error:
        db.session.rollback()
        logger.warning("An agent call could not be recorded (%s)", type(error).__name__)
        envelope, result_class = _unavailable()
    return envelope
