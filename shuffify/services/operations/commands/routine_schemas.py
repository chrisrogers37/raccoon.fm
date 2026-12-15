"""Closed server-captured configuration for routine and explicit executor commands.

These are private queue documents, never HTTP request schemas. Raw saved JSON
stays raw so admission cannot turn an executor's empty/gated/error path into a
different action. Reserved targets are derived, never trusted from a payload.
"""

from datetime import datetime, timezone
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictInt, model_validator

from shuffify.enums import JOB_STEPS
from shuffify.schemas.playlist_setup_requests import DripCount
from shuffify.schemas.workshop_finalize_requests import PlaylistID

from .schemas import ReviewedCommand

Identifier = Annotated[str, Field(min_length=1)]
RowID = Annotated[StrictInt, Field(gt=0)]
JobKind = Literal["raid", "shuffle", "raid_and_shuffle", "raid_and_drip", "rotate", "drip"]


class CapturedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class RoutineDefinition(CapturedModel):
    schedule_id: RowID | None
    job_type: JobKind
    target_playlist_id: PlaylistID
    target_playlist_name: str | None
    algorithm_name: str | None
    algorithm_params: JsonValue
    source_playlist_ids: JsonValue


class CapturedLink(CapturedModel):
    id: RowID
    raid_playlist_id: PlaylistID
    raid_playlist_name: str | None
    drip_count: DripCount
    drip_enabled: StrictBool


class CapturedPair(CapturedModel):
    id: RowID
    archive_playlist_id: PlaylistID
    archive_playlist_name: str | None


class CapturedSource(CapturedModel):
    id: RowID
    source_type: Literal["own", "external", "search_query"]
    source_playlist_id: str | None
    source_name: str | None
    search_query: str | None
    raid_count: StrictInt
    source_url: str | None


class CapturedLock(CapturedModel):
    position: StrictInt
    track_uri: Identifier
    occurrence_added_at: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)
    occurrence_snapshot_id: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)
    created_at: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)


class RoutineConfig(CapturedModel):
    link: CapturedLink | None
    pair: CapturedPair | None
    sources: list[CapturedSource]
    locks: list[CapturedLock]

    @property
    def legacy_lock_creation_times(self) -> tuple[tuple[int, str, str], ...]:
        return tuple(sorted((lock.position, lock.track_uri, lock.created_at)
                            for lock in self.locks if lock.created_at is not None))

    @property
    def dated_locks(self) -> tuple[tuple[int, str, str], ...]:
        return tuple(sorted(
            (lock.position, lock.track_uri, lock.occurrence_added_at)
            for lock in self.locks if lock.occurrence_added_at is not None and lock.occurrence_snapshot_id is None
        ))

    @property
    def revision_locks(self) -> tuple[tuple[int, str, str], ...]:
        return tuple(sorted(
            (lock.position, lock.track_uri, lock.occurrence_snapshot_id)
            for lock in self.locks if lock.occurrence_snapshot_id is not None
        ))

    @property
    def revision_lock_dates(self) -> tuple[tuple[int, str, str], ...]:
        return tuple(sorted(
            (lock.position, lock.track_uri, lock.occurrence_added_at)
            for lock in self.locks
            if lock.occurrence_snapshot_id is not None and lock.occurrence_added_at is not None
        ))


class RoutineCommand(ReviewedCommand):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)
    kind: ClassVar[str]
    definition: RoutineDefinition
    config: RoutineConfig

    @property
    def steps(self):
        return JOB_STEPS[self.definition.job_type]

    def targets_for(self, steps=None):
        selected = self.steps if steps is None else tuple(steps)
        if any(step not in self.steps for step in selected):
            raise ValueError("A configuration comparison includes an undeclared step")
        targets = {self.playlist_id}
        if any(step in selected for step in ("raid", "drip")) and self.config.link is not None:
            targets.add(self.config.link.raid_playlist_id)
        if any(step in selected for step in ("raid", "rotate")) and self.config.pair is not None:
            targets.add(self.config.pair.archive_playlist_id)
        return sorted(targets)

    @property
    def reserved_targets(self):
        return self.targets_for()

    @model_validator(mode="after")
    def validate_targets(self):
        if self.playlist_id != self.definition.target_playlist_id:
            raise ValueError("Definition target differs from command target")
        if any(step in self.steps for step in ("raid", "drip")) and self.config.link is not None:
            if self.config.link.raid_playlist_id == self.playlist_id:
                raise ValueError("The collection must be distinct from the target")
        if any(step in self.steps for step in ("raid", "rotate")) and self.config.pair is not None:
            if self.config.pair.archive_playlist_id == self.playlist_id:
                raise ValueError("The archive must be distinct from the target")
        return self


class StarterAttribution(CapturedModel):
    policy_version: Literal[1]
    schedule_id: RowID
    schedule_created_at: Identifier
    target_label: Identifier
    timezone: Identifier


def preserves_reviewed_dates(config):
    """A frozen v1 review was always positional. V2 can explicitly approve replacement."""
    return bool(config.get("exact_order_digest")) and config.get("exact_order_method") != "replace"


class ScheduleRunCommand(RoutineCommand):
    kind = "schedule_run"
    review_kind = "schedule"
    triggered_by: Literal["manual", "scheduler"] = "manual"
    exact_order_digest: str | None = Field(
        default=None, pattern="^[0-9a-f]{64}$", exclude_if=lambda value: value is None,
    )
    exact_order_method: Literal["move", "no_change", "replace"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    starter_attribution: StarterAttribution | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_schedule(self):
        if self.exact_order_method and self.exact_order_digest is None:
            raise ValueError("The exact order method requires a reviewed permutation")
        if self.exact_order_digest is not None and not (
            self.triggered_by == "manual" and self.definition.job_type == "shuffle"
            and self.definition.algorithm_name == "NewestFirstShuffle"
            and isinstance(self.definition.algorithm_params, dict)
            and type(self.definition.algorithm_params.get("jitter")) is int
            and self.definition.algorithm_params["jitter"] == 1 and self.reviewed is not None
        ):
            raise ValueError("Exact order requires a reviewed manual Newest First routine")
        if self.definition.schedule_id is None:
            raise ValueError("A saved routine requires its schedule identity")
        if self.starter_attribution is not None and self.starter_attribution.schedule_id != self.definition.schedule_id:
            raise ValueError("Starter attribution requires the captured routine identity")
        return self


class DirectRoutineCommand(RoutineCommand):
    triggered_by: Literal["manual"] = "manual"

    @model_validator(mode="after")
    def validate_direct_definition(self):
        if self.definition.schedule_id is not None or self.definition.job_type != self.review_kind:
            raise ValueError("Explicit executor definition differs from its command kind")
        extras = self.definition.source_playlist_ids
        if extras is not None and (not isinstance(extras, list) or any(not isinstance(item, str) for item in extras)):
            raise ValueError("Explicit source IDs must be a string list or null")
        params = {"force": True} if "drip" in self.steps else None
        if self.definition.algorithm_name is not None or self.definition.algorithm_params != params:
            raise ValueError("Explicit executor parameters differ from the requested action")
        return self


class RaidNowCommand(DirectRoutineCommand):
    kind = "raid_now"
    review_kind = "raid"


class DripNowCommand(DirectRoutineCommand):
    kind = "drip_now"
    review_kind = "drip"


class RaidAndDripCommand(DirectRoutineCommand):
    kind = "raid_and_drip"
    review_kind = "raid_and_drip"


def is_read_only_collect_reservation(operation, playlist_id):
    """Recognize a live, pure Collect and its read-only playlist roles."""
    kind, targets, payload = operation.kind, operation.targets, operation.payload
    owner, expires_at = operation.lease_owner, operation.lease_expires_at
    schema = {"raid_now": RaidNowCommand, "schedule_run": ScheduleRunCommand}.get(kind)
    if (
        operation.state != "running"
        or schema is None or owner is None or expires_at is None or expires_at <= datetime.now(timezone.utc)
        or not isinstance(payload, dict) or payload.get("version") != 1
    ):
        return False
    try:
        command = schema.model_validate(payload.get("command"))
    except ValueError:
        return False
    collection = command.config.link
    return (
        command.steps == ("raid",)
        and command.reserved_targets == targets
        and (collection is None or collection.raid_playlist_id != playlist_id)
    )
