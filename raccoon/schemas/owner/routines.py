"""Public selectors and safe projections. Execution plans never cross this boundary."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from raccoon.enums import JobType
from raccoon.services import execution_result_service as results

Ref = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32}$")]
Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
State = Literal["active", "paused", "workspace_paused", "needs_attention"]
Limit = Annotated[int, Field(ge=1, le=50)]
Cursor = Annotated[str, Field(min_length=1, max_length=512)]


class PublicModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)


class RoutineList(PublicModel):
    # None is the internal omitted value. Explicit JSON null is invalid.
    weekday: Weekday = None
    job_type: Literal[*JobType] = None
    state: State = None
    playlist_ref: Cursor = None
    limit: Limit = 20
    cursor: Cursor = None


class RoutineGet(PublicModel):
    routine_ref: Ref = None
    schedule_id: Annotated[int, Field(gt=0, lt=2**63)] = None
    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": ["routine_ref"]}, {"required": ["schedule_id"]},
    ]})

    @model_validator(mode="after")
    def exactly_one(self):
        if len(self.model_fields_set) != 1:
            raise ValueError("Select one saved routine")
        return self


class RunPreviewRequest(PublicModel):
    routine_ref: Ref
    expected_revision: Revision


class RoutineHistory(PublicModel):
    routine_ref: Ref
    limit: Limit = 10
    cursor: Cursor = None


class RunGet(PublicModel):
    run_ref: Ref


class Timing(PublicModel):
    kind: Literal["weekly", "daily", "interval", "advanced"]
    timezone: str | None
    weekday: Weekday | None = None
    time: str | None = None
    interval: str | None = None
    expression: str | None = None


class Routine(PublicModel):
    schedule_id: int
    routine_ref: Ref
    revision: Revision
    job_type: JobType
    state: State
    timing: Timing
    enabled: bool
    graph_role: Literal["anchor", "linked"] | None
    blocked_reason: Literal["workspace_paused", "workspace_disconnected", "routine_graph_linked"] | None
    algorithm: str | None
    jitter: int | None
    next_run_at: str | None


class RoutinePage(PublicModel):
    items: list[Routine]
    next_cursor: Cursor | None
    advanced_count: int
    # Only with a weekday: the listed routines whose timing alone doesn't tell whether they run on it.
    weekday_unclear: list[int] = None


class ScheduledSkip(PublicModel):
    scheduled_for: str
    reason: str


RunState = Literal["queued", "running", "compensating", "succeeded", "failed", "rolled_back",
                   "needs_attention", "skipped", "unknown"]


class HistoryItem(PublicModel):
    outcome: RunState | None = None
    run_ref: Ref | None
    state: RunState
    accepted_at: str | None
    completed_at: str | None
    trigger: Literal["manual", "scheduler", "unknown"]
    scheduled_skip: ScheduledSkip | None = None


class HistoryPage(PublicModel):
    items: list[HistoryItem]
    next_cursor: Cursor | None


class StepCount(PublicModel):
    name: Literal[*sorted(results.COUNTS)]
    value: Annotated[int, Field(ge=0, le=1_000_000)]


class StepResource(PublicModel):
    kind: Literal[*sorted(results.RESOURCE_KINDS)] | None
    status: Literal[*sorted(results.FACT_STATUSES)]
    affected_count: Annotated[int, Field(ge=0, le=1_000_000)] | None


class StepRecord(PublicModel):
    kind: Literal[*sorted(results.BOOKKEEPING)]
    status: Literal[*sorted(results.FACT_STATUSES)]
    affected_count: Annotated[int, Field(ge=0, le=1_000_000)] | None


class RunStep(PublicModel):
    step: Literal[*sorted(results.STEPS)]
    status: Literal[*sorted(results.STATUSES)]
    counts: list[StepCount] = Field(max_length=len(results.COUNTS))
    resources: list[StepResource] = Field(max_length=results.MAX_FACTS)
    bookkeeping: list[StepRecord] = Field(max_length=results.MAX_FACTS)


class RoutineDetail(PublicModel):
    execution_record: Literal["complete", "unknown"]
    steps: list[RunStep] = Field(min_length=1, max_length=results.MAX_STEPS)


class RunStatus(HistoryItem):
    rollback_scope: Literal["track_order_only"] | None = None
    routine_detail: RoutineDetail | None
    effect: Literal["none_verified", "target_verified", "inbox_verified", "unchanged_verified", "baseline_verified",
                    "partial_known", "unknown"]
    routine_ref: Ref | None
    overdue: bool
    updated_at: str
    restore_candidate: bool
    attention_resolution: Literal["open", "accepted_current_order", "restored", "none"]
    next_action: Literal["review_activity", "inspect_attention", "review_restore", "none"]
    changed_positions: int | None
    web_url: str | None


class LatestRequest(PublicModel):
    playlist_ref: Cursor = None


class LatestItem(PublicModel):
    routine_ref: Ref
    latest: HistoryItem | None


class LatestResults(PublicModel):
    items: list[LatestItem]
