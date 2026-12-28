import { reviewSourceRemoval } from "../core/source-review.ts";
import type { Occurrence } from "../core/types.ts";
import type { JsonRecord, Operation, WorkshopTrack } from "../../../api/contracts.ts";
import { ProtocolError } from "../../../api/errors.ts";
import { count, id as positive, record } from "../../../api/guards.ts";
import { sourceStepRefused } from "../../../operations/domain-evidence.ts";
import { labels } from "../../routines/model.ts";
import type {
  ArchiveReturnReview,
  QueuedAction,
  RetainedTask,
  SourceContext,
  SourceResult,
  SourceTask,
  SourceWork,
  StagedPendingRow,
  Staging,
  PendingTrack,
  PendingIdentity,
  RaidStatus,
  UpstreamSource,
} from "./types.ts";
export function createSourceAction(
  key: () => string,
  values: Pick<
    QueuedAction,
    "label" | "kind" | "path" | "body" | "resources"
  > & {
    key?: string;
    id?: string;
    requestedIds?: readonly number[];
    declaredSteps?: readonly string[];
    archiveReturn?: ArchiveReturnReview;
  },
): QueuedAction {
  const token = values.key ?? key();
  return freeze({
    ...values,
    id: values.id ?? token,
    key: token,
    phase: "ready",
    operationId: null,
    blockingOperationId: null,
    operation: null,
    error: "",
    retryUntil: 0,
    result: null,
    requestedIds: values.requestedIds ?? [],
    declaredSteps: values.declaredSteps ?? [],
  });
}

export const records = (v: unknown): Record<string, unknown>[] =>
  Array.isArray(v) ? v.filter(record) : [];
// The backend's PlaylistID: 1 to 255 letters and digits.
export const playlistId = (v: unknown): v is string =>
  typeof v === "string" && /^[A-Za-z0-9]+$/.test(v) && v.length <= 255;
export function freeze<T>(v: T): T {
  const value = structuredClone(v);
  const visit = (x: unknown) => {
    if (x && typeof x === "object") {
      Object.values(x).forEach(visit);
      Object.freeze(x);
    }
  };
  visit(value);
  return value;
}
export const sharedRestoreConflict =
  "Inbox and Archive are linked to the same playlist. Save each source change separately.";

export function prepareTasks(
  staging: Staging,
  desired: readonly string[],
  context: SourceContext,
  key: () => string = () => crypto.randomUUID(),
): SourceWork {
  const tasks: SourceTask[] = [];
  const ordered = [...staging].sort(
    (a, b) =>
      ["raid_promotion", "archive_restore", "archive_append"].indexOf(a.kind) -
      ["raid_promotion", "archive_restore", "archive_append"].indexOf(b.kind),
  );
  for (const entry of ordered) {
    const source =
      entry.kind === "raid_promotion" ? context.raid : context.archive;
    if ((source?.id ?? null) !== entry.source_playlist_id)
      throw Error(
        "The linked source changed. Review the new destination or keep the original staging.",
      );
    const selected =
      entry.kind === "raid_promotion"
        ? entry.pending_rows.map((x) => x.track_uri)
        : entry.track_uris;
    if (!selected.length) continue;
    if (
      entry.kind !== "archive_append" &&
      selected.some((x) => !desired.includes(x))
    )
      throw Error(
        "Some staged tracks are missing from the draft. Add them back or discard staging.",
      );
    if (
      entry.kind === "archive_restore" &&
      tasks.some(
        (task) =>
          task.kind === "raid_promotion" &&
          task.source?.id === source?.id &&
          task.body.source_review?.track_uris.length,
      )
    )
      throw Error(sharedRestoreConflict);
    const token = key();
    const base = {
      id: token,
      key: token,
      source: source ? { id: source.id, name: source.name } : null,
      dependsOn: [] as string[],
      selectedCount: selected.length,
    };
    const body = {
      source_playlist_id: source?.id ?? null,
      target_track_uris: [...desired],
    };
    if (entry.kind === "raid_promotion")
      tasks.push({
        ...base,
        kind: entry.kind,
        label: "Finish pending tracks",
        body: {
          ...body,
          track_ids: entry.pending_rows.map((x) => x.id),
          source_review: source ? reviewSourceRemoval(source, selected, entry.kind) : null,
        },
      });
    else if (entry.kind === "archive_restore")
      tasks.push({
        ...base,
        kind: entry.kind,
        label: "Finish archive restorations",
        body: {
          ...body,
          source_playlist_id: source!.id,
          track_uris: [...selected],
          source_review: reviewSourceRemoval(source!, selected, entry.kind),
        },
      });
    else {
      if (!context.archive)
        throw Error("Link an archive before reviewing these tracks.");
      const earlier = tasks.filter(
        (x) => x.source?.id === source!.id && x.kind !== "archive_append",
      );
      const removed = new Set(
        earlier.flatMap((x) =>
          x.kind === "raid_promotion"
            ? ordered
                .filter((y) => y.kind === "raid_promotion")
                .flatMap((y) => y.pending_rows.map((z) => z.track_uri))
            : x.body.track_uris,
        ),
      );
      tasks.push({
        ...base,
        kind: entry.kind,
        label: "Finish archiving removed tracks",
        dependsOn: earlier.map((x) => x.id),
        body: {
          ...body,
          source_playlist_id: source!.id,
          track_uris: [...selected],
          baseline_track_uris: context.archive.baseline_track_uris.filter(
            (x) => !removed.has(x),
          ),
        },
      });
    }
  }
  return freeze({ tasks });
}
export function removeArchiveCopy(
  queue: readonly string[],
  track: string,
  afterCount: number,
  baselineCount: number,
) {
  return afterCount < baselineCount &&
    queue.filter((x) => x === track).length < baselineCount - afterCount
    ? [...queue, track]
    : [...queue];
}
export function cancelArchiveCopies(
  queue: readonly string[],
  track: string,
  afterCount: number,
  baselineCount: number,
) {
  const result = [...queue];
  let extra =
    result.filter((x) => x === track).length -
    Math.max(0, baselineCount - afterCount);
  while (extra-- > 0) result.splice(result.lastIndexOf(track), 1);
  return result;
}
export function confirmedDismissal(
  facts: JsonRecord,
  requested: readonly number[],
): number[] | null {
  if (facts.database_status !== "complete") return null;
  if (
    !Array.isArray(facts.dismissed_ids) ||
    !facts.dismissed_ids.every(positive) ||
    !count(facts.dismissed_count) ||
    new Set(facts.dismissed_ids).size !== facts.dismissed_ids.length ||
    facts.dismissed_count !== facts.dismissed_ids.length ||
    facts.dismissed_ids.some((x) => !requested.includes(x))
  )
    throw new ProtocolError(
      "The dismissal receipt names an unconfirmed identity.",
    );
  return facts.dismissed_ids;
}
// A terminal operation can still leave the Inbox outcome unknown. Keep
// request phases separate so displaying that fact never enables a replay.
export function retainedOutcome(item: RetainedTask) {
  if (item.phase === "failed" && item.result?.status === "unknown") return "unknown";
  return item.phase;
}

/** A step refused before its first request changed nothing, even where its receipt leaves that open. */
export function stepFacts(operation: Operation, source: string | null): JsonRecord | null {
  const { result } = operation;
  if (!result || !sourceStepRefused(operation)) return result;
  return {
    ...result, resource: source, status: "failed",
    ...(result.source_status === "unknown" && { source_status: "not_started" }),
  };
}

export function sourceResult(
  task: Pick<SourceTask, "source">,
  facts: unknown,
): SourceResult {
  if (
    !record(facts) ||
    facts.resource !== (task.source?.id ?? null) ||
    !["complete", "not_required", "failed", "unknown"].includes(
      String(facts.status),
    ) ||
    (["complete", "not_required"].includes(String(facts.status)) &&
      (facts.success !== true ||
        facts.source_status === "unknown" ||
        ["unknown", "failed", "pending"].includes(
          String(facts.database_status),
        )))
  )
    return {
      status: "unknown",
      retryable: false,
      message:
        "This source result could not be verified. Keep the original task and check its status.",
      facts: record(facts) ? (facts as JsonRecord) : {},
    };
  return {
    status: facts.status as SourceResult["status"],
    retryable:
      facts.retryable === true &&
      facts.source_status !== "unknown" &&
      facts.database_status !== "unknown" &&
      facts.status === "failed",
    message:
      typeof facts.message === "string"
        ? facts.message
        : "Source outcome requires attention.",
    facts: facts as JsonRecord,
  };
}
export function matchPendingRows<T extends PendingIdentity>(
  visible: readonly T[],
  reviewed: readonly PendingIdentity[],
): T[] | null {
  const expected = new Map<number, string>();
  for (const row of reviewed) {
    if (expected.has(row.id) && expected.get(row.id) !== row.track_uri)
      return null;
    expected.set(row.id, row.track_uri);
  }

  const matchedIds = new Set<number>();
  const matches: T[] = [];
  for (const row of visible) {
    if (!expected.has(row.id)) continue;
    if (matchedIds.has(row.id) || expected.get(row.id) !== row.track_uri)
      return null;
    matchedIds.add(row.id);
    matches.push(row);
  }
  return matches.length === expected.size ? matches : null;
}

export function describePendingDraft(
  reviewed: readonly StagedPendingRow[],
  draft: readonly Occurrence[],
): string {
  const byKey = new Map(draft.map((row) => [row.key, row.uri]));
  const present = new Set(byKey.values());
  let added = 0, alreadyPresent = 0;
  for (const row of reviewed) {
    const key = row.draft_occurrence_key;
    if (key && byKey.get(key) === row.track_uri)
      added++;
    else if (present.has(row.track_uri)) alreadyPresent++;
  }
  const missing = reviewed.length - added - alreadyPresent;
  const finds = reviewed.length === 1 ? "find" : "finds";
  const songs = added === 1 ? "song" : "songs";
  const summary = `${reviewed.length} ${finds} reviewed · ${added} ${songs} added to draft · ${alreadyPresent} already present`;
  return missing ? `${summary} · ${missing} missing from draft` : summary;
}

const linkedAfterUnwatch = {
  continue: "go on without it.",
  changed: "stay stopped, because one of them was changed after they were linked. " +
    "“Let them go on” in Routines starts them again.",
  unusable: "stay stopped, because one of them can't run the way it is set up now.",
  no_source: "stop, because one of them collects too and has no source left.",
};
export function unwatchMessage(
  source: UpstreamSource, routine: RaidStatus["last_source_routine"], linked: RaidStatus["linked_routines"] = null,
) {
  const name = source.source_name ?? source.search_query ?? source.source_playlist_id;
  const deleted = routine &&
    `This is the last source. The routine “${labels[routine.job_type]}” (#${routine.id}) will be deleted with it.`;
  // The linked routines go on without the deleted one, or without only this source.
  const others = routine?.others ? `The routines linked with it ${linkedAfterUnwatch[routine.others]}` : linked?.unwatch;
  if (!deleted && !others)
    return `Unwatch ${name} (#${source.id}). Shared routines may change; existing inbox tracks remain.`;
  return [`Unwatch ${name} (#${source.id}).`, deleted, others, "Existing inbox tracks remain."].filter(Boolean).join(" ");
}

export function pendingTrack(track: PendingTrack): WorkshopTrack & { ambiguousPrimary?: true } {
  return {
    id: track.track_uri.split(":").pop()!,
    uri: track.track_uri,
    name: track.track_name,
    artists: track.track_artist_names ? [...track.track_artist_names] : [track.track_artists].filter(Boolean),
    ...(track.track_artist_names == null && track.track_artists?.includes(", ") && { ambiguousPrimary: true }),
    album_name: track.track_album ?? "",
    album_image_url: track.track_image_url,
    duration_ms: track.track_duration_ms ?? 0,
    is_local: false,
    added_at: null,
    artist_urls: [],
    track_url: `https://open.spotify.com/track/${track.track_uri.split(":").pop()}`,
  };
}
export const taskPath = (target: string, kind: SourceTask["kind"]) =>
  `/api/playlist/${encodeURIComponent(target)}` +
  {
    raid_promotion: "/pending-raids/finalize",
    archive_restore: "/pair/finalize-restore",
    archive_append: "/pair/archive",
  }[kind];
export const taskOperationKind = (kind: SourceTask["kind"]) =>
  ({
    raid_promotion: "workshop_finalize_raids",
    archive_restore: "workshop_finalize_restore",
    archive_append: "workshop_archive_append",
  })[kind];
