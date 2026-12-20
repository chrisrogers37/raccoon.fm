import { appendedRows, uris } from "../core/occurrences.ts";
import type { InboxEdit, InboxStage } from "../core/source-types.ts";
import type { WorkshopState } from "../core/types.ts";
import { cancelArchiveCopies, pendingTrack } from "./model.ts";
import type { PendingIdentity, PendingTrack, SourceState } from "./types.ts";

// A newly appended song owns one exact binding. A find that needed no
// addition stays staged as long as any copy remains. Legacy one/all can
// jointly review repeated finds for one URI and use membership after removal.
export function pendingAfterRemoval(state: SourceState, uri: string, key: string, remaining: number) {
  const rows = state.stagedPending;
  if (!remaining) return rows.filter((row) => row.track_uri !== uri);
  if (rows.some((row) => row.track_uri === uri && !row.draft_occurrence_key))
    return rows.map((row) => row.draft_occurrence_key === key ? { id: row.id, track_uri: uri } : row);
  return rows.filter((row) => row.draft_occurrence_key !== key);
}

export function collection(state: SourceState) {
  const link = state.status.value?.raid_link;
  return link ? {
    id: link.raid_playlist_id,
    name: link.raid_playlist_name ?? link.raid_playlist_id,
  } : null;
}

export function mismatches(rows: readonly PendingTrack[], expected: readonly PendingIdentity[]) {
  const byId = new Map(rows.map((row) => [row.id, row.track_uri]));
  return expected.filter((row) => byId.get(row.id) !== row.track_uri).map((row) => row.id);
}

export function projection(state: SourceState): InboxStage {
  const { stagedPending, pendingSource, archiveQueue, archiveSource } = state;
  return { stagedPending, pendingSource, archiveQueue, archiveSource };
}

export function inboxEdit(
  state: SourceState,
  draft: WorkshopState,
  action: { rows: readonly PendingTrack[] } | { release: number },
): InboxEdit | null {
  const previous = projection(state);
  const before = draft.working;
  const common = {
    before, previous,
    linkId: state.status.value?.raid_link?.id ?? null,
    collectionId: collection(state)?.id ?? null,
    archiveId: state.pair.value?.archive_playlist_id ?? null,
  };
  if ("release" in action) {
    if (!state.missingPending.includes(action.release)) return null;
    const stagedPending = previous.stagedPending.filter((row) => row.id !== action.release);
    return {
      ...common, kind: "Inbox release", after: before,
      findId: action.release,
      observedUri: state.pending.value.find((row) => row.id === action.release)?.track_uri ?? null,
      next: { ...previous, stagedPending, pendingSource: stagedPending.length ? previous.pendingSource : null },
    };
  }

  const after = appendedRows(before, action.rows.map(pendingTrack), "append-missing");
  const present = new Set(uris(after));
  if (!action.rows.length || action.rows.some((row) => !present.has(row.track_uri))) return null;
  const added = after.slice(before.length);
  const keys = new Map(added.map((row) => [row.uri, row.key]));
  const staged = action.rows.map(({ id, track_uri }) => {
    const key = keys.get(track_uri);
    // One/all can receive repeated finds. Only the first owns a new copy.
    keys.delete(track_uri);
    return key ? { id, track_uri, draft_occurrence_key: key } : { id, track_uri };
  });
  let archiveQueue = previous.archiveQueue;
  if (archiveQueue.length) {
    // Each newly added URI was absent before this append.
    for (const { uri } of added)
      archiveQueue = cancelArchiveCopies(archiveQueue, uri, 1,
        draft.baseline.filter((row) => row.uri === uri).length);
  }
  return {
    ...common, kind: "Inbox group", after,
    next: {
      stagedPending: [...previous.stagedPending, ...staged],
      pendingSource: previous.stagedPending.length ? previous.pendingSource : collection(state),
      archiveQueue,
      archiveSource: archiveQueue.length || state.stagedRestore.length ? previous.archiveSource : null,
    },
  };
}
