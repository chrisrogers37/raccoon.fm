"""
Pydantic schemas for pending raid track operations.
"""

from typing import List

from pydantic import BaseModel, ConfigDict, Field, model_validator

from raccoon.schemas.workshop_finalize_requests import PlaylistID, TrackURI

MAX_DISMISS_TRACKS = 200


class ReviewedCollection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: int = Field(gt=0)
    playlist_id: PlaylistID


class ReviewedDismissal(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    track_uris: list[TrackURI] = Field(min_length=1, max_length=MAX_DISMISS_TRACKS)
    collection: ReviewedCollection | None


class DismissTracksRequest(BaseModel):
    """Request to dismiss specific pending tracks."""

    model_config = ConfigDict(extra="forbid")
    track_ids: List[int] = Field(
        ..., min_length=1, max_length=MAX_DISMISS_TRACKS
    )
    reviewed_selection: ReviewedDismissal | None = None

    @model_validator(mode="after")
    def complete_review(self):
        if "reviewed_selection" not in self.model_fields_set:
            return self  # Legacy track_ids-only clients select the pending intersection.
        if (not self.reviewed_selection or len(self.reviewed_selection.track_uris) != len(self.track_ids)
                or len(set(self.track_ids)) != len(self.track_ids)):
            raise ValueError("Review each selected pending track exactly once.")
        return self
