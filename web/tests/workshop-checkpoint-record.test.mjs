import assert from "node:assert/strict";
import test from "node:test";
import {
  encodeStoredOrder,
  isStoredOrder,
  restoreStoredOrder,
  storageKey,
} from "../src/pages/workshop/core/checkpoint-record.ts";
import {
  commitSources,
  moveOccurrence,
  occurrences,
  uris,
} from "../src/pages/workshop/core/occurrences.ts";
import { track, uri } from "./workshop-data.mjs";

const scope = {
  actor: "fixture-private-actor",
  workspaceId: 37231,
  grantScope: "b".repeat(64),
  playlistId: "fixture-private-playlist",
};
const generation = 14;
const snapshot = "fixture-private-snapshot";
const songs = [track(1), track(1, "2026-02-01T00:00:00Z"), track(2)];
const context = (tracks = songs) => ({ scope, generation, baseline: occurrences(tracks), snapshot });
const edited = (state = context()) => ({
  baseline: state.baseline,
  snapshot: state.snapshot,
  working: [...state.baseline].reverse(),
  coverage: "complete",
  staging: [],
});

test("stored order includes only order and proof and restores distinct added copies without saved labels", async () => {
  const state = context();
  const added = occurrences([
    { ...track(1), name: "Private 🎵 title", artists: ["Private artist"] },
    { ...track(1), name: "Private other copy", artists: ["Private artist"] },
  ]);
  const value = await encodeStoredOrder(scope, generation, {
    ...edited(state),
    working: [added[0], state.baseline[1], added[1]],
    scope: { ...scope, actor: "other actor" },
    generation: 900,
    request: { credential: "fixture-secret-request" },
  });
  assert.deepEqual(value, {
    version: 1,
    generation,
    order: [uri(1), uri(1), uri(1)],
    sources: [null, 1, null],
    baselineCount: 3,
    fingerprint: value.fingerprint,
    requiresSnapshot: false,
  });
  const serialized = JSON.stringify(value);
  for (const privateData of [
    ...Object.values(scope), snapshot, "Private", "Example Album", songs[0].added_at, "fixture-secret-request",
  ]) {
    assert.equal(serialized.includes(String(privateData)), false);
  }

  const fresh = context();
  const rows = await restoreStoredOrder(structuredClone(value), fresh);
  assert.deepEqual(commitSources(fresh.baseline, rows).sources, [null, 1, null]);
  assert.deepEqual(uris(rows), value.order);
  assert.equal(rows[1], fresh.baseline[1]);
  assert.equal(new Set(rows.map(row => row.key)).size, 3);
  assert.deepEqual(rows[0].track.artists, []);
  assert.deepEqual(rows[2].track.artists, []);
});

test("555 songs and 14 moves round-trip through the record while preserving the exact dated copy", async (t) => {
  const tracks = [...songs, ...Array.from({ length: 552 }, (_, i) => track(i + 3))];
  const state = context(tracks);
  let working = state.baseline;
  for (let i = 0; i < 13; i++) working = moveOccurrence(working, working.at(-1).key, 3);
  const moved = moveOccurrence(working, state.baseline[1].key, 1);
  assert.deepEqual(uris(moved), uris(working));
  const value = await encodeStoredOrder(scope, generation, { ...edited(state), working: moved });
  const serialized = JSON.stringify(value);
  const bytes = Buffer.byteLength(serialized, "utf8");
  t.diagnostic(`Stored order JSON: ${bytes} UTF-8 bytes for 555 tracks`);
  assert.ok(bytes > 0 && bytes < 25_000);

  const fresh = context(tracks);
  const rows = await restoreStoredOrder(JSON.parse(serialized), fresh);
  assert.deepEqual(rows, [
    fresh.baseline[1], fresh.baseline[0],
    ...fresh.baseline.slice(-13),
    ...fresh.baseline.slice(2, -13),
  ]);
});

test("the record accepts 10,000 rows and empty orders and rejects payloads above its row bound", async (t) => {
  const tracks = Array.from({ length: 10_000 }, (_, i) => track(i + 1));
  const state = context(tracks);
  const edit = edited(state);
  const value = await encodeStoredOrder(scope, generation, edit);
  const bytes = Buffer.byteLength(JSON.stringify(value), "utf8");
  t.diagnostic(`Stored order JSON: ${bytes} UTF-8 bytes for 10,000 tracks`);
  assert.ok(bytes > 0 && bytes < 450_000);
  assert.equal(isStoredOrder(value), true);
  assert.deepEqual(await restoreStoredOrder(structuredClone(value), state), edit.working);

  const overLimit = [...state.baseline, ...occurrences([track(10_001)])];
  assert.equal(await encodeStoredOrder(scope, generation, { ...edit, working: overLimit }), null);
  assert.equal(await encodeStoredOrder(scope, generation, { ...edit, baseline: overLimit }), null);
  assert.equal(isStoredOrder({
    ...value,
    order: [...value.order, uri(10_001)],
    sources: [...value.sources, null],
  }), false);
  assert.equal(isStoredOrder({ ...value, baselineCount: 10_001 }), false);

  const empty = await encodeStoredOrder(scope, generation, { ...edit, working: [] });
  assert.deepEqual(await restoreStoredOrder(empty, state), []);
});

test("malformed records and extra data fail the structural guard and restore", async () => {
  const value = await encodeStoredOrder(scope, generation, edited());
  for (const invalid of [
    null, {}, [], { ...value, version: 2 }, { ...value, generation: -1 },
    { ...value, requiresSnapshot: 0 }, { ...value, fingerprint: "bogus" },
    { ...value, baselineCount: 2 }, { ...value, baselineCount: 2.5 },
    { ...value, sources: [2, 1] }, { ...value, sources: [2, 0, 0] },
    { ...value, sources: [2, , 0] }, { ...value, sources: [2, undefined, 0] },
    { ...value, sources: Object.assign([...value.sources], { protected: "no" }) },
    { ...value, order: [uri(2), "bad", uri(1)] }, { ...value, order: [uri(2), , uri(1)] },
    { ...value, order: Object.assign([...value.order], { credential: "no" }) },
    { ...value, actor: scope.actor }, { ...value, additions: {} },
    { ...value, snapshot_id: snapshot },
  ]) {
    assert.equal(isStoredOrder(invalid), false);
    assert.equal(await restoreStoredOrder(invalid, context()), null);
  }
});

test("structurally valid tampering and stale or retagged scope still fail proof verification", async () => {
  const state = context();
  const value = await encodeStoredOrder(scope, generation, edited(state));
  for (const tampered of [
    { ...value, sources: [2, 0, 1] }, // Same URI order, different dated copy.
    { ...value, order: [uri(1), uri(1), uri(2)] },
    { ...value, fingerprint: "f".repeat(64) },
    { ...value, requiresSnapshot: true },
  ]) {
    assert.equal(isStoredOrder(tampered), true);
    assert.equal(await restoreStoredOrder(tampered, state), null);
  }
  for (const other of [
    { ...state, scope: { ...scope, actor: "other actor" } },
    { ...state, scope: { ...scope, workspaceId: 4 } },
    { ...state, scope: { ...scope, grantScope: "c".repeat(64) } },
    { ...state, scope: { ...scope, playlistId: "another playlist" } },
    { ...state, snapshot: "another snapshot" },
    context([songs[0], track(1, "2026-03-01T00:00:00Z"), songs[2]]),
  ]) {
    assert.equal(await restoreStoredOrder(value, other), null);
  }
  assert.equal(await restoreStoredOrder(value, { ...state, generation: generation + 1 }), null);
  assert.equal(await restoreStoredOrder(
    { ...value, generation: generation + 1 },
    { ...state, generation: generation + 1 },
  ), null);
});

test("distinguishable dated copies encode and restore without a snapshot", async () => {
  const copies = songs.slice(0, 2);
  const state = { ...context(copies), snapshot: undefined };
  const value = await encodeStoredOrder(scope, generation, edited(state));
  assert.ok(value);
  assert.equal(value.requiresSnapshot, false);
  assert.deepEqual(value.sources, [1, 0]);
  const fresh = { ...context(copies), snapshot: undefined };
  assert.deepEqual(await restoreStoredOrder(value, fresh), [fresh.baseline[1], fresh.baseline[0]]);
});

test("ambiguous duplicates restore only with the matching caller snapshot", async () => {
  const state = context([track(1), track(1)]);
  const value = await encodeStoredOrder(scope, generation, edited(state));
  assert.equal(value.requiresSnapshot, true);
  assert.equal(JSON.stringify(value).includes(snapshot), false);
  assert.deepEqual(await restoreStoredOrder(value, state), [...state.baseline].reverse());
  assert.equal(await restoreStoredOrder(value, { ...state, snapshot: undefined }), null);
  assert.equal(await restoreStoredOrder(value, { ...state, snapshot: "changed" }), null);
  assert.equal(await restoreStoredOrder({ ...value, requiresSnapshot: false }, state), null);
  assert.equal(await encodeStoredOrder(scope, generation, { ...edited(state), snapshot: undefined }), null);
});

test("staged-only edits and incomplete coverage cannot replace the earlier safe order", async () => {
  const state = context();
  for (const stage of [
    { kind: "raid_promotion", source_playlist_id: null, pending_rows: [{ id: 7, track_uri: uri(1) }] },
    { kind: "archive_restore", source_playlist_id: "archive", track_uris: [uri(1)] },
  ]) {
    const edit = { ...edited(state), working: state.baseline, staging: [stage] };
    assert.equal(await encodeStoredOrder(scope, generation, edit), null);
  }
  for (const coverage of ["incomplete", "unknown"]) {
    assert.equal(await encodeStoredOrder(scope, generation, { ...edited(state), coverage }), null);
  }
});

test("storage keys are stable hex digests that distinguish numeric and delimiter-bearing tuple parts", async () => {
  const tuple = ["owner", "login|α", 17, "example"];
  const expected = await storageKey(tuple);
  assert.match(expected, /^[0-9a-f]{64}$/u);
  assert.equal(await storageKey([...tuple]), expected);
  for (const alternate of [
    ["owner", "login|α", "17", "example"], ["owner|login", "α", 17, "example"],
    ["playlist", ...tuple.slice(1)], ["owner", "login|α", 17, "example", ""],
  ]) {
    assert.notEqual(await storageKey(alternate), expected);
  }
});
