import { taskOperationKind } from "./model.ts";
import type { SourceState, SourceTask, TaskKind } from "./types.ts";

export interface StepSelection {
  targetOperationId: number;
  id: string;
  operationId: number | null;
}

export const stepLabels: Record<TaskKind, { review: string; finish: string }> = {
  raid_promotion: { review: "Review Inbox update", finish: "Finish Inbox update" },
  archive_restore: { review: "Review Archive removal", finish: "Finish Archive removal" },
  archive_append: { review: "Review Archive update", finish: "Finish updating Archive" },
};

export function hasStepLabels(kind: string): kind is TaskKind {
  return Object.hasOwn(stepLabels, kind);
}

// Source actions address tasks by ID. Never offer controls for an ambiguous ID,
// a different save, or a retry that replaced the originally selected task.
export function selectedStep(
  state: Pick<SourceState, "retained" | "actions">,
  selection: StepSelection,
) {
  const matches = state.retained.filter(({ task }) => task.id === selection.id);
  const item = matches[0];
  if (!item || matches.length !== 1 || item.targetOperationId !== selection.targetOperationId)
    return null;
  const actions = state.actions.filter((action) => action.id === selection.id);
  const action = actions[0];
  if (selection.operationId && action?.operationId !== selection.operationId) return null;
  if (actions.length > 1 || (action && (
    action.key !== item.task.key ||
    action.kind !== taskOperationKind(item.task.kind)
  ))) return null;
  return item;
}

export function stepEffect(task: SourceTask) {
  if (task.kind === "archive_append") {
    const n = task.body.track_uris.length;
    return `Add ${n} ${n === 1 ? "track" : "tracks"} to the end of ${task.source?.name ?? "the Archive"} on Spotify.`;
  }
  const inbox = task.kind === "raid_promotion" ? "Mark the selected Inbox finds as added." : "";
  if (!task.source) return inbox;
  const n = task.body.source_review?.track_uris.length ?? 0;
  const removal = n
    ? `Remove ${n} matching ${n === 1 ? "track" : "tracks"} from ${task.source.name} on Spotify.`
    : `No tracks to remove from ${task.source.name}.`;
  return [inbox, removal].filter(Boolean).join(" ");
}
