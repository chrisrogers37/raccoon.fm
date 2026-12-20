import { record } from "../../api/guards";
import {
  readRoutineStorage,
  STARTER_DRAFT_KEY,
  STARTER_PENDING_KEY,
  starterStorageFallback,
  writeRoutineStorage,
} from "../../auth/browser-storage";

export const weekdays = [
  ["sun", "Sunday"],
  ["mon", "Monday"],
  ["tue", "Tuesday"],
  ["wed", "Wednesday"],
  ["thu", "Thursday"],
  ["fri", "Friday"],
  ["sat", "Saturday"],
] as const;
const validZones = new Set<string>();
type Weekday = (typeof weekdays)[number][0];
export type StarterSchedule = {
  kind: "daily" | "weekly";
  weekday: Weekday;
  time: string;
  timezone: string;
};
export type StarterDraft = {
  version: 1;
  target: string;
  scope: string;
  timing: StarterSchedule;
};
export type PendingStarter = { key: string; target: string; scope: string };

export const isStarterPlaylistId = (value: unknown): value is string =>
  typeof value === "string" && /^[a-zA-Z0-9]{1,255}$/u.test(value);

export function suggestStarterSchedule(now = new Date()): StarterSchedule {
  const tomorrow = new Date(
    now.getFullYear(),
    now.getMonth(),
    now.getDate() + 1,
    9,
  );
  return {
    kind: "weekly",
    weekday: weekdays[tomorrow.getDay()]![0],
    time: "09:00",
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
  };
}

export function validStarterSchedule(value: unknown): value is StarterSchedule {
  if (
    !record(value) ||
    (value.kind !== "daily" && value.kind !== "weekly") ||
    !weekdays.some(([day]) => day === value.weekday) ||
    typeof value.time !== "string" ||
    !/^([01][0-9]|2[0-3]):[0-5][0-9]$/u.test(value.time) ||
    typeof value.timezone !== "string" ||
    !/^[A-Za-z][A-Za-z_0-9+-]*(\/[A-Za-z_0-9+-]+)*$/u.test(value.timezone)
  )
    return false;
  if (validZones.has(value.timezone)) return true;
  try {
    new Intl.DateTimeFormat(undefined, { timeZone: value.timezone });
    validZones.add(value.timezone);
    return true;
  } catch {
    return false;
  }
}

export function starterTimingBody({
  kind,
  weekday,
  time,
  timezone,
}: StarterSchedule) {
  return { kind, ...(kind === "weekly" ? { weekday } : {}), time, timezone };
}

export function starterScheduleLabel(timing: StarterSchedule) {
  const cadence =
    timing.kind === "daily"
      ? "Every day"
      : `Every ${weekdays.find(([day]) => day === timing.weekday)?.[1]}`;
  return `${cadence} at ${timing.time || "—"} · ${timing.timezone || "Select a time zone"}`;
}

type StarterStorageKey = typeof STARTER_DRAFT_KEY | typeof STARTER_PENDING_KEY;

function read(key: StarterStorageKey): unknown {
  try {
    const raw = starterStorageFallback.has(key)
      ? starterStorageFallback.get(key)
      : readRoutineStorage(key);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function write(key: StarterStorageKey, value: StarterDraft | PendingStarter | null) {
  const raw = value === null ? null : JSON.stringify(value);
  try {
    writeRoutineStorage(key, raw);
    starterStorageFallback.delete(key);
    return true;
  } catch {
    starterStorageFallback.set(key, raw);
    return false;
  }
}

export const writeStarterDraft = (draft: StarterDraft | null) =>
  write(STARTER_DRAFT_KEY, draft);
export const writePendingStarter = (pending: PendingStarter | null) =>
  write(STARTER_PENDING_KEY, pending);

export function readStarterDraft(scope: string | null): StarterDraft | null {
  const value = read(STARTER_DRAFT_KEY);
  if (
    scope &&
    record(value) &&
    Object.keys(value).length === 4 &&
    value.version === 1 &&
    value.scope === scope &&
    isStarterPlaylistId(value.target) &&
    record(value.timing) &&
    Object.keys(value.timing).length === 4 &&
    validStarterSchedule(value.timing)
  )
    return { version: 1, scope, target: value.target, timing: value.timing };
  writeStarterDraft(null);
  return null;
}

export function readPendingStarter(
  scope: string | null,
): PendingStarter | null {
  const value = read(STARTER_PENDING_KEY);
  if (
    scope &&
    record(value) &&
    Object.keys(value).length === 3 &&
    value.scope === scope &&
    isStarterPlaylistId(value.target) &&
    typeof value.key === "string" &&
    /^[A-Za-z0-9_-]{1,128}$/u.test(value.key)
  )
    return { scope, target: value.target, key: value.key };
  writePendingStarter(null);
  return null;
}
