"""Read-only starter examples and exact existing shuffle candidates."""

from itertools import islice
from random import Random

from sqlalchemy import select

from shuffify.enums import JobType
from shuffify.models.db import Schedule, db
from shuffify.services.api_response import error_payload
from shuffify.services.routine_activation_service import (
    STARTER_MOVABLE_TRACKS_REQUIRED,
    DefinitionError,
    read_starter_playlist,
    starter_tracks_are_viable,
)
from shuffify.services.routine_starter_eligibility import starter_available
from shuffify.services.schedule_utils import operation_label, serialize_timing
from shuffify.services.starter_policy import starter_unavailable
from shuffify.services.workshop_commit_service import IncompletePlaylistRead

EXCERPT_LIMIT = 6


def _excerpt(before, after, locked, *, sources=None):
    # When the first few positions are pinned, still show up to two positions that actually changed.
    moves = list(islice(
        (index for index, (old, new) in enumerate(zip(before, after)) if old["uri"] != new["uri"]), 2,
    ))
    first_positions = [index for index in range(min(len(before), EXCERPT_LIMIT)) if index not in moves]
    positions = sorted((moves + first_positions)[:EXCERPT_LIMIT])

    if sources is not None:
        return {
            "sampled_positions": [index + 1 for index in positions],
            "sampled_source_positions": [sources[index] + 1 for index in positions],
            "sampled_pinned_positions": [index + 1 for index in positions if index in locked],
        }

    def rows(tracks):
        return [{
            "position": index + 1,
            "title": tracks[index]["name"] if isinstance(tracks[index]["name"], str) else "Track",
            "artist": ", ".join(name for name in tracks[index]["artists"] if isinstance(name, str)),
            "locked": index in locked,
        } for index in positions]

    return {"before": rows(before), "after": rows(after)}


def starter_preview(api, workspace, target_id, grant, *, positions_only=False):
    try:
        playlist, locked, movable = read_starter_playlist(api, workspace, target_id)
    except IncompletePlaylistRead:
        return error_payload(
            "The playlist could not be read completely. Try again.", 503,
            error_code="starter_playlist_unavailable", retryable=True,
        ), 503
    except DefinitionError as error:
        return error_payload(str(error), 422, error_code="starter_playlist_ineligible"), 422

    candidates = db.session.scalars(
        select(Schedule).filter_by(workspace_id=workspace.id, target_playlist_id=target_id, job_type=JobType.SHUFFLE)
        .order_by(Schedule.id).execution_options(populate_existing=True)
    ).all()
    if not starter_available(db.session, workspace.id, grant):
        return starter_unavailable()
    example = None
    if starter_tracks_are_viable(movable):
        # Shuffle source positions so even duplicate copies have an unambiguous, content-free example.
        slots = range(len(playlist.tracks))
        free = [index for index in slots if index not in locked]
        Random(f"{target_id}:{playlist.snapshot_id}").shuffle(free)
        shuffled = iter(free)
        sources = [index if index in locked else next(shuffled) for index in slots]
        after = [playlist.tracks[index] for index in sources]
        example = _excerpt(playlist.tracks, after, locked, sources=sources if positions_only else None)
    elif not candidates:
        return error_payload(
            STARTER_MOVABLE_TRACKS_REQUIRED, 422, error_code="starter_playlist_ineligible",
        ), 422
    return {
        "success": True,
        "playlist": {"id": target_id, "name": playlist.name if isinstance(playlist.name, str) else "Playlist"},
        "example": example,
        "candidates": [{
            "id": row.id,
            "label": f"{operation_label(row.job_type)} routine #{row.id}",
            "timing": serialize_timing(row)["text"],
        } for row in candidates],
    }, 200
