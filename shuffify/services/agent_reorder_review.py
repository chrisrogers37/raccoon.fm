"""Private JSON review evidence and its separate model-safe position mapping."""

from shuffify.services.agent_read import utc_text
from shuffify.services.agent_reorder_preview import ALGORITHM, preview_newest_first


def pin_evidence(pins):
    """Capture active pin identity, provenance and lifetime in a stable order."""
    return [
        {
            "id": pin.id,
            "position": pin.position,
            "uri": pin.track_uri,
            "occurrence_added_at": utc_text(pin.occurrence_added_at),
            "occurrence_snapshot_id": pin.occurrence_snapshot_id,
            "created_at": utc_text(pin.created_at),
            "expires_at": utc_text(pin.expires_at),
        }
        for pin in sorted(pins, key=lambda pin: pin.id)
    ]


def build_review(observed, pins):
    sources, move_count = preview_newest_first(observed, pins)
    return {
        "snapshot_id": observed.snapshot_id,
        "playlist_name": observed.name,
        "pins": pin_evidence(pins),
        "rows": [
            {"uri": row["uri"], "added_at": row["added_at"], "title": row["name"], "artists": row["artists"]}
            for row in observed.tracks
        ],
        "sources": sources,
        "move_count": move_count,
    }


def public_review(review, *, expires_at):
    """List one-based source positions in proposed order. An unchanged order implies identity."""
    sources = review["sources"]
    pins = {pin["position"] for pin in review["pins"]}
    move_count = review["move_count"]
    return {
        "status": "preview" if move_count else "no_changes",
        "algorithm": ALGORITHM,
        "requires_confirmation": bool(move_count),
        "track_count": len(sources),
        "pinned_count": len(pins),
        "move_count": move_count,
        "expires_at": expires_at,
        "position_mapping": [source + 1 for source in sources] if move_count else [],
        "pinned_positions": sorted(slot + 1 for slot in pins) if move_count else [],
    }
