"""A one-time collection action. Saved settings come from get_setup, never a worker command."""

from typing import Literal

from pydantic import Field, model_validator

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import PublicModel, Revision
from shuffify.services.upstream_source_service import MAX_SOURCES_PER_TARGET


class CollectionRunPreview(PublicModel):
    playlist_ref: PlaylistRef
    expected_revision: Revision
    action: Literal["collect", "add", "collect_and_add"]
    source_playlist_refs: list[PlaylistRef] = Field(
        default=None, min_length=1, max_length=MAX_SOURCES_PER_TARGET,
        description="Collect only. Extra playlists to read once alongside all saved sources. Omit for saved sources.",
    )

    @model_validator(mode="after")
    def collect_inputs(self):
        if self.action == "add" and self.source_playlist_refs is not None:
            raise ValueError("Add reads the linked collection only")
        return self
