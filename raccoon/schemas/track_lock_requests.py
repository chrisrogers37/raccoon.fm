"""
Request validation schemas for track lock operations.
"""

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field, field_validator

from raccoon.schemas.requests import ADDED_AT_RE, TRACK_URI_RE, WorkshopBaselineSnapshot
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS


class TrackLockToggleRequest(BaseModel):
    """Schema for toggling a track lock."""

    track_uri: str = Field(
        ..., description="Spotify track URI to lock/unlock"
    )
    position: int = Field(
        ..., ge=0, description="0-indexed track position"
    )

    lock_id: Optional[int] = Field(
        default=None,
        ge=1,
        description="The existing pin to cycle",
    )

    added_at: Optional[datetime] = Field(
        default=None,
        description="Spotify added_at of the row, or null if unknown. With no lock ID, include to create only.",
    )
    expected_snapshot_id: Optional[str] = Field(
        default=None, min_length=1,
        description="Spotify revision of the baseline used to select a specific playlist entry.",
    )

    @property
    def create_only(self) -> bool:
        return self.lock_id is None and "added_at" in self.model_fields_set

    @field_validator("track_uri")
    @classmethod
    def validate_track_uri(cls, v: str) -> str:
        """Ensure URI looks like a Spotify track URI."""
        if not v.startswith("spotify:track:"):
            raise ValueError(
                f"Invalid track URI format: {v}"
            )
        return v


class TrackLockSelection(BaseModel, extra="forbid"):
    """One occurrence selected in the saved playlist, never a tier change."""

    track_uri: str = Field(pattern=TRACK_URI_RE.pattern)
    position: int = Field(strict=True, ge=0, lt=MAX_PLAYLIST_TRACKS)
    added_at: str | None = Field(pattern=ADDED_AT_RE.pattern)


class TrackLockBatchRequest(BaseModel, extra="forbid"):
    snapshot_id: WorkshopBaselineSnapshot | None = None
    tracks: list[TrackLockSelection] = Field(min_length=1, max_length=MAX_PLAYLIST_TRACKS)

    @field_validator("tracks")
    @classmethod
    def distinct_positions(cls, tracks):
        if len({track.position for track in tracks}) != len(tracks):
            raise ValueError("Select each playlist position only once.")
        return tracks


class TrackLockBulkUnlockRequest(BaseModel):
    """Schema for bulk-unlocking tracks."""

    track_uris: Optional[List[str]] = Field(
        default=None,
        max_length=MAX_PLAYLIST_TRACKS,
        description=(
            "Specific track URIs to unlock, "
            "or null to unlock all"
        ),
    )

    @field_validator("track_uris")
    @classmethod
    def validate_track_uris(
        cls, v: Optional[List[str]]
    ) -> Optional[List[str]]:
        """Validate URIs if provided."""
        if v is not None:
            for uri in v:
                if not uri.startswith("spotify:track:"):
                    raise ValueError(
                        f"Invalid track URI format: {uri}"
                    )
        return v
