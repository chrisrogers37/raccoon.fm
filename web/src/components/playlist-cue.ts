interface Row {
  id: string;
  name: string;
  track_count?: number | null;
}
export const playlistSize = (count: number | null) =>
  count === null
    ? "Count unavailable"
    : `${count} ${count === 1 ? "track" : "tracks"}`;
/** The end of the ID for each repeated name. Pass the full list: filtering must never change a cue. */
export function playlistCues(rows: readonly Row[]): Map<string, string> {
  const groups = new Map<string, Set<string>>();
  for (const row of rows) {
    const name = row.name.trim().toLocaleLowerCase();
    const ids = groups.get(name) ?? new Set<string>();
    groups.set(name, ids.add(row.id));
  }
  const cues = new Map<string, string>();
  for (const group of groups.values()) {
    if (group.size < 2) continue;
    const ids = [...group];
    for (const id of ids) {
      let n = 4;
      while (
        n < id.length &&
        ids.some((other) => other !== id && other.endsWith(id.slice(-n)))
      )
        n++;
      cues.set(id, "ID ending " + id.slice(-n));
    }
  }
  return cues;
}
/** What tells a repeated name apart, or nothing. */
export function playlistDetail(
  row: Row | undefined,
  cues: ReadonlyMap<string, string>,
): string {
  const cue = row && cues.get(row.id);
  if (!cue) return "";
  return row.track_count === undefined
    ? cue
    : cue + " · " + playlistSize(row.track_count);
}
/** The name, and what tells it apart where the name is repeated. */
export function playlistLabel(
  row: Row,
  cues: ReadonlyMap<string, string>,
): string {
  const detail = playlistDetail(row, cues);
  return detail ? row.name + " · " + detail : row.name;
}
