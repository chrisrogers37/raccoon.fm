"""A selection from a reviewed archive window, separate from staged Workshop returns."""

from typing import Annotated

from pydantic import Field, field_validator

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import PublicModel, Ref, Revision


class Unarchive(PublicModel):
    playlist_ref: PlaylistRef
    occurrence_refs: Annotated[list[Ref], Field(min_length=1, max_length=25, json_schema_extra={"uniqueItems": True})]
    expected_revision: Revision

    @field_validator("occurrence_refs")
    @classmethod
    def distinct(cls, refs):
        if len(refs) != len(set(refs)):
            raise ValueError("Select each occurrence at most once.")
        return refs


def registrations(operation):
    return (
        operation("archive unarchive", "/archive/unarchive/preview", "preview_unarchive", "unarchive", Unarchive,
                  "Review appending the selected archive copies in order, then removing every matching copy "
                  "from the archive. Use list_archived_tracks references and revision.", provider_read=True),
    )
