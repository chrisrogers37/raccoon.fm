"""Private, versioned queue intent after HTTP-specific parsing and ownership checks."""

from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from shuffify.schemas.requests import (
    ShuffleRequest,
    WorkshopBaselineSnapshot,
    WorkshopSaveMode,
    check_row_provenance,
)
from shuffify.schemas.workshop_finalize_requests import PlaylistID
from shuffify.services.live_review_bindings import ReviewBindingError, json_binding
from shuffify.services.workshop_save_plan import large_workshop_order
from shuffify.spotify.api import MAX_PLAYLIST_TRACKS

TrackURI = Annotated[str, Field(pattern=r'^spotify:track:[A-Za-z0-9]{22}$')]
PlaylistTracks = Annotated[list[TrackURI], Field(max_length=MAX_PLAYLIST_TRACKS)]


class Command(BaseModel):
    model_config = ConfigDict(extra='forbid')
    playlist_id: PlaylistID


class ReviewedCommand(Command):
    review_kind: ClassVar[str]
    reviewed: dict[str, str] | None = None

    @model_validator(mode='after')
    def validate_review(self):
        if self.reviewed is not None:
            try:
                result = json_binding(self.reviewed, self.review_kind)
            except ReviewBindingError as error:
                raise ValueError('Invalid review binding') from error
            if result is None or set(result) != set(self.reviewed):
                raise ValueError('Invalid review binding')
        return self


class ShuffleCommand(ReviewedCommand):
    review_kind = 'shuffle'
    algorithm: str
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode='after')
    def validate_algorithm(self):
        parsed = ShuffleRequest(algorithm=self.algorithm, **self.params)
        normalized = parsed.get_algorithm_params()
        if not set(self.params) <= set(normalized):
            raise ValueError('Unexpected algorithm parameter')
        self.algorithm, self.params = parsed.algorithm, normalized
        return self


class UndoSelectionPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    states: list[list[TrackURI]]
    current_index: StrictInt

    @model_validator(mode='after')
    def validate_selection(self):
        if not 0 < self.current_index < len(self.states):
            raise ValueError('No previous saved state is selected')
        return self

    @property
    def desired_uris(self):
        return list(self.states[self.current_index - 1])


class UndoCommand(ReviewedCommand):
    review_kind = 'undo'
    selection: UndoSelectionPayload


class VisibilityCommand(ReviewedCommand):
    review_kind = 'privacy'
    public: StrictBool


class SnapshotPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: Annotated[int, Field(gt=0)]
    workspace_id: Annotated[int, Field(gt=0)]
    playlist_id: PlaylistID
    playlist_name: str | None = None
    track_uris: Annotated[list[TrackURI], Field(min_length=1)]
    track_count: int | None = None
    snapshot_type: str | None = None
    trigger_description: str | None = None
    created_at: str | None = None

    def to_dict(self):
        return self.model_dump()


class SnapshotRestoreCommand(ReviewedCommand):
    review_kind = 'snapshot_restore'
    snapshot: SnapshotPayload

    @model_validator(mode='after')
    def validate_target(self):
        if self.snapshot.playlist_id != self.playlist_id:
            raise ValueError('Snapshot target differs from command target')
        return self


class WorkshopTask(BaseModel):
    """Minimal immutable source selection. The target is always the parent command's order."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["promote", "return", "append"]
    source_id: PlaylistID | None
    identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    track_ids: list[StrictInt] = Field(default_factory=list, max_length=MAX_PLAYLIST_TRACKS)
    track_uris: PlaylistTracks = Field(default_factory=list)
    archive_before: PlaylistTracks = Field(default_factory=list)


class WorkshopCommitCommand(Command):
    cleanup: list[WorkshopTask] = Field(default_factory=list, max_length=3, exclude_if=lambda value: not value)
    baseline_track_uris: PlaylistTracks
    track_uris: PlaylistTracks
    sources: list[StrictInt | None] | None = Field(default=None, max_length=MAX_PLAYLIST_TRACKS)
    # Ordered added_at of the baseline rows; absent on commands queued before it existed.
    baseline_added_at: list[str | None] | None = Field(default=None, max_length=MAX_PLAYLIST_TRACKS)
    baseline_snapshot_id: WorkshopBaselineSnapshot | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    reviewed_mode: WorkshopSaveMode | None = Field(default=None, exclude_if=lambda value: value is None)
    preserve_dated_order: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    # Existing serialized key for membership changes AND large, unpinned pure replacements.
    # In either case a late pin must invalidate the reviewed replacement.
    membership_pin_revision: str | None = Field(
        default=None, pattern=r'^[0-9a-f]{64}$', exclude_if=lambda value: value is None,
    )
    agent_reorder_pin_revision: str | None = Field(
        default=None, pattern=r'^[0-9a-f]{64}$', exclude_if=lambda value: value is None,
    )
    triggered_by: Literal["agent"] | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def reviewed_pin_revision(self) -> str | None:
        """One guard for both in-place moves and replacements. Never serialized."""
        return self.agent_reorder_pin_revision or self.membership_pin_revision

    @model_validator(mode='after')
    def validate_sources(self):
        check_row_provenance(self.baseline_track_uris, self.track_uris, self.sources, self.baseline_added_at)
        if self.membership_pin_revision is not None and (
            self.agent_reorder_pin_revision is not None or self.preserve_dated_order
            or self.sources is None or self.baseline_added_at is None
            or (self.triggered_by != "agent" and self.reviewed_mode not in ("add", "remove")
                and not large_workshop_order(self.baseline_track_uris, self.sources))
        ):
            raise ValueError("A reviewed replacement requires one captured source map")
        if (self.preserve_dated_order or self.agent_reorder_pin_revision is not None) and (
            self.sources is None or len(self.sources) != len(self.baseline_track_uris) or None in self.sources
            or self.baseline_added_at is None or None in self.baseline_added_at
        ):
            raise ValueError('A confirmed reorder requires a complete permutation of dated rows')
        return self
