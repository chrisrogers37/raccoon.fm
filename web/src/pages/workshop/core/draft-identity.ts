import { digest, record } from "../../../api/guards.ts";
import {
  commitSources,
  occurrences,
  placeholder,
  sameOrder,
  uris,
} from "./occurrences.ts";
import type {
  DeepReadonly,
  DraftOccurrenceMap,
  NamedDraft,
  Occurrence,
} from "./types.ts";

type Rows = readonly Occurrence[];
const unverifiable =
  "This playlist has changed or its copies could not be verified. Your edits are still here.";
const validSnapshot = (value: unknown): value is string =>
  typeof value === "string" && !!value.trim() && value.length <= 512;

export function isDraftMap(
  value: unknown,
  count: number,
): value is DraftOccurrenceMap {
  if (
    !record(value) ||
    Object.keys(value).length !== 5 ||
    value.version !== 1 ||
    !digest(value.fingerprint) ||
    typeof value.baseline_count !== "number" ||
    !Number.isSafeInteger(value.baseline_count) ||
    value.baseline_count < 0 ||
    value.baseline_count > 10000 ||
    (value.snapshot_id !== null && !validSnapshot(value.snapshot_id)) ||
    !Array.isArray(value.sources) ||
    value.sources.length !== count ||
    count > 10000
  )
    return false;
  const seen = new Set<number>();
  for (const index of value.sources) {
    if (index === null) continue;
    if (
      !Number.isSafeInteger(index) ||
      index < 0 ||
      index >= value.baseline_count ||
      seen.has(index)
    )
      return false;
    seen.add(index);
  }
  return true;
}

// Only referenced original copies need version proof. Dates with different offsets
// may name the same instant even though their raw strings differ.
function uncertainDates(baseline: Rows) {
  const dates = new Map<string, Set<number>>(),
    uncertain = new Set<string>();
  for (const { uri, track } of baseline) {
    const group = dates.get(uri) ?? new Set<number>();
    const time = Date.parse(track.added_at ?? "");
    if (!Number.isFinite(time) || group.has(time)) uncertain.add(uri);
    group.add(time);
    dates.set(uri, group);
  }
  return uncertain;
}
export function hasIndistinguishableCopies(rows: Rows) {
  const uncertain = uncertainDates(rows);
  const seen = new Set<string>();
  for (const { uri } of rows) {
    if (seen.has(uri) && uncertain.has(uri)) return true;
    seen.add(uri);
  }
  return false;
}
function needsVersion(baseline: Rows, sources: readonly (number | null)[]) {
  const uncertain = uncertainDates(baseline);
  return sources.some((index) => {
    if (index === null) return false;
    const uri = baseline[index]!.uri;
    return uncertain.has(uri);
  });
}

async function fingerprint(
  playlist: string,
  baseline: Rows,
  order: readonly string[],
  sources: readonly (number | null)[],
  snapshot: string | null,
) {
  const bytes = new TextEncoder().encode(
    JSON.stringify([
      1,
      playlist,
      baseline.map((row) => [row.uri, row.track.added_at ?? null]),
      order,
      sources,
      snapshot,
    ]),
  );
  const hash = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(hash), (n) =>
    n.toString(16).padStart(2, "0"),
  ).join("");
}

export async function encodeDraft(
  playlist: string,
  baseline: Rows,
  working: Rows,
  snapshot: string | undefined,
): Promise<DraftOccurrenceMap> {
  const { sources } = commitSources(baseline, working);
  if (!sources || new Set(working.map((r) => r.key)).size !== working.length)
    throw Error(unverifiable);
  const version = needsVersion(baseline, sources);
  if (version && !validSnapshot(snapshot))
    throw Error(
      "This playlist version could not be verified. Your edits are still here. Compare draft with Spotify lets you inspect the current order. Reloading would replace your edits.",
    );
  const snapshot_id = version ? snapshot! : null;
  return {
    version: 1,
    baseline_count: baseline.length,
    sources,
    snapshot_id,
    fingerprint: await fingerprint(
      playlist,
      baseline,
      uris(working),
      sources,
      snapshot_id,
    ),
  };
}

const fresh = (uri: string) => occurrences([placeholder(uri)])[0]!;
function legacy(order: readonly string[], baseline: Rows) {
  const byUri = new Map<string, Occurrence | null>();
  for (const row of baseline)
    byUri.set(row.uri, byUri.has(row.uri) ? null : row);
  const taken = new Set<string>();
  return order.map((uri) => {
    const row = byUri.get(uri);
    if (row === undefined) return fresh(uri);
    if (!row || taken.has(uri))
      throw Error(
        "This older draft does not tell us which copy to keep. Your edits are still here.",
      );
    taken.add(uri);
    return row;
  });
}

export async function restoreDraft(
  saved: DeepReadonly<NamedDraft>,
  baseline: Rows,
  snapshot: string | undefined,
): Promise<Occurrence[]> {
  const map = saved.occurrence_map,
    order = saved.track_uris;
  if (saved.mapUnavailable) throw Error(unverifiable);
  if (map == null) return legacy(order, baseline);
  if (map.version !== 1)
    throw Error("This saved draft uses an unsupported version.");
  if (
    !isDraftMap(map, order.length) ||
    map.baseline_count !== baseline.length ||
    (needsVersion(baseline, map.sources)
      ? map.snapshot_id !== snapshot
      : map.snapshot_id !== null) ||
    map.fingerprint !==
      (await fingerprint(
        saved.playlist_id,
        baseline,
        order,
        map.sources,
        map.snapshot_id,
      ))
  )
    throw Error(unverifiable);
  const rows = map.sources.map((index, i) =>
    index === null ? fresh(order[i]!) : baseline[index]!,
  );
  if (
    new Set(rows.map((r) => r.key)).size !== rows.length ||
    !sameOrder(uris(rows), order)
  )
    throw Error(unverifiable);
  return rows;
}
