import type { Occurrence } from "./types.ts";

export type RowEdit = {
  row: Occurrence;
  from: number | null;
  to: number | null;
};
export interface EditSummary {
  added: RowEdit[];
  removed: RowEdit[];
  /** The moved rows of a "move", otherwise every row whose rank changed. */
  reordered: RowEdit[];
  kind: "unchanged" | "move" | "swap" | "reordered";
}

/** The values of a longest sequence that rises from left to right, gaps allowed. */
function longestRising(values: readonly number[]): Set<number> {
  const ends: number[] = [], // where the best sequence of each length ends
    previous: number[] = [];
  values.forEach((value, i) => {
    let low = 0,
      high = ends.length;
    while (low < high) {
      const middle = (low + high) >> 1;
      if (values[ends[middle]!]! < value) low = middle + 1;
      else high = middle;
    }
    previous[i] = ends[low - 1] ?? -1;
    ends[low] = i;
  });
  const kept = new Set<number>();
  for (let i = ends.at(-1) ?? -1; i >= 0; i = previous[i]!) kept.add(values[i]!);
  return kept;
}

// Compare shared rows by rank, but report positions in the original full orders.
export function describeEdits(
  before: readonly Occurrence[],
  after: readonly Occurrence[],
): EditSummary {
  const index = (rows: readonly Occurrence[]) =>
    new Map(rows.map((r, i) => [r.key, i + 1]));
  const from = index(before),
    to = index(after);
  const edit = (row: Occurrence) => ({
    row,
    from: from.get(row.key) ?? null,
    to: to.get(row.key) ?? null,
  });
  const added = after.filter((r) => !from.has(r.key)).map(edit);
  const removed = before.filter((r) => !to.has(r.key)).map(edit);
  const a = before.filter((r) => to.has(r.key)),
    b = after.filter((r) => from.has(r.key));
  let start = 0,
    end = a.length - 1;
  while (start <= end && a[start]!.key === b[start]!.key) start++;
  while (end >= start && a[end]!.key === b[end]!.key) end--;
  if (end < start) return { added, removed, kind: "unchanged", reordered: [] };
  const reordered = a.filter((row, i) => row.key !== b[i]!.key);
  // The rows outside a longest rising sequence are the fewest that explain the
  // new order. They are named if they are at most a third of the rows whose
  // rank changed, so a shuffle still lists all of these.
  const place = (row: Occurrence) => from.get(row.key)!;
  const kept = longestRising(b.slice(start, end + 1).map(place));
  const moved = a.slice(start, end + 1).filter((row) => !kept.has(place(row)));
  if (moved.length * 3 <= reordered.length)
    return { added, removed, kind: "move", reordered: moved.map(edit) };
  return {
    added,
    removed,
    kind: end - start === 1 ? "swap" : "reordered",
    reordered: reordered.map(edit),
  };
}
