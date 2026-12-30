import type { Operation, PlaylistRef } from "../../../api/contracts.ts";
import type {
  DeepReadonly,
  Occurrence,
  SourceStagingSnapshot,
} from "./types.ts";

export type ObservedSource = DeepReadonly<PlaylistRef & {
  snapshot_id: string;
  baseline_track_uris: string[];
}>;
export type SourceContext = DeepReadonly<{
  target: PlaylistRef;
  raid: ObservedSource | null;
  archive: ObservedSource | null;
}>;
// Only unsent decisions affected by adding or releasing Inbox finds. Never
// capture a live listing, setting, retained operation or receipt in history.
export interface InboxStage {
  readonly stagedPending: Extract<SourceStagingSnapshot, { kind: "raid_promotion" }>["pending_rows"];
  readonly pendingSource: DeepReadonly<PlaylistRef> | null;
  readonly archiveQueue: readonly string[];
  readonly archiveSource: DeepReadonly<PlaylistRef> | null;
}
interface InboxEditState {
  readonly before: readonly Occurrence[];
  readonly after: readonly Occurrence[];
  readonly previous: InboxStage;
  readonly next: InboxStage;
  readonly linkId: number | null;
  readonly collectionId: string | null;
  readonly archiveId: string | null;
}
export type InboxEdit = InboxEditState & (
  | { readonly kind: "Inbox group" }
  | {
      readonly kind: "Inbox release";
      readonly findId: number;
      readonly observedUri: string | null;
    }
);
export interface PreparedInbox {
  readonly staging: readonly SourceStagingSnapshot[];
  /** All validation and allocation is complete. Install is one assignment. */
  install(): void;
  notify(): void;
}
/** The Inbox and Archive staging that one draft edit changed. */
export interface SourceStep {
  /** Check the current staging and sources without changing them. */
  prepare(undo: boolean): PreparedInbox | { readonly refused: string };
}
export interface SourceRemovalReview {
  readonly snapshot_id: string;
  readonly track_uris: readonly string[];
}
export interface SourcePrepareInput {
  readonly actor: string;
  readonly target: DeepReadonly<PlaylistRef>;
  readonly reviewId: number;
  readonly draftRevision: number;
  readonly configRevision: number;
  readonly lockRevision: number;
  readonly sourceRevision: number;
  readonly baseline: readonly string[];
  readonly desired: readonly string[];
  readonly staging: readonly SourceStagingSnapshot[];
  /** Fresh authoritative identities read by core, never mutable panel selection. */
  readonly sourceContext: SourceContext;
}
interface SourceTaskBase {
  readonly id: string;
  readonly key: string;
  readonly label: string;
  readonly source: DeepReadonly<PlaylistRef> | null;
  readonly dependsOn: readonly string[];
  readonly selectedCount: number;
}
interface SourceTaskBody {
  readonly source_playlist_id: string | null;
  readonly target_track_uris: readonly string[];
}
export type SourceReviewedTask = DeepReadonly<
  SourceTaskBase &
    (
      | {
          kind: "raid_promotion";
          body: SourceTaskBody & {
            track_ids: readonly number[];
            source_review: SourceRemovalReview | null;
          };
        }
      | {
          kind: "archive_restore";
          body: SourceTaskBody & {
            source_playlist_id: string;
            track_uris: readonly string[];
            source_review: SourceRemovalReview;
          };
        }
      | {
          kind: "archive_append";
          body: SourceTaskBody & {
            source_playlist_id: string;
            track_uris: readonly string[];
            baseline_track_uris: readonly string[];
          };
        }
    )
>;
export interface SourceReviewedWork {
  readonly tasks: readonly SourceReviewedTask[];
}
/** Detached proof for only the exact original target write and reviewed source work.
 * The explicit Save review authorizes the initial frozen chain once. This synchronous
 * hook performs no HTTP itself; the coordinator may schedule that authorized chain.
 * Failure/ambiguity needs explicit Finish/review, never an automatic retry/new key.
 */
export interface SourceTargetConfirmation {
  /** Present after opening a persisted receipt. Never auto-run a recovered step. */
  readonly recovered?: boolean;
  readonly actor: string;
  readonly target: DeepReadonly<PlaylistRef>;
  readonly reviewId: number;
  readonly operationId: number;
  readonly key: string;
  readonly savedTrackUris: readonly string[];
  readonly sourceReview: SourceReviewedWork;
  readonly staging: readonly SourceStagingSnapshot[];
  readonly sourceRevision: number;
}
/** An earlier save whose unfinished steps are over. There is nothing left to run, only to list. */
export interface RefusedSource {
  readonly operationId: number;
  readonly tasks: SourceReviewedWork["tasks"];
  readonly children: readonly { readonly key: string; readonly operation: Operation }[];
}
export interface SourceRetainedWork {
  readonly id: string;
  /** Original Workshop save, absent for standalone actions. */
  readonly targetOperationId?: number;
  readonly waitingForRemoval?: boolean;
  readonly summary?: string;
  /** False once the step is over: it stays listed, but no later save has to wait for it. */
  readonly open?: boolean;
  /** Presentation only: this never selects an endpoint or permission. */
  readonly kind: string;
  readonly label: string;
  readonly source: DeepReadonly<PlaylistRef> | null;
  readonly operationId: number | null;
  readonly status:
    | "ready"
    | "submitting"
    | "unknown"
    | "accepted"
    | "refused"
    | "failed"
    | "complete";
}
export interface RemovalChoice {
  readonly archiveName: string;
  readonly automatic: boolean;
  readonly eligible: boolean;
  readonly detail: string;
}
export interface GroupRemovalChoice {
  readonly resetDates?: number;
  readonly archiveName: string;
  readonly automatic: boolean;
  readonly archiveKeys: readonly string[];
  readonly released: readonly number[];
  readonly noLongerAdded: readonly number[];
  readonly canceledReturns: number;
}
export type GroupRemovalPrompt = (choice: GroupRemovalChoice) => Promise<RemovalAnswer>;
export type RemovalAnswer = "archive" | "remove" | null;
export type RemovalPrompt = (choice: RemovalChoice) => Promise<RemovalAnswer>;

/** Only successful manual removal/append emits these events. Named draft loads,
 * reorder/preview, reset and adopting a current observation never imply archival.
 */
export type ManualDraftMutation = DeepReadonly<
  {
    beforeRevision: number;
    afterRevision: number;
  } & (
    | {
        kind: "remove";
        archive: boolean;
        occurrence: Occurrence;
        beforeCount: number;
        afterCount: number;
        baselineCount: number;
      }
    | {
        kind: "append";
        occurrences: readonly Occurrence[];
        afterCounts: Readonly<Record<string, number>>;
        baselineCounts: Readonly<Record<string, number>>;
        origin: string;
      }
  )
>;
