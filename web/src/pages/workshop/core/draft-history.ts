import type { DraftEditSummary, Occurrence, TrackSelection } from "./types.ts";
import type { InboxEdit, SourceStep } from "./source-types.ts";

const limit = 20;
type Rows = readonly Occurrence[];
type LocalEdit = {
  readonly kind: "move" | "shuffle" | "remove" | "add";
  readonly label: string;
  readonly before: Rows;
  readonly after: Rows;
  readonly beforeSelection: TrackSelection | null;
  readonly afterSelection: TrackSelection | null;
  /** Present when this edit also changed Inbox or Archive staging. */
  readonly sources?: SourceStep;
};
export type DraftEdit = LocalEdit | InboxEdit;

export interface DraftHistory {
  readonly edits: readonly DraftEdit[];
  readonly cursor: number;
  /** The first edit started from the playlist as Spotify last confirmed it. */
  readonly fromSaved: boolean;
}

export const emptyHistory: DraftHistory = { edits: [], cursor: 0, fromSaved: false };

// A failed subscriber cannot roll back an installed edit or deprive the
// other view of its notification.
export function notifyInboxListeners(listeners: Set<() => void>, label = "Inbox") {
  for (const notify of listeners) {
    try {
      notify();
    } catch (error) {
      console.error(`Workshop ${label} subscriber failed`, error);
    }
  }
}

export function recordEdit(history: DraftHistory, edit: DraftEdit, clean = false): DraftHistory {
  const evicted = Math.max(0, history.cursor - limit + 1);
  const edits = [...history.edits.slice(evicted, history.cursor), edit];
  return {
    edits,
    cursor: edits.length,
    fromSaved: history.edits.length ? history.fromSaved && !evicted : clean,
  };
}

export const undoEntry = (history: DraftHistory) => history.edits[history.cursor - 1];

export const redoEntry = (history: DraftHistory) => history.edits[history.cursor];

const names: Partial<Record<DraftEdit["kind"], string>> = {
  remove: "removal",
  add: "addition",
};
/** The noun that follows Undo or Redo. */
export const editName = (kind: DraftEdit["kind"]) => names[kind] ?? kind;

export const trackCount = (count: number) => `${count} ${count === 1 ? "track" : "tracks"}`;

function editLabel(edit: DraftEdit) {
  if ("label" in edit) return edit.label;
  if (edit.kind === "Inbox release") return "Kept a song and released its Inbox find";
  const finds = edit.next.stagedPending.length - edit.previous.stagedPending.length;
  return `Added ${finds} ${finds === 1 ? "find" : "finds"} from the Inbox`;
}

export const summarizeHistory = ({ edits, cursor, fromSaved }: DraftHistory): DraftEditSummary => ({
  labels: edits.map(editLabel),
  applied: cursor,
  fromSaved,
});
