"""Read-only Workshop choices. Provider text and identifiers stay on the server."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import Cursor, Limit, PublicModel, Ref, Revision
from shuffify.schemas.requests import WorkshopSearchRequest


class WorkshopGet(PublicModel):
    playlist_ref: PlaylistRef
    limit: Limit = 20
    cursor: Cursor = None


class ArchiveList(WorkshopGet):
    limit: Annotated[int, Field(ge=1, le=25)] = 25


class SnapshotTracks(PublicModel):
    snapshot_ref: Cursor
    limit: Limit = 20
    cursor: Cursor = None


class TrackSearch(WorkshopSearchRequest, PublicModel):
    """Share the web catalog window and normalization with strict public input."""

    model_config = PublicModel.model_config


class ExternalGet(PublicModel):
    url: Annotated[str, Field(min_length=1, max_length=2048, description="Playlist link, URI or ID.")] = None
    query: Annotated[str, Field(min_length=1, max_length=200, description="Search the first ten matches.")] = None
    playlist_ref: Annotated[PlaylistRef, Field(description="A choice from this external search.")] = None
    limit: Limit = 20
    cursor: Cursor = None
    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": [key]} for key in ("url", "query", "playlist_ref")
    ]})

    @field_validator("url", "query")
    @classmethod
    def nonempty(cls, value):
        if not value.strip():
            raise ValueError("Enter a playlist link or search query")
        return value.strip()

    @model_validator(mode="after")
    def one_selector(self):
        if len(self.model_fields_set & {"url", "query", "playlist_ref"}) != 1:
            raise ValueError("Select one playlist or search by name")
        return self


class Occurrence(PublicModel):
    position: Annotated[int, Field(ge=1, description="One-based position in the source.")]
    occurrence_ref: Ref
    pinned: bool | None
    duplicate_of: Annotated[int, Field(ge=1, description="First matching position in the inspected window.")] | None


class OccurrencePage(PublicModel):
    source: Literal["live", "archive", "snapshot", "external"]
    status: Literal["ready", "restricted", "unsupported"]
    revision: Revision | None
    total: int | None
    pin_state: Literal["verified", "unresolved", "not_applicable"]
    items: list[Occurrence]
    next_cursor: Cursor | None


class SearchPage(PublicModel):
    revision: Revision
    items: list[Occurrence]
    next_offset: int | None


class ExternalCandidate(PublicModel):
    playlist_ref: PlaylistRef
    position: int
    track_count: int | None


class ExternalPage(PublicModel):
    mode: Literal["search", "playlist"]
    playlists: list[ExternalCandidate]
    tracks: OccurrencePage | None
    next_cursor: Cursor | None
