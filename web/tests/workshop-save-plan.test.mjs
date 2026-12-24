import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import { commitPreflight } from "../src/pages/workshop/core/save-plan.ts";
import { savedLockSlots } from "../src/pages/workshop/tools/model.ts";

test("a replacement cannot retain a locked copy by leaving its slot unchanged", () => {
  const baseline = ["a", "x", "b", "c", "x"];
  const draft = {
    baseline_track_uris: baseline,
    baseline_added_at: baseline.map((_, i) => `2026-01-0${i + 1}T00:00:00Z`),
    baseline_snapshot_id: "snapshot",
  };
  const plan = (sources, locked) => commitPreflight({
    ...draft, sources, track_uris: sources.map(i => baseline[i]),
  }, locked);
  assert.equal(plan([2, 1, 0, 4], [1]).error, "pin_unresolved");
  assert.equal(plan([2, 1, 0, 4]).mode, "replace");
  assert.equal(plan([0, 1, 2, 4], [0]).mode, "remove");
  assert.equal(plan([0, 1, 2, 4], [4]).error, "pin_moved");
});

const vectors = JSON.parse(
  readFileSync(new URL("../../tests/fixtures/workshop_save_preflight.json", import.meta.url), "utf8"),
);
const modes = new Set(["unchanged", "move", "add", "remove", "replace"]);
// The fixture describes the date consequence of the decision, outside the response shape.
const dateScopeByOutcome = {
  unchanged: "keep",
  move: "keep",
  replace: "reset_all",
  positional_save_too_large: "blocked",
};

function expandRecipe({ size, duplicate, order, left, prefix }) {
  assert.equal(size, 555);
  assert.equal(typeof duplicate, "boolean");
  assert.ok(order === "rotate" || order === "reverse");
  if (order === "rotate") {
    assert.ok([0, 1, 19, 20].includes(left));
    assert.equal(prefix, undefined);
  } else {
    assert.equal(left, undefined);
    assert.ok(prefix === undefined || prefix === 20 || prefix === 21);
  }

  const positions = Array.from({ length: size }, (_, i) => i);
  const pad = (value) => String(value).padStart(2, "0");
  const baseline = positions.map((i) => `spotify:track:${String(i).padStart(22, "0")}`);
  if (duplicate) baseline[size - 1] = baseline[0];

  const dates = positions.map((i) => `2026-01-01T00:${pad(Math.floor(i / 60))}:${pad(i % 60)}Z`);
  const reverseLength = prefix ?? size;
  // Reversing the first 20 or 21 rows takes 19 or 20 range moves.
  // Rotating by those amounts takes just one.
  const sources = order === "reverse"
    ? [...positions.slice(0, reverseLength).reverse(), ...positions.slice(reverseLength)]
    : [...positions.slice(left), ...positions.slice(0, left)];
  return { baseline, dates, desired: sources.map((i) => baseline[i]), sources };
}

function swappedRows(size) {
  const baseline = Array.from({ length: size }, (_, i) => `t${i}`);
  const pad = (value) => String(value).padStart(2, "0");
  const dates = baseline.map((_, i) => `2026-01-01T00:${pad(Math.floor(i / 60))}:${pad(i % 60)}Z`);
  const sources = [1, 0, ...baseline.map((_, i) => i).slice(2)];
  return { baseline, dates, desired: sources.map((i) => baseline[i]), sources };
}

// The same stored locks as the API reports them to the editor.
function lockedSlots(pins, baseline, dates, snapshot) {
  const rows = baseline.map((uri, i) => ({ key: `row-${i}`, uri, added_at: dates[i] }));
  const locks = pins.map((pin, id) => ({
    id: id + 1,
    spotify_playlist_id: "target",
    track_uri: pin.uri,
    position: pin.position,
    lock_tier: "super",
    created_at: pin.created_at ?? null,
    expires_at: null,
    added_at: pin.added_at ?? null,
    ...(pin.snapshot && { occurrence_snapshot_id: pin.snapshot }),
  }));
  return savedLockSlots(rows, locks, snapshot);
}

// The server's lock query leaves expired locks out, so the shared examples cannot hold one.
test("an expired lock no longer holds its track in place", () => {
  const now = Date.parse("2026-02-01T00:00:00Z");
  const rows = ["a", "b"].map((uri, i) => ({ key: `row-${i}`, uri, added_at: `2026-01-0${i + 1}T00:00:00Z` }));
  const lock = (id, expires_at) => ({
    id, spotify_playlist_id: "target", track_uri: rows[id].uri, position: id, lock_tier: "standard",
    created_at: null, expires_at, added_at: rows[id].added_at,
  });
  const locks = [lock(0, "2026-01-31T00:00:00Z"), lock(1, "2026-02-02T00:00:00Z")];
  assert.deepEqual(savedLockSlots(rows, locks, "one", now), [1]);
});

for (const entry of vectors) {
  test(entry.label, () => {
    const generated = Object.hasOwn(entry, "recipe");
    const { baseline, dates, desired, sources } = generated ? expandRecipe(entry.recipe)
      : entry.swap_first_two ? swappedRows(entry.swap_first_two) : entry;
    const { snapshot, result } = entry;
    assert.equal(typeof result, "string");
    assert.ok(result.length > 0);

    if (generated) {
      assert.equal(snapshot, "released-555");
      const input = JSON.stringify([baseline, dates, snapshot, desired, sources]);
      assert.equal(createHash("sha256").update(input, "utf8").digest("hex"), entry.input_sha256);

      const expectedChangedSlots = entry.changed_slots.flatMap(([first, last]) =>
        Array.from({ length: last - first + 1 }, (_, i) => first + i),
      );
      const changedSlots = sources.flatMap((source, i) => source === i ? [] : [i + 1]);
      assert.deepEqual(changedSlots, expectedChangedSlots);
    }

    const plan = commitPreflight({
      baseline_track_uris: baseline,
      track_uris: desired,
      sources,
      baseline_added_at: dates,
      baseline_snapshot_id: snapshot,
    }, lockedSlots(entry.pins ?? [], baseline, dates, snapshot));
    if (modes.has(result)) {
      assert.equal(plan.mode, result);
      assert.ok(!Object.hasOwn(plan, "error"));
    } else {
      assert.equal(plan.error, result);
      assert.equal(plan.message, entry.message);
      assert.ok(!Object.hasOwn(plan, "mode"));
    }

    if (generated) {
      const outcome = plan.mode ?? plan.error;
      assert.ok(Object.hasOwn(dateScopeByOutcome, outcome));
      assert.equal(dateScopeByOutcome[outcome], entry.date_scope);
    }
  });
}
