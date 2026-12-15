import type { Occurrence } from "./types.ts";

export type RowEdit = {
  row: Occurrence;
  from: number | null;
  to: number | null;
};
export interface EditSummary {
  added: RowEdit[];
  removed: RowEdit[];
  reordered: RowEdit[];
  kind: "unchanged" | "move" | "swap" | "reordered";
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
  if (end - start > 1) {
    let forward = a[start]!.key === b[end]!.key,
      reverse = a[end]!.key === b[start]!.key;
    for (let i = start; i < end && (forward || reverse); i++) {
      forward &&= a[i + 1]!.key === b[i]!.key;
      reverse &&= a[i]!.key === b[i + 1]!.key;
    }
    if (forward !== reverse)
      return {
        added,
        removed,
        kind: "move",
        reordered: [edit(a[forward ? start : end]!)],
      };
  }
  const reordered = a.filter((row, i) => row.key !== b[i]!.key).map(edit);
  return {
    added,
    removed,
    kind: end - start === 1 ? "swap" : "reordered",
    reordered,
  };
}
