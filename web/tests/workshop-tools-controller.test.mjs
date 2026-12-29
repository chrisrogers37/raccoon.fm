import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createApiClient } from "../src/api/client.ts";
import { createSessionStore } from "../src/auth/session-store.ts";
import { noteShuffleMethod, onShuffleMethod } from "../src/pages/library/shuffle-methods.ts";
import { createWorkshopController } from "../src/pages/workshop/core/controller.ts";
import { context, signed, json, operation, track, uri } from "./workshop-data.mjs";
const algorithms = JSON.parse(
  readFileSync(
    new URL("../fixtures/workshop-tools/algorithms.json", import.meta.url),
    "utf8",
  ),
);
const deferred = () => {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
};
const lock = (n = 1, tier = "standard") => ({
  id: n,
  spotify_playlist_id: "target",
  track_uri: uri(n),
  position: n - 1,
  lock_tier: tier,
  created_at: "2026-01-01T00:00:00Z",
  expires_at: tier === "super" ? null : "2099-01-01T00:00:00Z",
});
const snapshot = (id = 1, uris = [uri(1), uri(2), uri(1)]) => ({
  id,
  playlist_id: "target",
  playlist_name: "Evening Collection",
  track_uris: uris,
  track_count: uris.length,
  snapshot_type: "manual",
  trigger_description: "My snapshot",
  created_at: "2026-01-01T00:00:00Z",
});
async function harness(handle = () => null) {
  let actor = "alice";
  const calls = [];
  const api = createApiClient({
    getCsrfToken: () => "csrf",
    transport: async (path, init) => {
      calls.push({ path, init });
      return (
        (await handle(path, init)) ??
        json(
          path === "/api/workshop/target"
            ? { ...context(), algorithms, snapshot_id: "initial-revision" }
            : path.endsWith("/locks")
              ? { success: true, locks: [] }
              : path.includes("/snapshots?")
                ? { success: true, snapshots: [] }
                : { success: true },
        )
      );
    },
  });
  const session = createSessionStore(async () => signed(actor));
  await session.load();
  const listeners = new Set();
  let observed = new Map();
  const publish = (op) => {
    observed = new Map(observed).set(op.id, { operation: op });
    listeners.forEach((fn) => fn());
  };
  const c = createWorkshopController(api, session, "alice", "target", {
    operations: {
      subscribe: (fn) => (listeners.add(fn), () => listeners.delete(fn)),
      getSnapshot: () => observed,
      observe: () => {},
      accept: publish,
    },
  });
  await c.load();
  const { createToolsController } = await import(
    "../src/pages/workshop/tools/controller.ts"
  );
  const t = createToolsController(c);
  return {
    c,
    t,
    calls,
    publish,
    changeActor: async (v) => {
      actor = v;
      await session.refresh();
    },
  };
}
async function reload(h) {
  assert.equal(await h.c.checkCurrent(), true);
  assert.equal(h.c.adoptCurrent(h.c.getSnapshot().observation.id), true);
  await h.t.loadLocks();
}

test("refreshing the same locks preserves both directions but invalidates pending previews", async () => {
  for (const initial of [[], [lock(2)]]) {
    let pins = initial;
    const { c, t } = await harness((path) =>
      path.endsWith("/locks") ? json({ success: true, locks: pins }) : null,
    );
    await t.loadLocks();
    const { working } = c.getSnapshot();
    for (let step = 0; step < 2; step++) {
      const preview = c.getPreviewInput();
      assert.equal(c.applyPreview(preview, preview.track_uris, [2, 1, 0]), true);
    }
    assert.equal(c.undoOrder(), true);
    const input = c.getPreviewInput();
    pins = pins.map((pin) => Object.fromEntries(Object.entries(pin).reverse()));
    await t.loadLocks();
    assert.equal(c.canUndoOrder(), true);
    assert.equal(c.canRedoOrder(), true);
    assert.equal(c.applyPreview(input, input.track_uris, [2, 1, 0]), false);
    assert.equal(c.undoOrder(), true);
    assert.deepEqual(c.getSnapshot().working, working);
    assert.equal(c.redoOrder(), true);
    pins = [lock(2, "super")];
    await t.loadLocks();
    assert.equal(c.canUndoOrder(), false);
    assert.equal(c.canRedoOrder(), false);
  }
});

function assertPinConflict(h, held = {}) {
  assert.deepEqual(h.c.getPreviewInput().locked_positions, held);
  assert.match(h.t.getSnapshot().locks.conflict, /cannot tell which copy/);
  assert.equal(h.c.permission("preview").allowed, false);
  assert.equal(h.c.permission("save").allowed, false);
}

test("a snapshot-bound pin survives Drip dating both copies and holds again after a verified unique date", async () => {
  const dated = track(1);
  const undated = track(1, null);
  let tracks = [dated, undated];
  let snapshotId = "before-drip";
  let pin = null;
  let lastToggle;
  const h = await harness((path, init) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), tracks, snapshot_id: snapshotId });
    if (path.endsWith("/current-state"))
      return json({
        success: true, representable: true, loaded_at: "now", snapshot_id: snapshotId,
        current_tracks: tracks, current_track_uris: tracks.map((row) => row.uri),
      });
    if (path.endsWith("/locks")) return json({ success: true, locks: pin ? [pin] : [] });
    if (path.endsWith("/locks/toggle")) {
      const body = JSON.parse(init.body);
      lastToggle = body;
      if (pin) {
        pin = { ...pin, lock_tier: "super", expires_at: null };
        return json({ success: true, lock: pin });
      }
      assert.deepEqual(body, { track_uri: undated.uri, position: 1, added_at: null, expected_snapshot_id: snapshotId });
      pin = { ...lock(), position: 1, added_at: null, occurrence_snapshot_id: snapshotId };
      return json({ success: true, lock: pin });
    }
    return null;
  });
  await h.t.initialize();
  const assertHeld = (position, addedAt = null) => {
    assert.deepEqual(h.c.getPreviewInput().locked_positions, { [position]: undated.uri });
    const row = h.c.getSnapshot().working[position];
    assert.equal(row.track.added_at, addedAt);
    assert.equal(h.t.lockFor(row.key).id, pin.id);
    assert.equal(h.t.getSnapshot().locks.conflict, "");
  };
  await h.t.toggleLock(h.c.getSnapshot().working[1].key);
  assertHeld(1);
  await h.t.loadLocks();
  assertHeld(1);
  await reload(h);
  assertHeld(1);

  tracks = [dated, { ...undated, added_at: "2026-01-02T00:00:00Z" }];
  await reload(h);
  assertHeld(1, tracks[1].added_at);

  const rebound = { ...undated, added_at: dated.added_at };
  tracks = [track(2), dated, rebound];
  snapshotId = "after-drip";
  pin = { ...pin, position: 2, added_at: rebound.added_at, occurrence_snapshot_id: snapshotId };
  assert.equal(await h.c.checkCurrent(), true);
  assertPinConflict(h);
  await h.t.loadLocks();
  assertPinConflict(h);
  assert.equal(h.c.adoptCurrent(h.c.getSnapshot().observation.id), true);
  await h.t.loadLocks();
  assertHeld(2, rebound.added_at);

  tracks = [track(2), dated, { ...rebound, added_at: null }];
  await reload(h);
  assertHeld(2);
  await h.t.toggleLock(h.c.getSnapshot().working[2].key);
  assert.deepEqual(lastToggle, {
    track_uri: rebound.uri, position: 2, lock_id: pin.id, added_at: null,
    expected_snapshot_id: snapshotId,
  });

  tracks = [track(3), track(2), dated, rebound];
  snapshotId = "after-external-shift";
  await reload(h);
  assertPinConflict(h);
  assert.equal(h.t.lockFor(h.c.getSnapshot().working[2].key), undefined);

  const unique = { ...rebound, added_at: "2026-02-01T00:00:00Z" };
  tracks = [track(3), track(2), dated, unique];
  snapshotId = "after-confirmed-write";
  const unanchored = { ...lock(), position: 3, added_at: unique.added_at };
  pin = { ...unanchored, occurrence_snapshot_id: snapshotId };
  await reload(h);
  assertHeld(3, unique.added_at);
  await h.t.toggleLock(h.c.getSnapshot().working[3].key);
  assert.deepEqual(lastToggle, {
    track_uri: unique.uri, position: 3, lock_id: pin.id, added_at: unique.added_at,
    expected_snapshot_id: snapshotId,
  });

  pin = unanchored;
  await h.t.loadLocks();
  assertHeld(3, unique.added_at);
  await h.t.toggleLock(h.c.getSnapshot().working[3].key);
  assert.deepEqual(lastToggle, {
    track_uri: unique.uri, position: 3, lock_id: pin.id, added_at: unique.added_at,
  });
});

test("Reload only carries an unanchored dated pin through missing sibling data on the same verified snapshot", async () => {
  const dated = track(1);
  const sibling = track(1, "2026-01-02T00:00:00Z");
  const missingSiblingDate = [dated, { ...sibling, added_at: null }];
  let tracks = missingSiblingDate;
  let snapshotId = "initial-revision";
  const pin = { ...lock(), added_at: dated.added_at };
  const h = await harness((path) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), tracks, snapshot_id: snapshotId });
    if (path.endsWith("/current-state"))
      return json({
        success: true, representable: true, loaded_at: "now", snapshot_id: snapshotId,
        current_tracks: tracks, current_track_uris: tracks.map((row) => row.uri),
      });
    if (path.endsWith("/locks")) return json({ success: true, locks: [pin] });
    return null;
  });
  await h.t.initialize();
  assertPinConflict(h);

  tracks = [dated, sibling];
  await reload(h);
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: dated.uri });
  tracks = missingSiblingDate;
  await reload(h);
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: dated.uri });

  snapshotId = "external-revision";
  await reload(h);
  assertPinConflict(h);
});

test("a proved hold with incomplete dates blocks only unanchored tier changes and allows scoped removal", async () => {
  const dated = track(1);
  const sibling = track(1, "2026-01-02T00:00:00Z");
  const complete = [dated, sibling];
  const partial = [dated, { ...sibling, added_at: null }];
  const snapshotId = "verified-revision";
  const unanchored = { ...lock(), added_at: dated.added_at };
  let tracks = complete;
  let pin = unanchored;
  const toggles = [];
  const removals = [];
  const h = await harness((path, init) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), tracks, snapshot_id: snapshotId });
    if (path.endsWith("/current-state"))
      return json({
        success: true, representable: true, loaded_at: "now", snapshot_id: snapshotId,
        current_tracks: tracks, current_track_uris: tracks.map((row) => row.uri),
      });
    if (path.endsWith("/locks")) return json({ success: true, locks: pin ? [pin] : [] });
    if (path.endsWith("/locks/toggle")) {
      toggles.push(JSON.parse(init.body));
      return json({ success: true, lock: pin });
    }
    if (path.endsWith("/locks/1")) {
      removals.push(init.method);
      pin = null;
      return json({ success: true, count: 1 });
    }
    return null;
  });
  await h.t.initialize();
  const selected = () => h.c.getSnapshot().working[0].key;
  tracks = partial;
  await reload(h);
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: dated.uri });
  assert.equal(h.c.permission("preview").allowed, true);
  await h.t.toggleLock(selected());
  assert.deepEqual(toggles, []);
  assert.match(h.t.getSnapshot().locks.error, /Reload from Spotify to refresh the dates/);

  pin = { ...unanchored, occurrence_snapshot_id: snapshotId };
  await h.t.loadLocks();
  await h.t.toggleLock(selected());
  assert.deepEqual(toggles, [{
    track_uri: dated.uri, position: 0, lock_id: pin.id,
    added_at: dated.added_at, expected_snapshot_id: snapshotId,
  }]);

  tracks = complete;
  pin = unanchored;
  await reload(h);
  await h.t.toggleLock(selected());
  assert.deepEqual(toggles[1], {
    track_uri: dated.uri, position: 0, lock_id: pin.id, added_at: dated.added_at,
  });

  tracks = partial;
  await reload(h);
  const draft = h.c.getSnapshot().working;
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: dated.uri });
  assert.equal(await h.t.removeLock(pin.id), true);
  assert.deepEqual(removals, ["DELETE"]);
  assert.equal(h.c.getSnapshot().working, draft);
  assert.deepEqual(h.c.getPreviewInput().locked_positions, {});
});

test("removing an unresolved saved pin preserves the draft and other pins, and an unknown reply requires a read", async () => {
  const dated = track(1);
  const other = track(2);
  const unresolved = {
    ...lock(), id: 42, added_at: dated.added_at, occurrence_snapshot_id: "old-revision",
  };
  const held = { ...lock(2), id: 43, position: 2, added_at: other.added_at };
  let pins = [unresolved, held];
  let attempts = 0;
  let reads = 0;
  const lost = deferred();
  const h = await harness(async (path) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), tracks: [dated, dated, other], snapshot_id: "current-revision" });
    if (path.endsWith("/locks")) {
      reads++;
      return json({ success: true, locks: pins });
    }
    if (path.endsWith("/locks/42")) {
      attempts++;
      if (attempts === 1) {
        await lost.promise;
        throw Error("lost removal reply");
      }
      pins = [held];
      return json({ success: true, count: 1 });
    }
    return null;
  });
  await h.t.initialize();
  assertPinConflict(h, { 2: other.uri });
  assert.match(h.t.getSnapshot().locks.conflict, /Remove this lock/);
  assert.equal(h.c.appendTracks([track(8)], { mode: "append", origin: "catalog" }), true);
  const draft = h.c.getSnapshot().working;
  assert.equal(await h.t.removeLock(undefined), false);
  assert.equal(await h.t.removeLock(held.id), false);
  const release = h.c.claim({ owner: "test", resource: "tracks:target", access: "write", reason: "busy" });
  assert.equal(await h.t.removeLock(unresolved.id), false);
  release();
  assert.equal(attempts, 0);

  const pending = h.t.removeLock(unresolved.id);
  assert.equal(await h.t.removeLock(unresolved.id), false);
  lost.resolve();
  assert.equal(await pending, false);
  assert.equal(h.t.getSnapshot().locks.unknown, true);
  assert.equal(await h.t.removeLock(unresolved.id), false);
  assert.equal(attempts, 1);
  assert.equal(reads, 1);

  await h.t.loadLocks();
  assert.equal(h.t.getSnapshot().locks.unknown, false);
  assert.equal(await h.t.removeLock(unresolved.id), true);
  assert.equal(attempts, 2);
  assert.equal(reads, 3);
  assert.deepEqual(h.t.getSnapshot().locks.items, [held]);
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 2: other.uri });
  assert.equal(h.c.getSnapshot().working, draft);
  assert.equal(h.c.permission("preview").allowed, true);
});

for (const removeFirst of [41, 42]) {
  test(`a conflicting pin can be removed by ID ${removeFirst} without toggling either pin or changing the draft`, async () => {
    const older = track(1);
    const newer = track(1, "2026-02-01T00:00:00Z");
    const other = track(2);
    const dated = { ...lock(), id: 41, position: 0, added_at: older.added_at };
    const legacy = { ...lock(), id: 42, position: 2, added_at: null, created_at: "2026-01-15T00:00:00Z" };
    const unrelated = { ...lock(2), id: 43, position: 1, added_at: other.added_at };
    let pins = removeFirst === 41 ? [dated, legacy, unrelated] : [legacy, dated, unrelated];
    const removed = [];
    const h = await harness((path, init) => {
      if (path === "/api/workshop/target")
        return json({ ...context(), tracks: [newer, other, older], snapshot_id: "current-revision" });
      if (path.endsWith("/locks")) return json({ success: true, locks: pins });
      if (init.method === "DELETE" && path.endsWith(`/locks/${removeFirst}`)) {
        removed.push(removeFirst);
        pins = pins.filter((pin) => pin.id !== removeFirst);
        return json({ success: true, count: 1 });
      }
      return null;
    });
    await h.t.initialize();
    assert.equal(h.c.appendTracks([track(8)], { mode: "append", origin: "catalog" }), true);
    const draft = h.c.getSnapshot().working;
    assert.deepEqual(h.c.getPreviewInput().locked_positions, { 1: other.uri });
    assert.equal(h.t.lockFor(draft[2].key), undefined);
    assert.equal(h.c.permission("preview").allowed, false);
    await h.t.toggleLock(draft[2].key);
    assert.equal(h.calls.some((call) => call.path.endsWith("/locks/toggle")), false);
    assert.match(h.t.getSnapshot().locks.error, /More than one saved lock/);

    assert.equal(await h.t.removeLock(removeFirst), true);
    assert.deepEqual(removed, [removeFirst]);
    assert.equal(h.c.getSnapshot().working, draft);
    assert.equal(h.t.lockFor(draft[2].key).id, removeFirst === 41 ? 42 : 41);
    assert.equal(h.t.lockFor(draft[1].key).id, unrelated.id);
    assert.equal(h.c.permission("preview").allowed, true);
  });
}

test("same-instant copies and each copy with an unknown-date sibling need the adopted baseline snapshot", async () => {
  const tracks = [
    track(1), track(2, null), track(1, "2025-12-31T19:00:00-05:00"), track(3),
    track(2), track(4, "not-a-date"), track(4),
  ];
  const pins = [];
  let collecting = false;
  const h = await harness((path, init) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), tracks, playlist: { ...context().playlist, snapshot_id: "legacy-metadata" } });
    if (path.endsWith("/current-state"))
      return json({
        success: true, representable: true, loaded_at: "now", snapshot_id: "observed-revision",
        current_tracks: tracks, current_track_uris: tracks.map((row) => row.uri),
      });
    if (path.endsWith("/locks")) return json({ success: true, locks: pins });
    if (path.endsWith("/locks/toggle")) {
      const body = JSON.parse(init.body);
      if (collecting && body.expected_snapshot_id)
        return json({
          success: false, error_code: "playlist_busy", category: "error",
          message: "A routine is using this playlist. Try again.",
        }, 409);
      const pin = {
        ...lock(pins.length + 1), track_uri: body.track_uri,
        position: body.position, added_at: body.added_at,
      };
      pins.push(pin);
      return json({ success: true, lock: pin });
    }
    return null;
  });
  await h.t.initialize();
  const [duplicate, undated, sibling, unique, dated, , datedWithMalformedSibling] =
    h.c.getSnapshot().working;
  const sent = () => h.calls.filter(({ path }) => path.endsWith("/locks/toggle"))
    .map(({ init }) => JSON.parse(init.body));
  assert.equal(h.c.removeOccurrence(sibling.key), true);
  const draft = h.c.getSnapshot().working;
  await h.t.toggleLock(duplicate.key);
  await h.t.toggleLock(undated.key);
  await h.t.toggleLock(dated.key);
  await h.t.toggleLock(datedWithMalformedSibling.key);
  assert.deepEqual(sent(), []);
  assert.match(h.t.getSnapshot().locks.error, /Check current Spotify, then Reload from Spotify/);
  assert.equal(h.c.permission("collect").allowed, true);
  await h.t.toggleLock(unique.key);
  assert.deepEqual(sent(), [{ track_uri: unique.uri, position: 3, added_at: unique.track.added_at }]);
  await h.t.loadLocks();

  assert.equal(await h.c.checkCurrent(), true);
  await h.t.toggleLock(duplicate.key);
  await h.t.toggleLock(dated.key);
  assert.equal(sent().length, 1);
  assert.equal(h.c.getSnapshot().working, draft);
  assert.equal(h.c.adoptCurrent(h.c.getSnapshot().observation.id), true);
  await h.t.loadLocks();
  collecting = true;
  await h.t.toggleLock(duplicate.key);
  assert.equal(h.c.getSnapshot().baselineSnapshotId, "observed-revision");
  assert.match(h.t.getSnapshot().locks.error, /routine is using this playlist/);
  collecting = false;
  await h.t.toggleLock(undated.key);
  await h.t.toggleLock(duplicate.key);
  await h.t.loadLocks();
  await h.t.toggleLock(dated.key);
  await h.t.loadLocks();
  await h.t.toggleLock(datedWithMalformedSibling.key);
  assert.deepEqual(sent().slice(1), [
    { track_uri: duplicate.uri, position: 0, added_at: duplicate.track.added_at, expected_snapshot_id: "observed-revision" },
    { track_uri: undated.uri, position: 1, added_at: null, expected_snapshot_id: "observed-revision" },
    { track_uri: duplicate.uri, position: 0, added_at: duplicate.track.added_at, expected_snapshot_id: "observed-revision" },
    { track_uri: dated.uri, position: 4, added_at: dated.track.added_at, expected_snapshot_id: "observed-revision" },
    { track_uri: datedWithMalformedSibling.uri, position: 6, added_at: datedWithMalformedSibling.track.added_at, expected_snapshot_id: "observed-revision" },
  ]);
});

for (const refreshFirst of [false, true]) {
  test(`a moved same-date pin cannot be changed using the old baseline ${refreshFirst ? "after" : "before"} Refresh locks`, async () => {
    const date = "2026-01-01T00:00:00Z";
    const first = { ...track(1, date), name: "First copy" };
    const second = { ...first, name: "Second copy" };
    const current = [track(2), first, second];
    let livePin = refreshFirst ? null : {
      ...lock(1, "super"), id: 41, added_at: date, occurrence_snapshot_id: "before-drip",
    };
    const sent = [];
    const h = await harness((path, init) => {
      if (path === "/api/workshop/target")
        return json({ ...context(), tracks: [first, second], snapshot_id: "before-drip" });
      if (path.endsWith("/current-state"))
        return json({
          success: true, representable: true, loaded_at: "now", snapshot_id: "after-drip",
          current_tracks: current, current_track_uris: current.map((row) => row.uri),
        });
      if (path.endsWith("/locks")) return json({ success: true, locks: livePin ? [livePin] : [] });
      if (path.endsWith("/locks/toggle")) {
        const body = JSON.parse(init.body);
        sent.push(body);
        if (body.expected_snapshot_id !== "after-drip")
          return json({
            success: false, error_code: "stale_pin_baseline", category: "error",
            message: "The selected copy could not be confirmed.",
          }, 409);
        livePin = livePin.lock_tier === "standard"
          ? { ...livePin, lock_tier: "super", expires_at: null }
          : null;
        return json({ success: true, lock: livePin });
      }
      return null;
    });
    await h.t.initialize();
    const draft = h.c.getSnapshot().working;
    const oldSecond = draft[1];
    livePin = { ...lock(), id: 42, position: 1, added_at: date, occurrence_snapshot_id: "after-drip" };
    assert.equal(h.t.lockFor(oldSecond.key), undefined);
    if (refreshFirst) await h.t.loadLocks();
    const selected = draft[refreshFirst ? 1 : 0];
    assert.equal(h.t.lockFor(selected.key)?.id, refreshFirst ? undefined : 41);
    await h.t.toggleLock(selected.key);
    assert.deepEqual(sent, [{
      track_uri: uri(1), position: refreshFirst ? 1 : 0,
      ...(refreshFirst ? {} : { lock_id: 41 }),
      added_at: date, expected_snapshot_id: "before-drip",
    }]);
    assert.equal(livePin.lock_tier, "standard");
    assert.equal(h.c.getSnapshot().baselineSnapshotId, undefined);

    await h.t.loadLocks();
    await h.t.toggleLock(oldSecond.key);
    assert.equal(sent.length, 1);
    assert.match(h.t.getSnapshot().locks.error, /Check current Spotify, then Reload from Spotify/);
    assert.equal(h.c.getSnapshot().working, draft);

    await reload(h);
    const reloadedFirst = h.c.getSnapshot().working[1];
    assert.equal(reloadedFirst.track.name, first.name);
    assert.equal(h.t.lockFor(reloadedFirst.key).id, 42);
    await h.t.toggleLock(reloadedFirst.key);
    assert.equal(livePin.lock_tier, "super");
    await h.t.toggleLock(reloadedFirst.key);
    assert.equal(livePin, null);
    assert.deepEqual(sent.slice(1), Array.from({ length: 2 }, () => ({
      track_uri: uri(1), position: 1, lock_id: 42, added_at: date,
      expected_snapshot_id: "after-drip",
    })));
  });
}

async function sameDateReload(pinKind, { slotMatches = true, partialInitial = false } = {}) {
  const date = "2026-01-01T00:00:00Z";
  const original = track(1, date);
  const sibling = { ...original, name: "Sibling copy" };
  const other = track(2, date);
  const before = slotMatches ? [original, other, sibling] : [other, original, sibling];
  if (partialInitial) before.push({ ...sibling, added_at: null });
  let observed = before;
  const pin = { ...lock(), added_at: pinKind === "dated" ? date : null };
  const h = await harness((path) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), algorithms, tracks: before });
    if (path.endsWith("/current-state"))
      return json({
        success: true, representable: true, loaded_at: "now",
        current_tracks: observed, current_track_uris: observed.map((row) => row.uri),
      });
    if (path.endsWith("/locks")) return json({ success: true, locks: [pin] });
    return null;
  });
  await h.t.initialize();
  return {
    ...h, before, original, sibling, other,
    async observe(rows) {
      observed = rows;
      await reload(h);
    },
  };
}

test("a replacement requires unpinning and refreshes duplicate pins and dates after save", async () => {
  const oldDate = "2026-01-01T00:00:00Z";
  const newDate = "2026-01-02T00:00:00Z";
  const baseline = [track(3), track(1, oldDate), track(2), track(1, oldDate)];
  const saved = [
    { ...track(2, newDate), name: "Track 2 after save" },
    track(1, newDate),
    track(1, newDate),
    track(1, newDate),
  ];
  const pins = [1, 3].map((position) => ({
    ...lock(), id: position, position, added_at: oldDate, occurrence_snapshot_id: "before-save",
  }));
  const freshPin = {
    ...pins[1], position: 1, added_at: newDate, occurrence_snapshot_id: "saved-revision",
  };
  const terminalRead = deferred();
  const staleRead = deferred();
  let newPin;
  let reads = 0;
  let posts = 0;
  const h = await harness((path, init) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), tracks: baseline, snapshot_id: "before-save" });
    if (path.includes("/source-context?"))
      return json({ success: true, target: context().playlist, raid: null, archive: null });
    if (path.endsWith("/commit")) {
      const op = operation(2001 + posts++);
      return json({ success: true, operation_id: op.id, operation: op }, 202);
    }
    if (path.endsWith("/locks")) {
      reads++;
      if (reads === 2) return staleRead.promise;
      if (reads === 3) return terminalRead.promise;
      if (newPin) return json({ success: true, locks: [freshPin, newPin] });
      return json({ success: true, locks: pins });
    }
    if (path.endsWith("/locks/toggle")) {
      const body = JSON.parse(init.body);
      newPin = { ...lock(), ...body, id: 9, occurrence_snapshot_id: body.expected_snapshot_id };
      return json({ success: true, lock: newPin });
    }
    return null;
  });
  await h.t.initialize();
  const [discarded, removedPin, , keptPin] = h.c.getSnapshot().working;
  h.c.removeOccurrence(discarded.key);
  h.c.removeOccurrence(removedPin.key);
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 1: uri(1) });
  h.c.appendTracks([track(1, oldDate), track(1, oldDate)], { mode: "append", origin: "catalog" });
  const added = h.c.getSnapshot().working[2];
  await h.t.toggleLock(added.key);
  assert.equal(h.calls.filter((c) => c.path.endsWith("/locks/toggle")).length, 0);

  const blocked = await h.c.prepareReview();
  assert.equal(blocked.preflight.error, "pin_unresolved");
  assert.equal(await h.c.submitReviewed(blocked.id), false);
  assert.equal(posts, 0);
  // Simulate the lock panel reporting the owner's removal of the pins. A later
  // read can still observe a newly pinned copy and must ignore stale replies.
  assert.equal(h.c.setLocks({}), true);
  const review = await h.c.prepareReview();
  assert.deepEqual(review.body.sources, [2, 3, null, null]);
  assert.deepEqual(review.body.baseline_added_at, baseline.map((t) => t.added_at));
  assert.equal(await h.c.submitReviewed(review.id), true);
  const earlierLocks = h.t.loadLocks();
  h.publish(operation(2001, "succeeded", {
    success: true, target_status: "saved", confirmed_batches: 1, total_batches: 1,
    saved_track_uris: saved.map((t) => t.uri), current_track_uris: saved.map((t) => t.uri),
    current_tracks: saved, representable: true, loaded_at: newDate, snapshot_id: "saved-revision",
  }));
  assert.deepEqual(h.c.getSnapshot().baseline.map((r) => r.track.added_at), saved.map((t) => t.added_at));
  assert.equal(h.c.getSnapshot().working[0].track.name, saved[0].name);
  assert.equal(h.c.getSnapshot().baseline[1].key, keptPin.key);
  assert.equal(h.c.permission("save").allowed, false);
  const refreshed = h.t.loadLocks();
  terminalRead.resolve(json({ success: true, locks: [freshPin] }));
  await refreshed;
  staleRead.resolve(json({ success: true, locks: pins }));
  await earlierLocks;
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 1: uri(1) });
  assert.deepEqual(h.t.getSnapshot().locks.items.map((pin) => pin.id), [freshPin.id]);
  assert.equal(h.t.lockFor(keptPin.key).added_at, newDate);

  await h.t.toggleLock(added.key);
  const toggle = h.calls.find((c) => c.path.endsWith("/locks/toggle"));
  assert.deepEqual(JSON.parse(toggle.init.body), {
    track_uri: uri(1), position: 2, added_at: newDate, expected_snapshot_id: "saved-revision",
  });
  assert.equal(h.t.lockFor(added.key).id, 9);
  await h.t.loadLocks();
  assert.equal(h.c.moveOccurrence(h.c.getSnapshot().working[0].key, 4), true);
  const nextReview = await h.c.prepareReview();
  assert.equal(await h.c.submitReviewed(nextReview.id), true);
  const commits = h.calls.filter((c) => c.path.endsWith("/commit"));
  assert.deepEqual(JSON.parse(commits[1].init.body).baseline_added_at, saved.map((t) => t.added_at));
});
const lockedReason =
  "This save cannot keep every locked track in place. Undo the change, or use Unlock all tracks now in Track locks.";
// Four dated tracks with one lock on the third row.
async function lockedThirdRow() {
  const tracks = [1, 2, 3, 4].map((n) => track(n, `2026-01-0${n}T00:00:00Z`));
  const pin = { ...lock(3), added_at: tracks[2].added_at };
  const h = await harness((path) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), algorithms, tracks, snapshot_id: "locked-revision" });
    if (path.includes("/source-context?"))
      return json({ success: true, target: context().playlist, raid: null, archive: null });
    if (path.endsWith("/locks")) return json({ success: true, locks: [pin] });
    if (path.endsWith("/locks/unlock-all")) return json({ success: true, count: 1 });
    if (path.endsWith("/commit"))
      return json({ success: true, operation_id: 2001, operation: operation() }, 202);
    return null;
  });
  await h.t.initialize();
  assert.equal(Object.keys(h.c.getSnapshot().locks).length, 1);
  const commits = () => h.calls.filter((c) => c.path.endsWith("/commit")).length;
  return { ...h, commits };
}
for (const [name, removed] of [["an earlier row", 0], ["the locked row itself", 2]]) {
  test(`removing ${name} is refused at review without a commit and keeps the draft`, async () => {
    const h = await lockedThirdRow();
    h.c.removeOccurrence(h.c.getSnapshot().working[removed].key);
    const draft = h.c.getSnapshot().working.map((row) => row.key);
    const review = await h.c.prepareReview();
    assert.equal(review.preflight.error, "pin_moved");
    assert.equal(review.preflight.message, lockedReason);
    assert.equal(await h.c.submitReviewed(review.id), false);
    assert.equal(h.c.getSnapshot().notice, lockedReason);
    assert.equal(h.commits(), 0);
    assert.deepEqual(h.c.getSnapshot().working.map((row) => row.key), draft);

    assert.equal(h.c.undoOrder(), true);
    const restored = await h.c.prepareReview();
    assert.equal(restored.preflight.mode, "unchanged");
    h.c.removeOccurrence(h.c.getSnapshot().working[3].key);
    const allowed = await h.c.prepareReview();
    assert.equal(allowed.preflight.mode, "remove");
    assert.equal(await h.c.submitReviewed(allowed.id), true);
    assert.equal(h.commits(), 1);
  });
}
test("unlocking lets the same removal pass review", async () => {
  const h = await lockedThirdRow();
  h.c.removeOccurrence(h.c.getSnapshot().working[0].key);
  assert.equal((await h.c.prepareReview()).preflight.error, "pin_moved");
  assert.equal(await h.t.unlockAll(), true);
  const review = await h.c.prepareReview();
  assert.equal(review.preflight.mode, "remove");
  assert.equal(await h.c.submitReviewed(review.id), true);
  assert.equal(h.commits(), 1);
});
test("a retried snapshot list is fetched even while its form defers installing the result", async () => {
  let reads = 0;
  const h = await harness(path => path.includes("/snapshots?")
    ? ++reads === 1 ? Promise.reject(Error("list unavailable"))
      : json({success: true, snapshots: [snapshot(17)]}) : null);
  await h.t.initialize();
  await h.t.loadSnapshots();
  assert.ok(h.t.getSnapshot().snapshots.error);
  h.t.showSnapshotForm(true);
  await h.t.loadSnapshots();
  assert.equal(h.t.getSnapshot().snapshots.loaded, true);
  assert.deepEqual(h.t.getSnapshot().snapshots.items, []);
  assert.equal(reads, 2);
  h.t.showSnapshotForm(false);
  assert.deepEqual(h.t.getSnapshot().snapshots.items.map(s => s.id), [17]);
  assert.equal(reads, 2);
});
test("a snapshot list is fetched while delete confirmation defers its installation", async () => {
  const pending = deferred();
  const h = await harness(path => path.includes("/snapshots?") ? pending.promise : null);
  await h.t.initialize();
  const loading = h.t.loadSnapshots();
  h.t.confirmingSnapshot(17);
  pending.resolve(json({success: true, snapshots: [snapshot(17)]}));
  await loading;
  assert.equal(h.t.getSnapshot().snapshots.loaded, true);
  assert.deepEqual(h.t.getSnapshot().snapshots.items, []);
  h.t.confirmingSnapshot(null);
  assert.deepEqual(h.t.getSnapshot().snapshots.items.map(s => s.id), [17]);
});
test("initial lock read blocks editing until all duplicate occurrences are held; error requires explicit read retry", async () => {
  const read = deferred();
  let fail = true;
  const h = await harness((path) =>
    path.endsWith("/locks")
      ? fail
        ? Promise.reject(Error("read offline"))
        : read.promise
      : null,
  );
  await h.t.initialize();
  assert.equal(h.c.permission("draft").allowed, false);
  assert.equal(h.t.getSnapshot().locks.phase, "error");
  fail = false;
  const retry = h.t.loadLocks();
  assert.equal(h.c.permission("draft").allowed, false);
  read.resolve(json({ success: true, locks: [lock()] }));
  await retry;
  assert.equal(h.c.permission("draft").allowed, true);
  // The pin sits at slot 0, so only that copy of the duplicated track is held.
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: uri(1) });
});
test("a pin holds its own copy of a duplicated track and the other copy stays free", async () => {
  const h = await harness((path) =>
    path.endsWith("/locks") ? json({ success: true, locks: [lock(1)] }) : null,
  );
  await h.t.initialize();
  const [first, , second] = h.c.getSnapshot().working;
  assert.equal(h.c.getSnapshot().locks[first.key], true);
  assert.equal(h.c.getSnapshot().locks[second.key], undefined);
  assert.equal(h.t.lockFor(second.key), undefined);
});
for (const pinKind of ["dated", "legacy"]) {
  test(`Reload resolves a ${pinKind} pin with restored identical dates only when legacy slot matching applies`, async () => {
    const h = await sameDateReload(pinKind);
    const assertCompleteRead = () => {
      if (pinKind === "dated") assertPinConflict(h);
      else {
        assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: uri(1) });
        assert.equal(h.t.getSnapshot().locks.conflict, "");
        assert.equal(h.c.permission("preview").allowed, true);
        assert.equal(h.c.permission("save").allowed, true);
      }
    };
    assertCompleteRead();
    await h.observe([h.original, h.other, { ...h.sibling, added_at: null }]);
    assertPinConflict(h);
    await h.observe([{ ...h.original, added_at: null }, h.other, { ...h.sibling, added_at: null }]);
    assertPinConflict(h);
    await h.observe(h.before);
    assertCompleteRead();
  });
  for (const intermediate of ["partial", "reordered"]) {
    test(`Reload confirms a ${pinKind} contraction after a ${intermediate} observation`, async () => {
      const h = await sameDateReload(pinKind);
      const copies = intermediate === "partial"
        ? [h.original, h.sibling].map((row) => ({ ...row, added_at: null }))
        : [h.original, h.sibling];
      await h.observe([h.other, ...copies]);
      assertPinConflict(h);
      await h.observe([h.sibling, h.other]);
      assertPinConflict(h);
      await reload(h);
      assertPinConflict(h);
      await h.observe(h.before);
      assertPinConflict(h);
    });
  }
  test(`Reload keeps the observed ${pinKind} matches from an initially partial read`, async () => {
    const h = await sameDateReload(pinKind, { partialInitial: true });
    const later = { ...h.original, added_at: "2026-11-01T00:00:00Z" };
    await h.observe([h.sibling, later]);
    assertPinConflict(h);
    await reload(h);
    assertPinConflict(h);
  });
  test(`Reload resolves the ${pinKind} pin when copies have distinct dates`, async () => {
    const original = track(1, "2026-10-16T02:39:41Z");
    const newer = track(1, "2026-12-11T23:42:00Z");
    const before = [newer, original, track(2), track(3), track(4)];
    let observed = [before[2], newer, before[3], original, before[4]];
    const h = await harness((path) => {
      if (path === "/api/workshop/target") return json({ ...context(), tracks: before, algorithms });
      if (path.endsWith("/locks")) return json({
        success: true, locks: [{
          ...lock(), position: 1, created_at: "2026-11-01T00:00:00Z",
          added_at: pinKind === "dated" ? original.added_at : null,
        }],
      });
      if (path.endsWith("/current-state")) return json({
        success: true, representable: true, loaded_at: "now",
        current_tracks: observed, current_track_uris: observed.map(t => t.uri),
      });
      return null;
    });
    await h.t.initialize();
    async function adoptAndCheck() {
      assert.equal(await h.c.checkCurrent(), true);
      assert.equal(h.c.adoptCurrent(h.c.getSnapshot().observation.id), true);
      await h.t.loadLocks();
      const view = h.c.getSnapshot();
      for (const row of view.working) {
        const pinned = row.track.added_at === original.added_at && row.uri === original.uri;
        assert.equal(Boolean(h.t.lockFor(row.key)), pinned);
        assert.equal(Boolean(view.locks[row.key]), pinned);
      }
      const index = observed.indexOf(original);
      assert.deepEqual(h.c.getPreviewInput().locked_positions, index < 0 ? {} : { [index]: original.uri });
      assert.equal(h.t.getSnapshot().locks.conflict, "");
    }
    await adoptAndCheck();
    observed = observed.filter(t => t !== original);
    await adoptAndCheck();
    observed = before;
    await adoptAndCheck();
  });
  test(`Reload keeps a ${pinKind} pin unresolved after external removal of a same-date copy`, async () => {
    const date = "2026-01-01T00:00:00Z";
    const copy = track(1, date);
    const other = track(2, date);
    const observed = [other, copy];
    const original = { ...lock(), added_at: pinKind === "dated" ? date : null };
    const unaffected = { ...lock(2), added_at: date };
    const replacement = { ...original, position: 1, added_at: date };
    let pins = [original, unaffected];
    const h = await harness((path) => {
      if (path === "/api/workshop/target")
        return json({ ...context(), algorithms, tracks: [copy, other, copy] });
      if (path.endsWith("/current-state"))
        return json({
          success: true, representable: true, loaded_at: "now",
          current_tracks: observed, current_track_uris: observed.map((row) => row.uri),
        });
      if (path.endsWith("/locks")) return json({ success: true, locks: pins });
      if (path.endsWith("/locks/unlock-all")) {
        const count = pins.length;
        pins = [];
        return json({ success: true, count });
      }
      if (path.endsWith("/locks/toggle")) {
        pins = [replacement];
        return json({ success: true, lock: replacement });
      }
      return null;
    });
    await h.t.initialize();
    if (pinKind === "dated") assertPinConflict(h, { 1: uri(2) });
    else assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: uri(1), 1: uri(2) });

    for (let attempt = 0; attempt < 2; attempt++) {
      await reload(h);
      assertPinConflict(h, { 0: uri(2) });
    }

    await h.t.unlockAll();
    assert.equal(h.t.getSnapshot().locks.conflict, "");
    await h.t.toggleLock(h.c.getSnapshot().working[1].key);
    await reload(h);
    assert.deepEqual(h.c.getPreviewInput().locked_positions, { 1: uri(1) });
    assert.equal(h.c.permission("preview").allowed, true);
    assert.equal(h.c.permission("save").allowed, true);
  });
}
test("a legacy pin with an unresolved saved slot still establishes its same-date group", async () => {
  const h = await sameDateReload("legacy", { slotMatches: false });
  assertPinConflict(h);
  await h.observe([h.sibling, h.other]);
  assertPinConflict(h);
  await reload(h);
  assertPinConflict(h);
});
test("a duplicate replacement requires unpinning and resets group count on fresh pin read", async () => {
  const original = track(1);
  const sibling = { ...original, name: "Sibling copy" };
  const other = track(2);
  const before = [original, other, sibling];
  const saved = [original, other];
  const pin = lock();
  const h = await harness((path) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), algorithms, tracks: before, snapshot_id: "before-save" });
    if (path.includes("/source-context?"))
      return json({ success: true, target: context().playlist, raid: null, archive: null });
    if (path.endsWith("/locks")) return json({ success: true, locks: [pin] });
    if (path.endsWith("/commit"))
      return json({ success: true, operation_id: 2001, operation: operation() }, 202);
    if (path.endsWith("/current-state"))
      return json({
        success: true, representable: true, loaded_at: "now",
        current_tracks: saved, current_track_uris: saved.map((row) => row.uri),
      });
    return null;
  });
  await h.t.initialize();
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: uri(1) });
  h.c.removeOccurrence(h.c.getSnapshot().working[2].key);
  assert.equal(h.c.getCommitPreflight().error, "pin_unresolved");
  assert.equal(h.c.setLocks({}), true);
  const review = await h.c.prepareReview();
  assert.equal(await h.c.submitReviewed(review.id), true);
  h.publish(operation(2001, "succeeded", {
    success: true, target_status: "saved", confirmed_batches: 1, total_batches: 1,
    saved_track_uris: saved.map((row) => row.uri), current_track_uris: saved.map((row) => row.uri),
    current_tracks: saved, representable: true, loaded_at: "2026-01-02T00:00:00Z",
  }));
  await h.t.loadLocks();
  assert.equal(h.t.getSnapshot().locks.conflict, "");
  await reload(h);
  assert.equal(h.t.getSnapshot().locks.conflict, "");
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: uri(1) });
  assert.equal(h.c.permission("preview").allowed, true);
  assert.equal(h.c.permission("save").allowed, true);
});
test("Reload blocks preview and save until pins match the adopted rows, even after a failed refresh", async () => {
  const oldDate = "2026-01-01T00:00:00Z";
  const newDate = "2026-02-01T00:00:00Z";
  const stale = { ...lock(), added_at: oldDate, occurrence_snapshot_id: "before-reload" };
  const fresh = { ...stale, position: 2, added_at: newDate, occurrence_snapshot_id: "after-reload" };
  const rows = [track(1, newDate), track(2, newDate), track(1, newDate)];
  const pending = deferred();
  let reads = 0;
  const h = await harness((path) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), algorithms, tracks: [track(1, oldDate), track(2), track(1)], snapshot_id: "before-reload" });
    if (path.endsWith("/current-state"))
      return json({ success: true, representable: true, loaded_at: newDate,
        current_tracks: rows, current_track_uris: rows.map((row) => row.uri), snapshot_id: "after-reload" });
    if (path.endsWith("/locks")) {
      reads++;
      if (reads === 2) return pending.promise;
      return json({ success: true, locks: [reads === 1 ? stale : fresh] });
    }
    return null;
  });
  await h.t.initialize();
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: uri(1) });
  const allowedHolds = [];
  const unsubscribe = h.c.subscribe(() => {
    if (h.c.getSnapshot().baseline[0]?.track.added_at === newDate &&
        h.c.permission("save").allowed) {
      allowedHolds.push(h.c.getPreviewInput().locked_positions);
    }
  });
  assert.equal(await h.c.checkCurrent(), true);
  assert.equal(h.c.adoptCurrent(h.c.getSnapshot().observation.id), true);
  assert.equal(reads, 2);
  assert.equal(h.c.permission("preview").allowed, false);
  assert.equal(h.c.permission("save").allowed, false);
  assert.equal(await h.t.preview(), false);
  await assert.rejects(h.c.prepareReview(), /Confirm the active track locks/);

  const refresh = h.t.loadLocks();
  pending.resolve(json({ success: false, message: "Lock read unavailable." }, 503));
  await refresh;
  assert.equal(h.t.getSnapshot().locks.phase, "error");
  assert.equal(h.c.permission("save").allowed, false);
  assert.deepEqual(allowedHolds, []);

  await h.t.loadLocks();
  assert.equal(h.c.permission("save").allowed, true);
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 2: uri(1) });
  assert.ok(allowedHolds.length);
  for (const holds of allowedHolds) assert.deepEqual(holds, { 2: uri(1) });
  unsubscribe();
});
test("a pin whose slot no longer names its track is a visible conflict that blocks preview, not a guess or an all-copies hold", async () => {
  const h = await harness((path) =>
    path.endsWith("/locks")
      ? json({ success: true, locks: [{ ...lock(1), position: 1 }] })
      : null,
  );
  await h.t.initialize();
  const [first, , second] = h.c.getSnapshot().working;
  assert.equal(h.c.getSnapshot().locks[first.key], undefined);
  assert.equal(h.c.getSnapshot().locks[second.key], undefined);
  assert.match(h.t.getSnapshot().locks.conflict, /cannot tell which copy/);
  assert.equal(h.c.permission("save").allowed, false);
  assert.equal(await h.t.preview(), false);
});
test("pinning the second copy asks for a new pin and leaves the first pin alone", async () => {
  const secondDate = "2026-02-01T00:00:00Z";
  let toggled;
  const pins = [lock(1)];
  const h = await harness((path, init) => {
    if (path === "/api/workshop/target")
      return json({
        ...context(),
        tracks: [track(1), track(2), track(1, secondDate)],
        snapshot_id: "initial-revision",
      });
    if (path.endsWith("/locks/toggle")) {
      toggled = JSON.parse(init.body);
      const pin = {
        ...lock(1), id: toggled.lock_id ?? 9, position: toggled.position, added_at: toggled.added_at,
      };
      if (!toggled.lock_id) pins.push(pin);
      return json({ success: true, lock: pin });
    }
    return path.endsWith("/locks")
      ? json({ success: true, locks: pins })
      : null;
  });
  await h.t.initialize();
  const [first, , second] = h.c.getSnapshot().working;
  await h.t.toggleLock(second.key);
  assert.deepEqual(toggled, {
    track_uri: uri(1),
    position: 2,
    added_at: secondDate,
  });
  assert.equal(h.c.getSnapshot().locks[first.key], true);
  assert.equal(h.c.getSnapshot().locks[second.key], true);
  assert.equal(h.t.getSnapshot().locks.items.length, 2);
  await h.t.loadLocks();
  await h.t.toggleLock(first.key);
  assert.equal(toggled.lock_id, 1);
});
test("changing shuffle options keeps every earlier edit, removals included", async () => {
  const { c, t } = await harness();
  await t.initialize();
  const original = c.getSnapshot().working;
  c.moveOccurrence(original[2].key, 1);
  const moved = c.getSnapshot().working;
  assert.equal(await c.requestRemoval(original[0].key, async () => "remove"), true);
  t.selectAlgorithm(algorithms[1].class_name);
  t.setParameter("shuffle_percentage", "75");
  assert.equal(c.getSnapshot().editHistory.labels.length, 2);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.getSnapshot().working, moved);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, original);
});
test("changing shuffle options keeps the last move or shuffle undoable", async () => {
  const { c, t, calls } = await harness((path) =>
    path.endsWith("/preview-shuffle")
      ? json({
          success: true,
          shuffled_uris: [uri(2), uri(1), uri(1)],
          shuffled_sources: [2, 1, 0],
          algorithm_name: "Basic",
        })
      : null,
  );
  await t.initialize();
  const original = c.getSnapshot().working;
  c.moveOccurrence(original[2].key, 1);
  t.setParameter("keep_first", "4");
  assert.equal(c.canUndoOrder(), true);
  t.setParameter("keep_first", "0");
  assert.equal(c.getSnapshot().orderUndo.kind, "move");
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, original);

  c.moveOccurrence(original[2].key, 1);
  const beforeShuffle = c.getSnapshot().working;
  assert.equal(await t.preview(), true);
  const shuffled = c.getSnapshot().working;
  t.selectAlgorithm(algorithms[1].class_name);
  t.setParameter("shuffle_percentage", "75");
  assert.deepEqual(c.getSnapshot().working, shuffled);
  assert.equal(c.getSnapshot().orderUndo.kind, "shuffle");
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, beforeShuffle);
  const count = calls.length;
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, shuffled);
  assert.equal(calls.length, count);
  assert.equal(calls.filter(({ path }) => path.endsWith("/preview-shuffle")).length, 1);
});
test("a late shuffle after undo and redo cannot replace the same order at a new revision", async () => {
  const pending = deferred();
  const { c, t, calls } = await harness((path) =>
    path.endsWith("/preview-shuffle") ? pending.promise : null,
  );
  await t.initialize();
  c.moveOccurrence(c.getSnapshot().working[2].key, 1);
  const preview = t.preview();
  const moved = c.getSnapshot().working;
  assert.equal(c.undoOrder(), true);
  assert.equal(c.redoOrder(), true);
  pending.resolve(json({
    success: true, shuffled_uris: [uri(2), uri(1), uri(1)],
    shuffled_sources: [2, 1, 0], algorithm_name: "Basic",
  }));
  assert.equal(await preview, false);
  assert.deepEqual(c.getSnapshot().working, moved);
  assert.equal(c.getSnapshot().orderUndo.kind, "move");
  assert.deepEqual(calls.filter(({ init }) => init.method !== "GET").map(({ path }) => path),
    ["/api/workshop/target/preview-shuffle"]);
});
test("preview skips the request when there are fewer than two draft tracks", async () => {
  const { c, t, calls } = await harness();
  await t.initialize();
  for (const row of c.getSnapshot().working.slice(1)) {
    assert.equal(c.removeOccurrence(row.key), true);
  }
  const [onlyTrack] = c.getSnapshot().working;
  assert.equal(await t.preview(), false);
  assert.deepEqual(c.getSnapshot().working, [onlyTrack]);
  assert.equal(c.removeOccurrence(onlyTrack.key), true);
  assert.equal(await t.preview(), false);
  assert.deepEqual(c.getSnapshot().working, []);
  assert.equal(calls.some(({ path }) => path.endsWith("/preview-shuffle")), false);
});
test("preview freezes complete duplicate metadata and rejects a late result after switching algorithms", async () => {
  const pending = deferred();
  const h = await harness((path) =>
    path.endsWith("/preview-shuffle") ? pending.promise : null,
  );
  await h.t.initialize();
  const input = h.t.preview();
  assert.equal(h.t.getSnapshot().algorithm.busy, true);
  h.t.selectAlgorithm(algorithms[1].class_name);
  pending.resolve(
    json({
      success: true,
      shuffled_uris: [uri(2), uri(1), uri(1)],
      algorithm_name: "Example",
    }),
  );
  await input;
  assert.deepEqual(
    h.c.getSnapshot().working.map((o) => o.uri),
    [uri(1), uri(2), uri(1)],
  );
  assert.match(h.t.getSnapshot().algorithm.message, /changed|stale/i);
  const body = JSON.parse(
    h.calls.find((c) => c.path.endsWith("/preview-shuffle")).init.body,
  );
  assert.equal(body.tracks[0].added_at, "first");
  assert.equal(body.tracks[2].added_at, "second");
});
test("reverting an edited shuffle option still invalidates a pending preview", async () => {
  const pending = deferred();
  const { c, t } = await harness((path) =>
    path.endsWith("/preview-shuffle") ? pending.promise : null,
  );
  await t.initialize();
  const original = c.getSnapshot().working;
  c.moveOccurrence(original[2].key, 1);
  const beforePreview = c.getSnapshot().working;
  const preview = t.preview();
  t.setParameter("keep_first", "4");
  t.setParameter("keep_first", "0");
  pending.resolve(
    json({
      success: true,
      shuffled_uris: [uri(2), uri(1), uri(1)],
      shuffled_sources: [2, 1, 0],
      algorithm_name: "Basic",
    }),
  );

  assert.equal(await preview, false);
  assert.deepEqual(c.getSnapshot().working, beforePreview);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, original);
});
test("unconfirmed lock cycle is never retried; read reconciliation clears the protective claim", async () => {
  let reads = 0;
  const h = await harness((path) =>
    path.endsWith("/locks/toggle")
      ? Promise.reject(Error("lost reply"))
      : path.endsWith("/locks")
        ? json({ success: true, locks: reads++ ? [lock()] : [] })
        : null,
  );
  await h.t.initialize();
  const key = h.c.getSnapshot().working[0].key;
  await h.t.toggleLock(key);
  await h.t.toggleLock(key);
  assert.equal(
    h.calls.filter((c) => c.path.endsWith("/locks/toggle")).length,
    1,
  );
  assert.equal(h.c.permission("draft").allowed, false);
  assert.equal(h.t.getSnapshot().locks.unknown, true);
  await h.t.loadLocks();
  assert.equal(h.c.permission("draft").allowed, true);
  assert.equal(h.c.getSnapshot().locks[h.c.getSnapshot().working[0].key], true);
});
test("confirmed lock reply waits for an independent claim before installing, without repeating the write", async () => {
  const pending = deferred();
  let reads = 0;
  const h = await harness((path) =>
    path.endsWith("/locks/toggle") ? pending.promise
      : path.endsWith("/locks") ? json({ success: true, locks: reads++ ? [lock()] : [] })
      : null,
  );
  await h.t.initialize();
  const toggle = h.t.toggleLock(h.c.getSnapshot().working[0].key);
  const release = h.c.claim({
    owner: "other",
    resource: "tracks:target",
    access: "write",
    reason: "Independent write",
  });
  pending.resolve(json({ success: true, lock: lock() }));
  await toggle;
  assert.equal(h.t.getSnapshot().locks.phase, "installing");
  assert.equal(h.c.getSnapshot().locks[h.c.getSnapshot().working[0].key], undefined);
  release();
  assert.equal(h.c.getSnapshot().locks[h.c.getSnapshot().working[0].key], true);
  await h.t.loadLocks();
  assert.equal(h.t.getSnapshot().locks.phase, "ready");
  assert.equal(h.calls.filter((c) => c.path.endsWith("/toggle")).length, 1);
});
for (const keepSibling of [true, false]) {
  test(`a dated toggle acknowledges the new pin and refreshes the ${keepSibling ? "relocated" : "retired"} sibling`, async () => {
    const oldDate = "2026-01-01T00:00:00Z";
    const newDate = "2026-01-02T00:00:00Z";
    const stalePin = { ...lock(), added_at: oldDate };
    const newPin = { ...lock(), id: 9, added_at: newDate };
    const read = deferred();
    let reads = 0;
    const h = await harness((path) => {
      if (path === "/api/workshop/target")
        return json({
          ...context(),
          snapshot_id: "sibling-revision",
          tracks: [track(1, newDate), track(2), keepSibling ? track(1, oldDate) : track(3)],
        });
      if (path.endsWith("/locks/toggle")) return json({ success: true, lock: newPin });
      if (path.endsWith("/locks"))
        return reads++ ? read.promise : json({ success: true, locks: [stalePin] });
      return null;
    });
    await h.t.initialize();
    const [selected, , sibling] = h.c.getSnapshot().working;
    await h.t.toggleLock(selected.key);
    assert.equal(h.t.lockFor(selected.key).id, newPin.id);
    assert.equal(reads, 2);
    assert.equal(h.c.permission("preview").allowed, false);
    const refreshed = h.t.loadLocks();
    read.resolve(json({
      success: true, locks: keepSibling ? [{ ...stalePin, position: 2 }, newPin] : [newPin],
    }));
    await refreshed;
    assert.equal(h.t.lockFor(selected.key).id, newPin.id);
    assert.equal(h.t.lockFor(sibling.key)?.position, keepSibling ? 2 : undefined);
    assert.deepEqual(h.t.getSnapshot().locks.items.map((pin) => pin.id), keepSibling ? [1, 9] : [9]);
    const sent = h.calls.filter((c) => c.path.endsWith("/locks/toggle"));
    assert.equal(sent.length, 1);
    assert.deepEqual(JSON.parse(sent[0].init.body), {
      track_uri: selected.uri, position: 0, added_at: newDate,
    });
  });
}
test("catalog stale response cannot replace newer input, load-more failure retains rows, additions are missing-only", async () => {
  const first = deferred();
  let count = 0;
  const h = await harness((path, init) =>
    path === "/api/workshop/search"
      ? ++count === 1
        ? first.promise
        : count === 2
          ? json({
              success: true,
              query: "new",
              offset: 0,
              limit: 10,
              tracks: [track(3)],
              more: false,
            })
          : Promise.reject(Error("more offline"))
      : null,
  );
  await h.t.initialize();
  h.t.setQuery("old");
  const old = h.t.search();
  h.t.setQuery("new");
  await h.t.search();
  first.resolve(
    json({
      success: true,
      query: "old",
      offset: 0,
      limit: 10,
      tracks: [track(4)],
      more: false,
    }),
  );
  await old;
  assert.equal(h.t.getSnapshot().catalog.tracks[0].uri, uri(3));
  await h.t.search(true);
  assert.equal(h.t.getSnapshot().catalog.tracks.length, 1);
  const selected = h.t.getSnapshot().catalog.tracks[0];
  assert.equal(await h.t.addTrack(selected), true);
  assert.equal(await h.t.addTrack(selected), false);
  assert.equal(
    h.c.getSnapshot().working.filter((o) => o.uri === uri(3)).length,
    1,
  );
  assert.equal(
    h.calls.some((c) => /\/commit|\/replace|\/add-tracks/.test(c.path)),
    false,
  );
});
test("load more is offered only while the reply says another page follows; the last page keeps every row", async () => {
  const offsets = [];
  const h = await harness((path, init) => {
    if (path !== "/api/workshop/search") return null;
    const { offset } = JSON.parse(init.body);
    offsets.push(offset);
    return json({
      success: true,
      query: "deep",
      offset,
      limit: 10,
      tracks: Array.from({ length: 10 }, (_, i) => track(offset + i + 1)),
      more: offset === 0,
    });
  });
  await h.t.initialize();
  h.t.setQuery("deep");
  await h.t.search();
  assert.equal(h.t.getSnapshot().catalog.more, true);
  await h.t.search(true);
  const catalog = h.t.getSnapshot().catalog;
  assert.equal(catalog.more, false);
  assert.equal(catalog.tracks.length, 20);
  assert.deepEqual(offsets, [0, 10]);
});
test("resuming an order cannot silently re-sort an imported copy as undated", async () => {
  const { encodeStoredOrder, restoreStoredOrder } = await import("../src/pages/workshop/core/checkpoint-record.ts");
  const { createToolsController } = await import("../src/pages/workshop/tools/controller.ts");
  const live = [track(1, "2026-04-01T00:00:00Z"), track(2, "2026-06-01T00:00:00Z")];
  const source = track(1, "2026-07-01T00:00:00Z");
  let requests = 0;
  const h = await harness((path, init) => {
    if (path === "/api/workshop/target") return json({ ...context(), tracks: live, algorithms, snapshot_id: "s1" });
    if (!path.endsWith("/preview-shuffle")) return null;
    requests++;
    assert.deepEqual(JSON.parse(init.body).tracks.map(t => t.added_at), [...live, source].map(t => t.added_at));
    return json({
      success: true, shuffled_uris: [uri(1), uri(2), uri(1)], shuffled_sources: [2, 1, 0],
      algorithm_name: "Newest First",
    });
  });
  await h.t.initialize();
  h.c.appendTracks([source], { mode: "append", origin: "external" });
  h.t.selectAlgorithm("NewestFirstShuffle");
  h.t.setParameter("jitter", "1");
  assert.equal(await h.t.preview(), true);
  const { working, baseline } = h.c.getSnapshot();
  assert.deepEqual(working.map(o => o.track.added_at), [source.added_at, live[1].added_at, live[0].added_at]);
  const scope = { actor: "alice", workspaceId: 1, grantScope: "b".repeat(64), playlistId: "target" };
  const saved = await encodeStoredOrder(scope, 1, { working, baseline, snapshot: "s1", coverage: "complete", staging: [] });
  const restored = await restoreStoredOrder(saved, { scope, generation: 1, snapshot: "s1", baseline });
  assert.deepEqual(restored.map(o => o.uri), working.map(o => o.uri));
  assert.equal(restored[0].track.added_at, null);
  const tools = createToolsController({
    ...h.c, getSnapshot: () => ({ ...h.c.getSnapshot(), working: restored }),
  });
  tools.selectAlgorithm("NewestFirstShuffle");
  tools.setParameter("jitter", "1");
  assert.equal(await tools.preview(), false);
  assert.match(tools.getSnapshot().algorithm.error, /add.*again/i);
  assert.equal(requests, 1);
});
test("Inbox primary artist boundaries survive staging and only proven names can be saved as exact", async () => {
  const { pendingTrack } = await import("../src/pages/workshop/sources/model.ts");
  const { encodeDraft } = await import("../src/pages/workshop/core/draft-identity.ts");
  const { createToolsController } = await import("../src/pages/workshop/tools/controller.ts");
  const h = await harness();
  await h.t.initialize();
  const names = ["Private, Artist", "Guest"];
  const inbox = { track_name: "Track", track_uri: uri(3), track_artists: names.join(", ") };
  for (const current of [true, false]) {
    const track = pendingTrack({ ...inbox, track_artist_names: current ? names : null });
    const { baseline, working } = h.c.getSnapshot();
    const rows = [...working, { key: "pending", uri: track.uri, track }];
    const map = await encodeDraft("target", baseline, rows, "s1");
    assert.equal(map.additions[rows.length - 1].primary_exact, current ? true : undefined);
    let calls = 0;
    const tools = createToolsController({
      ...h.c, getSnapshot: () => ({ ...h.c.getSnapshot(), working: rows }), applyPreview: () => true,
    }, {
      preview: async body => {
        calls++;
        if (current) assert.deepEqual(body.tracks.at(-1).artists, names);
        assert.ok(!("ambiguousPrimary" in body.tracks.at(-1)));
        return { uris: rows.map(r => r.uri), sources: rows.map((_, i) => i) };
      },
    });
    tools.selectAlgorithm("ArtistSpacingShuffle");
    assert.equal(await tools.preview(), current);
    assert.equal(calls, Number(current));
    tools.selectAlgorithm("BasicShuffle");
    assert.equal(await tools.preview(), true);
    assert.equal(calls, Number(current) + 1);
  }
});
test("Artist Spacing can use a named draft addition with a primary artist", async () => {
  const { encodeDraft, restoreMappedDraft } = await import("../src/pages/workshop/core/draft-identity.ts");
  const { createToolsController } = await import("../src/pages/workshop/tools/controller.ts");
  const h = await harness();
  await h.t.initialize();
  h.c.appendTracks([track(3)], { mode: "append", origin: "catalog" });
  const { working, baseline } = h.c.getSnapshot();
  const order = working.map(row => row.uri);
  const map = await encodeDraft("target", baseline, working, "s1");
  let requests = 0;
  for (const withArtist of [true, false]) {
    if (!withArtist) delete map.additions;
    const restored = await restoreMappedDraft("target", order, map, baseline, "s1");
    const tools = createToolsController({
      ...h.c, getSnapshot: () => ({ ...h.c.getSnapshot(), working: restored }), applyPreview: () => true,
    }, {
      preview: async body => {
        requests++;
        assert.equal(body.tracks.at(-1).artists[0], "Example Artist");
        return { uris: order, sources: order.map((_, index) => index) };
      },
    });
    tools.selectAlgorithm("ArtistSpacingShuffle");
    assert.equal(await tools.preview(), withArtist);
  }
  assert.equal(requests, 1);
});
test("a shortened or missing primary artist cannot become an exact label after a second save", async () => {
  const { encodeDraft, restoreMappedDraft } = await import("../src/pages/workshop/core/draft-identity.ts");
  const h = await harness();
  await h.t.initialize();
  h.c.appendTracks([
    { ...track(3), artists: [null, "Guest artist"] },
    { ...track(4), artists: ["a".repeat(129)] },
    { ...track(5), artists: ["Full artist"] },
  ], { mode: "append", origin: "catalog" });
  const { working, baseline } = h.c.getSnapshot();
  const order = working.map(row => row.uri);
  const map = await encodeDraft("target", baseline, working, "s1");
  assert.equal(map.additions[5].primary_exact, true);
  delete map.additions[5].primary_exact; // Legacy display labels carry no provenance.
  const restored = await restoreMappedDraft("target", order, map, baseline, "s1");
  const next = await encodeDraft("target", baseline, restored, "s1");
  for (const label of Object.values(next.additions)) assert.equal(label.primary_exact, undefined);
});
test("single adds recheck only the original raw slot, bulk adds still recheck the full source", async () => {
  const selected = { ...track(3, "2026-02-02T00:00:00Z"), source_position: 4 };
  const revision = "e".repeat(64);
  const requests = [];
  const h = await harness((path, init) => {
    if (!path.endsWith("load-external-playlist")) return null;
    const body = JSON.parse(init.body);
    requests.push(body);
    const tracks = requests.length === 1 ? [{ ...track(4), source_position: 2 }, selected] : [selected];
    return json({
      success: true, mode: "tracks", source_revision: revision,
      playlist: { id: "sourceA", name: "From", owner_id: "A", description: null, track_count: tracks.length },
      tracks,
    });
  });
  await h.t.initialize();
  await h.t.loadExternal("sourceA");
  const row = h.t.getSnapshot().external.result.tracks[1];
  assert.equal(await h.t.addTrack(row, "external"), true);
  assert.equal(await h.t.appendExternal(), false);
  assert.deepEqual(requests, [
    { url: "sourceA" }, { url: "sourceA", source_position: 4, source_revision: revision }, { url: "sourceA" },
  ]);
});
test("an external occurrence must still have its original position, track and date when staged", async () => {
  const selected = { ...track(3, "2026-02-02T00:00:00Z"), source_position: 4 };
  let rows = [selected];
  const h = await harness(path => path.endsWith("load-external-playlist") ? json({
    success: true, mode: "tracks",
    playlist: { id: "sourceA", name: "From", owner_id: "A", description: null, track_count: rows.length },
    tracks: rows,
  }) : null);
  await h.t.initialize();
  const before = h.c.getSnapshot().working;
  for (const changed of [[], [{ ...selected, source_position: 5 }], [{ ...selected, added_at: null }],
    [{ ...track(4), source_position: 4 }]]) {
    for (const bulk of [false, true]) {
      rows = [selected];
      await h.t.loadExternal("sourceA");
      const original = h.t.getSnapshot().external.result.tracks[0];
      rows = changed;
      assert.equal(await (bulk ? h.t.appendExternal() : h.t.addTrack(original, "external")), false);
      assert.match(h.t.getSnapshot().external.error, /changed/i);
      assert.deepEqual(h.c.getSnapshot().working, before);
    }
  }
});
test("two clicks cannot stage a duplicate while checking a source or apply a late reply to another draft", async () => {
  const pending = deferred();
  const source = () => json({
    success: true, mode: "tracks",
    playlist: { id: "sourceA", name: "From", owner_id: "A", description: null, track_count: 1 },
    tracks: [track(3)],
  });
  let reads = 0;
  const h = await harness(path => path.endsWith("load-external-playlist")
    ? ++reads === 1 ? source() : pending.promise : null);
  await h.t.initialize();
  await h.t.loadExternal("sourceA");
  const selected = h.t.getSnapshot().external.result.tracks[0];
  const first = h.t.addTrack(selected, "external");
  assert.equal(await h.t.addTrack(selected, "external"), false);
  assert.equal(reads, 2);
  assert.ok(h.c.appendTracks([track(4)], { mode: "append", origin: "catalog" }));
  const changed = h.c.getSnapshot().working;
  pending.resolve(source());
  assert.equal(await first, false);
  assert.deepEqual(h.c.getSnapshot().working, changed);
  assert.match(h.t.getSnapshot().external.error, /draft changed/i);
});
test("adding a dated external copy keeps its own date even after a catalog match", async () => {
  const date = "2026-02-02T00:00:00Z";
  const h = await harness(path => {
    if (path === "/api/workshop/search")
      return json({ success: true, query: "same", offset: 0, limit: 10, tracks: [track(3, null)], more: false });
    if (path.endsWith("load-external-playlist"))
      return json({
        success: true, mode: "tracks",
        playlist: { id: "sourceA", name: "Same", owner_id: "A", description: null, track_count: 2 },
        tracks: [track(3), track(3, date)],
      });
    return null;
  });
  await h.t.initialize();
  h.t.setQuery("same");
  await h.t.search();
  await h.t.loadExternal("sourceA");
  const selected = h.t.getSnapshot().external.result.tracks[1];
  assert.equal(await h.t.addTrack(selected), false);
  assert.equal(await h.t.addTrack(selected, "external"), true);
  assert.equal(h.c.getSnapshot().working.at(-1).track.added_at, date);
  const original = h.c.getSnapshot().working.at(-1);
  assert.equal(await h.t.addTrack(selected, "external"), false);
  assert.equal(await h.t.addTrack(selected, "external", 1), true);
  assert.equal(await h.t.addTrack(selected, "external", 1), false);
  const copy = h.c.getSnapshot().working.at(-1);
  assert.notEqual(copy.key, original.key);
  assert.equal(copy.track.added_at, date);
  assert.equal(await h.t.appendExternal(), true);
  assert.equal(h.c.getSnapshot().working.at(-1).key, copy.key);
});
test("external restricted source keeps null count and never appends; selected exact identity loads only that source", async () => {
  const h = await harness((path, init) =>
    path.endsWith("load-external-playlist")
      ? json(
          JSON.parse(init.body).query
            ? {
                success: true,
                mode: "search",
                playlists: [
                  {
                    id: "sourceA",
                    name: "Same",
                    owner_display_name: "A",
                    image_url: null,
                    total_tracks: null,
                  },
                  {
                    id: "sourceB",
                    name: "Same",
                    owner_display_name: "B",
                    image_url: null,
                    total_tracks: 2,
                  },
                ],
              }
            : {
                success: true,
                mode: "restricted",
                playlist: {
                  id: "sourceB",
                  name: "Same",
                  owner_id: "B",
                  description: null,
                  track_count: null,
                },
                tracks: [],
                message: "Cannot read tracks",
                suggested_search: "Same",
              },
        )
      : null,
  );
  await h.t.initialize();
  h.t.setExternalInput("Same");
  await h.t.loadExternal();
  await h.t.loadExternal("sourceB");
  assert.equal(h.t.getSnapshot().external.result.playlist.track_count, null);
  assert.equal(await h.t.appendExternal(), false);
  assert.equal(h.c.hasDraft(), false);
  assert.deepEqual(
    JSON.parse(
      h.calls.filter((c) => c.path.endsWith("load-external-playlist")).at(-1)
        .init.body,
    ),
    { url: "sourceB" },
  );
});
test("snapshot detail cache retains duplicates and timeline list changes wait until create form closes", async () => {
  let list = 0;
  const h = await harness((path) =>
    path.includes("/snapshots?")
      ? json({ success: true, snapshots: [snapshot(++list)] })
      : path === "/api/snapshots/1"
        ? json({ success: true, snapshot: snapshot() })
        : null,
  );
  await h.t.initialize();
  await h.t.loadSnapshots();
  await h.t.viewSnapshot(1);
  h.t.closeSnapshot(1);
  await h.t.viewSnapshot(1);
  assert.equal(h.calls.filter((c) => c.path === "/api/snapshots/1").length, 1);
  assert.equal(
    h.t.getSnapshot().snapshots.details[1].value.track_uris.length,
    3,
  );
  h.t.showSnapshotForm(true);
  await h.t.loadSnapshots();
  assert.equal(h.t.getSnapshot().snapshots.items[0].id, 1);
  h.t.showSnapshotForm(false);
  assert.equal(h.t.getSnapshot().snapshots.items[0].id, 2);
});
test("unknown manual snapshot save retains intent and disables repeat until explicit create-another acknowledgement", async () => {
  const h = await harness((path, init) =>
    path.endsWith("/snapshots") && init.method === "POST"
      ? new Response("lost reply")
      : null,
  );
  await h.t.initialize();
  h.t.showSnapshotForm(true);
  h.t.setSnapshotDescription("Keep duplicates");
  await h.t.createSnapshot();
  await h.t.createSnapshot();
  assert.equal(
    h.calls.filter(
      (c) => c.init.method === "POST" && c.path.endsWith("/snapshots"),
    ).length,
    1,
  );
  assert.equal(h.t.getSnapshot().snapshots.createUnknown, true);
  assert.equal(h.t.getSnapshot().snapshots.description, "Keep duplicates");
  await h.t.loadSnapshots();
  assert.equal(h.t.getSnapshot().snapshots.createUnknown, true);
  h.t.allowAnotherSnapshot();
  await h.t.createSnapshot();
  assert.equal(
    h.calls.filter(
      (c) => c.init.method === "POST" && c.path.endsWith("/snapshots"),
    ).length,
    2,
  );
});
test("actor switch blocks tool mutation and late results cannot install another actors data", async () => {
  const pending = deferred();
  const h = await harness((path) =>
    path.endsWith("/locks/toggle") ? pending.promise : null,
  );
  await h.t.initialize();
  const action = h.t.toggleLock(h.c.getSnapshot().working[0].key);
  await h.changeActor("bob");
  pending.resolve(json({ success: true, lock: lock() }));
  await action;
  assert.equal(h.c.getSnapshot().locks[h.c.getSnapshot().working[0].key], undefined);
  assert.equal(h.c.permission("draft").allowed, false);
  assert.equal(await h.t.addTrack(track(3)), false);
});
test("authored 5xx after unsafe local writes remains unknown and cannot automatically repeat the POST", async () => {
  const h = await harness((path, init) =>
    init.method === "POST" &&
    (path.endsWith("/locks/toggle") || path.endsWith("/snapshots"))
      ? json(
          {
            success: false,
            error_code: "internal_error",
            message: "The local result could not be published.",
            category: "error",
          },
          500,
        )
      : null,
  );
  await h.t.initialize();
  await h.t.toggleLock(h.c.getSnapshot().working[0].key);
  assert.equal(h.t.getSnapshot().locks.unknown, true);
  await h.t.toggleLock(h.c.getSnapshot().working[0].key);
  assert.equal(
    h.calls.filter((c) => c.path.endsWith("/locks/toggle")).length,
    1,
  );
  await h.t.loadLocks();
  h.t.showSnapshotForm(true);
  await h.t.createSnapshot();
  assert.equal(h.t.getSnapshot().snapshots.createUnknown, true);
  await h.t.createSnapshot();
  assert.equal(
    h.calls.filter(
      (c) => c.path.endsWith("/snapshots") && c.init.method === "POST",
    ).length,
    1,
  );
});
test("context read failure followed by core retry cannot expose edits before the active lock read", async () => {
  let unavailable = true;
  const pending = deferred();
  const h = await harness((path) =>
    path === "/api/workshop/target" && unavailable
      ? json(
          {
            success: false,
            error_code: "upstream_unavailable",
            message: "Context offline",
            category: "error",
          },
          503,
        )
      : path.endsWith("/locks")
        ? pending.promise
        : null,
  );
  await h.t.initialize();
  assert.equal(h.c.getSnapshot().phase, "error");
  unavailable = false;
  await h.c.load();
  assert.equal(h.c.permission("draft").allowed, false);
  assert.equal(h.calls.filter((c) => c.path.endsWith("/locks")).length, 1);
  pending.resolve(json({ success: true, locks: [lock()] }));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(h.t.getSnapshot().locks.phase, "ready");
  // The pin sits at slot 0, so only that copy of the duplicated track is held.
  assert.deepEqual(h.c.getPreviewInput().locked_positions, { 0: uri(1) });
});
test("a pin holds its own copy of a duplicated track and the other copy stays free", async () => {
  const h = await harness((path) =>
    path.endsWith("/locks") ? json({ success: true, locks: [lock(1)] }) : null,
  );
  await h.t.initialize();
  const [first, , second] = h.c.getSnapshot().working;
  assert.equal(h.c.getSnapshot().locks[first.key], true);
  assert.equal(h.c.getSnapshot().locks[second.key], undefined);
  assert.equal(h.t.lockFor(second.key), undefined);
});
test("a pin whose slot no longer names its track is a visible conflict that blocks preview, not a guess or an all-copies hold", async () => {
  const h = await harness((path) =>
    path.endsWith("/locks")
      ? json({ success: true, locks: [{ ...lock(1), position: 1 }] })
      : null,
  );
  await h.t.initialize();
  const [first, , second] = h.c.getSnapshot().working;
  assert.equal(h.c.getSnapshot().locks[first.key], undefined);
  assert.equal(h.c.getSnapshot().locks[second.key], undefined);
  assert.match(h.t.getSnapshot().locks.conflict, /cannot tell which copy/);
  assert.equal(h.c.permission("save").allowed, false);
  assert.equal(await h.t.preview(), false);
});
test("pinning the second copy asks for a new pin and leaves the first pin alone", async () => {
  const secondDate = "2026-02-01T00:00:00Z";
  let toggled;
  const pins = [lock(1)];
  const h = await harness((path, init) => {
    if (path === "/api/workshop/target")
      return json({
        ...context(),
        tracks: [track(1), track(2), track(1, secondDate)],
        snapshot_id: "initial-revision",
      });
    if (path.endsWith("/locks/toggle")) {
      toggled = JSON.parse(init.body);
      const pin = {
        ...lock(1), id: toggled.lock_id ?? 9, position: toggled.position, added_at: toggled.added_at,
      };
      if (!toggled.lock_id) pins.push(pin);
      return json({ success: true, lock: pin });
    }
    return path.endsWith("/locks")
      ? json({ success: true, locks: pins })
      : null;
  });
  await h.t.initialize();
  const [first, , second] = h.c.getSnapshot().working;
  await h.t.toggleLock(second.key);
  assert.deepEqual(toggled, {
    track_uri: uri(1),
    position: 2,
    added_at: secondDate,
  });
  assert.equal(h.c.getSnapshot().locks[first.key], true);
  assert.equal(h.c.getSnapshot().locks[second.key], true);
  assert.equal(h.t.getSnapshot().locks.items.length, 2);
  await h.t.loadLocks();
  await h.t.toggleLock(first.key);
  assert.equal(toggled.lock_id, 1);
});
test("full lock retry hint is respected without any automatic POST replay", async () => {
  let count = 0;
  const h = await harness((path) =>
    path.endsWith("/locks/toggle")
      ? ++count === 1
        ? json(
            {
              success: false,
              error_code: "rate_limited",
              message: "Wait for this lock.",
              category: "error",
              retry_after: 120,
            },
            429,
          )
        : json({ success: true, lock: lock() })
      : null,
  );
  await h.t.initialize();
  const key = h.c.getSnapshot().working[0].key;
  await h.t.toggleLock(key);
  await h.t.toggleLock(key);
  assert.equal(count, 1);
  assert.ok(h.t.getSnapshot().locks.retryUntil - Date.now() > 119000);
  const clock = Date.now;
  try {
    Date.now = () => clock() + 120001;
    await h.t.toggleLock(key);
    assert.equal(count, 2);
    assert.equal(h.c.getSnapshot().locks[h.c.getSnapshot().working[0].key], true);
  } finally {
    Date.now = clock;
  }
});
test("only the snapshot reserved by another action is protected from exact-ID deletion", async () => {
  const h = await harness();
  await h.t.initialize();
  const release = h.c.claim({
    owner: "restore",
    resource: "snapshot:31",
    access: "write",
    reason: "This exact snapshot is being restored.",
  });
  assert.equal(await h.t.deleteSnapshot(31), false);
  assert.equal(
    h.calls.some((c) => c.path === "/api/snapshots/31"),
    false,
  );
  assert.equal(await h.t.deleteSnapshot(30), true);
  assert.equal(
    h.calls.filter((c) => c.init.method === "DELETE")[0].path,
    "/api/snapshots/30",
  );
  release();
});
const shownShuffle = (h) => {
  const { selected, values } = h.t.getSnapshot().algorithm;
  return { selected, values };
};
test("a playlist's saved method is preselected, saved as shown and dropped for the default", async () => {
  const h = await harness((path) =>
    path === "/api/workshop/target"
      ? json({
          ...context(),
          algorithms,
          snapshot_id: "initial-revision",
          shuffle_method: { algorithm: "ArtistSpacingShuffle", params: { min_spacing: 4 } },
          shuffle_defaults: { algorithm: "BalancedShuffle", params: { section_count: 6 } },
        })
      : null,
  );
  await h.t.initialize();
  assert.deepEqual(shownShuffle(h), {
    selected: "ArtistSpacingShuffle",
    values: { min_spacing: "4" },
  });
  h.c.moveOccurrence(h.c.getSnapshot().working[2].key, 1);
  h.t.setParameter("min_spacing", "3");
  const before = h.c.getSnapshot();
  const unchanged = () => {
    for (const key of ["working", "revision", "configRevision", "editHistory", "orderUndo", "review"])
      assert.equal(h.c.getSnapshot()[key], before[key], key);
    assert.equal(h.c.hasDraft(), true);
  };
  const sent = () =>
    h.calls
      .filter(({ path }) => path === "/api/playlist-preferences/target/shuffle-method")
      .map(({ init }) => [init.method, init.body && JSON.parse(init.body)]);
  const spacing = { algorithm: "ArtistSpacingShuffle", params: { min_spacing: 3 } };
  const told = [];
  onShuffleMethod(h.c.api, "alice", (id, saved) => told.push([id, saved.algorithm]));

  assert.equal(await h.t.rememberShuffle(), true);
  assert.deepEqual(sent(), [["PUT", spacing]]);
  assert.deepEqual(h.c.getSnapshot().context.shuffle_method, spacing);
  assert.equal(
    h.t.getSnapshot().remember.message,
    "Saved the shuffle method for Evening Collection.",
  );
  unchanged();

  assert.equal(await h.t.forgetShuffle(), true);
  assert.deepEqual(sent(), [["PUT", spacing], ["DELETE", undefined]]);
  assert.deepEqual(shownShuffle(h), {
    selected: "BalancedShuffle",
    values: { keep_first: "0", section_count: "6" },
  });
  assert.equal(
    h.t.getSnapshot().remember.message,
    "Evening Collection is back to your default.",
  );
  unchanged();
  assert.deepEqual(told, [["target", "ArtistSpacingShuffle"], ["target", null]]);
});
const spaced = (min_spacing) => ({ algorithm: "ArtistSpacingShuffle", params: { min_spacing } });
const remembering = (saved, handle = () => null) =>
  harness((path, init) =>
    path === "/api/workshop/target"
      ? json({ ...context(), algorithms, snapshot_id: "initial-revision", shuffle_method: saved })
      : handle(path, init),
  );
test("a Workshop with a draft follows its playlist's method when another page saves one", async () => {
  const h = await remembering(spaced(4));
  await h.t.initialize();
  h.c.moveOccurrence(h.c.getSnapshot().working[2].key, 1);
  const { working } = h.c.getSnapshot();
  noteShuffleMethod(h.c.api, "alice", "another", spaced(2));
  assert.deepEqual(shownShuffle(h).values, { min_spacing: "4" });
  noteShuffleMethod(h.c.api, "alice", "target", spaced(2));
  assert.deepEqual(shownShuffle(h).values, { min_spacing: "2" });
  assert.equal(h.c.getSnapshot().working, working);
});
test("after a save without an answer, the method shown before no longer reads as saved", async () => {
  const { showsSaved } = await import("../src/pages/workshop/tools/model.ts");
  let status = 500;
  const h = await remembering(spaced(4), (path) =>
    path.endsWith("/shuffle-method")
      ? json(status === 500 ? { success: false, message: "Try again." } : { success: true }, status)
      : null,
  );
  await h.t.initialize();
  const kept = () => {
    const { selected, values } = shownShuffle(h);
    return showsSaved(h.c.getSnapshot().context, selected, values, h.t.getSnapshot().remember.doubted);
  };
  assert.equal(kept(), true);
  h.t.setParameter("min_spacing", "3");
  assert.equal(await h.t.rememberShuffle(), false);
  h.t.setParameter("min_spacing", "4");
  assert.equal(kept(), false);
  status = 200;
  assert.equal(await h.t.rememberShuffle(), true);
  assert.equal(kept(), true);
});
test("an option typed while the Workshop saves or clears a method stays", async () => {
  let answer;
  const h = await remembering(spaced(4), (path) =>
    path.endsWith("/shuffle-method") ? answer.promise : null,
  );
  await h.t.initialize();
  const typing = async (write, value) => {
    answer = deferred();
    const done = write();
    h.t.setParameter("min_spacing", value);
    answer.resolve(json({ success: true }));
    assert.equal(await done, true);
    return shownShuffle(h);
  };
  h.t.setParameter("min_spacing", "3");
  assert.deepEqual(await typing(h.t.rememberShuffle, "5"), { selected: "ArtistSpacingShuffle", values: { min_spacing: "5" } });
  assert.deepEqual(await typing(h.t.forgetShuffle, "6"), { selected: "ArtistSpacingShuffle", values: { min_spacing: "6" } });
});
test("a method saved while the Workshop reads again is kept over the older answer", async () => {
  const saving = deferred(), reading = deferred();
  let reads = 0;
  const answer = () => json({ ...context(), algorithms, snapshot_id: "initial-revision", shuffle_method: spaced(4) });
  const h = await harness((path) =>
    path === "/api/workshop/target"
      ? (reads++ ? reading.promise : answer())
      : path.endsWith("/shuffle-method") ? saving.promise : null,
  );
  await h.t.initialize();
  h.t.setParameter("min_spacing", "3");
  const saved = h.t.rememberShuffle();
  const read = h.c.load({ recheckAccess: true });
  saving.resolve(json({ success: true }));
  assert.equal(await saved, true);
  reading.resolve(answer());
  assert.equal(await read, true);
  assert.deepEqual(h.c.getSnapshot().context.shuffle_method, spaced(3));
  assert.deepEqual(shownShuffle(h).values, { min_spacing: "3" });
  assert.equal(h.t.getSnapshot().remember.message, "Saved the shuffle method for Evening Collection.");
});
test("a playlist with nothing saved and no default starts with the first method", async () => {
  const h = await harness();
  await h.t.initialize();
  assert.deepEqual(shownShuffle(h), {
    selected: "BasicShuffle",
    values: { keep_first: "0" },
  });
});
test("after a fresh read, untouched controls follow a newly saved method and chosen ones stay", async () => {
  let shuffle_method;
  const h = await harness((path) =>
    path === "/api/workshop/target"
      ? json({
          ...context(),
          algorithms,
          snapshot_id: "initial-revision",
          ...(shuffle_method && { shuffle_method }),
        })
      : null,
  );
  await h.t.initialize();
  const read = async (algorithm, params) => {
    shuffle_method = { algorithm, params };
    assert.equal(await h.c.load({ recheckAccess: true }), true);
    return shownShuffle(h);
  };
  assert.deepEqual(await read("ArtistSpacingShuffle", { min_spacing: 2 }), {
    selected: "ArtistSpacingShuffle",
    values: { min_spacing: "2" },
  });
  h.t.setParameter("min_spacing", "5");
  assert.deepEqual(await read("BasicShuffle", { keep_first: 1 }), {
    selected: "ArtistSpacingShuffle",
    values: { min_spacing: "5" },
  });
});
test("busy local change retains the exact known operation ID for inspection", async () => {
  const h = await harness((path) =>
    path.endsWith("/locks/toggle")
      ? json(
          {
            success: false,
            error_code: "playlist_busy",
            message: "This target is reserved.",
            category: "error",
            operation_id: 42,
          },
          409,
        )
      : null,
  );
  await h.t.initialize();
  await h.t.toggleLock(h.c.getSnapshot().working[0].key);
  assert.equal(h.t.getSnapshot().locks.operationId, 42);
  assert.equal(h.t.getSnapshot().locks.unknown, false);
});

test("group lock requires the same selection and submits saved positions once", async () => {
  let items = [];
  const h = await harness((path, init) => {
    if (path.endsWith("/locks")) return json({ success: true, locks: items });
    if (path.endsWith("/locks/batch")) {
      const body = JSON.parse(init.body);
      assert.equal(body.snapshot_id, "initial-revision");
      assert.deepEqual(body.tracks.map(t => [t.position, t.track_uri]), [[1, uri(2)], [0, uri(1)]]);
      items = [lock(2), lock(1)];
      return json({ success: true, locks: items });
    }
  });
  await h.t.initialize();
  const rows = h.c.getSnapshot().working;
  h.c.moveOccurrence(rows[1].key, 1);
  h.c.beginSelection(rows[0].key);
  const stale = h.t.reviewLocks();
  h.c.toggleTrack(rows[1].key);
  await assert.rejects(stale.confirm(), /changed/);
  const plan = h.t.reviewLocks();
  assert.deepEqual(h.c.getSnapshot().working.slice(0, 2).map(row => plan.positionFor(row.key)), [1, 0]);
  await plan.confirm();
  await assert.rejects(plan.confirm(), /changed/);
  assert.equal(h.calls.filter(x => x.init.method === "POST").length, 1);
  assert.deepEqual(h.c.getSnapshot().working, [rows[1], rows[0], rows[2]]);
  assert.equal(h.c.canUndoOrder(), false);
});

test("an incomplete lock receipt keeps the selection from being sent twice", async () => {
  const h = await harness(path => path.endsWith("/locks/batch")
    ? json({ success: true, locks: [lock(1)] }) : null);
  await h.t.initialize();
  const rows = h.c.getSnapshot().working;
  h.c.beginSelection(rows[0].key);
  h.c.toggleTrack(rows[1].key);
  const plan = h.t.reviewLocks();
  await assert.rejects(plan.confirm(), /Refresh locks/);
  assert.equal(h.t.getSnapshot().locks.unknown, true);
  await assert.rejects(plan.confirm());
  assert.throws(() => h.t.reviewLocks());
  assert.equal(h.calls.filter(x => x.init.method === "POST").length, 1);
});

test("lock review keeps saved positions attached to each checked copy across a shuffle", async () => {
  const h = await harness();
  await h.t.initialize();
  const rows = h.c.getSnapshot().working;
  h.c.beginSelection(rows[0].key);
  h.c.toggleTrack(rows[1].key);
  assert.equal(h.c.applyPreview(h.c.getPreviewInput(), [uri(2), uri(1), uri(1)], [1, 0, 2]), true);
  const review = h.t.reviewLocks();
  assert.deepEqual(h.c.getSnapshot().working.slice(0, 2).map(row => review.positionFor(row.key)), [1, 0]);
});
