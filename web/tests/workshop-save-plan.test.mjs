import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import { commitPreflight } from "../src/pages/workshop/core/save-plan.ts";

const vectors = JSON.parse(
  readFileSync(new URL("../../tests/fixtures/workshop_save_preflight.json", import.meta.url), "utf8"),
);
const modes = new Set(["unchanged", "move", "add", "remove", "replace"]);

function expandRecipe({ size, duplicate, order, left }) {
  assert.equal(size, 555);
  assert.equal(typeof duplicate, "boolean");
  assert.ok(order === "rotate" || order === "reverse");
  if (order === "rotate") {
    assert.ok([0, 1, 19, 20].includes(left));
  } else {
    assert.equal(left, undefined);
  }

  const positions = Array.from({ length: size }, (_, i) => i);
  const pad = (value) => String(value).padStart(2, "0");
  const baseline = positions.map((i) => `spotify:track:${String(i).padStart(22, "0")}`);
  if (duplicate) baseline[size - 1] = baseline[0];

  const dates = positions.map((i) => `2026-01-01T00:${pad(Math.floor(i / 60))}:${pad(i % 60)}Z`);
  const sources = order === "reverse"
    ? positions.reverse()
    : [...positions.slice(left), ...positions.slice(0, left)];
  return { baseline, dates, desired: sources.map((i) => baseline[i]), sources };
}

for (const entry of vectors) {
  test(entry.label, () => {
    const generated = Object.hasOwn(entry, "recipe");
    const { baseline, dates, desired, sources } = generated ? expandRecipe(entry.recipe) : entry;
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
    });
    if (modes.has(result)) {
      assert.equal(plan.mode, result);
      assert.ok(!Object.hasOwn(plan, "error"));
    } else {
      assert.equal(plan.error, result);
      assert.ok(!Object.hasOwn(plan, "mode"));
    }

    if (generated) {
      // The fixture describes the date consequence of the decision, outside the response shape.
      const dateScopeByMode = { unchanged: "keep", move: "keep", replace: "reset_all" };
      const dateScope = Object.hasOwn(plan, "error") ? "blocked" : dateScopeByMode[plan.mode];
      assert.ok(Object.values(dateScopeByMode).includes(entry.date_scope) || entry.date_scope === "blocked");
      assert.equal(dateScope, entry.date_scope);
    }
  });
}
