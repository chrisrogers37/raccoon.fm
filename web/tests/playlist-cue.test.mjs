import assert from "node:assert/strict";
import test from "node:test";
import {
  playlistCues,
  playlistDetail,
  playlistLabel,
} from "../src/components/playlist-cue.ts";

test("only a repeated name gets the end of the ID and the size", () => {
  const rows = [
    { id: "aaaa1111", name: "Late Drive", track_count: 555 },
    { id: "bbbb2222", name: " late drive", track_count: 1 },
    { id: "cccc3333", name: "Late Drive", track_count: null },
    { id: "dddd4444", name: "Late Drive" },
    { id: "eeee5555", name: "Sunday", track_count: 9 },
  ];
  const cues = playlistCues(rows);
  assert.deepEqual(
    rows.map((row) => playlistLabel(row, cues)),
    [
      "Late Drive · ID ending 1111 · 555 tracks",
      " late drive · ID ending 2222 · 1 track",
      "Late Drive · ID ending 3333 · Count unavailable",
      "Late Drive · ID ending 4444",
      "Sunday",
    ],
  );
  assert.equal(playlistDetail(undefined, cues), "");
});

test("the end of the ID grows until it is unique, and a playlist listed twice is no twin", () => {
  const cues = playlistCues([
    { id: "x1abcd", name: "A" },
    { id: "y2abcd", name: "A" },
  ]);
  assert.equal(cues.get("x1abcd"), "ID ending 1abcd");
  assert.equal(cues.get("y2abcd"), "ID ending 2abcd");
  const same = { id: "x1abcd", name: "A" };
  assert.equal(playlistCues([same, same]).size, 0);
});
