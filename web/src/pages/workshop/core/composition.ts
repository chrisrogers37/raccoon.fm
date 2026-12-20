import type { Occurrence } from "./types.ts";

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

  for (const [index, { uri, track }] of working.entries()) {
    const position = index + 1;
    const copies = positions.get(uri);
    if (copies) copies.push(position);
    else positions.set(uri, [position]);

    const artist = track.artists[0]?.trim().normalize("NFC");
    const match = artist?.toLowerCase();
    const named = match && match !== "unknown" && match !== "unknown artist";
    if (artist && named) {
      known++;
      const group = artists.get(match);
      if (group) group.positions.push(position);
      else artists.set(match, { id: match, name: artist, positions: [position] });
    }

    if (named && run?.match === match) continue;
    finishRun(position - 1);
    run = artist && named ? { artist, match, start: position } : undefined;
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
