import type { TrackSelection, WorkshopState } from "./types.ts";

// Traversing the playlist, rather than the checks, gives every range and
// move a stable order even when the same recording appears more than once.
export function selectTrack(
  { working, locks }: WorkshopState,
  selection: TrackSelection,
  key: string,
  extend: boolean,
): TrackSelection | { error: string } {
  const end = working.findIndex((row) => row.key === key);
  if (end < 0) return { error: "This track is no longer in the draft." };
  const start = extend ? working.findIndex((row) => row.key === selection.anchor) : -1;
  const keys = new Set(selection.keys);
  if (start < 0) {
    if (locks[key]) return { error: "Held tracks cannot be selected." };
    if (!keys.delete(key)) keys.add(key);
  } else {
    for (let i = Math.min(start, end); i <= Math.max(start, end); i++) {
      const row = working[i]!;
      if (locks[row.key]) return { error: `Track #${i + 1} is held. Select a range without held tracks.` };
      keys.add(row.key);
    }
  }
  return {
    keys: working.filter((row) => keys.has(row.key)).map((row) => row.key),
    anchor: start < 0 ? key : selection.anchor,
    active: key,
  };
}

export function survivingSelection({ working, selection, locks }: WorkshopState) {
  if (!selection) return null;
  const available = new Set(working.filter((row) => !locks[row.key]).map((row) => row.key));
  const keys = selection.keys.filter((key) => available.has(key));
  return {
    keys,
    anchor: selection.anchor && available.has(selection.anchor) ? selection.anchor : null,
    active: selection.active && available.has(selection.active)
      ? selection.active
      : keys[0] ?? available.values().next().value ?? null,
  };
}
