import type {
  Algorithm,
  ShuffleParams,
  WorkshopContext,
} from "../../../api/contracts.ts";
import { sameOption, startingAlgorithm } from "../../library/model.ts";
import type { DeepReadonly, Occurrence } from "../core/types.ts";
import type { ExternalIntent, Snapshot, TrackLock } from "./types.ts";

export const pinSnapshotRequiredMessage =
  "Choose Check current Spotify, then Reload from Spotify before changing the lock for this copy. Your edits stay until you confirm reload.";
export const pinCompleteDatesRequiredMessage =
  "Check current Spotify, then Reload from Spotify to refresh the dates for every copy before changing this lock.";

const pinSnapshotRows = new WeakMap<
  readonly Occurrence[],
  { required: ReadonlySet<string>; unknownDateUris: ReadonlySet<string> }
>();
function pinSnapshotRequirements(baseline: readonly Occurrence[]) {
  const cached = pinSnapshotRows.get(baseline);
  if (cached) return cached;

  const required = new Set<string>();
  const unknownDateUris = new Set<string>();
  const firstByInstant = new Map<string, string>();
  for (const copy of baseline) {
    const instant = stamp(copy.track.added_at);
    if (instant === null) {
      unknownDateUris.add(copy.uri);
      continue;
    }
    const identity = JSON.stringify([copy.uri, instant]);
    const first = firstByInstant.get(identity);
    if (first === undefined) firstByInstant.set(identity, copy.key);
    else {
      required.add(first);
      required.add(copy.key);
    }
  }
  if (unknownDateUris.size)
    for (const copy of baseline)
      if (unknownDateUris.has(copy.uri)) required.add(copy.key);
  const requirements = { required, unknownDateUris };
  pinSnapshotRows.set(baseline, requirements);
  return requirements;
}

export function requiresPinSnapshot(baseline: readonly Occurrence[], key: string): boolean {
  return pinSnapshotRequirements(baseline).required.has(key);
}

export function pinTierChangeNeedsCompleteDates(
  baseline: readonly Occurrence[],
  lock: TrackLock,
): boolean {
  return lock.occurrence_snapshot_id === undefined &&
    stamp(lock.added_at) !== null &&
    pinSnapshotRequirements(baseline).unknownDateUris.has(lock.track_uri);
}

/** A saved option wins over the method's own default. */
export function parameterDefaults(
  algorithm: Algorithm,
  saved: ShuffleParams = {},
): Record<string, string> {
  return Object.fromEntries(
    Object.entries(algorithm.parameters).map(([key, p]) => [
      key,
      String(saved[key as keyof ShuffleParams] ?? p.default),
    ]),
  );
}
type Starting = DeepReadonly<
  Pick<WorkshopContext, "algorithms" | "shuffle_method" | "shuffle_defaults">
>;
/** What the tool starts from: the playlist's own method, then the user's default. */
const starts = (context: Starting) => [
  context.shuffle_method,
  context.shuffle_defaults,
];
export function startingValues(
  context: Starting,
  algorithm: Algorithm,
): Record<string, string> {
  return parameterDefaults(
    algorithm,
    starts(context).find((start) => start?.algorithm === algorithm.class_name)
      ?.params,
  );
}
export function startingShuffle(
  context: Starting,
): { selected: string; values: Record<string, string> } | undefined {
  const algorithm =
    startingAlgorithm(context.algorithms, starts(context)) ??
    context.algorithms[0];
  return (
    algorithm && {
      selected: algorithm.class_name,
      values: startingValues(context, algorithm as Algorithm),
    }
  );
}
/**
 * Whether the controls show exactly what this playlist has saved. A doubted
 * method counts as not saved until the next answer brings a new one.
 */
export function showsSaved(
  context: Starting,
  selected: string,
  values: Readonly<Record<string, string>>,
  doubted?: Starting["shuffle_method"],
): boolean {
  const saved = context.shuffle_method,
    algorithm = context.algorithms.find((a) => a.class_name === selected);
  if (!saved || saved === doubted || !algorithm || saved.algorithm !== selected)
    return false;
  return Object.entries(
    parameterDefaults(algorithm as Algorithm, saved.params),
  ).every(([key, value]) => sameOption(values[key], value));
}
export function parameterErrors(
  algorithm: Algorithm,
  values: Readonly<Record<string, string>>,
): Record<string, string> {
  const errors: Record<string, string> = {};
  for (const [key, p] of Object.entries(algorithm.parameters)) {
    const value = values[key] ?? "";
    if (p.type === "string") {
      if (!p.options.includes(value))
        errors[key] = "Choose one of the listed options.";
      continue;
    }
    const number = Number(value);
    if (!value.trim() || !Number.isFinite(number))
      errors[key] = "Enter a number.";
    else if (p.type === "integer" && !Number.isInteger(number))
      errors[key] = "Enter a whole number.";
    else if (p.min !== undefined && number < p.min)
      errors[key] = `Enter at least ${p.min}.`;
    else if (p.max !== undefined && number > p.max)
      errors[key] = `Enter at most ${p.max}.`;
  }
  return errors;
}
const lockActive = (
  l: Pick<TrackLock, "lock_tier" | "expires_at">,
  now: number,
) =>
  l.lock_tier === "super" ||
  l.expires_at === null ||
  (snapshotDate(l.expires_at)?.getTime() ?? 0) > now;
export interface LockResolution {
  /** Draft rows held, by occurrence key. */
  held: Record<string, boolean>;
  /** The pin holding each held row. */
  byKey: Record<string, TrackLock>;
  /** The rows each pin holds (never more than one). */
  keysByLock: Record<number, string[]>;
  /** Pins whose row cannot be told from another copy; they hold nothing. */
  conflicts: Record<number, string>;
  /** Saved rows claimed by more than one pin. */
  overlappingRows: Record<string, string>;
}
const stamp = (value: string | null | undefined) =>
  snapshotDate(value ?? null)?.getTime() ?? null;
function compatiblePinDates(
  pinned: string | null | undefined,
  observed: string | null | undefined,
): boolean {
  const pinnedDate = stamp(pinned);
  const observedDate = stamp(observed);
  if ((pinned !== null && pinnedDate === null) ||
      (observed !== null && observedDate === null))
    return false;
  return pinned === null || observed === null || pinnedDate === observedDate;
}

type LockRow = { key: string; uri: string; added_at?: string | null };
type PinCopy = { key: string; date: number | null; position: number };
export type PinGroupKnowledge =
  | {
      kind: "verified";
      date: number;
      count: number;
      uniqueOnSnapshot?: { snapshotId: string; position: number };
    }
  | { kind: "snapshot-bound" }
  | { kind: "contracted" };

function pinCopies(rows: readonly LockRow[], lock: TrackLock): PinCopy[] {
  return rows.flatMap((row, position) =>
    row.uri === lock.track_uri ? [{ key: row.key, date: stamp(row.added_at), position }] : [],
  );
}

function legacyCandidates(copies: readonly PinCopy[], made: number | null) {
  return copies.filter(({ date }) => made !== null && date !== null && date <= made);
}

function sharedDate(copies: readonly PinCopy[]) {
  const date = copies[0]?.date ?? null;
  return copies.every((copy) => copy.date === date) ? date : null;
}

/**
 * Keep the minimum number of matching copies already seen for each pin. A verified loss with survivors
 * makes the pin unresolved until the pin is replaced or a save is confirmed.
 */
export function observePinGroups(
  rows: readonly LockRow[],
  locks: readonly TrackLock[],
  previous: ReadonlyMap<number, PinGroupKnowledge>,
  now = Date.now(),
  baselineSnapshotId?: string,
): Map<number, PinGroupKnowledge> {
  const groups = new Map<number, PinGroupKnowledge>();
  for (const lock of locks) {
    if (!lockActive(lock, now)) continue;
    const prior = previous.get(lock.id);
    const fingerprint = stamp(lock.added_at);
    if (lock.occurrence_snapshot_id !== undefined) {
      groups.set(lock.id, { kind: "snapshot-bound" });
      continue;
    }
    if (prior?.kind === "contracted") {
      groups.set(lock.id, prior);
      continue;
    }
    const verified = prior?.kind === "verified" &&
      (fingerprint === null || prior.date === fingerprint)
      ? prior
      : undefined;
    const copies = pinCopies(rows, lock);
    // A pin can lose its snapshot proof once the returned date identifies one copy.
    if (
      prior?.kind === "snapshot-bound" &&
      (fingerprint === null ||
        copies.some((copy) => copy.date === null) ||
        copies.filter((copy) => copy.date === fingerprint).length !== 1)
    ) {
      groups.set(lock.id, prior);
      continue;
    }
    // Legacy candidates can agree on the date even when the saved slot is stale.
    const date = fingerprint ?? verified?.date ??
      sharedDate(legacyCandidates(copies, stamp(lock.created_at)));
    if (date === null) continue;
    const matches = copies.filter((copy) => copy.date === date);
    const incomplete = copies.some((copy) => copy.date === null);
    // Missing dates can hide additional matches but cannot undo a match we saw.
    const count = incomplete ? Math.max(matches.length, verified?.count ?? 0) : matches.length;
    if (count === 0) continue;
    // A count from an incomplete read cannot establish uniqueness.
    const uniqueOnSnapshot = incomplete
      ? verified?.uniqueOnSnapshot
      : baselineSnapshotId && fingerprint !== null && matches.length === 1
        ? { snapshotId: baselineSnapshotId, position: matches[0]!.position }
        : undefined;
    groups.set(lock.id, verified && count < verified.count
      ? { kind: "contracted" }
      : { kind: "verified", date, count, ...(uniqueOnSnapshot && { uniqueOnSnapshot }) });
  }
  return groups;
}

/**
 * Find each pin's saved row before checking whether it is still in the draft.
 * Snapshot-bound pins require the observed revision, slot and URI. A returned
 * date must agree with the pin when present.
 * A tie between other dated copies requires a row confirmed on this baseline.
 * A legacy pin can also use that slot for identical predating copies.
 * An ambiguous pin holds nothing and is reported as a conflict.
 */
export function resolveLocks(
  baseline: readonly LockRow[],
  working: readonly { key: string; uri: string }[],
  locks: readonly TrackLock[],
  known: ReadonlyMap<number, string> = new Map(),
  now = Date.now(),
  groups?: ReadonlyMap<number, PinGroupKnowledge>,
  baselineSnapshotId?: string,
): LockResolution {
  const out: LockResolution = {
    held: {},
    byKey: {},
    keysByLock: {},
    conflicts: {},
    overlappingRows: {},
  };
  const saved = new Map(baseline.map((r) => [r.key, r]));
  const inDraft = new Map(working.map((r) => [r.key, r.uri]));
  const claims = new Map<string, TrackLock[]>();
  for (const lock of locks) {
    if (!lockActive(lock, now)) continue;
    const copies = pinCopies(baseline, lock),
      pinned = saved.get(known.get(lock.id) ?? ""),
      pinnedRow = pinned?.uri === lock.track_uri ? pinned : undefined,
      atSlot = baseline[lock.position],
      slotRow = atSlot?.uri === lock.track_uri ? atSlot : undefined,
      fingerprint = stamp(lock.added_at),
      group = groups?.get(lock.id),
      occurrenceSnapshotId = lock.occurrence_snapshot_id,
      unknown = copies.some((copy) => copy.date === null);
    let keys: string[] | null;
    if (occurrenceSnapshotId !== undefined) {
      keys =
        occurrenceSnapshotId === baselineSnapshotId &&
        slotRow &&
        compatiblePinDates(lock.added_at, slotRow.added_at)
          ? [slotRow.key]
          : null;
    } else if (group?.kind === "contracted" || group?.kind === "snapshot-bound") {
      keys = null;
    } else if (fingerprint !== null) {
      const match = copies.filter((copy) => copy.date === fingerprint);
      const confirmed = baselineSnapshotId && pinnedRow && slotRow?.key === pinnedRow.key &&
        match.some((copy) => copy.key === pinnedRow.key);
      const unique = group?.kind === "verified" && group.date === fingerprint && group.count === 1
        ? group.uniqueOnSnapshot
        : undefined;
      if (confirmed) keys = [pinnedRow.key];
      else if (unknown) keys =
        unique && unique.snapshotId === baselineSnapshotId &&
        match.length === 1 && match[0]!.position === unique.position
          ? [match[0]!.key]
          : null;
      else keys = match.length <= 1 ? match.map((copy) => copy.key) : null;
    } else if (group || copies.some((copy) => copy.date !== null)) {
      const made = stamp(lock.created_at);
      const before = legacyCandidates(copies, made);
      if (unknown || made === null) keys = null;
      else if (before.length <= 1) keys = before.map((copy) => copy.key);
      else if (slotRow && sharedDate(before) !== null && before.some((copy) => copy.key === slotRow.key))
        keys = [slotRow.key];
      else keys = null;
    } else if (pinnedRow) {
      keys = [pinnedRow.key];
    } else if (slotRow) {
      keys = [slotRow.key];
    } else keys = copies.length <= 1 ? copies.map((r) => r.key) : null;
    out.keysByLock[lock.id] = [];
    if (keys === null) {
      out.conflicts[lock.id] =
        occurrenceSnapshotId !== undefined || group?.kind === "snapshot-bound"
          ? "Workshop cannot tell which copy was pinned. Check current Spotify, then Reload from Spotify. If the pin is still unresolved, choose Remove this lock in Track locks and pin the copy you want."
          : "Workshop cannot tell which copy was pinned. Choose Remove this lock in Track locks, then pin the copy you want.";
      continue;
    }
    for (const key of keys) {
      const pins = claims.get(key);
      if (pins) pins.push(lock);
      else claims.set(key, [lock]);
    }
  }
  // Evaluate overlap on the saved rows before projecting any holds into the draft.
  for (const [key, pins] of claims) {
    if (pins.length > 1) {
      const message =
        "More than one saved lock points to this copy. In Track locks, use Remove this lock on the lock you want to release.";
      out.overlappingRows[key] = message;
      for (const pin of pins) out.conflicts[pin.id] = message;
      continue;
    }
    const pin = pins[0]!;
    if (inDraft.get(key) !== pin.track_uri) continue;
    out.keysByLock[pin.id] = [key];
    out.held[key] = true;
    out.byKey[key] = pin;
  }
  return out;
}
/**
 * The baseline slot of each active lock as the save check will see it, including
 * locks whose row has left the draft. Follows ObservedPinRows.resolve_locks: the
 * server has no memory of this session, and reads an undated lock only at its
 * saved slot unless another lock carries a date or revision.
 */
export function savedLockSlots(
  baseline: readonly LockRow[],
  locks: readonly TrackLock[],
  baselineSnapshotId?: string,
  now = Date.now(),
): (number | null)[] {
  const active = locks.filter((lock) => lockActive(lock, now));
  const identified = (lock: TrackLock) =>
    stamp(lock.added_at) !== null || lock.occurrence_snapshot_id !== undefined;
  const mixed = active.some(identified);
  const resolution = resolveLocks(
    baseline, baseline, active, undefined, now, undefined, baselineSnapshotId,
  );
  const positions = new Map(baseline.map((row, position) => [row.key, position]));
  const slots = active.map((lock) => {
    const byDate = mixed && lock.created_at !== null &&
      baseline.some((row) => row.uri === lock.track_uri && stamp(row.added_at) !== null);
    if (!identified(lock) && !byDate)
      return baseline[lock.position]?.uri === lock.track_uri ? lock.position : null;
    return positions.get(resolution.keysByLock[lock.id]?.[0] ?? "") ?? null;
  });
  // Two locks on one copy leave the server unable to place either.
  return slots.map((slot, i) => (slots.indexOf(slot) === i ? slot : null));
}
export function lockLabel(
  lock: Pick<TrackLock, "lock_tier" | "expires_at">,
): string {
  return lock.lock_tier === "super"
    ? "Super-locked"
    : lock.expires_at && Number.isFinite(Date.parse(lock.expires_at))
      ? `Locked until ${snapshotDate(lock.expires_at)!.toLocaleDateString()}`
      : "Locked";
}
export function lockAction(
  lock: Pick<TrackLock, "lock_tier"> | undefined,
): string {
  return !lock
    ? "Lock for 30 days"
    : lock.lock_tier === "standard"
      ? "Lock permanently"
      : "Unlock";
}
export function externalIntent(value: string): ExternalIntent {
  const input = value.trim();
  if (!input) throw Error("Enter a playlist link or a playlist name.");
  if (input.length > 200) throw Error("Use at most 200 characters.");
  return /^(?:https?:\/\/|spotify:playlist:)/iu.test(input) ||
    /^[A-Za-z0-9]{22}$/u.test(input)
    ? { url: input }
    : { query: input };
}
export function duration(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return "Duration unavailable";
  const seconds = Math.floor(ms / 1000);
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}
export function snapshotType(type: string): string {
  return (
    (
      {
        auto_pre_shuffle: "Pre-shuffle",
        auto_pre_raid: "Pre-Collect",
        auto_pre_commit: "Workshop backup",
        auto_pre_rotate: "Before rotation",
        auto_pre_drip: "Before Drip",
        scheduled_pre_execution: "Auto-backup",
        manual: "Manual",
      } as Record<string, string>
    )[type] ?? "Snapshot"
  );
}
export function snapshotDate(value: string | null): Date | null {
  if (!value) return null;
  const d = new Date(
    /(?:Z|[+-]\d{2}:\d{2})$/iu.test(value) ? value : `${value}Z`,
  );
  return Number.isFinite(d.getTime()) ? d : null;
}
export function groupSnapshots<T extends Pick<Snapshot, "created_at">>(
  snapshots: readonly T[],
  now = Date.now(),
): { label: string; snapshots: T[] }[] {
  const today = new Date(now);
  today.setHours(0, 0, 0, 0);
  const yesterday = new Date(today);
  yesterday.setDate(yesterday.getDate() - 1);
  const groups = [
    { label: "Today", snapshots: [] as T[] },
    { label: "Yesterday", snapshots: [] as T[] },
    { label: "Older", snapshots: [] as T[] },
  ];
  for (const snapshot of snapshots) {
    const date = snapshotDate(snapshot.created_at);
    const i = date && date >= today ? 0 : date && date >= yesterday ? 1 : 2;
    groups[i]!.snapshots.push(snapshot);
  }
  return groups.filter((g) => g.snapshots.length > 0);
}
export function trackDifference(count: number, current: number): string {
  const delta = count - current;
  return delta === 0
    ? "Same track count"
    : `${delta > 0 ? "+" : "−"}${Math.abs(delta)} track${Math.abs(delta) === 1 ? "" : "s"}`;
}
export function relativeTime(value: string | null, now = Date.now()): string {
  const date = snapshotDate(value);
  if (!date) return "Date unavailable";
  const age = Math.max(0, now - date.getTime());
  if (age < 60000) return "Just now";
  if (age < 3600000) {
    const n = Math.floor(age / 60000);
    return `${n} minute${n === 1 ? "" : "s"} ago`;
  }
  if (age < 86400000) {
    const n = Math.floor(age / 3600000);
    return `${n} hour${n === 1 ? "" : "s"} ago`;
  }
  return date.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}
