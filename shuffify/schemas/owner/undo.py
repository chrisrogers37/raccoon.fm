"""History for one owner connection. Never exchange browser state or track lists."""

from typing import Literal

from shuffify.schemas.owner.routines import Cursor, PublicModel, Revision


class HistoryGet(PublicModel):
    playlist_ref: Cursor


class UndoPreview(HistoryGet):
    expected_revision: Revision


class HistoryView(PublicModel):
    playlist_ref: Cursor
    revision: Revision
    scope: Literal["connection"] = "connection"
    saved_versions: int
    undo_steps: int
    eligible: bool
    blocked_reason: Literal["no_history", "at_original", "current_order_changed", "playlist_busy",
                            "check_playlist", "unsupported_order"] | None
    next_action: Literal["preview_undo", "none", "review_snapshots", "check_operation", "review_activity"]
