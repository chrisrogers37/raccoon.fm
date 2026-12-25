import { isOperation } from "../../../api/client.ts";
import type { JsonValue, Operation } from "../../../api/contracts.ts";
import { ProtocolError } from "../../../api/errors.ts";
import { record, trackURI } from "../../../api/guards.ts";
import type { CommitMode } from "./types.ts";
import type { SourceReviewedWork } from "./source-types.ts";
import { continuationRequests } from "./source-review.ts";
import { sameOrder } from "./occurrences.ts";

export function sourcePlan(work: SourceReviewedWork): JsonValue {
  return {
    steps: work.tasks.map(({ key, kind, source, body }) => {
      const { target_track_uris: _, ...selection } = body;
      return { key, kind, source_name: source?.name ?? null, body: selection };
    }),
  } as unknown as JsonValue;
}

interface PendingSave {
  key: string;
  reviewed_mode?: CommitMode;
  operation: Operation;
  baseline_track_uris: string[];
  track_uris: string[];
  tasks: SourceReviewedWork["tasks"];
  children: { key: string; operation: Operation }[];
  refused?: PendingSave[];
}
const order = (v: unknown): v is string[] =>
  Array.isArray(v) && v.length <= 10000 && v.every(trackURI);

export function pendingSave(context: unknown, target: string): PendingSave | null {
  const value = record(context) && context.pending_source_save;
  if (!value) return null;
  const saved = interruptedSave(value, target);
  const refused = saved.refused ?? [];
  if (!Array.isArray(refused)) throw new ProtocolError("Reopen this playlist to verify the interrupted save.");
  return { ...saved, refused: refused.map((item) => interruptedSave(item, target)) };
}

function interruptedSave(value: unknown, target: string): PendingSave {
  const invalid = () => new ProtocolError("Reopen this playlist to verify the interrupted save.");
  if (
    !record(value) || typeof value.key !== "string" || !value.key ||
    (value.reviewed_mode != null &&
      !["move", "add", "remove", "replace", "unchanged"].includes(String(value.reviewed_mode))) ||
    !isOperation(value.operation) || value.operation.kind !== "workshop_commit" ||
    !value.operation.targets.includes(target) ||
    !order(value.baseline_track_uris) || !order(value.track_uris) ||
    !Array.isArray(value.tasks) || !value.tasks.length || value.tasks.length > 3 ||
    !Array.isArray(value.children)
  ) throw invalid();
  const keys = new Set<string>();
  for (const t of value.tasks) {
    if (!record(t) || typeof t.key !== "string" || t.id !== t.key || !t.key ||
        keys.has(t.key) || t.key === value.key ||
        typeof t.label !== "string" || !t.label.trim() ||
        !record(t.body) || !order(t.body.target_track_uris) ||
        !sameOrder(t.body.target_track_uris, value.track_uris) ||
        !Array.isArray(t.dependsOn) || t.dependsOn.some(k => !keys.has(k)) ||
        (t.source === null ? t.kind !== "raid_promotion" || t.body.source_playlist_id !== null :
          !record(t.source) || typeof t.source.name !== "string" ||
          typeof t.source.id !== "string" || t.source.id === target ||
          t.source.id !== t.body.source_playlist_id)
    ) throw invalid();
    const { body } = t;
    const selection = t.kind === "raid_promotion" ? body.track_ids : body.track_uris;
    if (!Array.isArray(selection) || !selection.length || selection.length !== t.selectedCount ||
        (t.kind === "raid_promotion"
          ? !selection.every(id => Number.isSafeInteger(id) && id > 0)
          : (t.kind !== "archive_append" && t.kind !== "archive_restore") || !order(selection)) ||
        (t.kind === "archive_append"
          ? !order(body.baseline_track_uris)
          : t.source && (!record(body.source_review) ||
            typeof body.source_review.snapshot_id !== "string" || !order(body.source_review.track_uris)))
    ) throw invalid();
    keys.add(t.key);
  }
  const saved = value as unknown as PendingSave;
  const requests = continuationRequests(target, { tasks: saved.tasks });
  for (const entry of saved.children) {
    const request = requests.find(c => c.request.key === entry?.key)?.request;
    if (!request || !keys.delete(entry.key) || !isOperation(entry.operation) ||
        request.expected.kind !== entry.operation.kind ||
        !entry.operation.targets.includes(target)) throw invalid();
  }
  return saved;
}
