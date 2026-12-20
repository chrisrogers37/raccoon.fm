import type { Occurrence } from "./types.ts";

const limit = 20;
type Rows = readonly Occurrence[];
type Reorder = {
  readonly kind: "move" | "shuffle";
  readonly before: Rows;
  readonly after: Rows;
};

// A removal may also stage source work. Its callback is valid once and must
// never become part of a replayable sequence.
type Removal = {
  readonly kind: "remove";
  readonly before: Rows;
  readonly restoreStaging?: () => void;
};

export type DraftHistory =
  | { readonly edits: readonly Reorder[]; readonly cursor: number }
  | Removal;

export const emptyHistory: DraftHistory = { edits: [], cursor: 0 };

export function recordReorder(history: DraftHistory, edit: Reorder): DraftHistory {
  const edits = "edits" in history
    ? history.edits.slice(Math.max(0, history.cursor - limit + 1), history.cursor)
    : [];
  edits.push(edit);
  return { edits, cursor: edits.length };
}

export function undoEntry(history: DraftHistory) {
  return "edits" in history ? history.edits[history.cursor - 1] : history;
}

export function redoEntry(history: DraftHistory) {
  return "edits" in history ? history.edits[history.cursor] : undefined;
}
