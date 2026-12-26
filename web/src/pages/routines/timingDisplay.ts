import { createElement, useEffect, useReducer } from "react";
import type { RoutineRow } from "../../api/contracts";

type Timing = RoutineRow["timing"];

export const scheduledShufflesPaused = "Scheduled shuffle runs are paused for everyone.";

/** The time zone that a new routine starts with. */
export const deviceTimeZone = () => Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";

/** The timing text with its zone, naming the zone only once. */
export function timingLine(timing: Timing, missingZone?: string): string {
  const zone = timing.effective_timezone ?? missingZone;
  return zone && !timing.text.toLowerCase().includes(zone.toLowerCase())
    ? `${timing.text} · ${zone}`
    : timing.text;
}

/** Plain explanation for a routine that runs on the scheduler's own clock. */
export function legacyTimingNote(timing: Timing): string {
  const zone = timing.effective_timezone
    ? ` (${timing.effective_timezone})`
    : "";
  return `This routine runs on the scheduler's clock${zone}. Change its timing to pick a timezone.`;
}

/** A moment in the supplied zone, or the viewer's local time when omitted. */
export function formatNextRun(instant: string | number, timeZone?: string): string {
  return new Date(instant).toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    timeZoneName: "short",
    timeZone,
  });
}

function workerInstant(iso: string | null): number | null {
  // Offset-free strings would otherwise be interpreted in the viewer's time zone.
  if (typeof iso !== "string" ||
      !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})$/u.test(iso)) {
    return null;
  }
  // Date.parse can roll impossible calendar dates into the following month.
  if (new Date(iso.slice(0, 10)).getUTCDate() !== Number(iso.slice(8, 10))) return null;
  const instant = Date.parse(iso);
  return Number.isFinite(instant) ? instant : null;
}

export function nextRunDisplay(
  row: RoutineRow,
  now: number,
  localZone?: string,
): { label: string; expiresAt?: number } {
  const { status, starter_timing: starter, next_run_at } = row.registration;
  const unavailable = { label: "Unavailable" };
  if (row.state === "paused" || status === "paused") return { label: "Paused" };
  if (row.state === "workspace_paused" || status === "workspace_paused") return { label: "Workspace paused" };
  if (!row.schedule.target_playlist_id || !row.schedule.is_enabled ||
      row.graph?.role === "linked" || row.graph?.reason) return unavailable;
  if (starter?.state === "due") return { label: "Catching up" };
  if (starter?.state === "pending") return { label: "Waiting for scheduler registration" };
  if (row.state !== "active" || status !== "registered") return unavailable;

  const instant = workerInstant(next_run_at);
  const zone = row.timing.effective_timezone;
  if (instant === null || typeof zone !== "string" || !zone) return unavailable;
  if (instant <= now) return { label: "Time passed. Refresh for an update." };

  try {
    const date = new Date(instant);
    const routine = formatNextRun(instant, zone);
    // Compare wall clocks on the scheduled date, including daylight saving and date changes.
    const sameTime = date.toLocaleString(undefined, { timeZone: localZone }) ===
      date.toLocaleString(undefined, { timeZone: zone });
    return {
      label: sameTime ? routine : `${routine}\nYour time: ${formatNextRun(instant, localZone)}`,
      expiresAt: instant,
    };
  } catch {
    // An unsupported routine zone must never silently become the viewer's zone.
    return unavailable;
  }
}

/** When a run started, in its routine's zone, or null when that is not known. */
export function runTime(started: unknown, zone?: string | null): string | null {
  const instant = typeof started === "string" ? workerInstant(started) : null;
  if (instant === null) return null;
  try {
    return formatNextRun(instant, zone ?? undefined);
  } catch {
    // The text names its zone, so the viewer's cannot be mistaken for an unsupported one.
    return formatNextRun(instant);
  }
}

/** Expire a displayed time in place. The existing refresh controls read a new slot. */
export function NextRunTime({ row, stale, className }: { row: RoutineRow; stale: boolean; className?: string }) {
  const { label, expiresAt } = nextRunDisplay(row, Date.now());
  const [, tick] = useReducer((value: number) => value + 1, 0);
  // Re-arm after every render, including the tick that follows a capped or early timeout.
  useEffect(() => {
    if (expiresAt === undefined) return;
    // A slot may be farther away than the maximum browser timeout.
    const timer = window.setTimeout(tick, Math.min(expiresAt - Date.now(), 2_147_483_647));
    return () => window.clearTimeout(timer);
  });
  // The label may put the viewer's time on a second line.
  return createElement("p", { className: className ? `${className} whitespace-pre-line` : "whitespace-pre-line" },
    `${stale ? "Last known next run" : "Next run"}: ${label}`);
}
