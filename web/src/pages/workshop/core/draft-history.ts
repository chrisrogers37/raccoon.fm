import type { Occurrence, RemovalUndo } from "./types.ts";
import type { InboxEdit } from "./source-types.ts";

const limit = 20;
type Rows = readonly Occurrence[];
type Reorder = {
  readonly kind: "move" | "shuffle";
  readonly before: Rows;
  readonly after: Rows;
};

// A removal may also stage source work. Its Undo is valid once and must
// never become part of a replayable sequence.
type Removal = {
  readonly kind: "remove";
  readonly before: Rows;
  readonly sourceUndo?: RemovalUndo;
};

export type DraftHistory =
  | { readonly edits: readonly (Reorder | InboxEdit)[]; readonly cursor: number }
  | Removal;

export const emptyHistory: DraftHistory = { edits: [], cursor: 0 };

// A failed subscriber cannot roll back an installed edit or deprive the
// other view of its notification.
export function notifyInboxListeners(listeners: Set<() => void>) {
  for (const notify of listeners) {
    try {
      notify();
    } catch (error) {
      console.error("Workshop Inbox subscriber failed", error);
    }
  }
}

export function recordEdit(history: DraftHistory, edit: Reorder | InboxEdit): DraftHistory {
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
