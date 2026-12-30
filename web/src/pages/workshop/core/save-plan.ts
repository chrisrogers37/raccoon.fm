import type { CommitBody, CommitMode } from "./types.ts";

export type CommitPreflight =
  | { readonly mode: CommitMode }
  | { readonly error: string; readonly message: string };

const reasons = {
  missing_row_provenance:
    "The exact draft rows could not be verified. Your edits are still here.",
  indistinguishable_occurrences:
    "Spotify cannot verify a swap between copies of the same song with identical or missing added dates. Undo that swap or edit the draft before saving.",
  occurrence_snapshot_required:
    "Spotify did not provide the playlist version needed to identify these copies. Your edits are still here.",
  positional_save_too_large:
    "This reorder needs too many Spotify requests to save safely. Undo the shuffle or save smaller changes.",
  pin_moved:
    "This save cannot keep every locked track in place. Undo the change, or use Unlock all tracks now in Track locks.",
  pin_unresolved:
    "This save would replace the whole playlist and reset its locked tracks. Undo the change, try a smaller one, or use Unlock all tracks now in Track locks.",
  same_uri_replacement:
    "To replace a track with the same song, save the removal before adding it again.",
};

const blocked = (error: keyof typeof reasons): CommitPreflight => ({
  error,
  message: reasons[error],
});

function dateIdentity(date: string | null | undefined) {
  if (date && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(date)) {
    const time = Date.parse(date);
    if (Number.isFinite(time)) return time;
  }
  return date || null;
}

/** Saved copies that need a playlist version as well as their added dates. */
export function ambiguousGroups(
  uris: readonly string[],
  dates: readonly (string | null)[],
) {
  const counts = new Map<string, number>();
  for (const uri of uris) counts.set(uri, (counts.get(uri) ?? 0) + 1);
  const seen = new Map<string, number>();
  const groups = new Map<string, Set<number>>();
  uris.forEach((uri, index) => {
    if (counts.get(uri) === 1) return;
    const date = dateIdentity(dates[index]);
    const fingerprint = JSON.stringify([uri, date]);
    const first = seen.get(fingerprint);
    if (date === null || first !== undefined) {
      const slots = groups.get(uri) ?? new Set<number>();
      if (first !== undefined) slots.add(first);
      slots.add(index);
      groups.set(uri, slots);
    }
    seen.set(fingerprint, index);
  });
  return groups;
}

function crossesIdenticalRows(
  uris: readonly string[],
  dates: readonly (string | null)[],
  sources: readonly number[],
) {
  const latest = new Map<string, number>();
  return sources.some((source) => {
    const fingerprint = JSON.stringify([uris[source], dateIdentity(dates[source])]);
    const crossed = (latest.get(fingerprint) ?? -1) > source;
    latest.set(fingerprint, source);
    return crossed;
  });
}

function fitsPositionalBudget(sources: readonly number[]) {
  // Match occurrence_moves.py. One contiguous run of up to 100 rows is one
  // Spotify range. Its first source orders it relative to the other ranges.
  const tails: number[] = [];
  let blocks = 0;
  for (let i = 0; i < sources.length;) {
    const source = sources[i]!;
    let length = 1;
    while (length < 100 && sources[i + length] === source + length) length++;
    i += length;
    blocks++;
    let low = 0;
    let high = tails.length;
    while (low < high) {
      const mid = Math.floor((low + high) / 2);
      if (tails[mid]! < source) low = mid + 1;
      else high = mid;
    }
    tails[low] = source;
  }
  const moves = blocks - tails.length;
  const scan = Math.max(1, Math.ceil(sources.length / 50)) + 2;
  return 2 * scan + 5 * (2 * scan + 1) + moves * (scan + 1) <= 750;
}

const inBaselineOrder = (sources: readonly number[]) =>
  sources.every((source, index) => index === 0 || sources[index - 1]! < source);

/** One entry per active lock: its baseline slot, or null when no copy matches it. */
export type LockedSlots = readonly (number | null)[];

/** The queue and worker repeat these rules in workshop_save_plan.py. */
export function commitPreflight(body: CommitBody, locked: LockedSlots = []): CommitPreflight {
  const {
    baseline_track_uris: baseline,
    track_uris: desired,
    sources,
    baseline_added_at: dates,
    baseline_snapshot_id: snapshot,
  } = body;
  const pinned = locked.length > 0;
  const lockMoved = () =>
    locked.some((slot) => slot === null || slot >= sources!.length || sources![slot] !== slot);
  if (!sources || !dates) return blocked("missing_row_provenance");
  if (sources.length === baseline.length && sources.every((source, i) => source === i))
    return { mode: "unchanged" };
  if (sources.includes(null) && baseline.length === desired.length &&
      baseline.every((uri, i) => uri === desired[i]))
    return blocked("same_uri_replacement");

  const retained = sources.filter((source): source is number => source !== null);
  if (retained.length === baseline.length && retained.length === desired.length) {
    if (!pinned && baseline.length > 100 && new Set(baseline).size === baseline.length)
      return { mode: "replace" };
    if (!fitsPositionalBudget(retained)) return blocked("positional_save_too_large");
    if (crossesIdenticalRows(baseline, dates, retained))
      return blocked("indistinguishable_occurrences");
    if (!snapshot && ambiguousGroups(baseline, dates).size)
      return blocked("occurrence_snapshot_required");
    return { mode: "move" };
  }
  if (!snapshot && ambiguousGroups(baseline, dates).size)
    return blocked("occurrence_snapshot_required");

  if (retained.length === baseline.length && inBaselineOrder(retained)) {
    const start = sources.indexOf(null);
    const stop = start + desired.length - baseline.length;
    if (sources.slice(start, stop).every((source) => source === null))
      return lockMoved() ? blocked("pin_moved") : { mode: "add" };
  }
  if (retained.length === desired.length && inBaselineOrder(retained)) {
    const remaining = new Set(desired);
    const retainedSources = new Set(retained);
    if (!baseline.some((uri, i) => !retainedSources.has(i) && remaining.has(uri)))
      return lockMoved() ? blocked("pin_moved") : { mode: "remove" };
  }
  return pinned ? blocked("pin_unresolved") : { mode: "replace" };
}
