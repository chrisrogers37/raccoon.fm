import { uris } from "../core/occurrences.ts";
import { ambiguousGroups } from "../core/save-plan.ts";
import type { CommitPreflight } from "../core/save-plan.ts";
import type { WorkshopState } from "../core/types.ts";
import type { TrackLock } from "./types.ts";
import type { resolveLocks } from "./model.ts";

/** Describe the evidence behind the save checks. Only preflight and the
 * controller's permissions decide whether the current draft is blocked. */
export function overviewChecks(
  { baseline, working }: Pick<WorkshopState, "baseline" | "working">,
  locks: readonly TrackLock[],
  resolution: ReturnType<typeof resolveLocks>,
  preflight: CommitPreflight,
  unmatched: ReadonlySet<string> = new Set(),
) {
  const saved = new Map(baseline.map((row, i) => [row.key, i + 1]));
  const slots = new Map(working.map((row, i) => [row.key, i + 1]));
  const copies = new Map<string, number[]>();
  working.forEach(({ uri }, i) => {
    const group = copies.get(uri);
    if (group) group.push(i + 1);
    else copies.set(uri, [i + 1]);
  });
  const ambiguous = ambiguousGroups(uris(baseline), baseline.map(row => row.track.added_at));
  const checks = Array.from(ambiguous, ([uri, affected]) => {
    const indices = [...affected].sort((a, b) => a - b);
    const name = baseline[indices[0]!]!.track.name;
    const positions = indices.flatMap(i => slots.get(baseline[i]!.key) ?? []);
    return {
      id: uri, name, positions, count: positions.length,
      label: "Copies to check",
      preview: "Matching or missing dates",
      reason: `Saved ${indices.slice(0, 3).map(i => "#" + (i + 1)).join(", ")}${indices.length > 3 ? "…" : ""} · ` +
        "These copies have matching or missing added dates. Spotify can’t verify every swap. Keep their original order.",
    };
  });
  for (const lock of locks) {
    const keys = resolution.keysByLock[lock.id];
    if (!keys) continue;
    const key = keys[0];
    const current = key && slots.get(key);
    const original = (key && saved.get(key)) || lock.position + 1;
    const replacement = "error" in preflight && preflight.error === "pin_unresolved";
    const disputed = key && unmatched.has(key);
    if (current && current === original && !replacement && !disputed) continue;
    const candidates = copies.get(lock.track_uri) ?? [];
    const row = current ? working[current - 1] : baseline.find(item => item.uri === lock.track_uri);
    const conflict = resolution.conflicts[lock.id];
    const positions = disputed || conflict ? candidates : current ? [current] : [];
    checks.push({
      id: `lock-${lock.id}`, name: row?.track.name ?? lock.track_uri, positions, count: positions.length,
      label: `Lock at #${disputed ? lock.position + 1 : original}`, preview: current ? `Held at #${current}` : "Check lock",
      reason: conflict ? `${conflict} Any matches shown are possible copies only.`
        : disputed ? `Workshop holds #${current}, but the save check can’t confirm the same copy. Check Track locks before cleanup.`
        : current && replacement ? "Replacing the playlist would reset this lock."
        : current ? `This held track moved from saved #${original} to #${current} in the draft.`
        : `No draft row matches the held copy at saved #${original}. Check Track locks before saving.`,
    });
  }
  return { checks, saved, ambiguous };
}
