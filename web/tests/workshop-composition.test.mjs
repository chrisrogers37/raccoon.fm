import assert from "node:assert/strict";
import test from "node:test";
import { workshopContext, workshopTrack } from "../src/fixtures/workshop.ts";
import { separateFromRun, summarizeDraft } from "../src/pages/workshop/core/composition.ts";
import { overviewChecks } from "../src/pages/workshop/tools/overview-checks.ts";
import { resolveLocks } from "../src/pages/workshop/tools/model.ts";
import { occurrences } from "../src/pages/workshop/core/occurrences.ts";

test("a run proposal needs a known different neighbor on each side of its landing", () => {
  const rows = occurrences(["A", "A", "A", "B", "A"].map((name, i) =>
    ({ ...workshopTrack(i), artists: [name] })));
  assert.equal(separateFromRun(rows, 1, 3), null);
  assert.equal(separateFromRun(rows.slice(0, 4), 1, 3), 4);
  assert.equal(separateFromRun(rows.slice(0, 4).reverse(), 2, 4), 1);
  const unproven = rows.map((row, i) => i === 1 ? { ...row, restoredAddition: true }
    : i === 3 ? { ...row, track: { ...row.track, ambiguousPrimary: true } } : row);
  assert.deepEqual(summarizeDraft(unproven).runs, []);
  assert.equal(separateFromRun(unproven, 1, 3), null);
});

test("copy evidence follows the affected slots, including offset-equivalent and missing dates", () => {
  const baseline = occurrences([workshopTrack(1), workshopTrack(1, "2026-02-01T12:00:00Z"),
    workshopTrack(1, "2026-01-01T07:00:00-05:00"), workshopTrack(1, null)]);
  const working = [baseline[2], baseline[1], baseline[0]];
  const { checks, ambiguous } = overviewChecks({ working, baseline }, [], resolveLocks([], [], []), { mode: "move" });
  assert.deepEqual([...ambiguous.get(baseline[0].uri)], [0, 2, 3]);
  assert.deepEqual(checks[0].positions, [3, 1]);
  assert.match(checks[0].reason, /#1, #3, #4/);
});

test("Overview distinguishes displaced, absent and unresolved holds from a save verdict", () => {
  const baseline = occurrences([workshopTrack(1), workshopTrack(2), workshopTrack(3), workshopTrack(3)]);
  const working = [baseline[2], baseline[0], baseline[3]];
  const pins = [0, 1, 2].map(i => ({ id: i + 1, track_uri: baseline[i].uri, position: i,
    lock_tier: "super", added_at: baseline[i].track.added_at }));
  const saved = baseline.map(row => ({ ...row, added_at: row.track.added_at }));
  const { checks } = overviewChecks({ working, baseline }, pins, resolveLocks(saved, working, pins), { mode: "move" });
  assert.deepEqual(checks.map(c => c.positions), [[1, 3], [2], [], [1, 3]]);
  assert.match(checks[1].reason, /saved #1 to #2/);
  assert.match(checks[2].reason, /No draft row/);
  assert.match(checks[3].reason, /possible copies only/);
});

test("10,000 copies stay in one repeat group with every position addressable", () => {
  const working = occurrences(Array(10_000).fill(workshopTrack(1)));
  const summary = summarizeDraft(working);
  const { checks } = overviewChecks({ working, baseline: working }, [], resolveLocks([], [], []), { mode: "unchanged" });
  assert.equal(summary.repeats.length, 1);
  assert.equal(summary.runs[0].end, 10_000);
  assert.equal(checks.length, 1);
  assert.equal(checks[0].positions.at(-1), 10_000);
});

test("empty and single-row drafts have no runs or repeats", () => {
  assert.deepEqual(summarizeDraft([]), { known: 0, artists: [], runs: [], repeats: [] });
  const single = summarizeDraft(occurrences([workshopTrack(1)]));
  assert.equal(single.known, 1);
  assert.deepEqual(single.artists[0].positions, [1]);
  assert.deepEqual(single.runs, []);
  assert.deepEqual(single.repeats, []);
});

test("adjacent unknown first credits never form a guest or unknown run", () => {
  const rows = occurrences(
    [[null, "Guest"], [" ", "Guest"], [], ["Unknown Artist", "Guest"], ["unknown"]].map(
      (artists, i) => ({ ...workshopTrack(i + 1), artists }),
    ),
  );
  assert.deepEqual(summarizeDraft(rows), { known: 0, artists: [], runs: [], repeats: [] });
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
  const summary = summarizeDraft(rows);
  assert.equal(summary.known, 11);
  assert.deepEqual(summary.artists, [
    { id: "café", name: "Café", positions: [2, 3, 4, 5, 7, 8, 10] },
    { id: "lumen", name: "Lumen", positions: [12, 13, 14] },
    { id: "other", name: "Other", positions: [1] },
  ]);
  assert.deepEqual(summary.runs, [
    { artist: "Café", start: 2, end: 5 },
    { artist: "Lumen", start: 12, end: 14 },
    { artist: "Café", start: 7, end: 8 },
  ]);
  assert.deepEqual(summary.repeats, []);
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
  const summary = summarizeDraft(occurrences(tracks));
  assert.equal(summary.known, 553);
  assert.deepEqual(summary.artists.find(({ id }) => id === "lumen")?.positions, [248, 249, 250]);
  assert.deepEqual(summary.runs.filter(({ start, end }) => end - start >= 2), [
    { artist: "Lumen", start: 248, end: 250 },
  ]);
  assert.deepEqual(summary.repeats, [[41, 418]]);
});
