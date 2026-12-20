import assert from "node:assert/strict";
import test from "node:test";
import {
  classifyCheckpoint,
  encodeCheckpoint,
  validateCheckpoint,
} from "../src/pages/workshop/core/checkpoint.ts";
import {
  commitSources,
  moveOccurrence,
  occurrences,
  uris,
} from "../src/pages/workshop/core/occurrences.ts";
import { track, uri } from "./workshop-data.mjs";

const scope = {
  actor: "alice",
  workspaceId: 1,
  grantScope: "a".repeat(64),
  playlistId: "target",
};
const tracks = [track(1), track(1, "2026-02-01T00:00:00Z"), track(2)];
const current = (songs = tracks) => ({
  scope,
  generation: 14,
  baseline: occurrences(songs),
  snapshot: "snapshot-1",
});
const edit = (state = current()) => ({
  ...state,
  working: [...state.baseline].reverse(),
  staging: [],
  coverage: "complete",
});

test("14 moves in 555 songs recover the exact second copy even when swapping it leaves URIs unchanged", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", () => assert.fail("Unexpected request"));
  const songs = [...tracks, ...Array.from({ length: 552 }, (_, i) => track(i + 3))];
  const state = current(songs);
  let working = state.baseline;
  for (let i = 0; i < 13; i++)
    working = moveOccurrence(working, working.at(-1).key, 3);
  const swapped = moveOccurrence(working, state.baseline[1].key, 1);
  assert.deepEqual(uris(swapped), uris(working));
  const saved = await encodeCheckpoint({ ...edit(state), working: swapped });
  const fresh = current(songs);
  const rows = await validateCheckpoint(JSON.parse(JSON.stringify(saved)), fresh);
  const expected = [
    fresh.baseline[1], fresh.baseline[0],
    ...fresh.baseline.slice(-13),
    ...fresh.baseline.slice(2, -13),
  ];
  assert.deepEqual(rows.map(row => row.key), expected.map(row => row.key));
  assert.equal(rows[0], fresh.baseline[1]);
  assert.equal(fetch.mock.callCount(), 0);
});

test("removed slots, repeated additions and an empty order round-trip without reusing a copy", async () => {
  const state = current();
  const added = occurrences([track(1), track(1)]);
  const working = [added[0], state.baseline[1], added[1]];
  const fresh = current();
  const saved = await encodeCheckpoint({ ...edit(state), working });
  const rows = await validateCheckpoint(saved, fresh);
  assert.deepEqual(commitSources(fresh.baseline, rows).sources, [null, 1, null]);
  assert.deepEqual(uris(rows), [uri(1), uri(1), uri(1)]);
  assert.equal(new Set(rows.map(row => row.key)).size, 3);
  saved.map.additions[0].artists = Array(1);
  assert.equal(await validateCheckpoint(saved, fresh), null);

  const empty = await encodeCheckpoint({ ...edit(state), working: [] });
  assert.deepEqual(await validateCheckpoint(empty, fresh), []);
});

test("checkpoints omit editor history, reviews, locks, receipts and source actions", async () => {
  const saved = await encodeCheckpoint({
    ...edit(),
    orderUndo: { before: tracks },
    history: [tracks],
    review: { kind: "commit" },
    receipt: { operationId: 1 },
    locks: { key: true },
  });
  assert.deepEqual(Object.keys(saved).sort(), ["generation", "map", "order", "scope", "version"]);
  assert.deepEqual(saved.scope, scope);
  assert.deepEqual(Object.keys(saved.map).sort(), [
    "baseline_count", "fingerprint", "snapshot_id", "sources", "version",
  ]);
});

test("a missing, malformed or stale map rejects the entire order without a legacy URI fallback", async () => {
  const saved = await encodeCheckpoint(edit());
  const { map, ...withoutMap } = saved;
  const fresh = current();
  for (const invalid of [
    null, {}, withoutMap, { ...saved, map: null }, { ...saved, version: 2 },
    { ...saved, staging: [] }, { ...saved, order: [uri(2), "bad", uri(1)] },
    { ...saved, order: saved.order.slice(1) }, { ...saved, order: [...saved.order].reverse() },
    { ...saved, order: Array(10001).fill(uri(1)) },
    ...[
      { version: 2 }, { baseline_count: 2 }, { fingerprint: "f".repeat(64) },
      { sources: [2, 1] }, { sources: [2, 0, 0] }, { sources: [2, 1, 3] },
      { sources: [2, 0, 1] }, { sources: [2, null, 0] },
    ].map(diff => ({ ...saved, map: { ...map, ...diff } })),
  ]) {
    assert.equal(await validateCheckpoint(invalid, fresh), null);
  }

  // A legacy named copy could still be unambiguous. A checkpoint must prove every slot.
  const unique = current([track(1), track(2)]);
  const unambiguous = await encodeCheckpoint(edit(unique));
  assert.equal(await validateCheckpoint({ ...unambiguous, map: null }, unique), null);
});

test("a changed baseline, including a different date on a removed row, invalidates all copies", async () => {
  const state = current();
  const saved = await encodeCheckpoint({ ...edit(state), working: [state.baseline[1]] });
  assert.deepEqual(await validateCheckpoint(saved, state), [state.baseline[1]]);
  assert.equal(await validateCheckpoint(saved, { ...state, snapshot: "new-version" }), null);
  for (const changed of [
    [tracks[1], tracks[0], tracks[2]],
    [track(1, "2026-01-02T00:00:00Z"), tracks[1], tracks[2]],
    [tracks[0], tracks[1], track(3)],
    tracks.slice(0, 2),
  ]) {
    assert.equal(await validateCheckpoint(saved, current(changed)), null);
  }
});

test("validation uses the exact copy map captured before the asynchronous proof", async () => {
  const saved = await encodeCheckpoint(edit());
  const fresh = current();
  const pending = validateCheckpoint(saved, fresh);
  // Both orders have the same URIs. A late swap must not change which copy won.
  saved.map.sources.splice(1, 2, 0, 1);
  assert.deepEqual(await pending, [...fresh.baseline].reverse());
});

test("missing and tied copy dates require the same verified playlist snapshot", async () => {
  for (const date of [null, "2025-12-31T19:00:00-05:00"]) {
    const state = current([track(1), track(1, date)]);
    const saved = await encodeCheckpoint(edit(state));
    assert.deepEqual(await validateCheckpoint(saved, state), [...state.baseline].reverse());
    for (const snapshot of [undefined, "changed"]) {
      assert.equal(await validateCheckpoint(saved, { ...state, snapshot }), null);
    }
    assert.equal(await encodeCheckpoint({ ...edit(state), snapshot: undefined }), null);
  }
});

test("another actor, workspace, login grant, playlist or tab generation cannot reuse or retag a checkpoint", async () => {
  const saved = await encodeCheckpoint(edit());
  const fresh = current();
  for (const change of [
    { scope: { ...scope, actor: "bob" } },
    { scope: { ...scope, workspaceId: 2 } },
    { scope: { ...scope, grantScope: "b".repeat(64) } },
    { scope: { ...scope, playlistId: "similar-name" } },
    { generation: fresh.generation + 1 },
  ]) {
    const other = { ...fresh, ...change };
    assert.equal(await validateCheckpoint(saved, other), null);
    assert.equal(await validateCheckpoint({ ...saved, ...change }, other), null);
  }
});

test("encoding refuses missing scope, invalid IDs, bad generations and unverifiable row identities", async () => {
  const input = edit();
  for (const change of [
    { scope: null }, { scope: { ...scope, actor: " " } },
    { scope: { ...scope, workspaceId: 0 } }, { scope: { ...scope, playlistId: "" } },
    { scope: { ...scope, grantScope: undefined } }, { scope: { ...scope, grantScope: "stale" } },
    { generation: -1 }, { generation: 1.5 }, { generation: Number.MAX_SAFE_INTEGER + 1 },
    { working: [input.working[0], input.working[0]] },
    { working: [{ ...input.working[0], uri: "bad" }] },
    { working: [{ ...input.baseline[0], track: input.baseline[1].track }] },
  ]) {
    assert.equal(await encodeCheckpoint({ ...input, ...change }), null);
  }
});

const verified = {
  scope: "verified",
  baseline: "verified",
  coverage: "complete",
  operation: "verified-no-conflict",
};

test("Inbox and Archive staging with zero additions protects only the earlier order for explicit confirmation", async () => {
  const state = current();
  const earlier = await encodeCheckpoint(edit(state));
  for (const stage of [
    { kind: "raid_promotion", source_playlist_id: null, pending_rows: [{ id: 7, track_uri: uri(1) }] },
    { kind: "archive_restore", source_playlist_id: "archive", track_uris: [uri(1)] },
    { kind: "archive_append", source_playlist_id: "archive", track_uris: [uri(1)], baseline_track_uris: [] },
  ]) {
    // Staging alone can be dirty, or the earlier draft can still contain its moves.
    for (const working of [state.baseline, edit(state).working]) {
      const input = { ...edit(state), working, staging: [stage] };
      assert.equal(await encodeCheckpoint(input), null);
    }
  }
  // Even a later reorder with no staged rows cannot clear the earlier warning.
  assert.equal(await encodeCheckpoint({ ...edit(), coverage: "incomplete" }), null);
  assert.equal(await encodeCheckpoint({ ...edit(), coverage: "unknown" }), null);
  const incomplete = { ...verified, coverage: "incomplete" };
  assert.equal(classifyCheckpoint(incomplete), "inspect-only");
  assert.equal(classifyCheckpoint({ ...incomplete, earlierOrder: "verified" }), "confirm-earlier-order");
  assert.deepEqual(await validateCheckpoint(earlier, state), [...state.baseline].reverse());
});

test("only positive operation evidence allows a choice, even when order and account match", () => {
  assert.equal(classifyCheckpoint(verified), "resume");
  for (const coverage of ["complete", "incomplete"]) {
    const evidence = { ...verified, coverage, earlierOrder: "verified" };
    for (const operation of [undefined, "unknown", "outstanding", "submitting", "accepted", "partial"]) {
      assert.equal(classifyCheckpoint({ ...evidence, operation }), "inspect-only");
    }
    for (const baseline of [undefined, "changed", "unknown"]) {
      assert.equal(classifyCheckpoint({ ...evidence, baseline }), "inspect-only");
    }
    for (const scope of [undefined, "mismatch", "unknown"]) {
      assert.equal(classifyCheckpoint({ ...evidence, scope }), "hidden");
    }
  }
  for (const coverage of [undefined, "unknown"])
    assert.equal(classifyCheckpoint({ ...verified, coverage, earlierOrder: "verified" }), "inspect-only");
});
