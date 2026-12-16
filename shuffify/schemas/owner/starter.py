"""Guided starter selection, explicit visit and first scheduled progress."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import Cursor, Limit, PublicModel, Ref
from shuffify.schemas.owner.schedules import RoutineTiming

Surface = Literal["library", "routines"]
VisitRef = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{54}$")]


class StarterGet(PublicModel):
    surface: Surface
    playlist_ref: PlaylistRef = None
    routine_ref: Ref = None
    cursor: Cursor = None
    limit: Limit = 20

    @model_validator(mode="after")
    def one_view(self):
        if self.routine_ref and self.playlist_ref:
            raise ValueError("Choose a playlist or a saved starter.")
        if (self.routine_ref or self.playlist_ref) and self.model_fields_set & {"cursor", "limit"}:
            raise ValueError("Only the eligible playlist list is paged.")
        return self


class StarterVisit(PublicModel):
    surface: Surface
    visit_ref: VisitRef


class StarterCreate(PublicModel):
    playlist_ref: PlaylistRef
    policy_version: int = Field(ge=1, le=1)
    timing: RoutineTiming
    create_another: bool = False


class StarterProgress(PublicModel):
    routine_ref: Ref
    state: Literal["pending", "waiting", "delayed", "running", "unchanged", "skipped", "failed",
                   "uncertain", "verified", "unavailable"]
    run_ref: Ref | None
    first_due_at: str | None
    changed_positions: int | None


class StarterExample(PublicModel):
    playlist_ref: PlaylistRef
    candidate_routine_refs: list[Ref]
    can_create: bool
    sampled_positions: list[int]
    sampled_source_positions: list[int] = Field(description="One-based source of each sample slot, example only.")
    sampled_pinned_positions: list[int]


class StarterView(PublicModel):
    status: Literal["unavailable", "no_candidate", "eligible", "example", "progress"]
    surface: Surface
    policy_version: int
    playlist_refs: list[PlaylistRef] | None = None
    next_cursor: Cursor | None = None
    visit_ref: VisitRef | None = None
    example: StarterExample | None = None
    progress: StarterProgress | None = None
