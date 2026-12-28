import type {
  JsonRecord,
  Operation,
  WorkshopTrack,
  RoutineRow,
  JobExecution,
  JobType,
} from "../../../api/contracts.ts";
import type { SourceStagingSnapshot } from "../core/types.ts";
import type { CountRange } from "../../../api/guards.ts";
export interface PendingTrack {
  id: number;
  target_playlist_id: string;
  track_uri: string;
  track_name: string;
  track_artists: string | null;
  track_artist_names?: readonly string[] | null;
  track_album: string | null;
  track_image_url: string | null;
  track_duration_ms: number | null;
  source_playlist_id: string | null;
  source_name: string | null;
  status: "pending" | "promoted" | "dismissed";
  created_at: string | null;
  resolved_at: string | null;
}
export interface UpstreamSource {
  id: number;
  target_playlist_id: string;
  source_type: string;
  source_playlist_id: string | null;
  source_name: string | null;
  source_url: string | null;
  search_query: string | null;
  raid_count: number;
  last_track_count: number | null;
  last_resolve_status: string | null;
}
export interface RaidLink {
  id: number;
  target_playlist_id: string;
  raid_playlist_id: string;
  raid_playlist_name: string | null;
  drip_count: number;
  drip_enabled: boolean;
}
export type ArchivedTrack = WorkshopTrack & { archive_position?: number };
export interface ArchiveReturnReview {
  archiveId: string;
  previewRef: string;
  key: string;
  positions: number[];
  removed: number;
  pins: number;
  tracksAdded: number;
  totalAfter: number;
  archiveAfter: number;
}
export interface ArchivePair {
  id: number;
  production_playlist_id: string;
  archive_playlist_id: string;
  archive_playlist_name: string | null;
  auto_archive_on_remove: boolean;
}
export const LINKED_CHANGES = ["settings", "unwatch", "count", "off", "on", "stop"] as const;
export type LinkedChange = (typeof LINKED_CHANGES)[number];
export interface RaidStatus {
  sources: UpstreamSource[];
  raid_link: RaidLink | null;
  // The routine that unwatching the only source also deletes.
  last_source_routine: {
    id: number;
    job_type: JobType;
    // What becomes of the routines linked with it. Null without any.
    others?: "continue" | "changed" | "unusable" | "no_source" | null;
  } | null;
  // What each kind of change does to linked routines, in the server's words. Null without any.
  linked_routines: Record<LinkedChange, string> | null;
  source_count: number;
  max_sources: number;
  raid_count_range: CountRange;
  drip_count_range: CountRange;
}
export interface PlaylistChoice {
  id: string;
  name: string;
  image_url: string | null;
  total_tracks: number | null;
}
export type { SourceContext } from "../core/source-types.ts";
export type SourceTask = import("../core/source-types.ts").SourceReviewedTask;
export type SourceWork = import("../core/source-types.ts").SourceReviewedWork;
export type TaskKind = SourceTask["kind"];
export interface SourceResult {
  status: "complete" | "not_required" | "failed" | "unknown";
  retryable: boolean;
  message: string;
  facts: JsonRecord;
}
export type ActionPhase =
  | "ready"
  | "submitting"
  | "unknown"
  | "accepted"
  | "failed"
  | "complete"
  | "refused";
export interface QueuedAction {
  id: string;
  key: string;
  label: string;
  kind: string;
  path: string;
  body: JsonRecord;
  resources: readonly {
    resource: string;
    access: "read" | "write";
  }[];
  phase: ActionPhase;
  operationId: number | null;
  blockingOperationId: number | null;
  operation: Operation | null;
  error: string;
  retryUntil: number;
  result: JsonRecord | null;
  requestedIds: readonly number[];
  declaredSteps: readonly string[];
  archiveReturn?: ArchiveReturnReview;
}
export interface RetainedTask {
  task: SourceTask;
  targetOperationId: number;
  phase: ActionPhase;
  result: SourceResult | null;
  inspection: SourceResult | null;
  /** Its playlist or source is no longer as reviewed, so trying it again cannot succeed. */
  superseded?: boolean;
}
export interface ReadState<T> {
  phase: "idle" | "loading" | "ready" | "error";
  value: T;
  error: string;
  retryUntil: number;
}
export type StagedPendingRow = Extract<
  SourceStagingSnapshot,
  { kind: "raid_promotion" }
>["pending_rows"][number];

export type PendingIdentity = Pick<PendingTrack, "id" | "track_uri">;
export interface DismissalReview {
  readonly rows: readonly PendingTrack[];
  readonly selection: readonly PendingIdentity[];
  readonly shown: SourceState;
  readonly destination: { id: string; name: string };
  readonly collection: string | null;
}
export interface SelectionReview {
  readonly rows: readonly PendingTrack[];
  readonly additions: readonly PendingTrack[];
  readonly collection: SourceState["pendingSource"];
  readonly destination: { id: string; name: string };
  readonly linkId: number | null;
  readonly selectionRevision: number;
  readonly revision: number;
  readonly lockRevision: number;
  readonly configRevision: number;
  readonly sourceRevision: number;
}

export interface SourceState {
  pair: ReadState<ArchivePair | null>;
  status: ReadState<RaidStatus | null>;
  pending: ReadState<PendingTrack[]>;
  pendingSelection: readonly PendingIdentity[] | null;
  selectionRevision: number;
  missingPending: readonly number[];
  archive: ReadState<{
    tracks: ArchivedTrack[];
    total: number;
  }>;
  owned: ReadState<PlaylistChoice[]>;
  stagedPending: readonly StagedPendingRow[];
  stagedRestore: readonly WorkshopTrack[];
  archiveQueue: readonly string[];
  pendingSource: {
    id: string;
    name: string;
  } | null;
  archiveSource: {
    id: string;
    name: string;
  } | null;
  retained: readonly RetainedTask[];
  actions: readonly QueuedAction[];
  url: string;
  dripInput: string;
  sourceCountInputs: Record<number, string>;
  selectedCollection: string;
  selectedArchive: string;
  message: string;
  error: string;
  busy: boolean;
  retryUntil: number;
  configurationUnknown: boolean;
  routines: ReadState<RoutineRow[]>;
  latest: Record<number, JobExecution | null>;
  histories: Record<number, ReadState<JobExecution[]>>;
  runReview: {
    id: string;
    label: string;
    context: JsonRecord;
    revision: number;
    configRevision: number;
    sourceRevision: number;
    actionId: string | null;
    kind: string;
    scheduleId: number | null;
  } | null;
}
export type Staging = readonly SourceStagingSnapshot[];
