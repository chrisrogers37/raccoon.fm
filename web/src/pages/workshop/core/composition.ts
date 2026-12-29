import type { Occurrence } from "./types.ts";

function firstArtist(row: Occurrence | undefined) {
  if (!row || row.track.ambiguousPrimary || (row.restoredAddition && !row.exactPrimary)) return;
  const name = row.track.artists[0]?.trim().normalize("NFC");
  if (name && !/^unknown( artist)?$/iu.test(name)) return name;
}

/** Move one song across a neighbor, only if both new neighbors are known
 * to be different first artists. Positions are one-based, including the end. */
export function separateFromRun(rows: readonly Occurrence[], start: number, end: number) {
  const artist = firstArtist(rows[start - 1])?.toLowerCase();
  const different = (row: Occurrence | undefined) => {
    const other = firstArtist(row)?.toLowerCase();
    return !!other && other !== artist;
  };
  if (!artist) return null;
  if (different(rows[end]) && (end + 1 === rows.length || different(rows[end + 1]))) return end + 1;
  if (different(rows[start - 2]) && (start === 2 || different(rows[start - 3]))) return start - 1;
  return null;
}

export function summarizeDraft(working: readonly Occurrence[]) {
  let known = 0;
  const artists = new Map<string, { id: string; name: string; positions: number[] }>();
  const runs: { artist: string; start: number; end: number }[] = [];
  const positions = new Map<string, number[]>();
  let run: { artist: string; match: string; start: number } | undefined;

  function finishRun(end: number) {
    if (run && end - run.start + 1 >= 2)
      runs.push({ artist: run.artist, start: run.start, end });
  }

  for (const [index, row] of working.entries()) {
    const { uri } = row;
    const position = index + 1;
    const copies = positions.get(uri);
    if (copies) copies.push(position);
    else positions.set(uri, [position]);

    const artist = firstArtist(row);
    const match = artist?.toLowerCase();
    if (artist && match) {
      known++;
      const group = artists.get(match);
      if (group) group.positions.push(position);
      else artists.set(match, { id: match, name: artist, positions: [position] });
    }

    if (match && run?.match === match) continue;
    finishRun(position - 1);
    run = artist && match ? { artist, match, start: position } : undefined;
  }
  finishRun(working.length);

  const repeats = [...positions.values()].filter((copies) => copies.length > 1);
  return {
    known,
    artists: [...artists.values()].sort(
      (a, b) => b.positions.length - a.positions.length || a.positions[0]! - b.positions[0]!,
    ),
    runs: runs.sort((a, b) => (b.end - b.start) - (a.end - a.start) || a.start - b.start),
    repeats,
  };
}
