import { retainedOutcome, taskOperationKind } from "./model.ts";
import type { RetainedTask, SourceState, SourceTask, TaskKind } from "./types.ts";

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

function trackCount(uris: readonly string[]) {
  const n = uris.length;
  if (n === 1) return "1 track";
  return new Set(uris).size === 1 ? n + " copies of the same track" : n + " tracks";
}

export function stepSummary(item: RetainedTask, waiting: boolean, canFinish: boolean) {
  const { task } = item;
  const name = task.source?.name || (task.kind === "raid_promotion" ? "Inbox" : "the Archive");
  const count = task.kind === "raid_promotion"
    ? task.selectedCount + (task.selectedCount === 1 ? " Inbox find" : " Inbox finds")
    : trackCount(task.body.track_uris);
  const update = task.kind === "archive_append" ? "adding " + count + " to " + name
    : task.kind === "archive_restore" ? "removing " + count + " from " + name
    : "marking " + count + " as added" + (task.source ? " from " + name : "");
  const outcome = retainedOutcome(item);
  if (waiting) return name + " needs the earlier removal first.";
  if (outcome === "unknown") {
    if (task.kind === "archive_append")
      return "We couldn’t confirm whether " + count + " reached " + name + (task.selectedCount === 1 ? ". Don’t add it again." : ". Don’t add them again.");
    return "We couldn’t confirm the update for " + count + " in " + name + ". Don’t repeat it.";
  }
  if (outcome === "submitting" || outcome === "accepted")
    return "Still working on " + update + ".";
  if (item.superseded && outcome === "ready")
    return "The saved order changed. Review the earlier plan for " + name + ".";
  if (canFinish) return "Ready to finish " + update + ".";
  if (outcome === "refused") return "The request was refused before " + update + ".";
  if (outcome === "failed") return "Review the earlier attempt at " + update + ".";
  return "Review the earlier plan for " + name + ".";
}

export function stepEffect(task: SourceTask) {
  if (task.kind === "archive_append") {
    const count = trackCount(task.body.track_uris);
    return `Add ${count} to the end of ${task.source?.name ?? "the Archive"} on Spotify.`;
  }
  const inbox = task.kind === "raid_promotion" ? "Mark the selected Inbox finds as added." : "";
  if (!task.source) return inbox;
  const n = task.body.source_review?.track_uris.length ?? 0;
  const removal = n
    ? `Remove ${n} matching ${n === 1 ? "track" : "tracks"} from ${task.source.name} on Spotify.`
    : `No tracks to remove from ${task.source.name}.`;
  return [inbox, removal].filter(Boolean).join(" ");
}
