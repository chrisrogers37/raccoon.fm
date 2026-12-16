"""Pin selectors use human positions and opaque, workspace-bound saved pin references."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import Cursor, Limit, PublicModel, Ref, Revision

Position = Annotated[int, Field(ge=1, le=10000, description="One-based position in the current playlist.")]
Proof = Literal["date", "snapshot", "unresolved"]


class PinList(PublicModel):
    playlist_ref: PlaylistRef
    limit: Limit = 20
    cursor: Cursor = None


class PinGet(PublicModel):
    playlist_ref: PlaylistRef
    position: Position = None
    pin_ref: Ref = None
    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": ["position"]}, {"required": ["pin_ref"]},
    ]})

    @model_validator(mode="after")
    def one_selection(self):
        if (self.position is None) == (self.pin_ref is None):
            raise ValueError("Choose a current position or an exact saved pin")
        return self


class PinUpdate(PinGet):
    action: Literal["pin", "make_permanent", "unpin"]
    expected_revision: Revision

    @model_validator(mode="after")
    def require_position(self):
        if self.action == "pin" and self.position is None:
            raise ValueError("Choose a current position to pin")
        return self


class PinClear(PublicModel):
    playlist_ref: PlaylistRef
    expected_revision: Revision
    pin_refs: Annotated[list[Ref], Field(
        min_length=1, max_length=100, json_schema_extra={"uniqueItems": True},
        description="Exact saved pins to release. Omit to review releasing all active pins.",
    )] = None

    @field_validator("pin_refs")
    @classmethod
    def distinct_pins(cls, refs):
        if len(set(refs)) != len(refs):
            raise ValueError("Select each saved pin once")
        return refs


class SavedPin(PublicModel):
    pin_ref: Ref
    stored_position: int
    current_position: int | None
    proof: Proof
    tier: Literal["standard", "super"]
    expires_at: str | None


class PinOverview(PublicModel):
    playlist_ref: PlaylistRef
    revision: Revision
    track_count: int | None
    active_pin_count: int


class PinPage(PinOverview):
    items: list[SavedPin]
    next_cursor: Cursor | None


class PinDetail(PinOverview):
    position: int | None
    pin: SavedPin | None
    proof: Proof
