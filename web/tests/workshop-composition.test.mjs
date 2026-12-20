import assert from "node:assert/strict";
import test from "node:test";
import { workshopContext, workshopTrack } from "../src/fixtures/workshop.ts";
import { summarizeDraft } from "../src/fixtures/workshop-overview.ts";
import { occurrences } from "../src/pages/workshop/core/occurrences.ts";

test("empty and single-row drafts have no runs or repeats", () => {
  assert.deepEqual(summarizeDraft([]), { known: 0, runs: [], repeats: [] });
  assert.deepEqual(summarizeDraft(occurrences([workshopTrack(1)])), {
    known: 1,
    runs: [],
    repeats: [],
  });
});

test("adjacent unknown first credits never form a guest or unknown run", () => {
  const rows = occurrences(
    [[null, "Guest"], [" ", "Guest"], [], [null, "Guest"]].map(
      (artists, i) => ({ ...workshopTrack(i + 1), artists }),
    ),
  );
  assert.deepEqual(summarizeDraft(rows), { known: 0, runs: [], repeats: [] });
});

test("runs use adjacent first credits, normalize names and include a maximal trailing run", () => {
  const credits = [
    ["Other", "Café"],
    ["  Cafe\u0301  ", "Guest"],
    ["CAFÉ"],
    ["café", "Other"],
    ["Café"],
    [null, "Café"],
    ["Café"],
    ["Cafe\u0301"],
    ["  ", "Café"],
    ["Café"],
    [],
    ["Lumen"],
    ["Lumen", "Guest"],
    ["lumen"],
  ];
  const rows = occurrences(
    credits.map((artists, index) => ({
      ...workshopTrack(index + 1),
      artists,
    })),
  );
  assert.deepEqual(summarizeDraft(rows), {
    known: 11,
    runs: [
      { artist: "Café", start: 2, end: 5 },
      { artist: "Lumen", start: 12, end: 14 },
    ],
    repeats: [],
  });
});

test("repeats keep tied copies and order exact URI groups by their first row", () => {
  const rows = occurrences(
    [1, 2, 2, 3, 1, 1].map((id) => ({
      ...workshopTrack(id),
      name: "Same title",
    })),
  );
  assert.equal(rows[0].track.added_at, rows[4].track.added_at);
  assert.deepEqual(summarizeDraft(rows).repeats, [
    [1, 5, 6],
    [2, 3],
  ]);
});

test("the 555-track overview fixture excludes guest credits and distinguishes equal titles", () => {
  const { tracks } = workshopContext("target", "workshop-overview");
  assert.equal(tracks.length, 555);
  assert.equal(tracks[246].artists[1], "Lumen");
  assert.equal(tracks[250].artists[1], "Lumen");
  assert.equal(tracks[40].name, tracks[509].name);
  assert.notEqual(tracks[40].uri, tracks[509].uri);
  assert.deepEqual(summarizeDraft(occurrences(tracks)), {
    known: 553,
    runs: [{ artist: "Lumen", start: 248, end: 250 }],
    repeats: [[41, 418]],
  });
});
