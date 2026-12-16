"""Library controls and the content-free projection for authorized connections."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from shuffify.schemas.owner.routines import Cursor, Limit, PublicModel, Ref, Revision, RunStatus

PlaylistRef = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[A-Za-z0-9_-]+$")]
Section = Literal["favorites", "playlists", "hidden"]


class LibraryList(PublicModel):
    section: Literal["visible", "all", "favorites", "playlists", "hidden"] = "visible"
    name: Annotated[str, Field(min_length=1, max_length=255, description="Exact owner-supplied name.")] = None
    owned: bool = None
    refresh: bool = Field(default=False, description="Also refresh the web Library playlist cache.")
    limit: Limit = 20
    cursor: Cursor = None


class PlaylistList(PublicModel):
    access: Literal["owned", "editable"] = Field(
        default="editable", description="Visible choices. Collaborative rows stay read-only for delegated setup.",
    )
    refresh: bool = False
    limit: Limit = 20
    cursor: Cursor = None


class PlaylistInspect(PublicModel):
    playlist_ref: PlaylistRef
    run_ref: Ref = None


class PlaylistInspection(PublicModel):
    playlist_ref: PlaylistRef
    inspection_only: Literal[True]
    kind: Literal["tracks", "visibility"]
    comparison: Literal["match", "mismatch", "intent_unavailable", "observation_unavailable"]
    track_count: int | None
    public: bool | None
    run: RunStatus | None


class PlaylistGet(PublicModel):
    playlist_ref: PlaylistRef
    pin_position: Annotated[int, Field(ge=1, le=10000, description="One-based track position to check.")] = None


class Preferences(PublicModel):
    section: Section
    pinned: bool
    hidden: bool


class LibraryItem(PublicModel):
    playlist_ref: PlaylistRef
    owned: bool
    collaborative: bool
    public: bool | None
    track_count: int | None
    has_description: bool | None
    preferences: Preferences
    blocked_reason: Literal["owner_required"] | None


class LibraryPage(PublicModel):
    revision: Revision | None
    connection_state: Literal[
        "ready", "paused", "app_setup", "connect_spotify", "reconnect_spotify", "withdrawal_cleanup",
    ]
    items: list[LibraryItem] | None
    next_cursor: Cursor | None


class PlaylistSetup(PublicModel):
    saved_source_count: int
    linked_collection: Literal["missing", "owned", "unavailable"]
    automatic_add: bool
    active_pin_count: int
    pin_check: Literal["not_requested", "verified", "not_pinned", "needs_review"]
    existing_routine_count: int


class PlaylistDetail(LibraryItem):
    revision: Revision
    setup: PlaylistSetup | None


class LibraryPatch(PublicModel):
    expected_revision: Revision
    playlist_ref: PlaylistRef
    pinned: bool = Field(default=None, description="Favorite this playlist in the Library.")
    hidden: bool = Field(default=None, description="Hide this playlist in the Library.")

    @model_validator(mode="after")
    def require_change(self):
        if not self.model_fields_set & {"pinned", "hidden"}:
            raise ValueError("Supply pinned or hidden")
        return self


class LibraryMove(PublicModel):
    expected_revision: Revision
    playlist_ref: PlaylistRef
    position: Annotated[int, Field(ge=1, le=500, description="One-based position in the current visible section.")]


class LibraryReset(PublicModel):
    expected_revision: Revision
