import { record } from "../../api/guards";
import {
  EDIT_PENDING_PREFIX,
  STARTER_DRAFT_KEY,
  STARTER_PENDING_KEY,
  starterStorageFallback,
} from "../../auth/browser-storage";
import { deviceTimeZone } from "./timingDisplay";

import { weekdays } from "./futureRuns";
export { weekdays };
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
    timezone: deviceTimeZone(),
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

function read(key: string): unknown {
  try {
    const raw = starterStorageFallback.has(key)
      ? starterStorageFallback.get(key)
      : window.sessionStorage.getItem(key);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function write(key: string, value: StarterDraft | PendingStarter | string | null) {
  const raw = value === null ? null : JSON.stringify(value);
  try {
    if (raw === null) window.sessionStorage.removeItem(key);
    else window.sessionStorage.setItem(key, raw);
    starterStorageFallback.delete(key);
    return true;
  } catch {
    starterStorageFallback.set(key, raw);
    return false;
  }
}

// A lost edit response must survive reload without retaining the signed request.
export function pendingEdit(scope: string) {
  const key = read(EDIT_PENDING_PREFIX + scope);
  return typeof key === "string" && /^[A-Za-z0-9_-]{1,128}$/u.test(key) ? key : null;
}
export const rememberEdit = (scope: string, key: string | null) =>
  write(EDIT_PENDING_PREFIX + scope, key);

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
