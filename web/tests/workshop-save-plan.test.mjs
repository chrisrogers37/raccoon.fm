import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { commitPreflight } from "../src/pages/workshop/core/save-plan.ts";

const vectors = JSON.parse(
  readFileSync(new URL("../../tests/fixtures/workshop_save_preflight.json", import.meta.url), "utf8"),
);
for (const entry of vectors) {
  test(entry.label, () => {
    const plan = commitPreflight({
      baseline_track_uris: entry.baseline,
      track_uris: entry.desired,
      sources: entry.sources,
      baseline_added_at: entry.dates,
      baseline_snapshot_id: entry.snapshot,
    });
    assert.equal(plan.error ?? plan.mode, entry.result);
  });
}

for (const duplicate of [false, true]) {
  for (const moves of [1, 19, 20, 554]) {
    test(`555 tracks, ${moves} moves, duplicate ${duplicate}`, () => {
      const positions = Array.from({ length: 555 }, (_, i) => i);
      const trackUris = positions.map(String);
      if (duplicate) trackUris[554] = trackUris[0];
      const sources = moves === 554
        ? [...positions].reverse()
        : [...positions.slice(moves), ...positions.slice(0, moves)];
      const plan = commitPreflight({
        baseline_track_uris: trackUris,
        track_uris: sources.map((i) => trackUris[i]),
        sources,
        baseline_added_at: positions.map(String),
        baseline_snapshot_id: "one",
      });
      // A contiguous rotation fits in one range. Unpinned, unique
      // long orders disclose the replacement path before confirmation.
      assert.equal(plan.error ?? plan.mode, !duplicate
        ? "replace"
        : moves === 554 ? "positional_save_too_large" : "move");
    });
  }
}
