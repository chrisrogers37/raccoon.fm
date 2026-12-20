import type {
  ActivityFeedDetail,
  ActivityFeedPage,
  AttentionState,
  FeedEntry,
} from "../../api/contracts.ts";
import { ProtocolError } from "../../api/errors.ts";
import { count, id, record } from "../../api/guards.ts";
import { isActivity, isActivityExecution, isQuickStats } from "./model.ts";

export const attentionLabels: Record<AttentionState, string> = {
  open: "Needs attention",
  reviewed: "Reviewed",
  resolved: "Resolved",
};

export function activityTarget(hash: string) {
  const match = /^#(run|incident|entry)-([1-9]\d*)$/u.exec(hash);
  if (!match || !id(Number(match[2]))) return null;
  return { kind: match[1] === "run" ? "run" : "entry", id: Number(match[2]) };
}

function isEntry(value: unknown): value is FeedEntry {
  return (
    record(value) &&
    id(value.id) &&
    (value.triggered_by == null || value.triggered_by === "manual" || value.triggered_by === "scheduler") &&
    typeof value.type === "string" &&
    typeof value.title === "string" &&
    typeof value.description === "string" &&
    typeof value.occurred_at === "string" &&
    (value.state === null ||
      (typeof value.state === "string" &&
        Object.hasOwn(attentionLabels, value.state))) &&
    (value.href === null ||
      (typeof value.href === "string" &&
        /^\/(?!\/)[^\\\u0000-\u001f]*$/u.test(value.href))) &&
    (value.run === null || isActivityExecution(value.run)) &&
    (value.operation_available === undefined || typeof value.operation_available === "boolean") &&
    (value.source_tasks === undefined || (value.source_tasks === true && id(value.operation_id))) &&
    (value.operation_id === undefined ||
      (id(value.operation_id) &&
        (!value.run || value.operation_id === value.run.id))) &&
    (value.activity === null || isActivity(value.activity)) &&
    Array.isArray(value.history) &&
    value.history.every(
      (item) =>
        record(item) &&
        typeof item.description === "string" &&
        typeof item.occurred_at === "string",
    )
  );
}

function isScopedResponse(value: unknown): value is Record<string, unknown> {
  return (
    record(value) &&
    value.success === true &&
    id(value.workspace_id) &&
    typeof value.show_spotify_history === "boolean" &&
    count(value.grant_generation)
  );
}
export function parseFeedPage(value: unknown): ActivityFeedPage {
  if (
    !isScopedResponse(value) ||
    !Array.isArray(value.entries) ||
    value.entries.length > 100 ||
    !value.entries.every(isEntry) ||
    !(
      value.next_cursor === null ||
      (typeof value.next_cursor === "string" && value.next_cursor !== "")
    ) ||
    !Array.isArray(value.types) ||
    !value.types.every(
      (item) =>
        record(item) &&
        typeof item.value === "string" &&
        typeof item.label === "string",
    ) ||
    !(value.stats === undefined || isQuickStats(value.stats))
  )
    throw new ProtocolError("The activity page is incomplete.", 200);
  return value as unknown as ActivityFeedPage;
}

export function parseFeedDetail(
  value: unknown,
  target: NonNullable<ReturnType<typeof activityTarget>>,
): ActivityFeedDetail {
  if (
    !isScopedResponse(value) ||
    !(
      value.entry === null ||
      (isEntry(value.entry) &&
        (target.kind === "run"
          ? (value.entry.run?.id ?? value.entry.operation_id)
          : value.entry.id) === target.id)
    )
  )
    throw new ProtocolError("The linked activity could not be verified.", 200);
  return value as unknown as ActivityFeedDetail;
}
