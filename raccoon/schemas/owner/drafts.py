"""Short-lived, connection-bound Workshop edits. Positions are one-based."""

from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from raccoon.schemas.owner.direct import ShuffleOptions
from raccoon.schemas.owner.library import PlaylistRef
from raccoon.schemas.owner.routines import Cursor, Limit, PublicModel, Ref, Revision
from raccoon.schemas.owner.selections import ExternalGet, TrackSearch
from raccoon.schemas.owner.settings import Algorithm
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS

Position = Annotated[int, Field(ge=1, le=MAX_PLAYLIST_TRACKS)]
Name = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")]
Picks = Annotated[list[Ref], Field(min_length=1, max_length=50)]


class Move(PublicModel):
    op: Literal["move"]
    position: Position
    to: Position


class Remove(PublicModel):
    op: Literal["remove"]
    position: Position


class Add(PublicModel):
    op: Literal["add", "merge", "missing", "replace"]
    occurrence_refs: Picks
    catalog: TrackSearch = None
    external: ExternalGet = None
    position: Position = None

    @model_validator(mode="after")
    def single_source(self):
        if (self.catalog is None) == (self.external is None) or (self.external and self.external.query):
            raise ValueError("Repeat the exact catalog or external page used to choose the rows")
        if self.position is not None and self.op != "add":
            raise ValueError("Only an add has a destination")
        return self


class Load(PublicModel):
    op: Literal["load"]
    session_ref: Ref
    expected_revision: Revision


class Stage(PublicModel):
    playlist_ref: PlaylistRef
    draft_ref: Ref = None
    expected_revision: Revision
    edits: list[Move | Remove | Add | Load] = Field(max_length=50, description="Ordered edits. Pass [] to open.")


class DraftChange(PublicModel):
    draft_ref: Ref
    expected_revision: Revision


class DraftCommit(DraftChange):
    # None is the internal omitted value. Explicit JSON null is invalid.
    archive_removed: bool = Field(default=None, description=(
        "Prepare an archive step for removed songs, to confirm after the save. "
        "If omitted, the archive's automatic setting decides. false only removes them."
    ))


class _BulkStage(DraftChange):
    all: Literal[True] = None

    @field_validator("all", mode="before")
    @classmethod
    def explicit_all(cls, value):
        if value is not True:
            raise ValueError("Use true to select every available row")
        return value


class StagePending(_BulkStage):
    pending_refs: Picks = None
    inbox_revision: Revision

    @model_validator(mode="after")
    def selection(self):
        if (self.pending_refs is None) == (self.all is None):
            raise ValueError("Choose exact references or all")
        return self


class StageArchive(_BulkStage):
    occurrence_refs: Picks = None
    archive_revision: Revision

    @model_validator(mode="after")
    def selection(self):
        if (self.occurrence_refs is None) == (self.all is None):
            raise ValueError("Choose exact references or all")
        return self


class Shuffle(DraftChange):
    algorithm_name: Algorithm
    algorithm_params: ShuffleOptions = Field(default_factory=ShuffleOptions)


class DraftGet(PublicModel):
    draft_ref: Ref
    cursor: Cursor = None
    limit: Limit = 20


class DraftItem(PublicModel):
    position: int
    source_position: int | None
    source: Literal["live", "catalog", "external", "inbox", "archive", "saved"]
    duplicate_of: int | None
    pinned: bool


class DraftPage(PublicModel):
    draft_ref: Ref
    playlist_ref: PlaylistRef
    revision: Revision
    expires_at: str
    track_count: int
    items: list[DraftItem]
    next_cursor: Cursor | None
    pending_count: int
    archive_count: int


class Discarded(PublicModel):
    status: Literal["discarded"]


class SessionList(PublicModel):
    playlist_ref: PlaylistRef


class SessionGet(PublicModel):
    session_ref: Ref
    cursor: Cursor = None
    limit: Limit = 20


class Session(PublicModel):
    session_ref: Ref
    revision: Revision
    updated_at: str
    track_count: int


class SessionPage(PublicModel):
    items: list[Session]
    quota: int


class SessionDetail(Session):
    playlist_ref: PlaylistRef
    removed_identity: bool
    items: list[DraftItem]
    next_cursor: Cursor | None


class Save(DraftChange):
    name: Name

    @field_validator("name")
    @classmethod
    def meaningful(cls, value):
        if not value.strip():
            raise ValueError("Choose a name")
        return value.strip()


class Delete(PublicModel):
    session_ref: Ref
    expected_revision: Revision


class Edit(Delete):
    name: Name = None
    draft_ref: Ref = None
    draft_revision: Revision = None

    @model_validator(mode="after")
    def changed(self):
        if (self.draft_ref is None) != (self.draft_revision is None) or not (self.draft_ref or self.name):
            raise ValueError("Supply a name or a specific draft revision")
        if self.name is not None:
            Save.meaningful(self.name)
        return self
