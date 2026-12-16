import { test } from "node:test";
import assert from "node:assert/strict";
const uri = (n) => `spotify:track:${String(n).padStart(22, "0")}`;
const track = (n, added = "2026-01-01T00:00:00Z") => ({
  id: String(n).padStart(22, "0"),
  uri: uri(n),
  name: `Track ${n}`,
  artists: ["Example Artist"],
  artist_urls: [null],
  duration_ms: 180000,
  is_local: false,
  added_at: added,
  album_name: "Example Album",
  album_image_url: null,
  track_url: `https://open.spotify.com/track/${String(n).padStart(22, "0")}`,
});
export { uri, track };
test("FIFO occurrence keys and duplicate provenance survive reorder while new copies get new keys", async () => {
  const m = await import("../src/pages/workshop/core/occurrences.ts");
  const original = m.occurrences([
    track(1, "first"),
    track(2),
    track(1, "second"),
  ]);
  const moved = m.remap(original, [uri(1), uri(1), uri(2), uri(1)]);
  assert.deepEqual(
    moved.slice(0, 3).map((o) => o.key),
    [original[0].key, original[2].key, original[1].key],
  );
  assert.deepEqual(
    moved.slice(0, 2).map((o) => o.track.added_at),
    ["first", "second"],
  );
  assert.ok(!original.some((o) => o.key === moved[3].key));
  assert.equal(
    m.removeOccurrence(moved, moved[0].key).filter((o) => o.uri === uri(1))
      .length,
    2,
  );
  assert.deepEqual(m.uris(original), [uri(1), uri(2), uri(1)]);
});
test("duplicate-aware summary distinguishes membership and shared occurrence order", async () => {
  const { summarize } =
    await import("../src/pages/workshop/core/occurrences.ts");
  assert.deepEqual(
    summarize([uri(1), uri(2), uri(1)], [uri(1), uri(1), uri(2), uri(3)]),
    { added_count: 1, removed_count: 0, order_changed: true },
  );
  assert.deepEqual(summarize([uri(1), uri(2)], []), {
    added_count: 0,
    removed_count: 2,
    order_changed: false,
  });
});
test("adopting an observed order keeps FIFO keys but replaces each occurrence presentation authoritatively", async () => {
  const { observedOccurrences, occurrences } =
    await import("../src/pages/workshop/core/occurrences.ts");
  const old = occurrences([track(1, "old-first"), track(1, "old-second")]);
  const current = observedOccurrences(old, [
    track(1, "new-first"),
    track(1, "new-second"),
  ]);
  assert.deepEqual(
    current.map((r) => r.key),
    old.map((r) => r.key),
  );
  assert.deepEqual(
    current.map((r) => r.track.added_at),
    ["new-first", "new-second"],
  );
});

test("a swap of two copies of one URI is a draft change, a summary change and a mismatch with Spotify", async () => {
  const m = await import("../src/pages/workshop/core/occurrences.ts");
  const uri = `spotify:track:${"x".repeat(22)}`;
  const rows = m.occurrences([
    { ...m.placeholder(uri), added_at: "2026-01-01T00:00:00Z" },
    { ...m.placeholder(uri), added_at: "2026-01-02T00:00:00Z" },
  ]);
  const swapped = [rows[1], rows[0]];
  assert.equal(m.sameOrder(m.uris(rows), m.uris(swapped)), true);
  assert.equal(m.sameRows(rows, swapped), false);
  assert.equal(m.sameRows(rows, rows), true);
  assert.equal(m.summarizeRows(rows, swapped).order_changed, true);
  assert.equal(m.summarizeRows(rows, rows).order_changed, false);
  const spotify = rows.map((r) => r.track);
  assert.equal(m.sameObservedRows(spotify, rows), true);
  assert.equal(m.sameObservedRows(spotify, swapped), false);
});

test("the finder returns exact copies and absolute slots without filtering the draft", async () => {
  const { findKeys } = await import("../src/pages/workshop/core/find.ts");
  const { occurrences } =
    await import("../src/pages/workshop/core/occurrences.ts");
  const rows = occurrences(
    Array.from({ length: 555 }, (_, i) => ({
      ...track(i === 554 ? 1 : i + 1),
      name: i === 0 || i === 554 ? "Café #1" : "Title",
      artists: i ? [null] : ["DJ 42"],
      album_name: i ? null : "One.",
    })),
  );
  const keys = rows.map((r) => r.key);
  assert.deepEqual(findKeys(rows, " CAFÉ "), [keys[0], keys[554]]);
  for (const q of ["#1", "42", "one."])
    assert.deepEqual(findKeys(rows, q), [keys[0]]);
  assert.deepEqual(findKeys(rows, "#555"), [keys[554]]);
  for (const q of ["#556", "#0", " "]) assert.deepEqual(findKeys(rows, q), []);
  assert.deepEqual(
    rows.map((r) => r.key),
    keys,
  );
});

test("review summarizes a rotation or swap by exact copy, independent of membership changes", async () => {
  const { describeEdits } =
    await import("../src/pages/workshop/core/review-diff.ts");
  const { occurrences } =
    await import("../src/pages/workshop/core/occurrences.ts");
  const [a, b, c, d, e] = occurrences([
    track(1),
    track(2),
    track(1),
    track(3),
    track(4),
  ]);
  const change = describeEdits([a, b, c, d], [e, b, c, a]);
  assert.equal(change.kind, "move");
  assert.deepEqual(change.reordered, [{ row: a, from: 1, to: 4 }]);
  assert.deepEqual(change.added, [{ row: e, from: null, to: 1 }]);
  assert.deepEqual(change.removed, [{ row: d, from: 4, to: null }]);
  assert.deepEqual(describeEdits([a, b, c], [c, a, b]).reordered, [
    { row: c, from: 3, to: 1 },
  ]);
  assert.equal(describeEdits([a, c], [c, a]).kind, "swap");
  assert.equal(describeEdits([a, b, c, d], [c, d, a, b]).reordered.length, 4);
  assert.equal(describeEdits([a, b, c], []).removed.length, 3);
  const many = occurrences(Array.from({ length: 10000 }, (_, i) => track(i)));
  assert.equal(
    describeEdits(many, [...many.slice(1), many[0]]).reordered.length,
    1,
  );
});

import {
  encodeDraft,
  restoreDraft,
} from "../src/pages/workshop/core/draft-identity.ts";
import { commitSources, occurrences } from "../src/pages/workshop/core/occurrences.ts";
import { describeEdits } from "../src/pages/workshop/core/review-diff.ts";
test("a fresh editor restores the actual surviving copy and keeps added copies new", async () => {
  const tracks = [track(1), track(2), track(1, "2026-02-01T00:00:00Z")];
  const rows = occurrences(tracks),
    fresh = occurrences(tracks);
  for (const sources of [[1, 2], [0, 1], [2, 1, 0], [null, 2], []]) {
    const working = sources.map((i) =>
      i === null ? occurrences([track(1)])[0] : rows[i],
    );
    const saved = {
      playlist_id: "p",
      track_uris: working.map((row) => row.uri),
      occurrence_map: await encodeDraft("p", rows, working),
    };
    assert.deepEqual(saved.occurrence_map.sources, sources);
    const restored = await restoreDraft(saved, fresh);
    assert.deepEqual(
      restored.map((row) =>
        fresh.indexOf(row) < 0 ? null : fresh.indexOf(row),
      ),
      sources,
    );
    await assert.rejects(
      restoreDraft({ ...saved, playlist_id: "other" }, fresh),
    );
    await assert.rejects(
      restoreDraft(saved, occurrences([track(1), track(2), track(1)])),
    );
  }
  const map = await encodeDraft("p", rows, rows);
  for (const diff of [
    { version: 2 },
    { fingerprint: "a".repeat(64) },
    { sources: [0, 1, 0] },
    { sources: [2, 1, 0] },
    { sources: [0, 1, 3] },
  ]) {
    await assert.rejects(
      restoreDraft(
        {
          playlist_id: "p",
          track_uris: tracks.map((t) => t.uri),
          occurrence_map: { ...map, ...diff },
        },
        fresh,
      ),
    );
  }
  await assert.rejects(
    restoreDraft({ track_uris: [uri(1)] }, fresh),
    /which copy/,
  );
  assert.deepEqual(await restoreDraft({ track_uris: [uri(2)] }, fresh), [
    fresh[1],
  ]);
});
test("missing or tied added dates require one matching playlist version", async () => {
  for (const date of [null, "bad", "2025-12-31T19:00:00-05:00"]) {
    const rows = occurrences([track(1), track(1, date)]);
    await assert.rejects(encodeDraft("p", rows, [rows[1]]));
    const occurrence_map = await encodeDraft("p", rows, [rows[1]], "v1");
    const saved = { playlist_id: "p", track_uris: [uri(1)], occurrence_map };
    await assert.rejects(restoreDraft(saved, rows, "v2"));
    await assert.rejects(restoreDraft(saved, rows));
    assert.deepEqual(await restoreDraft(saved, rows, "v1"), [rows[1]]);
  }
  const singleton = occurrences([track(1, null)]);
  await assert.rejects(encodeDraft("p", singleton, singleton));
});

test("a restored draft keeps distinct credited additions and legacy additions remain distinguishable", async () => {
  const baseline = occurrences([track(1)]);
  const working = [...baseline, ...occurrences([
    { ...track(2), name: "Afternoon", artists: ["First Artist"] },
    { ...track(3), name: "Evening", artists: ["Second Artist"] },
  ])];
  const occurrence_map = await encodeDraft("p", baseline, working);
  const saved = { playlist_id: "p", track_uris: working.map((r) => r.uri), occurrence_map };
  const restored = await restoreDraft(saved, baseline);
  const changes = describeEdits(baseline, restored);
  assert.deepEqual(changes.added.map(({ row }) => [row.track.name, row.track.artists]), [
    ["Afternoon", ["First Artist"]],
    ["Evening", ["Second Artist"]],
  ]);
  assert.deepEqual(commitSources(baseline, restored).sources, [0, null, null]);
  const { additions, ...legacyMap } = occurrence_map;
  assert.ok(additions);
  const legacy = await restoreDraft({ ...saved, occurrence_map: legacyMap }, baseline);
  assert.notEqual(legacy[1].track.name, legacy[2].track.name);
  assert.match(legacy[1].track.name, new RegExp(legacy[1].track.id));
});

test("named drafts match the hosted copy fingerprint for distinct and equivalent dates", async () => {
  const { readFileSync } = await import("node:fs");
  const cases = JSON.parse(readFileSync(new URL("../../tests/fixtures/workshop_draft_identity.json", import.meta.url)));
  for (const { date, snapshot, expected } of cases) {
    const baseline = occurrences([track(1), track(2), track(1, date)]);
    const map = await encodeDraft("p", baseline, [baseline[2], baseline[1]], "snapshot-2");
    assert.equal(map.fingerprint, expected);
    assert.equal(map.snapshot_id, snapshot);
    assert.deepEqual(map.sources, [2, 1]);
  }
});
