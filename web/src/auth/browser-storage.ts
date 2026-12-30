/** Actor-bound routine choices retained for a same-tab setup handoff. */
// Use the same keys as rollback bundles so any version can update or clear this tab's choices.
export const ROUTINE_CONTINUATION_KEY = "shuffify:react-routine-continuation:v1";
export const EDIT_PENDING_PREFIX = "shuffify:pending-routine-edit:v1:";
export const STARTER_DRAFT_KEY = "shuffify:starter-draft:v1";
export const STARTER_PENDING_KEY = "shuffify:starter-pending:v1";
export const SAVED_DRAFT_KEY = "workshop.saved-draft.v1";

// Keep starter progress in the current document when sessionStorage is unavailable.
export const starterStorageFallback = new Map<string, string | null>();

export function clearRoutineContinuation() {
  starterStorageFallback.clear();
  clearKeys(EDIT_PENDING_PREFIX);
  try {
    for (const key of [ROUTINE_CONTINUATION_KEY, STARTER_DRAFT_KEY, STARTER_PENDING_KEY]) {
      window.sessionStorage.removeItem(key);
    }
  } catch {
    // Optional browser storage must not prevent native signout.
  }
}

function clearKeys(start: string, except?: string, storage?: Storage) {
  try {
    const tab = storage ?? window.sessionStorage;
    for (const key of Object.keys(tab)) {
      if (key.startsWith(start) && key !== except) tab.removeItem(key);
    }
  } catch {
    // As above: sign-out goes ahead.
  }
}

/** Unconfirmed saved drafts, for every account and playlist used in this tab. */
export const clearSavedDrafts = () => clearKeys(SAVED_DRAFT_KEY);

const RACCOON_KEY = "raccoon.chat.v1:";
export const raccoonKey = (user: string, workspace: number) => RACCOON_KEY + JSON.stringify([user, workspace]);

const openConversations = new Set<() => void>();
/** Ends an open conversation before the tab's conversations are cleared, so that it writes nothing back. */
export function onRaccoonCleared(end: () => void) {
  openConversations.add(end);
  return () => void openConversations.delete(end);
}

/** The raccoon's conversations in this tab, except one that goes on. */
export function clearRaccoon(except?: string, storage?: Storage) {
  if (except === undefined) openConversations.forEach((end) => end());
  clearKeys(RACCOON_KEY, except, storage);
}
