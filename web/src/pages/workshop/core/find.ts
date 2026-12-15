import type { Occurrence } from "./types.ts";

const normalize = (text: string) => text.normalize("NFC").toLocaleLowerCase();

export function findKeys(rows: readonly Occurrence[], input: string): string[] {
  const query = normalize(input.trim());
  if (!query) return [];
  if (/^#[0-9]+$/.test(query)) {
    const row = rows[Number(query.slice(1)) - 1];
    return row ? [row.key] : [];
  }
  const keys: string[] = [];
  for (const { key, track } of rows) {
    if (
      [track.name, ...track.artists, track.album_name].some(
        (text) => text && normalize(text).includes(query),
      )
    )
      keys.push(key);
  }
  return keys;
}
