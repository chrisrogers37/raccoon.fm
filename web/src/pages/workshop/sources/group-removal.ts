import type { WorkshopState } from "../core/types.ts";
import type { SourceState } from "./types.ts";
import { pendingAfterRemoval } from "./inbox-edit.ts";

export function checkRemovalSource(
  copies: WorkshopState["working"],
  savedKeys: ReadonlySet<string>,
  finds: SourceState["stagedPending"],
  restore: boolean,
) {
  const pending = finds.length;
  const ambiguousSource =
    "This song has an ambiguous staged source. Review its source staging before removing it.";
  if (restore && (copies.length !== 1 || pending > 0))
    throw Error(ambiguousSource);

  const draftCopies = copies.filter((copy) => !savedKeys.has(copy.key));
  if (pending && copies.length > 1 && draftCopies.length) {
    // Repeated finds can share a song. Only the exact copy appended by
    // stagePending gets addition credit, even if a different copy remains.
    const added = finds.filter((find) => find.draft_occurrence_key !== undefined);
    const addedKey = added[0]?.draft_occurrence_key;
    if (
      added.length !== 1 ||
      !draftCopies.some((copy) => copy.key === addedKey) ||
      new Set(copies.map((copy) => copy.key)).size !== copies.length
    )
      throw Error(ambiguousSource);
  }
}

// Count copies once across the entire edit. A newly added copy is never sent to
// the Archive, and an earlier staged removal already accounts for its own copy.
export function groupRemoval(draft: WorkshopState, state: SourceState) {
  const keys = new Set(draft.selection?.keys);
  const removed = draft.working.filter(row => keys.has(row.key));
  const saved = new Set(draft.baseline.map(row => row.key));
  const remaining = new Map<string, number>(), available = new Map<string, number>();
  for (const { uri } of draft.baseline) available.set(uri, (available.get(uri) ?? 0) + 1);
  for (const uri of state.archiveQueue) available.set(uri, (available.get(uri) ?? 0) - 1);
  for (const { uri, key } of draft.working) {
    if (keys.has(key)) continue;
    remaining.set(uri, (remaining.get(uri) ?? 0) + 1);
    available.set(uri, (available.get(uri) ?? 0) - 1);
  }
  const restores = new Set(state.stagedRestore.map(row => row.uri));
  const pending = new Set(state.stagedPending.map(row => row.track_uri));
  const removedUris = new Set(removed.map(row => row.uri));
  for (const uri of removedUris) {
    if (!restores.has(uri) && !pending.has(uri)) continue;
    checkRemovalSource(draft.working.filter(row => row.uri === uri), saved,
      state.stagedPending.filter(row => row.track_uri === uri), restores.has(uri));
  }
  const archive = new Map<string, string>();
  let stagedPending = state.stagedPending;
  for (const { key, uri } of removed) {
    if (restores.has(uri)) continue;
    if (pending.has(uri)) {
      stagedPending = pendingAfterRemoval({ ...state, stagedPending }, uri, key, remaining.get(uri) ?? 0);
    }
    if (state.pair.value && saved.has(key) && (available.get(uri) ?? 0) > 0) {
      archive.set(key, uri);
      available.set(uri, available.get(uri)! - 1);
    }
  }
  const stagedRestore = state.stagedRestore.filter(row => !removedUris.has(row.uri));
  const kept = new Set(stagedPending.map(row => row.id));
  const released = state.stagedPending.filter(row => !kept.has(row.id)).map(row => row.id);
  const noLongerAdded = state.stagedPending
    .filter(row => kept.has(row.id) && row.draft_occurrence_key && keys.has(row.draft_occurrence_key))
    .map(row => row.id);
  const pair = state.pair.value;
  return {
    choice: {
      archiveName: pair?.archive_playlist_name?.trim() || pair?.archive_playlist_id || "",
      automatic: pair?.auto_archive_on_remove ?? false,
      archiveKeys: [...archive.keys()],
      released,
      noLongerAdded,
      canceledReturns: state.stagedRestore.length - stagedRestore.length,
    },
    stage(includeArchive: boolean) {
      const archiveQueue = includeArchive ? [...state.archiveQueue, ...archive.values()] : state.archiveQueue;
      const archiveSource = state.archiveSource ?? (pair && {
        id: pair.archive_playlist_id, name: pair.archive_playlist_name || pair.archive_playlist_id,
      });
      return {
        stagedPending, stagedRestore, archiveQueue,
        pendingSource: stagedPending.length ? state.pendingSource : null,
        archiveSource: archiveQueue.length || stagedRestore.length ? archiveSource : null,
      };
    },
  };
}
