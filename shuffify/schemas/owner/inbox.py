"""Private Inbox selections. Destination and pending references contain no provider text."""

from typing import Annotated

from pydantic import ConfigDict, Field, field_validator, model_validator

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import Cursor, Limit, PublicModel, Ref, Revision
from shuffify.schemas.pending_raid_requests import MAX_DISMISS_TRACKS


class InboxList(PublicModel):
    cursor: Cursor = None


class InboxTarget(PublicModel):
    inbox_ref: PlaylistRef = Field(default=None, description="Destination returned by list_inbox.")
    playlist_ref: PlaylistRef = Field(default=None, description="Alternatively use an owned playlist reference.")
    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": ["inbox_ref"]}, {"required": ["playlist_ref"]},
    ]})

    @model_validator(mode="after")
    def one_destination(self):
        if (self.inbox_ref is None) == (self.playlist_ref is None):
            raise ValueError("Select one destination")
        return self


class InboxGet(InboxTarget):
    limit: Limit = 20
    cursor: Cursor = None


class InboxDismiss(InboxTarget):
    expected_revision: Revision
    pending_refs: Annotated[list[Ref], Field(
        min_length=1, max_length=MAX_DISMISS_TRACKS, json_schema_extra={"uniqueItems": True},
        description="Exact pending copies. Confirm each batch separately.",
    )]

    @field_validator("pending_refs")
    @classmethod
    def no_duplicates(cls, values):
        if len(values) != len(set(values)):
            raise ValueError("Select each record only once")
        return values


class PendingItem(PublicModel):
    pending_ref: Ref
    created_at: str


class InboxGroup(PublicModel):
    inbox_ref: PlaylistRef
    pending_count: int
    newest: list[PendingItem]


class InboxPage(PublicModel):
    items: list[InboxGroup]
    next_cursor: Cursor | None


class InboxDetail(PublicModel):
    inbox_ref: PlaylistRef
    revision: Revision
    pending_count: int
    items: list[PendingItem]
    next_cursor: Cursor | None
