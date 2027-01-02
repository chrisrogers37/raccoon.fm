import type { CommitPreflight } from "./save-plan.ts";
import type {
  SourcePrepareInput,
  SourceReviewedWork,
  SourceTargetConfirmation,
  SourceRetainedWork,
  RefusedSource,
  ManualDraftMutation,
  RemovalPrompt,
  GroupRemovalPrompt,
  InboxEdit,
  PreparedInbox,
  SourceStep,
} from "./source-types.ts";
import type { DraftEdit } from "./draft-history.ts";
import type {
  JsonRecord,
  Operation,
  PlaylistRef,
  WorkshopContext,
  WorkshopTrack,
} from "../../../api/contracts.ts";
export type DeepReadonly<T> = T extends readonly (infer E)[]
  ? readonly DeepReadonly<E>[]
  : T extends object
    ? { readonly [K in keyof T]: DeepReadonly<T[K]> }
    : T;
export interface Occurrence {
  /** Order-only storage cannot prove the original added date, album or full artist list. */
  readonly restoredAddition?: true;
  readonly exactPrimary?: true;
  readonly key: string;
  readonly uri: string;
  /** A flattened Inbox display label cannot prove primary artist boundaries. */
  readonly track: DeepReadonly<WorkshopTrack> & { readonly ambiguousPrimary?: true };
}
export type SourceStagingSnapshot =
  | {
      readonly kind: "raid_promotion";
      readonly source_playlist_id: string | null;
      readonly pending_rows: readonly {
        readonly id: number;
        readonly track_uri: string;
        readonly draft_occurrence_key?: string;
      }[];
    }
  | {
      readonly kind: "archive_append";
      readonly source_playlist_id: string;
      readonly track_uris: readonly string[];
      readonly baseline_track_uris: readonly string[];
    }
  | {
      readonly kind: "archive_restore";
      readonly source_playlist_id: string;
      readonly track_uris: readonly string[];
    };
export interface SourceCoordinator {
  snapshot(): readonly SourceStagingSnapshot[];
  /** Return uncommitted staging; this must never discard saved/uncertain effects. */
  discard(): void;
  subscribe(invalidate: () => void): () => void;
  prepareReview?(
    input: SourcePrepareInput,
  ): SourceReviewedWork | Promise<SourceReviewedWork>;
  targetConfirmed?(proof: SourceTargetConfirmation): void;
  retainedWork?(): readonly SourceRetainedWork[];
  listRefused?(saves: readonly RefusedSource[]): void;
  manualDraftMutation?(event: ManualDraftMutation): void;
  /** Both removals call `checking` once nothing is left to ask and the last check begins. */
  requestGroupRemoval?(
    keys: ReadonlySet<string>,
    ask: GroupRemovalPrompt,
    checking: () => void,
    apply: (stage: PreparedInbox, archiveCount: number) => boolean,
  ): Promise<boolean>;
  requestRemoval?(
    key: string,
    ask: RemovalPrompt,
    checking: () => void,
    apply: (archive: boolean) => boolean,
  ): Promise<boolean>;
  /** Start one draft edit. Call the result after it settles; null means staging did not change. */
  beginStep?(): () => SourceStep | null;
  prepareInbox?(edit: InboxEdit, undo: boolean): PreparedInbox | null;
}
export type PermissionGroup =
  | "draft"
  | "preview"
  | "locks"
  | "review"
  | "save"
  | "history"
  | "snapshot"
  | "snapshot-read"
  | "snapshot-create"
  | "snapshot-delete"
  | "metadata"
  | "collect"
  | "routine"
  | "pause";
export interface Permission {
  allowed: boolean;
  reason: string;
}
export interface ResourceClaim {
  readonly owner: string;
  readonly resource: string;
  readonly access: "read" | "write";
  readonly reason: string;
}
export interface PreviewInput {
  readonly previewGeneration: number;
  readonly draftRevision: number;
  readonly lockRevision: number;
  /** Occurrence keys of the draft rows, in the order previewed. */
  readonly keys: readonly string[];
  readonly track_uris: readonly string[];
  readonly locked_positions: Readonly<Record<number, string>>;
}
export interface OrderSummary {
  added_count: number;
  removed_count: number;
  order_changed: boolean;
}
export type CommitMode = "unchanged" | "move" | "add" | "remove" | "replace";
export interface CommitBody {
  readonly baseline_track_uris: readonly string[];
  readonly track_uris: readonly string[];
  /** Per saved slot, the baseline index of its row (null when added); lets pins follow their own row. */
  readonly sources?: readonly (number | null)[];
  /** Dates of the exact baseline rows that were reviewed. */
  readonly baseline_added_at?: readonly (string | null)[];
  readonly baseline_snapshot_id?: string;
  readonly reviewed_mode?: CommitMode;
}
export interface ReviewBinding {
  version: 1;
  scope: string;
  before_order: string | null;
  history: string | null;
}
export interface SnapshotRestoreReview {
  version: 1;
  kind: "snapshot_restore";
  label: string;
  target: PlaylistRef;
  snapshot: { id: number; created_at: string };
  resources: {
    resource: string;
    resource_name: string;
    role: "target";
    domain: "spotify";
    access: "write";
    mutation_type: "track_order" | "track_membership";
    field: null;
  }[];
  steps: JsonRecord[];
  required_bookkeeping: string[];
  review_binding: ReviewBinding;
  current: { track_count: number; track_uris: string[]; loaded_at: string };
  action: {
    snapshot_id: number;
    desired_track_uris: string[];
    summary: OrderSummary;
  };
}
export interface VisibilityReview {
  version: 1;
  kind: "privacy";
  label: string;
  target: PlaylistRef;
  resources: {
    resource: string;
    resource_name: string;
    role: "target";
    domain: "spotify";
    access: "write";
    mutation_type: "track_order" | "track_membership" | "metadata";
    field: "public" | null;
  }[];
  required_bookkeeping: string[];
  review_binding: ReviewBinding;
  current: { public: boolean; loaded_at: string };
  action: { public: boolean };
}
export type ReviewedAction = DeepReadonly<
  {
    id: number;
    revision: number;
    configRevision: number;
    lockRevision: number;
    sourceRevision: number;
    key: string;
    target: PlaylistRef;
    baseline: Occurrence[];
    desired: Occurrence[];
    staging: SourceStagingSnapshot[];
    summary: OrderSummary;
  } & (
    | { kind: "commit"; body: CommitBody; preflight: CommitPreflight; sourceReview: SourceReviewedWork }
    | {
        kind: "snapshot_restore";
        snapshotId: number;
        context: SnapshotRestoreReview;
      }
    | { kind: "privacy"; public: boolean; context: VisibilityReview }
  )
>;
export interface CurrentObservation {
  readonly id: number;
  readonly track_uris: readonly string[];
  readonly tracks: readonly DeepReadonly<WorkshopTrack>[];
  readonly snapshot_id?: string;
  readonly loaded_at: string;
  readonly representable: true;
  readonly recovery_blocked?: boolean;
}
export interface TargetResult {
  target_status:
    "saved" | "already_applied" | "not_written" | "partial" | "unknown";
  message: string;
  error_code: string | null;
  requires_refresh: boolean;
  confirmed_batches: number;
  total_batches: number;
  retryable: boolean;
  saved_track_uris?: string[];
  /** Undefined for a URI-only receipt, null when observed rows contradict it. */
  saved_tracks?: CurrentObservation["tracks"] | null;
  snapshot_id?: string;
  playlist_state?: JsonRecord;
  /** Keep all rich worker facts, including target effects when history fails. */
  facts: JsonRecord;
}
export interface Receipt {
  /** Proved child plus fresh parent resolution; original result facts stay intact. */
  readonly restoredBy?: number;
  readonly holdAcknowledged?: boolean;
  readonly review: ReviewedAction;
  readonly status:
    "submitting" | "unknown" | "accepted" | "settled" | "refused";
  readonly operationId: number | null;
  readonly busyId: number | null;
  readonly operation: Operation | null;
  readonly result: TargetResult | null;
  readonly message: string;
  readonly retryUntil: number;
}
export interface DraftTrackLabel {
  primary_exact?: true;
  name: string;
  artists: string[];
}
export interface DraftOccurrenceMap {
  version: 1;
  baseline_count: number;
  fingerprint: string;
  snapshot_id: string | null;
  sources: (number | null)[];
  additions?: Record<string, DraftTrackLabel>;
}
export interface NamedDraft {
  occurrence_map?: DraftOccurrenceMap | null;
  mapUnavailable?: "version" | "references";
  draft_write_id?: string;
  revision: string;
  id: number;
  playlist_id: string;
  session_name: string;
  track_uris: string[];
  track_count: number;
  created_at: string | null;
  updated_at: string | null;
}
export type NamedDraftWrite =
  | {
      kind: "create";
      writeId: string;
      name: string;
      order: string[];
      map: DraftOccurrenceMap;
    }
  | {
      kind: "update";
      writeId: string;
      id: number;
      revision: string;
      name: string;
      order: string[];
      map: DraftOccurrenceMap;
    }
  | { kind: "delete"; writeId: string; id: number; revision: string };
export type ToolId =
  | "algorithms"
  | "overview"
  | "locks"
  | "catalog"
  | "external"
  | "snapshots"
  | "details"
  | "sources"
  | "archive"
  | "routines";
export interface TrackSelection {
  readonly keys: readonly string[];
  readonly anchor: string | null;
  readonly active: string | null;
}
/** The replayable edits in this draft, oldest first. */
export interface DraftEditSummary {
  readonly labels: readonly string[];
  /** Edits from this index onward are undone. */
  readonly applied: number;
  readonly fromSaved: boolean;
}
export interface WorkshopState {
  readonly selection: TrackSelection | null;
  readonly orderUndo: { readonly kind: DraftEdit["kind"] } | null;
  readonly orderRedo: { readonly kind: DraftEdit["kind"] } | null;
  readonly editHistory: DraftEditSummary;
  readonly phase: "idle" | "loading" | "ready" | "error";
  readonly context: WorkshopContext | null;
  readonly error: Error | null;
  readonly baseline: readonly Occurrence[];
  readonly baselineSnapshotId: string | undefined;
  readonly working: readonly Occurrence[];
  readonly revision: number;
  readonly configRevision: number;
  readonly lockRevision: number;
  readonly sourceRevision: number;
  readonly locks: Readonly<Record<string, boolean>>;
  readonly staging: readonly SourceStagingSnapshot[];
  readonly claims: readonly ResourceClaim[];
  /** How many tracks are being removed: confirmed, still in the draft, and waiting for the last check. */
  readonly removing: number;
  readonly retainedSourceWork: readonly SourceRetainedWork[];
  readonly sourceHandoff: SourceTargetConfirmation | null;
  readonly sourceError: string;
  readonly reviewing: boolean;
  readonly review: ReviewedAction | null;
  readonly receipt: Receipt | null;
  readonly observation: CurrentObservation | null;
  readonly checking: boolean;
  readonly notice: string;
  readonly retryUntil: number;
  readonly drafts: readonly NamedDraft[];
  readonly draftsLoaded: boolean;
  readonly draftsBusy: boolean;
  readonly draftsUnknown: boolean;
  readonly draftsError: string;
}
