"""Request schemas for finalizing Workshop source tasks (raid, restore, archive).

Each request names the exact tracks it acts on; no endpoint expands the
current inbox.
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints

from shuffify.schemas.requests import TRACK_URI_RE
from shuffify.spotify.api import MAX_PLAYLIST_TRACKS

TrackURI = Annotated[str, StringConstraints(strict=True, pattern=TRACK_URI_RE.pattern)]
PlaylistID = Annotated[
    str,
    StringConstraints(
        strict=True, min_length=1, max_length=255, pattern=r"^[a-zA-Z0-9]+$"
    ),
]


class ReviewedSourceRemoval(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    snapshot_id: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=512, pattern=r"\S")]
    track_uris: list[TrackURI] = Field(max_length=MAX_PLAYLIST_TRACKS)


class SourceFinalizeRequest(BaseModel):
    source_playlist_id: PlaylistID
    target_track_uris: list[TrackURI] = Field(max_length=MAX_PLAYLIST_TRACKS)
    inspect_only: StrictBool = False


class FinalizeRaidRequest(SourceFinalizeRequest):
    source_playlist_id: PlaylistID | None
    source_review: ReviewedSourceRemoval | None = None
    track_ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(min_length=1, max_length=MAX_PLAYLIST_TRACKS)


class ArchiveTrackSelection(SourceFinalizeRequest):
    track_uris: list[TrackURI] = Field(min_length=1, max_length=MAX_PLAYLIST_TRACKS)


class FinalizeRestoreRequest(ArchiveTrackSelection):
    source_review: ReviewedSourceRemoval | None = None


class FinalizeArchiveRequest(ArchiveTrackSelection):
    baseline_track_uris: list[TrackURI] = Field(max_length=MAX_PLAYLIST_TRACKS)
