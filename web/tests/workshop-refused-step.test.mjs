// A source step the worker refused stays listed and keeps no later save waiting.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createApiClient } from "../src/api/client.ts";
import { createSessionStore } from "../src/auth/session-store.ts";
import { getAdmissionRegistry, safelySettled } from "../src/operations/admissions.ts";
import { createWorkshopController } from "../src/pages/workshop/core/controller.ts";
import { createSourcesController } from "../src/pages/workshop/sources/controller.ts";
import { selectedStep, stepEffect } from "../src/pages/workshop/sources/linked-review.ts";
import { context, json, operation, signed, track, uri } from "./workshop-data.mjs";

const tick = () => new Promise((resolve) => setTimeout(resolve, 5));
const REASON = "Check the earlier linked update before saving another change to Spotify.";
const SAVED = [uri(1), uri(2), uri(3)];
const PROOF = { actor: "alice", workspaceId: 1, grantScope: "grant", consentEpoch: 1 };
const kinds = {
  archive_append: {
    operation: "workshop_archive_append", count: "archived_count", source: { id: "archive", name: "Archive" },
    body: { track_uris: [uri(8)], baseline_track_uris: [uri(9)] }, label: "Finish archiving removed tracks",
  },
  archive_restore: {
    operation: "workshop_finalize_restore", count: "restored_count", source: { id: "archive", name: "Archive" },
    body: { track_uris: [uri(3)], source_review: { snapshot_id: "1", track_uris: [uri(3)] } },
    label: "Finish archive restorations",
  },
  raid_promotion: {
    operation: "workshop_finalize_raids", count: "promoted_count", source: { id: "collection", name: "Finds" },
    body: { track_ids: [7], source_review: { snapshot_id: "1", track_uris: [uri(3)] } }, label: "Finish pending tracks",
    // The worker leaves the collection open although it stopped before its first request.
    result: { source_status: "unknown", database_status: "pending" },
  },
};
const step = (kind, key = "step", dependsOn = []) => ({
  id: key, key, kind, label: kinds[kind].label, source: kinds[kind].source, selectedCount: 1, dependsOn,
  body: { source_playlist_id: kinds[kind].source.id, target_track_uris: SAVED, ...kinds[kind].body },
});
const child = (kind, state = "failed", result = {}, id = 301) => ({
  ...operation(id, state, state === "running" ? null : {
    success: false, status: "failed", aggregate_status: "partial", error_code: "source_changed", retryable: false,
    resource: kinds[kind].source.id, message: "The source playlist changed.", affected_count: 0,
    [kinds[kind].count]: 0, ...kinds[kind].result, ...result,
  }),
  kind: kinds[kind].operation, targets: [kinds[kind].source.id, "target"], progress: { batches_done: 0, total_batches: 0 },
});
const save = (tasks, children = {}, id = 300) => ({
  key: `save-${id}`, reviewed_mode: "remove", tasks, refused: [],
  operation: operation(id, "succeeded", {
    success: true, target_status: "saved", saved_track_uris: SAVED, confirmed_batches: 1, total_batches: 1,
  }),
  baseline_track_uris: [...SAVED, uri(8)], track_uris: SAVED,
  children: Object.entries(children).map(([key, value]) => ({ key, operation: value })),
});
// How the server sends a save beside the newest.
const beside = (value) => ({ ...value, operation: { ...value.operation, result: null } });

function operationStore() {
  let snapshot = new Map();
  const listeners = new Set();
  return {
    subscribe: (fn) => (listeners.add(fn), () => listeners.delete(fn)),
    getSnapshot: () => snapshot,
    observe() {},
    accept(value) {
      const settled = !["queued", "running"].includes(value.state);
      snapshot = new Map(snapshot).set(value.id, {
        id: value.id, operation: value, observation: settled ? "settled" : "watching", error: null,
      });
      listeners.forEach((fn) => fn());
    },
  };
}

// Every call opens the playlist anew: a session, a registry and controllers of its own.
async function open(pending, { order = SAVED, handle = () => null, checkpoint = false } = {}) {
  const live = { order, saves: 0 }, posts = [];
  const page = () => ({
    ...context(), tracks: live.order.map((value) => track(Number(value.slice(-6)))),
    ...(pending && { pending_source_save: structuredClone(pending) }),
  });
  const api = createApiClient({
    getCsrfToken: () => "csrf",
    transport: async (path, init) => {
      const body = init.body ? JSON.parse(init.body) : null;
      if (init.method === "POST") posts.push({ path, body });
      const answer = await handle(path, body);
      if (answer) return answer;
      if (path === "/api/workshop/target") return json(page());
      if (path.includes("/source-context")) return json({
        success: true, target: { id: "target", name: "Evening Collection" }, raid: null, archive: null,
      });
      if (path.endsWith("/commit")) {
        live.order = body.track_uris;
        const id = 900 + live.saves++;
        return json({ success: true, operation_id: id, operation: operation(id, "succeeded", {
          success: true, target_status: "saved", saved_track_uris: live.order, current_track_uris: live.order,
          saved_tracks: page().tracks, confirmed_batches: 1, total_batches: 1, loaded_at: "2026-01-01T00:00:00Z",
        }) }, 202, { Location: `/api/operations/${id}` });
      }
      return json(path.endsWith("/pair") ? { success: true, paired: false }
        : path.endsWith("/pending-raids") ? { success: true, tracks: [] } : { success: true });
    },
  });
  const session = createSessionStore(async () => {
    const value = signed("alice");
    if (checkpoint) value.setup.spotify_grant_scope = PROOF.grantScope;
    return value;
  });
  await session.load();
  const operations = operationStore();
  const c = createWorkshopController(api, session, "alice", "target", { operations, checkpoint });
  const t = createSourcesController(c, { operations });
  await t.initialize();
  await tick();
  assert.equal(c.getSnapshot().phase, "ready", c.getSnapshot().error?.message);
  return {
    c, t, posts, live, admissions: getAdmissionRegistry(api, "alice", operations),
    listed: () => c.getSnapshot().retainedSourceWork.map(({ id, status }) => [id, status]),
    async removeFirstAndSave() {
      await c.requestRemoval(c.getSnapshot().working[0].key, async () => "remove");
      const review = await c.prepareReview();
      await c.submitReviewed(review.id);
      await tick();
      assert.equal(c.getSnapshot().notice, "Playlist saved to Spotify.");
    },
  };
}
const waits = (page) => {
  for (const group of ["save", "review", "snapshot", "metadata"])
    assert.deepEqual(page.c.permission(group), { allowed: false, reason: REASON }, group);
};
const free = (page) => {
  for (const group of ["save", "review", "snapshot", "metadata"])
    assert.deepEqual(page.c.permission(group), { allowed: true, reason: "" }, group);
};

for (const kind of Object.keys(kinds))
  test(`${kind}: a refused step stays listed through every later save and visit`, async () => {
    const pending = save([step(kind)], { step: child(kind) });
    let order = SAVED;
    for (let visit = 0; visit < 2; visit++) {
      const page = await open(pending, { order });
      free(page);
      assert.deepEqual(page.listed(), [["step", "failed"]]);
      await page.removeFirstAndSave();
      order = page.live.order;
      assert.equal(order.length, SAVED.length - visit - 1);
      free(page);
      assert.equal(await page.c.load({ recheckAccess: true }), true);
      assert.equal(page.c.getSnapshot().phase, "ready", page.c.getSnapshot().error?.message);
      assert.deepEqual(page.listed(), [["step", "failed"]]);
      assert.equal(page.c.getSnapshot().receipt.operationId, 900, "the older save replaced the new result");
      const item = selectedStep(page.t.getSnapshot(), { id: "step", targetOperationId: 300, operationId: 301 });
      assert.deepEqual(item.task.body, pending.tasks[0].body);
      assert.deepEqual(page.posts.map(({ path }) => path), ["/api/workshop/target/commit"]);
    }
  });

test("a step refused right after its save frees the page without a reload", async () => {
  const page = await open(save([step("archive_append")]), {
    handle: (path) => path.endsWith("/pair/archive")
      ? json({ success: true, operation_id: 301, operation: child("archive_append") }, 202, { Location: "/api/operations/301" })
      : null,
  });
  waits(page);
  await page.t.runTask("step");
  assert.deepEqual(page.listed(), [["step", "failed"]]);
  free(page);
});

test("every refused step beside the newest is listed and can be opened", async () => {
  const pending = save([step("archive_append")], { step: child("archive_append") });
  pending.refused = [
    save([step("raid_promotion", "older")], { older: child("raid_promotion", "failed", {}, 201) }, 200),
    save([step("archive_restore", "oldest")], { oldest: child("archive_restore", "failed", {}, 101) }, 100),
  ].map(beside);
  const page = await open(pending, { order: [uri(2), uri(1)] });
  free(page);
  assert.deepEqual(new Set(page.listed().map(([id, status]) => `${id} ${status}`)),
    new Set(["step failed", "older failed", "oldest failed"]));
  for (const [id, targetOperationId, operationId] of [["step", 300, 301], ["older", 200, 201], ["oldest", 100, 101]])
    assert.equal(selectedStep(page.t.getSnapshot(), { id, targetOperationId, operationId })?.task.id, id);
  await page.removeFirstAndSave();
  assert.equal(page.listed().length, 3);
  pending.refused[0].tasks = [];
  await assert.rejects(open(pending), /Reopen this playlist to verify the interrupted save/);
});

test("a save beside the newest is listed the same without its own result", async () => {
  const older = Object.keys(kinds).map((kind, i) =>
    save([step(kind, `older-${i}`)], { [`older-${i}`]: child(kind, "failed", {}, 201 + i) }, 101 + i));
  const pages = [];
  for (const refused of [older, older.map(beside)]) {
    const page = await open({ ...save([step("archive_append")], { step: child("archive_append") }), refused });
    const { retained, actions } = page.t.getSnapshot();
    pages.push(JSON.parse(JSON.stringify({ retained, actions, listed: page.c.getSnapshot().retainedSourceWork })));
    free(page);
    await page.removeFirstAndSave();
  }
  assert.deepEqual(pages[1], pages[0]);
  // The list and the step's own view show the linked playlist, the number of songs and the reason. The step keeps its songs.
  Object.keys(kinds).forEach((kind, i) => {
    const { name } = kinds[kind].source, id = `older-${i}`;
    const [item] = pages[1].retained.filter(({ task }) => task.id === id);
    const [row] = pages[1].listed.filter((entry) => entry.id === id);
    assert.deepEqual([row.source.name, row.status, item.task.selectedCount], [name, "failed", 1]);
    assert.equal(item.result.message, "The source playlist changed.");
    assert.match(stepEffect(item.task), new RegExp(`1 (matching )?track (to|from).*${name}`));
    assert.deepEqual(item.task.body, step(kind).body);
  });
});

test("a step that can still run keeps the next save waiting", async () => {
  const kind = "archive_append", quota = { retryable: true, error_code: "source_write_rejected" };
  for (const [name, children] of [
    ["not started", {}],
    ["running", { step: child(kind, "running") }],
    ["to be tried again", { step: child(kind, "failed", quota) }],
    ["not read", { step: child("raid_promotion", "failed", { retryable: true, error_code: "upstream_read_failed" }) }],
  ]) {
    const [first] = Object.values(children);
    const page = await open(save([step(first?.kind === "workshop_finalize_raids" ? "raid_promotion" : kind)], children));
    assert.equal(page.t.canReviewRetry("step"), first?.state === "failed", name);
    waits(page);
    await assert.rejects(page.c.prepareReview(), { message: REASON }, name);
  }
  // Trying again needs the playlist exactly as saved.
  free(await open(save([step(kind)], { step: child(kind, "failed", quota) }), { order: SAVED.toReversed() }));
});

test("a changed order needs explicit confirmation of the exact reservation and a worker refusal frees the next save", async () => {
  const page = await open(save([step("archive_append")]), {
    order: SAVED.toReversed(),
    handle: path => path.endsWith("/pair/archive") ? json({
      success: true, operation_id: 301, operation: child("archive_append", "failed", {
        error_code: "target_changed", message: "The saved playlist changed.",
      }),
    }, 202, { Location: "/api/operations/301" }) : null,
  });
  const [item] = page.t.getSnapshot().retained;
  assert.equal(item.superseded, true);
  assert.equal(page.t.canRunTask({ ...item, targetOperationId: 99 }), false);
  assert.equal(await page.t.runTask("step"), false);
  assert.equal(await page.t.runTask("step", { ...item }), false);
  assert.equal(page.posts.length, 0);
  waits(page);
  await page.t.runTask("step", item);
  assert.deepEqual(page.posts, [{ path: "/api/playlist/target/pair/archive", body: item.task.body }]);
  assert.equal(await page.t.runTask("step", item), false);
  free(page);
  await page.removeFirstAndSave();
  assert.equal(page.live.saves, 1);
});

test("a step without an answer reads as uncertain, never as failed, and keeps the next save waiting", async () => {
  for (const kind of Object.keys(kinds)) {
    const unclear = child(kind, "needs_attention", { status: "unknown", affected_count: null, [kinds[kind].count]: null });
    for (const order of [SAVED, SAVED.toReversed()]) {
      const page = await open(save([step(kind)], { step: unclear }), { order });
      assert.deepEqual(page.listed(), [["step", "unknown"]]);
      assert.equal(await page.t.runTask("step"), false);
      assert.equal(await page.t.submit("step", true), false);
      assert.equal(await page.t.reviewRetry("step"), false);
      assert.equal(page.posts.length, 0);
      waits(page);
    }
  }
  // Without proof that nothing was sent, a failed step waits as well.
  const sent = child("raid_promotion");
  sent.progress = { batches_done: 0, total_batches: 1 };
  assert.equal(safelySettled(sent), false);
  waits(await open(save([step("raid_promotion")], { step: sent })));
});

test("a step waiting for a refused one is over with it, one waiting for a retry is not", async () => {
  const tasks = [step("archive_restore"), step("archive_append", "append", ["step"])];
  const page = await open(save(tasks, { step: child("archive_restore") }));
  assert.deepEqual(page.listed(), [["step", "failed"], ["append", "ready"]]);
  free(page);
  await page.removeFirstAndSave();
  waits(await open(save(tasks, { step: child("archive_restore", "failed", { retryable: true }) })));
});

test("a step refused before the worker planned anything is over", async () => {
  for (const kind of Object.keys(kinds)) {
    const early = child(kind);
    early.progress = {};
    free(await open(save([step(kind)], { step: early })));
  }
});

test("a step canceled before it ran is failed, not uncertain", async () => {
  const canceled = child("archive_append");
  Object.assign(canceled, { progress: {}, result: {
    success: false, category: "error", retryable: false, error_code: "workspace_paused", target_status: "not_written",
    message: "This operation was canceled when the workspace was paused.",
  } });
  const page = await open(save([step("archive_append")], { step: canceled }));
  assert.deepEqual(page.listed(), [["step", "failed"]]);
  assert.equal(page.t.getSnapshot().retained[0].result.message, canceled.result.message);
  free(page);
});

const reads = (live) => (path) =>
  path.includes("/source-context") ? json({
    success: true, target: { id: "target", name: "Evening Collection" }, raid: null,
    archive: { id: live.archive ?? "archive", name: "Archive", snapshot_id: live.version ?? "1", baseline_track_uris: [uri(3)] },
  }) : path.includes("/current-state") ? json({
    success: true, target_status: "not_written", message: "Read.", snapshot_id: "9", representable: true,
    current_track_uris: live.order ?? SAVED, current_tracks: (live.order ?? SAVED).map((value) => track(Number(value.slice(-6)))),
    loaded_at: "2026-01-01T00:00:00Z", recovery_blocked: live.open,
  }) : path.endsWith("/pair/finalize-restore") ? json({
    success: true, operation_id: 302, operation: child("archive_restore", "failed", { retryable: true }, 302),
  }, 202, { Location: "/api/operations/302" }) : null;

test("a retry that cannot succeed frees the page, one that can stops it again", async () => {
  const retryable = save([step("archive_restore"), step("archive_append", "append", ["step"])], {
    step: child("archive_restore", "failed", { retryable: true }),
  });
  for (const [change, error] of [
    [{ version: "2" }, /^The original source changed/],
    [{ archive: "another" }, /^The original source is no longer linked/],
    [{ order: SAVED.toReversed() }, /^The saved target changed/],
  ]) {
    const live = { ...change };
    const page = await open(retryable, { handle: (path) => reads(live)(path) });
    waits(page);
    assert.equal(await page.t.reviewRetry("step"), false);
    assert.match(page.t.getSnapshot().error, error);
    free(page);
    // Everything is as reviewed again: the step can be tried, and the one behind it still waits for it.
    for (const key of Object.keys(live)) delete live[key];
    assert.equal(page.admissions.getSnapshot().get("append").status, "refused");
    assert.equal(await page.t.reviewRetry("step"), true, page.t.getSnapshot().error);
    assert.equal(page.admissions.getSnapshot().get("append").status, "reserved");
    waits(page);
    const [again] = page.t.getSnapshot().retained;
    await page.t.runTask(again.task.id);
    assert.deepEqual(page.listed().map(([, status]) => status), ["failed", "ready"]);
    waits(page);
  }
});

test("a listed step is not listed again when the tab comes back to the playlist", async () => {
  const older = save([step("archive_append", "older")], { older: child("archive_append", "failed", {}, 201) }, 200);
  const first = { ...save([step("archive_restore")]), refused: [beside(older)] };
  let current = first;
  const page = await open(null, {
    handle: (path) => path === "/api/workshop/target" ? json({
      ...context(), tracks: SAVED.map((value) => track(Number(value.slice(-6)))), pending_source_save: structuredClone(current),
    }) : path.endsWith("/pair/finalize-restore") ? json({
      success: true, operation_id: 301, operation: child("archive_restore"),
    }, 202, { Location: "/api/operations/301" }) : null,
  });
  await page.t.runTask("step");
  free(page);
  current = { ...older, refused: [beside(save([step("archive_restore")], { step: child("archive_restore") }))] };
  assert.equal(await page.c.load({ recheckAccess: true }), true);
  assert.deepEqual(page.listed().toSorted(), [["older", "failed"], ["step", "failed"]]);
  assert.equal(page.c.getSnapshot().receipt.operationId, 300);
  // A save from another tab brings its own step along, and the listed ones once more.
  current = { ...save([step("raid_promotion", "newer")], { newer: child("raid_promotion", "failed", {}, 401) }, 400),
    refused: [current.refused[0], beside(older)] };
  assert.equal(await page.c.load({ recheckAccess: true }), true);
  assert.deepEqual(page.listed().toSorted(), [["newer", "failed"], ["older", "failed"], ["step", "failed"]]);
});

test("a step the server does not accept is over only if its source changed", async () => {
  for (const [reply, over] of [
    [{ success: false, status: "failed", error_code: "source_changed", retryable: false, affected_count: 0 }, true],
    [{ success: false, error_code: "playlist_busy", operation_id: 77, retryable: true }, false],
    [{ success: false, error_code: "workspace_paused", retryable: false }, false],
    [{ success: false, status: "failed", error_code: "database_read_failed", retryable: true }, false],
  ]) {
    const page = await open(save([step("archive_restore"), step("archive_append", "append", ["step"])]), {
      handle: (path) => path.endsWith("/pair/finalize-restore") ? json({ category: "error", message: "No.", ...reply }, 409) : null,
    });
    await page.t.runTask("step");
    (over ? free : waits)(page);
  }
});

// There is no browser storage here. The page then asks the server right before it sends a save.
async function withoutStorage(t, live) {
  const page = await open(save([step("archive_append")], { step: child("archive_append") }), {
    checkpoint: true, handle: (path) => reads(live)(path),
  });
  t.after(page.c.checkpoints.connect(PROOF, () => PROOF));
  await tick();
  assert.equal(page.c.checkpoints.getSnapshot().storageUnavailable, true);
  free(page);
  await page.c.requestRemoval(page.c.getSnapshot().working[0].key, async () => "remove");
  page.send = async () => {
    const review = await page.c.prepareReview();
    await page.c.submitReviewed(review.id);
    await tick();
    return page.c.getSnapshot().notice;
  };
  return page;
}

test("a save stopped by something still open says what to look at, and is sent once that is settled", async (t) => {
  const live = { open: true };
  const page = await withoutStorage(t, live);
  for (let attempt = 0; attempt < 2; attempt++)
    assert.equal(await page.send(),
      "This save was not sent. Review any open save results or playlist holds before saving.");
  // The save it means is still there to be opened, and so is the draft.
  assert.equal(page.c.getSnapshot().receipt.operationId, 300);
  assert.deepEqual([page.posts, page.c.getSnapshot().working.length], [[], SAVED.length - 1]);
  live.open = false;
  assert.equal(await page.send(), "Playlist saved to Spotify.");
  assert.deepEqual(page.posts.map(({ path }) => path), ["/api/workshop/target/commit"]);
});

test("a save stopped by another order says to check the order, unless something is open as well", async (t) => {
  const order = SAVED.toReversed();
  for (const [live, notice] of [
    [{ open: false, order }, "This save was not sent. Check the browser order and review the draft again."],
    [{ open: true, order }, "This save was not sent. Review any open save results or playlist holds before saving."],
    // A server that does not say whether something is open.
    [{}, "This save was not sent. Check the browser order and review the draft again."],
  ]) {
    const page = await withoutStorage(t, live);
    assert.equal(await page.send(), notice);
    assert.deepEqual(page.posts, []);
  }
});
