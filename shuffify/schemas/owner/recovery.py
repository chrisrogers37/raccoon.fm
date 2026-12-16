"""Recovery references select one playlist hold or one immutable parent operation."""

from typing import Literal

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import PublicModel, Ref, Revision


class HoldGet(PublicModel):
    playlist_ref: PlaylistRef


class HoldKeep(HoldGet):
    expected_revision: Revision


class HoldView(HoldGet):
    held: bool
    order_only: bool
    revision: Revision | None
    track_count: int
    access: Literal["owner", "collaborator"]
    metadata_fields: list[Literal["public", "description", "name"]]
    current_public: bool | None
    requires_owner_review: bool


class RestorePreview(PublicModel):
    run_ref: Ref
