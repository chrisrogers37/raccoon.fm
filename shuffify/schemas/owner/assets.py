"""Shared setup uses the same changes and ranges as the web editor, with opaque resource selectors."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import PublicModel, Ref, Revision
from shuffify.schemas.owner.schedules import RoutineTiming
from shuffify.schemas.playlist_setup_requests import (
    MAX_CHANGES,
    DripCount,
    RaidCount,
    SearchQuery,
    SectionDigests,
)
from shuffify.services.agent_playlist_match import MAX_URL_LENGTH


class SetupGet(PublicModel):
    playlist_ref: PlaylistRef


class SourceWatch(SetupGet):
    url: Annotated[str, Field(min_length=1, max_length=MAX_URL_LENGTH)]
    expected_revision: Revision
    auto_schedule: bool = False
    timing: RoutineTiming = None

    @model_validator(mode="after")
    def explicit_scheduling(self):
        if self.timing is not None and not self.auto_schedule:
            raise ValueError("Timing requires an explicit scheduling request.")
        return self


class AddSource(PublicModel):
    op: Literal["add_playlist_source"]
    asset_ref: PlaylistRef


class AddExternal(PublicModel):
    op: Literal["add_playlist_source"]
    url: Annotated[str, Field(min_length=1, max_length=MAX_URL_LENGTH)]


class AddSearch(PublicModel):
    op: Literal["add_search_source"]
    query: SearchQuery


class SourceCount(PublicModel):
    op: Literal["set_source_count"]
    source_ref: PlaylistRef
    count: RaidCount


class RemoveSource(PublicModel):
    op: Literal["remove_source", "remove_routine_source"]
    source_ref: PlaylistRef


class Link(PublicModel):
    op: Literal["link_collection", "replace_collection", "pair_archive", "replace_archive"]
    asset_ref: PlaylistRef


class Unlink(PublicModel):
    op: Literal["unlink_collection", "unpair_archive"]


class CollectionSet(PublicModel):
    op: Literal["set_drip"]
    drip_enabled: bool = None
    drip_count: DripCount = None

    @model_validator(mode="after")
    def require_setting(self):
        if self.drip_enabled is None and self.drip_count is None:
            raise ValueError("Choose automatic add or a collection limit.")
        return self


class ArchiveSet(PublicModel):
    op: Literal["set_auto_archive"]
    auto_archive_on_remove: bool


Change = AddSource | AddExternal | AddSearch | SourceCount | RemoveSource | Link | Unlink | CollectionSet | ArchiveSet


class SetupSave(SetupGet):
    expected_revision: Revision
    changes: Annotated[list[Change], Field(min_length=1, max_length=MAX_CHANGES)]
    section_digests: SectionDigests = None


class Source(PublicModel):
    ordinal: int
    source_ref: PlaylistRef
    kind: Literal["own", "external", "search_query", "routine_only"]
    count: int | None
    complete: bool
    routine_refs: list[Ref]


class Collection(PublicModel):
    asset_ref: PlaylistRef | None
    drip_enabled: bool
    drip_count: int


class Archive(PublicModel):
    asset_ref: PlaylistRef | None
    auto_archive_on_remove: bool


class SetupView(SetupGet):
    revision: Revision
    section_digests: SectionDigests
    sources: list[Source]
    max_saved_sources: int
    saved_source_count: int
    routine_only_source_count: int
    collection: Collection | None
    archive: Archive | None
    routine_refs: list[Ref]
