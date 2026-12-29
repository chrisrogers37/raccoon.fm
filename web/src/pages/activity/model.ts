import type { ApiClient } from "../../api/client.ts";
import { spotifyGrantHeaders } from "../../api/client.ts";
import type {
  Activity,
  ActivityContext,
  ActivityExecution,
  ActivityRunContext,
  AvailableExecutionDetail,
  ExecutionCounts,
  ExecutionStep,
  JsonValue,
  JobExecution,
  QuickStats,
  JobType,
  StarterProgressState,
  TriggeredBy,
} from "../../api/contracts.ts";
import { ProtocolError } from "../../api/errors.ts";
import { count, id, record } from "../../api/guards.ts";
export const operations: Record<JobType, string> = {
  raid: "Collect for review",
  shuffle: "Reorder existing tracks",
  raid_and_shuffle: "Collect then reorder",
  raid_and_drip: "Collect then add to playlist",
  drip: "Add collected tracks",
  rotate: "Rotate with archive",
};
export const steps = {
  raid: "Collect",
  shuffle: "Reorder",
  drip: "Add to playlist",
  rotate: "Rotate",
} as const;
export const stepStatus = {
  complete: "Completed",
  partial: "Partly completed",
  unknown: "Could not be verified",
  failed: "Failed",
  restored: "Restoration verified",
  not_started: "Did not start",
  pending: "Not started yet",
} as const;
export const factStatus = {
  complete: "Verified",
  failed: "Failed before a confirmed change",
  unknown: "Changes could not be verified",
  restored: "Restoration verified",
  not_required: "No change needed",
} as const;
export const roles = {
  target: "Target playlist",
  collection: "Linked collection",
  archive: "Archive",
} as const;
export const bookkeeping = {
  pending_stage: "Review inbox staging",
  pending_promotion: "Review inbox promotion",
  pending_restore: "Review inbox restoration",
  execution_record: "Run history",
} as const;
export const bookkeepingStatus = {
  complete: "Verified",
  failed: "Failed; no change confirmed",
  unknown: "Change could not be verified",
  restored: "Restoration verified",
  not_required: "No change needed",
} as const;
export const restoreStatus = {
  complete: "Restoration verified",
  failed: "Restoration failed",
  unknown: "Restoration could not be verified",
  restored: "Restoration verified",
  not_required: "No restoration needed",
} as const;
export const recordStatus = {
  complete: "Saved",
  failed: "Save failed",
  unknown: "Save could not be verified",
  restored: "Restoration verified",
  not_required: "No save needed",
} as const;
const legacy: Record<string, string> = {
  success: "Completed",
  failed: "Run failed",
  running: "In progress",
  skipped: "Skipped",
  failed_rolled_back: "Run failed; rollback reported",
  partial: "Partly completed",
  unknown: "Needs review — result could not be verified",
};
const starterLabels = {
  pending: "Waiting for scheduler registration",
  waiting: "Waiting for the first scheduled run",
  delayed: "Scheduled shuffle delayed",
  running: "Scheduled shuffle in progress",
  verified: "Scheduled shuffle verified",
  unchanged: "Scheduled shuffle left the order unchanged",
  skipped: "Scheduled shuffle skipped",
  failed: "Scheduled shuffle failed",
  uncertain: "Could not verify the scheduled shuffle",
  unavailable: "Scheduled result unavailable",
} as const satisfies Record<StarterProgressState, string>;

export function starterStatus(state: StarterProgressState, positions: number | null = null): string {
  return state === "verified" && positions !== null
    ? `${starterLabels[state]} · ${positions} ${positions === 1 ? "position" : "positions"} changed`
    : starterLabels[state];
}

export function isStarterProgressState(value: unknown): value is StarterProgressState {
  return typeof value === "string" && Object.hasOwn(starterLabels, value);
}

const countLabels: Record<keyof ExecutionCounts, readonly [string, string]> = {
  tracks_collected: ["collected for review", "No new tracks collected"],
  tracks_moved_to_target: ["added to target", "No tracks added to target"],
  tracks_removed_from_collection: [
    "removed from collection",
    "No tracks removed from collection",
  ],
  tracks_reordered: ["positions changed", "Order unchanged"],
  tracks_archived: ["moved to archive", "No tracks moved to archive"],
  tracks_returned: ["returned to target", "No tracks returned to target"],
  archive_overlaps_removed: [
    "overlaps removed from archive",
    "No archive overlaps removed",
  ],
  tracks_removed_from_target: [
    "removed from target",
    "No tracks removed from target",
  ],
  tracks_removed_from_archive: [
    "removed from archive",
    "No tracks removed from archive",
  ],
};
export function exactDetail(
  record: Pick<JobExecution, "id" | "result_detail">,
): AvailableExecutionDetail | null {
  const detail = record.result_detail;
  return detail.detail_status === "available" &&
    detail.execution_id === record.id
    ? detail
    : null;
}
function scheduledStarterState(run: ActivityExecution): StarterProgressState | null {
  if (run.triggered_by !== "scheduler") return null;
  if (run.starter_outcome_version === 1 && run.starter_outcome)
    return run.starter_outcome === "rolled_back" ? "failed" : run.starter_outcome;
  if (!run.starter_timezone) return null;
  if (run.status === "running") return "running";
  if (run.status === "queued") return "delayed";
  return "uncertain";
}
export function runCategory(
  record: ActivityExecution,
): "unavailable" | "running" | "complete" | "partial" | "unknown" {
  const starter = scheduledStarterState(record);
  if (starter === "verified" || starter === "unchanged") return "complete";
  if (starter === "running" || starter === "delayed") return "running";
  if (starter === "uncertain") return "unknown";
  const detail = exactDetail(record);
  return !detail
    ? "unavailable"
    : detail.run_state === "running"
      ? "running"
      : detail.outcome;
}
export function runOperation(record: ActivityExecution): JobType | "unknown" {
  return exactDetail(record)?.operation ?? record.job_type;
}
export function runTitle(record: ActivityExecution): string {
  if (record.outcome === "needs_attention") return "Run needs attention";
  if (record.outcome === "skipped") return "Run skipped";
  const starter = scheduledStarterState(record);
  if (starter)
    return record.starter_outcome === "rolled_back"
      ? "Scheduled shuffle failed · restoration verified"
      : starterStatus(starter, record.starter_changed_positions);
  const detail = exactDetail(record);
  return detail
    ? `${operations[detail.operation]} — ${detail.run_state === "running" ? "In progress" : detail.outcome === "complete" ? "Completed" : detail.outcome === "partial" ? "Partly completed" : "Needs review — result could not be verified"}`
    : Object.hasOwn(legacy, record.status)
      ? legacy[record.status]!
      : "Run status unavailable";
}
export function originLabel(origin: TriggeredBy): string {
  return origin === "manual"
    ? "Manual action"
    : origin === "scheduler"
      ? "Scheduled run"
      : "Origin unavailable";
}
export function eventDescription(event: Activity): string {
  const description = event.description || displayType(event.activity_type),
    split = description.indexOf(":");
  if (
    event.triggered_by === "manual" &&
    description.startsWith("Manual ") &&
    split >= 0
  ) {
    const key = description.slice(7, split);
    if (Object.hasOwn(operations, key))
      return `Manual ${operations[key as JobType]}:${description.slice(split + 1)}`;
  }
  return description;
}
export function displayType(type: string): string {
  return type
    .replaceAll("_", " ")
    .replace(/\b\w/gu, (letter) => letter.toUpperCase());
}
export function eventTypes(events: Activity[]): string[] {
  return [
    ...new Set(events.map((event) => event.activity_type).filter(Boolean)),
  ].sort();
}
export function filterRuns(
  runs: ActivityExecution[],
  operation: string,
  category: string,
): ActivityExecution[] {
  return runs.filter(
    (run) =>
      (operation === "all" || runOperation(run) === operation) &&
      (category === "all" || runCategory(run) === category),
  );
}
export function filterEvents(events: Activity[], filter: string): Activity[] {
  return events.filter(
    (event) =>
      filter === "all" ||
      (filter === "manual"
        ? event.triggered_by === "manual"
        : filter === `type:${event.activity_type}`),
  );
}
export function countLines(step: ExecutionStep): string[] {
  if (["failed", "not_started", "pending"].includes(step.status)) return [];
  return (Object.keys(countLabels) as (keyof ExecutionCounts)[]).flatMap(
    (key) => {
      const value = step.counts?.[key];
      return value === undefined
        ? []
        : [
            value === 0
              ? countLabels[key][1]
              : `${value} ${countLabels[key][0]}`,
          ];
    },
  );
}
export function unreadSources(names: string[]): string {
  return `Not every source could be read${names.length ? `: ${names.join(", ")}` : ""}.`;
}
export function missingSnapshot(reason: string): string {
  return `No snapshot of the previous order was stored.${reason ? ` ${reason}` : ""}`;
}
export function dateText(value: string | null, timeZone?: string): string {
  if (!value || Number.isNaN(Date.parse(value))) return "Time unavailable";
  try {
    return new Intl.DateTimeFormat(undefined, {
      dateStyle: "medium",
      timeStyle: "short",
      timeZone,
    }).format(new Date(value)) + (timeZone === "UTC" ? " UTC" : timeZone ? ` (${timeZone})` : "");
  } catch {
    return "Time zone unavailable";
  }
}
export function activityRunHref(executionId: number): string {
  return `/activity?execution_id=${executionId}`;
}
export function activityRunSelection(search: string): string | null {
  const values = new URLSearchParams(search).getAll("execution_id");
  if (!values.length) return null;
  return values.length === 1 ? values[0]! : "";
}
export function validExecutionId(selection: string | null): selection is string {
  return selection !== null && /^[1-9][0-9]{0,9}$/u.test(selection) && Number(selection) <= 2_147_483_647;
}
export function routineHref(id: number | null): string | null {
  return id === null ? null : `/routines?routine_id=${id}&view=history`;
}
export function playlistHref(id: string | null): string | null {
  return id ? `/workshop/${encodeURIComponent(id)}` : null;
}
/** The page where a person decides about a playlist that waits after a change could not be verified. */
export const playlistHoldHref = (id: string) => `/workshop#hold-playlist=${encodeURIComponent(id)}`;
export const heldPlaylist = (hash: string) => /^#hold-playlist=([A-Za-z0-9]+)$/u.exec(hash)?.[1] ?? null;
const text = (v: unknown) => typeof v === "string";
const optionalText = (v: unknown) => v === undefined || text(v);
const nullableText = (v: unknown) => v === null || text(v);
const origin = (v: unknown) =>
  v === null || v === "manual" || v === "scheduler";
const choice = (v: unknown, values: object) =>
  typeof v === "string" && Object.hasOwn(values, v);
const json = (v: unknown): v is JsonValue =>
  v === null ||
  text(v) ||
  typeof v === "boolean" ||
  (typeof v === "number" && Number.isFinite(v)) ||
  (Array.isArray(v) && v.every(json)) ||
  (record(v) && Object.values(v).every(json));
const counts = (v: unknown) =>
  v === undefined ||
  (record(v) &&
    Object.entries(v).every(
      ([key, value]) => Object.hasOwn(countLabels, key) && count(value),
    ));
function detail(v: unknown): boolean {
  if (!record(v)) return false;
  if (v.detail_status === "unavailable")
    return v.version === null && v.steps === null;
  if (
    v.detail_status !== "available" ||
    v.version !== 1 ||
    !id(v.execution_id) ||
    !choice(v.operation, operations) ||
    !["complete", "partial", "unknown"].includes(String(v.outcome)) ||
    !(
      v.run_state === undefined ||
      v.run_state === "running" ||
      v.run_state === "finished"
    ) ||
    !(
      v.execution_record === undefined ||
      v.execution_record === "complete" ||
      v.execution_record === "unknown"
    ) ||
    !(
      v.resource_ids === undefined ||
      (record(v.resource_ids) &&
        Object.entries(v.resource_ids).every(
          ([key, value]) => Object.hasOwn(roles, key) && text(value),
        ))
    ) ||
    !Array.isArray(v.steps) ||
    v.steps.length < 1 ||
    v.steps.length > 4
  )
    return false;
  return v.steps.every(
    (step) =>
      record(step) &&
      choice(step.step, steps) &&
      choice(step.status, stepStatus) &&
      (step.unread_sources === undefined ||
        (Array.isArray(step.unread_sources) && step.unread_sources.length <= 12 && step.unread_sources.every(text))) &&
      (step.missing_snapshot === undefined ||
        (typeof step.missing_snapshot === "string" && step.missing_snapshot.length <= 256)) &&
      counts(step.counts) &&
      Array.isArray(step.resources) &&
      step.resources.length <= 12 &&
      step.resources.every(
        (fact) =>
          record(fact) &&
          text(fact.resource) &&
          choice(fact.status, factStatus) &&
          (fact.phase === undefined ||
            fact.phase === "archive_purge" ||
            choice(fact.phase, steps)) &&
          (fact.kind === undefined || choice(fact.kind, roles)) &&
          (fact.mutation_type === undefined ||
            fact.mutation_type === "track_order" ||
            fact.mutation_type === "track_membership") &&
          (fact.affected_count === undefined || count(fact.affected_count)) &&
          typeof fact.dispatched === "boolean",
      ) &&
      Array.isArray(step.bookkeeping) &&
      step.bookkeeping.length <= 12 &&
      step.bookkeeping.every(
        (fact) =>
          record(fact) &&
          choice(fact.kind, bookkeeping) &&
          choice(fact.status, factStatus) &&
          optionalText(fact.resource) &&
          (fact.affected_count === undefined || count(fact.affected_count)),
      ),
  );
}
function starterOutcome(run: Record<string, unknown>): boolean {
  if (
    run.starter_outcome === undefined &&
    run.starter_outcome_version === undefined &&
    run.starter_changed_positions === undefined
  )
    return true;
  return run.triggered_by === "scheduler" &&
    run.starter_outcome_version === 1 &&
    ["verified", "unchanged", "skipped", "failed", "uncertain", "rolled_back"].some((value) => run.starter_outcome === value) &&
    (run.starter_outcome === "verified"
      ? id(run.starter_changed_positions)
      : run.starter_changed_positions === null);
}
export function isQuickStats(value: unknown): value is QuickStats {
  return (
    record(value) &&
    [
      "total_shuffles",
      "total_scheduled_runs",
      "total_snapshots",
      "active_schedule_count",
    ].every((key) => count(value[key]))
  );
}
export function isActivity(event: unknown): event is Activity {
  return (
    record(event) &&
    id(event.id) &&
    text(event.activity_type) &&
    text(event.description) &&
    nullableText(event.playlist_id) &&
    nullableText(event.playlist_name) &&
    (event.metadata === null ||
      (record(event.metadata) && json(event.metadata))) &&
    nullableText(event.created_at) &&
    origin(event.triggered_by)
  );
}
export function isActivityExecution(run: unknown): run is ActivityExecution {
  return (
    record(run) &&
    id(run.id) &&
    (run.schedule_id === null || id(run.schedule_id)) &&
    nullableText(run.started_at) &&
    nullableText(run.completed_at) &&
    text(run.status) &&
    (run.tracks_added === null || count(run.tracks_added)) &&
    (run.tracks_total === null || count(run.tracks_total)) &&
    nullableText(run.error_message) &&
    (run.operation_available === undefined || typeof run.operation_available === "boolean") &&
    (run.scheduled_skip === undefined ||
      (record(run.scheduled_skip) &&
        text(run.scheduled_skip.reason) &&
        text(run.scheduled_skip.scheduled_for))) &&
    nullableText(run.schedule_name) &&
    (run.job_type === "unknown" || choice(run.job_type, operations)) &&
    origin(run.triggered_by) &&
    optionalText(run.starter_timezone) &&
    starterOutcome(run) &&
    detail(run.result_detail)
  );
}
export function parseActivityContext(value: unknown): ActivityContext {
  if (
    !record(value) ||
    value.success !== true ||
    (value.message !== undefined && !text(value.message)) ||
    (value.category !== undefined && value.category !== "success") ||
    !isQuickStats(value.stats) ||
    !Array.isArray(value.activities) ||
    value.activities.length > 100 ||
    !value.activities.every(isActivity) ||
    !Array.isArray(value.executions) ||
    value.executions.length > 20 ||
    !value.executions.every(isActivityExecution)
  )
    throw new ProtocolError(
      "The activity response is incomplete or exceeds its history bounds.",
      200,
    );
  return value as unknown as ActivityContext;
}
export function parseActivityRunContext(value: unknown, expectedId: number): ActivityRunContext {
  if (
    !record(value) ||
    value.success !== true ||
    !optionalText(value.message) ||
    (value.category !== undefined && value.category !== "success") ||
    (value.execution !== null && (!isActivityExecution(value.execution) || value.execution.id !== expectedId))
  )
    throw new ProtocolError("The selected run response does not match this link.", 200);
  return value as unknown as ActivityRunContext;
}

/** Starter proof is visible only to a session that identifies its Spotify grant. */
export function hasStarterProof(run: ActivityExecution | null | undefined): boolean {
  return !!(run?.starter_timezone || run?.starter_outcome);
}

export async function readActivity(
  api: ApiClient, path: string, signal?: AbortSignal, grant?: string,
): Promise<unknown> {
  const result = await api.request<unknown>(path, {
    cache: "no-store", signal: signal ?? null, headers: spotifyGrantHeaders(grant),
  });
  if (result.status !== "completed")
    throw new ProtocolError("Activity reads cannot accept operations.", 202);
  return result.data;
}
export async function loadActivityRun(
  api: ApiClient, selection: string, signal?: AbortSignal, grant?: string,
): Promise<ActivityExecution | null> {
  if (!validExecutionId(selection)) return null;
  const executionId = Number(selection);
  const data = await readActivity(api, `/api${activityRunHref(executionId)}`, signal, grant);
  return parseActivityRunContext(data, executionId).execution;
}
export async function loadActivity(api: ApiClient, signal?: AbortSignal, grant?: string): Promise<ActivityContext> {
  return parseActivityContext(await readActivity(api, "/api/activity", signal, grant));
}
