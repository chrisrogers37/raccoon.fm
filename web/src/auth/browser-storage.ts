/** Actor-bound routine choices retained for a same-tab setup handoff. */
export const ROUTINE_CONTINUATION_KEY = "raccoon:react-routine-continuation:v1";
export const STARTER_DRAFT_KEY = "raccoon:starter-draft:v1";
export const STARTER_PENDING_KEY = "raccoon:starter-pending:v1";

const previousKeys = {
  [ROUTINE_CONTINUATION_KEY]: "shuffify:react-routine-continuation:v1",
  [STARTER_DRAFT_KEY]: "shuffify:starter-draft:v1",
  [STARTER_PENDING_KEY]: "shuffify:starter-pending:v1",
};
type RoutineStorageKey = keyof typeof previousKeys;

// Let an already-open tab finish its handoff after updating to the new build.
export function readRoutineStorage(key: RoutineStorageKey) {
  const storage = window.sessionStorage;
  return storage.getItem(key) ?? storage.getItem(previousKeys[key]);
}

export function writeRoutineStorage(key: RoutineStorageKey, value: string | null) {
  const storage = window.sessionStorage;
  if (value === null) storage.removeItem(key);
  else storage.setItem(key, value);
  storage.removeItem(previousKeys[key]);
}

// Keep starter progress in the current document when sessionStorage is unavailable.
export const starterStorageFallback = new Map<string, string | null>();

export function clearRoutineContinuation() {
  starterStorageFallback.clear();
  try {
    for (const key of [ROUTINE_CONTINUATION_KEY, STARTER_DRAFT_KEY, STARTER_PENDING_KEY] as const) {
      writeRoutineStorage(key, null);
    }
  } catch {
    // Optional browser storage must not prevent native signout.
  }
}
