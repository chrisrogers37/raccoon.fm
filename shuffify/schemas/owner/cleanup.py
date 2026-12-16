"""Only the server can bind a cleanup task to a completed target save."""

from typing import Literal

from shuffify.schemas.owner.routines import PublicModel, Ref, Revision

TaskKind = Literal["promote", "return", "append"]


class CleanupList(PublicModel):
    run_ref: Ref


class CleanupInspect(PublicModel):
    task_ref: Ref


class CleanupRetry(CleanupInspect):
    expected_revision: Revision


class CleanupTask(CleanupInspect):
    kind: TaskKind
    selected_count: int
    last_run_ref: Ref | None


class CleanupPage(PublicModel):
    items: list[CleanupTask]


class CleanupView(CleanupTask):
    status: Literal["ready", "pending", "complete", "unknown", "blocked"]
    revision: Revision
    retry_allowed: bool
    affects_all_matching_copies: bool
    matching_source_count: int | None
    target_write: Literal[False] = False
