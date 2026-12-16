import { summarizeRows } from "./occurrences.ts";
import type { WorkshopState } from "./types.ts";

type Revisions = Pick<WorkshopState, "revision" | "configRevision" | "lockRevision" | "sourceRevision">;

export function reviewMatches(state: Revisions, review: Revisions) {
  return (
    review.revision === state.revision &&
    review.configRevision === state.configRevision &&
    review.lockRevision === state.lockRevision &&
    review.sourceRevision === state.sourceRevision
  );
}

export function captureReview(state: WorkshopState, playlistId: string, id: number, key: string) {
  return {
    id,
    revision: state.revision,
    configRevision: state.configRevision,
    lockRevision: state.lockRevision,
    sourceRevision: state.sourceRevision,
    key,
    target: { id: playlistId, name: state.context!.playlist.name },
    baseline: [...state.baseline],
    desired: [...state.working],
    staging: structuredClone(state.staging),
    summary: summarizeRows(state.baseline, state.working),
  };
}
