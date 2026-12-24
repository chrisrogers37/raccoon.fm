/** Actor-bound routine choices retained for a same-tab setup handoff. */
// Use the same keys as rollback bundles so any version can update or clear this tab's choices.
export const ROUTINE_CONTINUATION_KEY = "shuffify:react-routine-continuation:v1";
export const STARTER_DRAFT_KEY = "shuffify:starter-draft:v1";
export const STARTER_PENDING_KEY = "shuffify:starter-pending:v1";
export const SAVED_DRAFT_KEY = "workshop.saved-draft.v1";

// Keep starter progress in the current document when sessionStorage is unavailable.
export const starterStorageFallback = new Map<string, string | null>();

export function clearRoutineContinuation() {
  starterStorageFallback.clear();
  try {
    for (const key of [ROUTINE_CONTINUATION_KEY, STARTER_DRAFT_KEY, STARTER_PENDING_KEY]) {
      window.sessionStorage.removeItem(key);
    }
  } catch {
    // Optional browser storage must not prevent native signout.
  }
}

/** Unconfirmed saved drafts, for every account and playlist used in this tab. */
export function clearSavedDrafts() {
  try {
    const storage = window.sessionStorage;
    for (const key of Object.keys(storage)) {
      if (key.startsWith(SAVED_DRAFT_KEY)) storage.removeItem(key);
    }
  } catch {
    // As above: sign-out goes ahead.
  }
}
