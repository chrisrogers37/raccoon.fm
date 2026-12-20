import { digest, record, trackURI } from "../../../api/guards.ts";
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
  DraftTrackLabel,
  NamedDraft,
  NamedDraftWrite,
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
    !Object.keys(value).every((key) =>
      ["version", "fingerprint", "baseline_count", "snapshot_id", "sources", "additions"].includes(key),
    ) ||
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
  if ("additions" in value) {
    if (!record(value.additions)) return false;
    for (const [key, track] of Object.entries(value.additions)) {
      if (!/^(0|[1-9][0-9]{0,3})$/u.test(key) || value.sources[Number(key)] !== null ||
          !record(track) || !Object.keys(track).every(k => ["name", "artists", "primary_exact"].includes(k)) ||
          !labelText(track.name, 256) || !Array.isArray(track.artists) ||
          ("primary_exact" in track && (track.primary_exact !== true || !track.artists.length)) ||
          track.artists.length > 5 || !track.artists.every((name) => labelText(name, 128)))
        return false;
    }
  }
  return true;
}

const labelText = (value: unknown, limit: number): value is string =>
  typeof value === "string" && !!value.trim() && value.length <= limit;

function boundedLabel(value: string, limit: number) {
  // A UTF-16 slice can split an astral character. Keep the JSON well-formed
  // for the database even at the display length boundary.
  return value.trim().slice(0, limit).replace(/[\u0000\uD800-\uDFFF]/gu, "\uFFFD").trim();
}

function addedLabels(working: Rows, sources: readonly (number | null)[]) {
  const labels: Record<string, DraftTrackLabel> = {};
  let size = 0;
  for (const [index, row] of working.entries()) {
    if (sources[index] !== null) continue;
    const fallback = placeholder(row.uri);
    const name = boundedLabel(row.track.name, 256);
    if (!name || name === fallback.name || name === fallbackLabel(row.uri)) continue;
    const artists = row.track.artists
      .map((artist) => boundedLabel(artist ?? "", 128))
      .filter(Boolean)
      .slice(0, 5);
    // A display label may be truncated or have lost a blank primary. Never give
    // a legacy display string more authority merely because it was saved again.
    const label: DraftTrackLabel = { name, artists };
    if (!row.track.ambiguousPrimary && (!row.restoredAddition || row.exactPrimary) &&
        artists.length && artists[0] === row.track.artists[0])
      label.primary_exact = true;
    size += JSON.stringify(label).length + 8;
    if (size > 250_000) break;
    labels[index] = label;
  }
  return Object.keys(labels).length ? { additions: labels } : {};
}

function isDraftWrite(value: unknown): value is NamedDraftWrite {
  if (!record(value) || typeof value.writeId !== "string" ||
      !/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/u.test(value.writeId) ||
      (value.kind !== "create" && value.kind !== "update" && value.kind !== "delete"))
    return false;
  if (value.kind !== "create" &&
      (!Number.isSafeInteger(value.id) || Number(value.id) < 1 || !labelText(value.revision, 64)))
    return false;
  return value.kind === "delete" || (
    labelText(value.name, 255) && Array.isArray(value.order) &&
    value.order.every(trackURI) && isDraftMap(value.map, value.order.length)
  );
}

export function recoverDraftWrite(key: string): NamedDraftWrite | null {
  try {
    const stored: unknown = JSON.parse(globalThis.sessionStorage.getItem(key) ?? "null");
    return isDraftWrite(stored) ? stored : null;
  } catch {
    return null;
  }
}

export function rememberDraftWrite(key: string, write: NamedDraftWrite | null) {
  try {
    if (write) globalThis.sessionStorage.setItem(key, JSON.stringify(write));
    else globalThis.sessionStorage.removeItem(key);
  } catch {
    // The controller still holds the request when tab storage is unavailable.
  }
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
    ...addedLabels(working, sources),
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

const fallbackLabel = (uri: string) => `Saved track (${uri.split(":")[2] ?? uri})`;
function fresh(uri: string, label?: DeepReadonly<DraftTrackLabel>) {
  const [row] = occurrences([{
    ...placeholder(uri),
    name: label?.name ?? fallbackLabel(uri),
    artists: label?.artists ?? [],
  }]);
  return { ...row!, restoredAddition: true as const, ...(label?.primary_exact && { exactPrimary: true as const }) };
}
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
  return restoreMappedDraft(saved.playlist_id, order, map, baseline, snapshot);
}

export async function restoreMappedDraft(
  identity: string,
  order: readonly string[],
  map: unknown,
  baseline: Rows,
  snapshot: string | undefined,
): Promise<Occurrence[]> {
  if (
    !isDraftMap(map, order.length) ||
    map.baseline_count !== baseline.length ||
    (needsVersion(baseline, map.sources)
      ? map.snapshot_id !== snapshot
      : map.snapshot_id !== null) ||
    map.fingerprint !==
      (await fingerprint(
        identity,
        baseline,
        order,
        map.sources,
        map.snapshot_id,
      ))
  )
    throw Error(unverifiable);
  const rows = map.sources.map((index, i) =>
    index === null ? fresh(order[i]!, map.additions?.[i]) : baseline[index]!,
  );
  if (
    new Set(rows.map((r) => r.key)).size !== rows.length ||
    !sameOrder(uris(rows), order)
  )
    throw Error(unverifiable);
  return rows;
}
