import type { Occurrence } from "../pages/workshop/core/types.ts";

export function summarizeDraft(working: readonly Occurrence[]) {
  let known = 0;
  const runs: { artist: string; start: number; end: number }[] = [];
  const positions = new Map<string, number[]>();
  let run: { artist: string; match: string; start: number } | undefined;

  function finishRun(end: number) {
    if (run && end - run.start + 1 >= 3)
      runs.push({ artist: run.artist, start: run.start, end });
  }

  for (const [index, { uri, track }] of working.entries()) {
    const position = index + 1;
    const copies = positions.get(uri);
    if (copies) copies.push(position);
    else positions.set(uri, [position]);

    const artist = track.artists[0]?.trim().normalize("NFC");
    const match = artist?.toLowerCase();
    if (artist) known++;

    if (run?.match === match) continue;
    finishRun(position - 1);
    run = artist && match ? { artist, match, start: position } : undefined;
  }
  finishRun(working.length);

  const repeats = [...positions.values()].filter((copies) => copies.length > 1);
  return { known, runs, repeats };
}
