import type {
  Algorithm,
  RoutineHistoryEntry,
  JobType,
  JsonRecord,
  PlaylistRef,
  RoutineDefinition,
  RoutineRow,
  SavedRunReview,
  RoutinesContext,
} from "../../api/contracts.ts";
import { ProtocolError } from "../../api/errors.ts";
import { countRange, digest, id, record } from "../../api/guards.ts";
import type { CountRange } from "../../api/guards.ts";
import { isStarterProgressState } from "../activity/model.ts";
import type { useConfirm } from "../../components/tasks/ConfirmDialog.tsx";
import { deviceTimeZone, timingLine } from "./timingDisplay.ts";
export const labels: Record<JobType, string> = {
  raid: "Collect",
  shuffle: "Shuffle",
  raid_and_shuffle: "Collect and shuffle",
  raid_and_drip: "Collect and add",
  drip: "Add collected tracks",
  rotate: "Rotate",
};
export const operationLabel = (kind: string) =>
  labels[kind as JobType] ?? "Operation unavailable";
export const playlistPath = (target: string) =>
  `/playlist/${encodeURIComponent(target)}`;
export const graphEditMessage =
  "This routine is part of a graph. Its definition can only change with the graph.";
export const graphRunMessage =
  "Run now is unavailable because this routine starts as part of a scheduled graph run.";
// Each routine state's code and the text the routine pages show for it.
export const stateLabels = {
  active: "Active",
  paused: "Paused",
  workspace_paused: "Workspace paused",
  needs_attention: "Saved—registration needs attention",
  deleted: "Deleted",
} as const satisfies Record<RoutineRow["state"], RoutineRow["state_label"]> & {
  deleted: string;
};
type StateCode = keyof typeof stateLabels;
// Replies send the state code as state.
export function stateCode({ state }: { state?: unknown }) {
  return typeof state === "string" && Object.hasOwn(stateLabels, state)
    ? (state as StateCode)
    : undefined;
}
export function parseNavigation(search: string) {
  const query = new URLSearchParams(search),
    raw = query.get("schedule_id"),
    origin = query.get("origin") ?? query.get("from") ?? "playlist";
  if (
    !["playlist", "routines"].includes(origin) ||
    (raw !== null && (!/^[0-9]{1,18}$/u.test(raw) || !id(Number(raw))))
  )
    throw new TypeError("This routine link is unavailable.");
  return {
    scheduleId: raw === null ? null : Number(raw),
    origin: origin as "playlist" | "routines",
  };
}
export function graphTiming(graph: NonNullable<RoutineRow["graph"]>) {
  if (graph.role === "anchor") return "Starts this routine graph.";
  if (!graph.upstream_ids.length) return `Runs on the schedule of Routine #${graph.anchor_id}.`;
  const upstream = new Intl.ListFormat("en").format(graph.upstream_ids.map((value) => `Routine #${value}`));
  return `Waits for ${upstream} to succeed in the same run.`;
}
const named = (row: RoutineRow) => `${operationLabel(row.definition.job_type)} (#${row.schedule_id})`;
/** This routine and those linked with it that still exist, in the order in which they run. */
const linkedRows = (row: RoutineRow, rows: readonly RoutineRow[]) => row.graph
  ? rows.filter((other) => other.graph?.anchor_id === row.graph!.anchor_id)
    .sort((a, b) => (a.graph!.position ?? 0) - (b.graph!.position ?? 0) || a.schedule_id - b.schedule_id)
  : [];
const listed = (rows: readonly RoutineRow[]) => new Intl.ListFormat("en").format(rows.map(named));
function pausedNote(rows: readonly RoutineRow[]) {
  const paused = rows.find((row) => !row.schedule.is_enabled);
  return !paused ? "" : rows.length === 1 ? " It stays paused."
    : ` ${named(paused)} is paused, so none of them runs until you resume it.`;
}
function goOn(rows: readonly RoutineRow[]) {
  const time = timingLine(rows[0]!.timing);
  return (rows.length === 1
    ? `${named(rows[0]!)} goes on as an ordinary routine: ${time}.`
    : `${time}: ${rows.map(named).join(", then ")}.`) + pausedNote(rows);
}
/** The first way to delete a linked routine. It approves nothing, so links that are stopped stay so. */
function keepOthers(others: readonly RoutineRow[], after: NonNullable<RoutineRow["graph"]>["others"]) {
  const choice = { value: "continue", label: "The others go on without it", confirmLabel: "Delete routine" };
  if (after !== "changed" && after !== "unusable") return { ...choice, help: goOn(others) };
  return {
    ...choice,
    label: "The others stay, but stopped",
    help: `${listed(others)} stay stopped, because one of them ${after === "changed"
      ? "was changed after they were linked. “Let them go on” starts them again afterwards."
      : "can't run the way it is set up now."}`,
  };
}
export function deletionReview(row: RoutineRow, rows: readonly RoutineRow[]) {
  const others = linkedRows(row, rows).filter((other) => other.schedule_id !== row.schedule_id),
    count = others.length + 1;
  const kept = "The Spotify playlist, run receipts and snapshots stay available.";
  return {
    title: `Delete routine #${row.schedule_id}?`,
    message: others.length
      ? `${named(row)} is linked with ${listed(others)}. ` +
        `Its legacy history is deleted too. ${kept}`
      : `Delete routine #${row.schedule_id} and its legacy history? ${kept}`,
    confirmLabel: "Delete routine",
    danger: true,
    choices: others.length ? [
      keepOthers(others, row.graph?.others),
      { value: "delete_all", label: "Delete all of them", confirmLabel: `Delete all ${count} routines`,
        help: `All ${count} routines and their legacy history are deleted.` },
    ] : undefined,
  };
}
export type Linked = "continue" | "delete_all";
/** What the owner confirmed, or null. Only linked routines have a choice. */
export async function confirmDeletion(
  { confirm, choose }: Pick<ReturnType<typeof useConfirm>, "confirm" | "choose">,
  row: RoutineRow, rows: readonly RoutineRow[],
): Promise<{ linked?: Linked } | null> {
  const { choices, ...review } = deletionReview(row, rows);
  if (!choices) return (await confirm(review)) ? {} : null;
  const linked = await choose({ ...review, choices });
  return linked === "continue" || linked === "delete_all" ? { linked } : null;
}
/** Confirming it approves the linked routines as they are now, so it shows what each of them does. */
export function repairReview(row: RoutineRow, rows: readonly RoutineRow[]) {
  const linked = linkedRows(row, rows), target = row.schedule.target_playlist_name ?? "Playlist name unavailable";
  return {
    title: "Let them go on?",
    message: `${linked.length === 1 ? `${named(row)} goes on as an ordinary routine.`
      : "These routines go on as they are now, one after the other."}${pausedNote(linked)} ${target}, ${
      timingLine(linked[0]!.timing)}:`,
    confirmLabel: "Let them go on",
    routines: linked.map((one) => ({ id: one.schedule_id, name: named(one), does: one.graph?.does ?? [] })),
  };
}

export function normalizeRow(value: unknown): RoutineRow {
  if (
    !record(value) ||
    !id(value.schedule_id) ||
    !record(value.schedule) ||
    value.schedule.id !== value.schedule_id ||
    !record(value.definition) ||
    value.definition.target_playlist_id !== value.schedule.target_playlist_id ||
    typeof value.schedule_revision !== "string" ||
    !record(value.timing) ||
    !record(value.registration)
  )
    throw new ProtocolError("The exact routine response is incomplete.");
  const state = stateCode(value);
  // Only an activation reply reports a deleted routine; a row never does.
  if (!state || state === "deleted")
    throw new ProtocolError("The routine state is unavailable.");
  const graph = value.graph;
  if (graph !== undefined && (
    !record(graph) ||
    (graph.role !== "anchor" && graph.role !== "linked") ||
    !id(graph.anchor_id) ||
    !Array.isArray(graph.upstream_ids) ||
    !graph.upstream_ids.every(id) ||
    graph.upstream_ids.includes(value.schedule_id) ||
    (graph.role === "anchor" ? graph.anchor_id !== value.schedule_id || graph.upstream_ids.length > 0
      : graph.anchor_id === value.schedule_id) ||
    (graph.reason !== null && typeof graph.reason !== "string") ||
    (graph.reason_label !== null && typeof graph.reason_label !== "string")
  ))
    throw new ProtocolError("The routine graph link is incomplete.");
  const progress = value.starter_progress;
  if (progress !== undefined && (
    !record(progress) ||
    !isStarterProgressState(progress.state) ||
    (progress.execution_id !== null && !id(progress.execution_id)) ||
    (progress.state === "verified"
      ? !id(progress.execution_id) || !id(progress.changed_positions)
      : progress.changed_positions !== null)
  ))
    throw new ProtocolError("The scheduled result is incomplete.");
  return {
    ...value,
    state,
    state_label: stateLabels[state],
  } as unknown as RoutineRow;
}
export function parseRoutines(value: unknown): RoutinesContext {
  if (
    !record(value) ||
    value.success !== true ||
    !Array.isArray(value.routines) ||
    !Array.isArray(value.playlists)
  )
    throw new ProtocolError("The routines response is incomplete.");
  const rows = value.routines.map(normalizeRow);
  if (new Set(rows.map((row) => row.schedule_id)).size !== rows.length)
    throw new ProtocolError("Routine identities are duplicated.");
  return { ...value, routines: rows } as RoutinesContext;
}
export interface SetupContext {
  version: 1;
  target: PlaylistRef;
  sources: {
    id: number;
    type: string;
    playlist_id: string | null;
    search_query: string | null;
    name: string;
    raid_count: number;
  }[];
  routine_only_sources: { playlist_id: string; routine_ids: number[] }[];
  collection: {
    playlist_id: string;
    name: string;
    drip_count: number;
    drip_enabled: boolean;
  } | null;
  archive: {
    playlist_id: string;
    name: string;
    auto_archive_on_remove: boolean;
  } | null;
  routines: {
    id: number;
    operation: string;
    is_enabled: boolean;
    timing_text: string;
  }[];
  limits: { raid_count: CountRange; drip_count: CountRange };
  configuration_revision: string;
  section_digests: Record<
    "sources" | "collection" | "archive" | "routines",
    string
  >;
  state_digest: string;
}
export interface GuidedContext {
  success: true;
  target: PlaylistRef;
  prerequisites: SetupContext;
  dependency_revision: string;
  routines: RoutineRow[];
  algorithms: Algorithm[];
  capabilities: Partial<
    Record<JobType, { available: boolean; reason: string | null }>
  >;
  requested_schedule_id: number | null;
  origin: "playlist" | "routines";
}
export interface RoutineDraft {
  job_type: JobType;
  algorithm_name: string | null;
  algorithm_params: JsonRecord;
  timing: JsonRecord;
}
export interface ReviewRequest {
  request_key: string;
  definition: Record<string, unknown>;
  schedule_id?: number | null;
  expected_revision?: string | null;
  desired_enabled?: boolean;
  create_another: boolean;
  rebind_target?: boolean;
}
export interface RoutineReview {
  success: true;
  definition: RoutineDefinition;
  intent: JsonRecord;
  dependency_revision: string;
  schedule_revision: string | null;
  candidate_schedule_ids: number[];
  warnings: string[];
  resource_scope: JsonRecord;
}
export interface ActivationReply {
  success: true;
  accepted: true;
  replayed: boolean;
  schedule_id: number;
  accepted_at: string;
  dependency_revision: string;
  state: StateCode;
  schedule: RoutineRow["schedule"] | null;
  schedule_revision?: string;
  registration?: RoutineRow["registration"];
}
export type SetupChange = {
  op: string;
  [key: string]: string | number | boolean;
};
export interface SetupReview {
  success: true;
  configuration_revision: string;
  changes: unknown[];
  affected_routines: unknown[];
  unaffected_routines: unknown[];
  notes: string[];
  expected_state_digest: string;
  acknowledgment: JsonRecord;
}
export interface RunReview {
  localDeadline?: number;
  run_once?: SavedRunReview;
  review_binding: { scope: string };
  resources: {
    resource: string;
    resource_name: string | null;
    role: string;
    access: string;
    domain: string;
  }[];
  [name: string]: unknown;
}

export function matchesReviewedShuffle(review: RunReview, scheduleId: number, target: string): boolean {
  return review.kind === "schedule" &&
    record(review.schedule) &&
    review.schedule.id === scheduleId &&
    review.schedule.job_type === "shuffle" &&
    record(review.target) &&
    review.target.id === target;
}

export function parseSetup(value: unknown): SetupContext {
  if (
    !record(value) ||
    value.version !== 1 ||
    !record(value.target) ||
    typeof value.target.id !== "string" ||
    typeof value.target.name !== "string" ||
    !Array.isArray(value.sources) ||
    !Array.isArray(value.routines) ||
    !Array.isArray(value.routine_only_sources) ||
    !record(value.limits) ||
    !countRange(value.limits.raid_count) ||
    !countRange(value.limits.drip_count) ||
    !digest(value.configuration_revision) ||
    !record(value.section_digests) ||
    !["sources", "collection", "archive", "routines"].every((name) =>
      digest((value.section_digests as Record<string, unknown>)[name]),
    )
  )
    throw new ProtocolError("The playlist settings response is incomplete.");
  return structuredClone(value) as unknown as SetupContext;
}
// The min and max of the setup pages' count inputs, from the context's limits.
export const countInputs = ({ limits }: SetupContext) => ({
  source: { min: limits.raid_count[0], max: limits.raid_count[1] },
  drip: { min: limits.drip_count[0], max: limits.drip_count[1] },
});
export function parseGuided(value: unknown): GuidedContext {
  if (
    !record(value) ||
    value.success !== true ||
    !record(value.target) ||
    !digest(value.dependency_revision) ||
    !Array.isArray(value.routines) ||
    !Array.isArray(value.algorithms) ||
    !record(value.capabilities)
  )
    throw new ProtocolError("The routine setup response is incomplete.");
  return {
    ...value,
    prerequisites: parseSetup(value.prerequisites),
    routines: value.routines.map(normalizeRow),
  } as unknown as GuidedContext;
}
export function activationBody(request: ReviewRequest, review: RoutineReview) {
  if (
    !record(review.definition) ||
    !record(review.intent) ||
    !digest(review.dependency_revision) ||
    review.schedule_revision !== (request.expected_revision ?? null)
  )
    throw new ProtocolError("The review no longer matches this exact routine.");
  if (
    !request.schedule_id &&
    !request.create_another &&
    review.candidate_schedule_ids.length
  )
    throw new ProtocolError(
      "Choose an exact routine or Create another routine, then review again.",
    );
  return {
    ...structuredClone(request),
    definition: structuredClone(review.definition),
    intent: structuredClone(review.intent),
    dependency_revision: review.dependency_revision,
  };
}
function subject(change: SetupChange) {
  if (
    ["link_collection", "replace_collection", "unlink_collection"].includes(
      change.op,
    )
  )
    return "collection";
  if (["pair_archive", "replace_archive", "unpair_archive"].includes(change.op))
    return "archive";
  if (change.op === "set_drip") return "drip";
  if (change.op === "set_auto_archive") return "auto-archive";
  if (change.op === "add_playlist_source")
    return `playlist:${change.playlist_id}`;
  if (change.op === "add_search_source") return `search:${change.search_query}`;
  return `source:${change.source_id ?? change.playlist_id}`;
}
export function stageChange(changes: SetupChange[], change: SetupChange) {
  const previous = changes.find((item) => subject(item) === subject(change));
  return [
    ...changes.filter((item) => subject(item) !== subject(change)),
    change.op === "set_drip" ? { ...previous, ...change } : change,
  ];
}
export const newRoutineDraft = (): RoutineDraft => ({
  job_type: "shuffle",
  algorithm_name: "BasicShuffle",
  algorithm_params: {},
  timing: { kind: "interval", interval: "daily", timezone: deviceTimeZone() },
});
/** The timing with the usual values for another kind. The time zone stays the one it had. */
export function changeTimingKind({ timezone, effective_timezone }: JsonRecord, kind: string): JsonRecord {
  const zone = [timezone, effective_timezone].find((value) => typeof value === "string" && value.trim());
  return {
    kind,
    interval: "daily",
    time: "09:00",
    weekday: "mon",
    expression: "0 9 * * *",
    timezone: zone ?? deviceTimeZone(),
  };
}
export function draftFromRow(row: RoutineRow): RoutineDraft {
  return {
    job_type: row.definition.job_type,
    algorithm_name: row.definition.algorithm_name,
    algorithm_params: structuredClone(row.definition.algorithm_params),
    timing: structuredClone(row.timing) as unknown as JsonRecord,
  };
}
export interface Continuation {
  v: 1;
  ownerId: string;
  targetId: string;
  scheduleId: number | null;
  revision: string | null;
  origin: "playlist" | "routines";
  draft: RoutineDraft;
  timingDirty?: boolean;
  expiresAt: number;
}
export function makeContinuation(
  ownerId: string,
  targetId: string,
  scheduleId: number | null,
  revision: string | null,
  origin: "playlist" | "routines",
  draft: RoutineDraft,
  now = Date.now(),
): Continuation {
  return {
    v: 1,
    ownerId,
    targetId,
    scheduleId,
    revision,
    origin,
    draft: structuredClone(draft),
    expiresAt: now + 1800000,
  };
}
export function readContinuation(
  raw: string | null,
  owner: string,
  target: string,
  now = Date.now(),
): Continuation | null {
  try {
    if (!raw || raw.length > 8192) return null;
    const value: unknown = JSON.parse(raw);
    if (
      !record(value) ||
      value.v !== 1 ||
      value.ownerId !== owner ||
      value.targetId !== target ||
      !["playlist", "routines"].includes(String(value.origin)) ||
      typeof value.expiresAt !== "number" ||
      value.expiresAt <= now ||
      value.expiresAt > now + 1800000 ||
      !(
        (value.scheduleId === null && value.revision === null) ||
        (id(value.scheduleId) && digest(value.revision))
      ) ||
      !record(value.draft) ||
      !Object.hasOwn(labels, String(value.draft.job_type)) ||
      !record(value.draft.algorithm_params) ||
      !record(value.draft.timing) ||
      (value.timingDirty !== undefined && typeof value.timingDirty !== "boolean") ||
      Object.keys(value).some(
        (key) =>
          ![
            "v",
            "ownerId",
            "targetId",
            "scheduleId",
            "revision",
            "origin",
            "draft",
            "timingDirty",
            "expiresAt",
          ].includes(key),
      )
    )
      return null;
    return value as unknown as Continuation;
  } catch {
    return null;
  }
}
export function parseHistory(value: unknown): RoutineHistoryEntry[] {
  if (!record(value) || value.success !== true || !Array.isArray(value.history))
    throw new ProtocolError("This routine history could not be loaded.");
  return value.history.map((row) => {
    if (
      !record(row) ||
      !id(row.id) ||
      !record(row.result_detail) ||
      (row.operation_available !== undefined && typeof row.operation_available !== "boolean") ||
      (row.scheduled_skip !== undefined &&
        (!record(row.scheduled_skip) || typeof row.scheduled_skip.reason !== "string" ||
          typeof row.scheduled_skip.scheduled_for !== "string")) ||
      (row.held_playlist_id !== undefined && typeof row.held_playlist_id !== "string") ||
      typeof row.result_detail.detail_status !== "string"
    )
      throw new ProtocolError("This run detail is incomplete.");
    return row as unknown as RoutineHistoryEntry;
  });
}

export function listDeepLink(search: string, hash: string): number | null {
  const query = new URLSearchParams(search);
  const raw = query.get("routine_id") ?? /^#routine-([0-9]+)$/u.exec(hash)?.[1];
  if (raw === null || raw === undefined) return null;
  if (!/^[0-9]{1,18}$/u.test(raw) || !id(Number(raw)))
    throw new TypeError("This exact routine link is unavailable.");
  return Number(raw);
}
export function safeAvailableDetail(value: unknown, executionId: number) {
  if (
    !record(value) ||
    value.detail_status !== "available" ||
    value.version !== 1 ||
    value.execution_id !== executionId ||
    !Array.isArray(value.steps) ||
    !value.steps.length ||
    value.steps.length > 4 ||
    !value.steps.every(
      (step) =>
        record(step) &&
        typeof step.step === "string" &&
        typeof step.status === "string" &&
        Array.isArray(step.resources) &&
        step.resources.every(
          (fact) => record(fact) && typeof fact.status === "string",
        ) &&
        Array.isArray(step.bookkeeping) &&
        step.bookkeeping.every(
          (fact) =>
            record(fact) &&
            typeof fact.kind === "string" &&
            typeof fact.status === "string",
        ) &&
        (step.counts === undefined || record(step.counts)) &&
        (step.unread_sources === undefined || Array.isArray(step.unread_sources)) &&
        (step.missing_snapshot === undefined || typeof step.missing_snapshot === "string"),
    )
  )
    return null;
  return value as unknown as import("../../api/contracts.ts").AvailableExecutionDetail;
}
