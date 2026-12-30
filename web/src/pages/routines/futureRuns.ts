import type { IntervalTiming, RoutineDefinition, RoutineRow } from "../../api/contracts.ts";
import { record } from "../../api/guards.ts";

// Every interval the routine contract allows, in menu order, with its label.
export const intervals: Record<IntervalTiming["interval"], string> = {
  every_6h: "Every 6 hours",
  every_12h: "Every 12 hours",
  daily: "Every day",
  every_3d: "Every 3 days",
  weekly: "Every week",
};

export const weekdays = [
  ["sun", "Sunday"],
  ["mon", "Monday"],
  ["tue", "Tuesday"],
  ["wed", "Wednesday"],
  ["thu", "Thursday"],
  ["fri", "Friday"],
  ["sat", "Saturday"],
] as const;

/** Basic skips locked positions before counting tracks to keep. */
export function basicShuffle(definition: RoutineDefinition) {
  if (definition.job_type !== "shuffle" || definition.algorithm_name !== "BasicShuffle" ||
      !record(definition.algorithm_params)) return null;
  const { keep_first: count = 0 } = definition.algorithm_params;
  if (typeof count !== "number" || !Number.isSafeInteger(count) || count < 0) return null;
  if (!count) return "Shuffle all unlocked songs." + (definition.algorithm_params.keep_first === undefined ? " (Default)" : "");
  return count === 1 ? "Keep the first unlocked song in place and shuffle the rest."
    : "Keep the first " + count + " unlocked songs in place and shuffle the rest.";
}

export function savedShuffle(row: RoutineRow) {
  return !row.graph && row.schedule.target_playlist_id ? basicShuffle(row.definition) : null;
}

// Read only the two simple calendar forms normalized by the server. Never predict a slot.
export function calendarTime({ schedule_type, schedule_value, advanced_cron }: RoutineDefinition) {
  if (advanced_cron || schedule_type !== "cron") return null;
  const clock = /^([0-5]?\d) ([01]?\d|2[0-3]) \* \* (\*|mon|tue|wed|thu|fri|sat|sun)$/u.exec(schedule_value);
  if (!clock) return null;
  const [, minute, hour, day] = clock;
  const time = hour!.padStart(2, "0") + ":" + minute!.padStart(2, "0");
  const weekday = weekdays.find(([value]) => value === day);
  return weekday ? { kind: "weekly" as const, time, weekday: weekday[0], day: weekday[1] }
    : { kind: "daily" as const, time };
}

export function scheduleLabel(definition: RoutineDefinition, saved?: RoutineRow) {
  const { schedule_type, schedule_value, timezone } = definition;
  const schedulerZone = saved?.timing.legacy && saved.timing.effective_timezone;
  const zone = timezone ?? (schedulerZone ? "Scheduler time zone (" + schedulerZone + ")" : "Scheduler time zone");
  if (schedule_type === "interval" && Object.hasOwn(intervals, schedule_value))
    return intervals[schedule_value as IntervalTiming["interval"]] + " · " + zone;
  const calendar = calendarTime(definition);
  if (!calendar) return "Custom schedule · " + schedule_value + " · " + zone;
  return "Every " + (calendar.day ?? "day") + " at " + calendar.time + " · " + zone;
}

export function sameRules(a: RoutineDefinition, b: RoutineDefinition) {
  return a.job_type === b.job_type && a.algorithm_name === b.algorithm_name &&
    a.timezone === b.timezone && a.schedule_type === b.schedule_type &&
    a.schedule_value === b.schedule_value && a.advanced_cron === b.advanced_cron &&
    Object.keys(a.algorithm_params).length === Object.keys(b.algorithm_params).length &&
    Object.entries(a.algorithm_params).every(([key, value]) => value === b.algorithm_params[key]) &&
    a.source_playlist_ids.length === b.source_playlist_ids.length &&
    a.source_playlist_ids.every((value, index) => value === b.source_playlist_ids[index]);
}
