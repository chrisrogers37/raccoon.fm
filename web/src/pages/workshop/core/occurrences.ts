import type { WorkshopTrack } from "../../../api/contracts.ts";
import { trackURI } from "../../../api/guards.ts";
import type { DeepReadonly, Occurrence, OrderSummary } from "./types.ts";
let issued = 0;
export const sameOrder = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length && a.every((u, i) => u === b[i]);
/** Same rows in the same order: a swap of two copies of one URI is a difference. */
export const sameRows = (a: readonly Occurrence[], b: readonly Occurrence[]) =>
  a.length === b.length && a.every((r, i) => r.key === b[i]!.key);
/** The URI summary, plus a reorder that moves rows without changing the URI list. */
export function summarizeRows(
  before: readonly Occurrence[],
  after: readonly Occurrence[],
): OrderSummary {
  const summary = summarize(uris(before), uris(after));
  if (summary.order_changed) return summary;
  const kept = new Set(after.map((r) => r.key)),
    was = new Set(before.map((r) => r.key));
  return {
    ...summary,
    order_changed: !sameOrder(
      before.filter((r) => kept.has(r.key)).map((r) => r.key),
      after.filter((r) => was.has(r.key)).map((r) => r.key),
    ),
  };
}
/** Whether Spotify's rows are the draft's rows: same URI and added date per slot. */
export const sameObservedRows = (
  observed: readonly { readonly uri: string; readonly added_at?: string | null }[],
  rows: readonly Occurrence[],
) =>
  observed.length === rows.length &&
  observed.every(
    (t, i) =>
      t.uri === rows[i]!.uri &&
      (t.added_at ?? null) === (rows[i]!.track.added_at ?? null),
  );
export const uris = (rows: readonly Occurrence[]) => rows.map((r) => r.uri);
export function freeze<T>(value: T): DeepReadonly<T> {
  if (value && typeof value === "object") {
    Object.values(value).forEach(freeze);
    Object.freeze(value);
  }
  return value as DeepReadonly<T>;
}
export const artistLine = ({ artists }: { readonly artists: readonly (string | null)[] }) =>
  artists.filter(Boolean).join(", ") || "Artist unavailable";
export function placeholder(uri: string): WorkshopTrack {
  const id = uri.split(":")[2] ?? "";
  return {
    id,
    uri,
    name: "Saved track",
    artists: [],
    artist_urls: [],
    duration_ms: null,
    is_local: false,
    added_at: null,
    album_name: null,
    album_image_url: null,
    track_url: /^[A-Za-z0-9]{22}$/u.test(id)
      ? `https://open.spotify.com/track/${id}`
      : null,
  };
}
function occurrence(track: DeepReadonly<WorkshopTrack>): Occurrence {
  return freeze({
    key: `o${++issued}`,
    uri: track.uri,
    track: {
      ...track,
      artists: [...track.artists],
      artist_urls: [...track.artist_urls],
    },
  });
}
export const occurrences = (tracks: readonly DeepReadonly<WorkshopTrack>[]) =>
  tracks.map(occurrence);
export function appendedRows(
  rows: readonly Occurrence[],
  tracks: readonly DeepReadonly<WorkshopTrack>[],
  mode: "append" | "append-missing",
) {
  const next = [...rows], seen = new Set(uris(rows));
  for (const track of tracks) {
    if (!trackURI(track.uri) || track.is_local) continue;
    if (mode === "append-missing" && seen.has(track.uri)) continue;
    next.push(occurrence(track));
    seen.add(track.uri);
  }
  return next;
}
/** Reuse distinct occurrences FIFO; never collapse duplicate metadata into a URI map. */
export function remap(
  previous: readonly Occurrence[],
  next: readonly string[],
  tracks: readonly DeepReadonly<WorkshopTrack>[] = [],
): Occurrence[] {
  const queues = new Map<string, Occurrence[]>();
  previous.forEach((r) => queues.set(r.uri, [...(queues.get(r.uri) ?? []), r]));
  const supplied = new Map<string, DeepReadonly<WorkshopTrack>[]>();
  tracks.forEach((t) =>
    supplied.set(t.uri, [...(supplied.get(t.uri) ?? []), t]),
  );
  return next.map((uri) => {
    const old = queues.get(uri)?.shift();
    const suppliedTrack = supplied.get(uri)?.shift();
    return (
      old ??
      occurrence(
        suppliedTrack ??
          previous.find((r) => r.uri === uri)?.track ??
          placeholder(uri),
      )
    );
  });
}
export function moveOccurrence(
  rows: readonly Occurrence[],
  key: string,
  position: number,
): Occurrence[] {
  const from = rows.findIndex((r) => r.key === key);
  if (from < 0 || !Number.isFinite(position)) return [...rows];
  const to = Math.max(0, Math.min(rows.length - 1, Math.trunc(position) - 1));
  const copy = [...rows];
  const [r] = copy.splice(from, 1);
  copy.splice(to, 0, r!);
  return copy;
}
export function planMove(
  rows: readonly Occurrence[],
  keys: readonly string[],
  start: number,
  holds: Readonly<Record<string, boolean>>,
): { error: string } | {
  rows: readonly Occurrence[];
  moved: readonly Occurrence[];
  start: number;
  end: number;
  before: Occurrence | null;
  after: Occurrence | null;
  shiftedHolds: number;
  changed: boolean;
} {
  if (!keys.length) return { error: "Select at least one track to move." };
  const selected = new Set(keys);
  if (selected.size !== keys.length)
    return { error: "The selection contains a repeated track copy." };
  const lastStart = rows.length - selected.size + 1;
  if (lastStart < 1) return { error: "The selected tracks changed. Check your selection." };
  if (!Number.isInteger(start) || start < 1 || start > lastStart)
    return { error: `Enter a whole playlist position from 1 to ${lastStart}.` };

  const originalPositions = new Map<string, number>();
  const moved: Occurrence[] = [];
  const remaining: Occurrence[] = [];
  for (const [index, row] of rows.entries()) {
    if (typeof row?.key !== "string" || !row.key || originalPositions.has(row.key))
      return { error: "Track copies could not be identified in this playlist." };
    originalPositions.set(row.key, index);
    (selected.has(row.key) ? moved : remaining).push(row);
  }
  if (moved.length !== selected.size)
    return { error: "The selected tracks changed. Check your selection." };
  if (moved.some((row) => holds[row.key] === true))
    return { error: "Held tracks cannot be moved directly." };

  // The destination is final, but the held slots are checked in the current order.
  const end = start + moved.length - 1;
  const insertion = start - 1;
  if (rows.slice(insertion, end).some((row) => holds[row.key] === true))
    return { error: "The destination includes a held track. Choose another position." };

  const next = [...remaining.slice(0, insertion), ...moved, ...remaining.slice(insertion)];
  const changed = !sameRows(rows, next);
  const shiftedHolds = next.filter(
    (row, index) => holds[row.key] === true && originalPositions.get(row.key) !== index,
  ).length;
  return {
    rows: changed ? next : rows,
    moved,
    start,
    end,
    before: next[insertion - 1] ?? null,
    after: next[end] ?? null,
    shiftedHolds,
    changed,
  };
}
export const removeOccurrence = (rows: readonly Occurrence[], key: string) =>
  rows.filter((r) => r.key !== key);
export function summarize(
  before: readonly string[],
  after: readonly string[],
): OrderSummary {
  const counts = (list: readonly string[]) => {
    const m = new Map<string, number>();
    list.forEach((u) => m.set(u, (m.get(u) ?? 0) + 1));
    return m;
  };
  const a = counts(before),
    b = counts(after);
  let added_count = 0,
    removed_count = 0;
  for (const u of new Set([...a.keys(), ...b.keys()])) {
    added_count += Math.max(0, (b.get(u) ?? 0) - (a.get(u) ?? 0));
    removed_count += Math.max(0, (a.get(u) ?? 0) - (b.get(u) ?? 0));
  }
  const shared = (list: readonly string[], other: Map<string, number>) => {
    const seen = new Map<string, number>();
    return list.filter((u) => {
      const n = (seen.get(u) ?? 0) + 1;
      seen.set(u, n);
      return n <= (other.get(u) ?? 0);
    });
  };
  return {
    added_count,
    removed_count,
    order_changed: !sameOrder(shared(before, b), shared(after, a)),
  };
}
/** Current-state observations replace presentation per occurrence, preserving only the UI key FIFO. */
export function observedOccurrences(
  previous: readonly Occurrence[],
  tracks: readonly DeepReadonly<WorkshopTrack>[],
): Occurrence[] {
  if (!previous.length) return occurrences(tracks);
  // Pop in original occurrence order while adopting the fresh observed metadata.
  const keys = new Map<string, string[]>();
  for (let i = previous.length - 1; i >= 0; i--) {
    const { uri, key } = previous[i]!;
    const matches = keys.get(uri);
    if (matches) matches.push(key);
    else keys.set(uri, [key]);
  }
  return tracks.map((track) => {
    const key = keys.get(track.uri)?.pop();
    return key
      ? freeze({ key, uri: track.uri, track: structuredClone(track) })
      : occurrence(track);
  });
}
/**
 * Which baseline row each draft slot holds (null for a row added in the draft).
 * Omitted when the draft cannot identify those rows.
 */
export function commitSources(
  baseline: readonly Occurrence[],
  working: readonly Occurrence[],
): { sources?: (number | null)[] } {
  const at = new Map(baseline.map((r, i) => [r.key, i]));
  const seen = new Set<number>();
  const sources: (number | null)[] = [];
  for (const row of working) {
    const i = at.get(row.key);
    if (i === undefined) {
      sources.push(null);
      continue;
    }
    if (seen.has(i) || baseline[i]!.uri !== row.uri) return {};
    seen.add(i);
    sources.push(i);
  }
  return { sources };
}
