import { test } from "node:test";
import assert from "node:assert/strict";
import { createApiClient } from "../src/api/client.ts";
import { createSessionStore } from "../src/auth/session-store.ts";
import { createWorkshopController } from "../src/pages/workshop/core/controller.ts";
import { createSourcesController } from "../src/pages/workshop/sources/controller.ts";
import { describePendingDraft } from "../src/pages/workshop/sources/model.ts";
import { context, signed, json, operation, track, uri } from "./workshop-data.mjs";
import routineSeed from "../fixtures/routines/initial.json" with { type: "json" };
const pending = (id = 7) => ({
  id,
  target_playlist_id: "target",
  track_uri: uri(3),
  track_name: "Three",
  track_artists: "Artist",
  track_album: null,
  track_image_url: null,
  track_duration_ms: 0,
  source_playlist_id: null,
  source_name: "Source",
  status: "pending",
  created_at: null,
  resolved_at: null,
});
const pair = {
  id: 9,
  production_playlist_id: "target",
  archive_playlist_id: "archive",
  archive_playlist_name: "Archive",
  auto_archive_on_remove: true,
};
const raidStatus = (link = null) => ({
  success: true,
  raid_status: {
    sources: [],
    raid_link: link,
    source_count: 0,
    max_sources: 10,
    raid_count_range: [1, 100],
    drip_count_range: [1, 50],
  },
});
async function harness(handle = () => null, providedOperations = null) {
  const calls = [];
  const api = createApiClient({
    getCsrfToken: () => "csrf",
    transport: async (path, init) => {
      calls.push({ path, init });
      return (
        (await handle(path, init)) ??
        json(
          path === "/api/workshop/target"
            ? context()
            : path.endsWith("/pair")
              ? { success: true, paired: true, pair }
              : path.endsWith("/pending-raids")
                ? { success: true, tracks: [pending()] }
                : path.endsWith("/raid-status")
                  ? raidStatus()
                  : { success: true },
        )
      );
    },
  });
  let actor = "alice", workspace = 1;
  const session = createSessionStore(async () => ({
    ...signed(actor), workspace: { id: workspace, name: "My workspace" },
  }));
  await session.load();
  const operations = providedOperations ?? {
    subscribe: () => () => {},
    getSnapshot: () => new Map(),
    observe: () => {},
    accept: () => {},
  };
  const c = createWorkshopController(api, session, "alice", "target", {
    operations,
  });
  const t = createSourcesController(c, { operations });
  return {
    c,
    t,
    calls,
    changeActor: async (value) => {
      actor = value;
      await session.refresh();
    },
    changeWorkspace: async (id) => {
      workspace = id;
      await session.refresh();
    },
  };
}
test("pair bootstrap claim precedes context load, remains after outage, explicit retry releases only its own claim", async () => {
  let fail = true;
  const h = await harness((path) =>
    path.endsWith("/pair") && fail ? Promise.reject(Error("offline")) : null,
  );
  await h.t.initialize();
  assert.equal(h.c.permission("draft").allowed, false);
  assert.equal(h.t.getSnapshot().pair.phase, "error");
  const release = h.c.claim({
    owner: "other",
    resource: "tracks:target",
    access: "write",
    reason: "Other action",
  });
  fail = false;
  await h.t.loadPair();
  assert.equal(h.c.permission("draft").allowed, false);
  release();
  assert.equal(h.c.permission("draft").allowed, true);
});
test("overlapping source initializations share the pending and status reads after access is checked", async () => {
  const access = Promise.withResolvers();
  const olderReturn = Promise.withResolvers();
  const pendingRead = Promise.withResolvers();
  const h = await harness(async (path) => {
    if (path === "/api/workshop/target") await access.promise;
    if (path.endsWith("/pending-raids")) await pendingRead.promise;
  });
  // Control when the first caller resumes independently of core request sharing.
  const load = h.c.load;
  let firstLoad = true;
  h.c.load = async (options) => {
    const delay = firstLoad;
    firstLoad = false;
    await load(options);
    if (delay) await olderReturn.promise;
  };
  const countReads = (suffix) => h.calls.filter(({ path }) => path.endsWith(suffix)).length;
  const first = h.t.initialize();
  const handoff = h.t.initialize({ inboxHandoff: true });
  await tick();
  assert.equal(countReads("/pending-raids"), 0);
  assert.equal(countReads("/raid-status"), 0);
  access.resolve();
  await tick();
  assert.equal(h.t.getSnapshot().status.phase, "ready");
  assert.equal(h.t.getSnapshot().pending.phase, "loading");
  const later = h.t.initialize();
  pendingRead.resolve();
  await Promise.all([handoff, later]);
  olderReturn.resolve();
  await first;
  assert.equal(countReads("/pending-raids"), 1);
  assert.equal(countReads("/raid-status"), 1);
  assert.deepEqual(h.t.visiblePending().map((row) => row.id), [7]);
});
test("staging exact pending IDs is local and discard returns rows without a promote POST", async () => {
  const h = await harness();
  await h.t.initialize();
  await h.t.loadPending();
  assert.equal(await h.t.stagePending([7]), true);
  assert.equal(h.t.snapshot()[0].pending_rows[0].id, 7);
  const working = h.c.getSnapshot().working;
  assert.equal(working.at(-1).uri, uri(3));
  assert.equal(h.t.snapshot()[0].pending_rows[0].draft_occurrence_key, working.at(-1).key);
  assert.equal(
    describePendingDraft(h.t.getSnapshot().stagedPending, working),
    "1 find reviewed · 1 song added to draft · 0 already present",
  );
  h.c.discardLocal();
  assert.deepEqual(h.t.snapshot(), []);
  assert.equal(h.t.visiblePending().length, 1);
  assert.equal(h.calls.filter((x) => x.init.method === "POST").length, 0);
});
test("one missing pending ID blocks the entire staging request", async () => {
  const h = await harness();
  await h.t.initialize();
  const working = h.c.getSnapshot().working;
  assert.equal(await h.t.stagePending([7, 8]), false);
  assert.equal(
    h.t.getSnapshot().error,
    "One of these rows is held by another action or no longer pending.",
  );
  assert.deepEqual(h.t.snapshot(), []);
  assert.deepEqual(h.c.getSnapshot().working, working);
  assert.deepEqual(h.t.visiblePending().map((row) => row.id), [7]);
});

test("staging present songs retains all pending identities without adding occurrences", async () => {
  const first = { ...pending(7), track_uri: uri(1) };
  const second = { ...pending(8), track_uri: uri(2) };
  const h = await harness((path) =>
    path.endsWith("/pending-raids")
      ? json({ success: true, tracks: [first, second] })
      : null,
  );
  await h.t.initialize();
  const working = h.c.getSnapshot().working;
  assert.equal(await h.t.stagePending([8, 7, 8]), true);
  assert.deepEqual(h.t.snapshot()[0].pending_rows, [
    { id: 7, track_uri: uri(1) },
    { id: 8, track_uri: uri(2) },
  ]);
  assert.deepEqual(h.c.getSnapshot().working, working);
  assert.deepEqual(h.t.visiblePending(), []);
  assert.equal(h.calls.filter((x) => x.init.method === "POST").length, 0);
});

for (const { added, removals } of [
  { added: 6, removals: [uri(4), uri(1)] },
  { added: 0, removals: [] },
]) {
  test(`review keeps all seven finds with ${added} draft additions and the exact linked cleanup`, async () => {
    const numbers = [1, 3, 4, 5, 6, 7, 8];
    const finds = numbers.map((n, i) => ({ ...pending(7 + i), track_uri: uri(n) }));
    const target = context();
    if (!added) target.tracks.push(...numbers.slice(1).map((n) => track(n)));
    target.playlist.total_tracks = target.tracks.length;
    const source = {
      id: "collection",
      name: "Holding room",
      snapshot_id: "collection-1",
      baseline_track_uris: [uri(91), ...removals],
    };
    const h = await harness((path) => {
      if (path === "/api/workshop/target") return json(target);
      if (path.includes("/source-context?"))
        return json({ success: true, target: target.playlist, raid: source, archive: null });
      if (path.endsWith("/pending-raids"))
        return json({ success: true, tracks: finds });
      if (path.endsWith("/raid-status"))
        return json(raidStatus({
          id: 1,
          target_playlist_id: "target",
          raid_playlist_id: source.id,
          raid_playlist_name: source.name,
          drip_count: 1,
          drip_enabled: false,
        }));
    });
    await h.t.initialize();
    const before = h.c.getSnapshot().working;
    const callsBeforeStaging = h.calls.length;
    assert.equal(await h.t.stagePending([7, 8]), true);
    assert.equal(await h.t.stagePending([13, 12, 11, 10, 9]), true);
    assert.equal(h.calls.length, callsBeforeStaging);

    const { working } = h.c.getSnapshot();
    assert.deepEqual(working.slice(0, before.length), before);
    assert.deepEqual(working.slice(before.length).map((row) => row.uri), added ? numbers.slice(1).map(uri) : []);
    const counts = `7 finds reviewed · ${added} songs added to draft · ${7 - added} already present`;
    assert.equal(describePendingDraft(h.t.getSnapshot().stagedPending, working), counts);
    assert.equal(h.t.getSnapshot().stagedPending[0].draft_occurrence_key, undefined);
    assert.deepEqual(h.t.visiblePending(), []);

    const review = await h.c.prepareReview();
    const [{ body, selectedCount }] = review.sourceReview.tasks;
    assert.equal(selectedCount, 7);
    assert.deepEqual(body.track_ids, finds.map((row) => row.id));
    assert.deepEqual(body.source_review, {
      snapshot_id: source.snapshot_id,
      track_uris: removals,
    });
    assert.equal(describePendingDraft(review.staging[0].pending_rows, review.desired), counts);
    assert.equal(h.calls.filter(({ init }) => init.method === "POST").length, 0);
  });
}

test("a repeated find shares one addition and a replacement copy does not inherit its credit", async () => {
  const h = await harness((path) => {
    if (path.endsWith("/pending-raids"))
      return json({ success: true, tracks: [pending(7), pending(8)] });
    if (path.includes("/source-context?"))
      return json({ success: true, target: context().playlist, raid: null, archive: null });
  });
  await h.t.initialize();
  assert.equal(await h.t.stagePending([8, 7]), true);
  const original = h.c.getSnapshot().working.at(-1);
  assert.deepEqual(h.t.getSnapshot().stagedPending, [
    { id: 7, track_uri: uri(3), draft_occurrence_key: original.key },
    { id: 8, track_uri: uri(3) },
  ]);
  const initial = "2 finds reviewed · 1 song added to draft · 1 already present";
  assert.equal(describePendingDraft(h.t.getSnapshot().stagedPending, h.c.getSnapshot().working), initial);

  assert.equal(h.c.appendTracks([track(3)], { mode: "append", origin: "test" }), true);
  const before = h.c.getSnapshot().working;
  const other = before.at(-1);
  const staging = h.t.snapshot();
  assert.notEqual(original.key, other.key);
  assert.equal(h.c.removeOccurrence(original.key), false);
  for (const [removed, reason, counts] of [
    [other, /staging stays unchanged/, initial],
    [original, /stay staged.*no longer count/, "2 finds reviewed · 0 songs added to draft · 2 already present"],
  ]) {
    let prompts = 0;
    assert.equal(await h.c.requestRemoval(removed.key, async (choice) => {
      prompts++;
      assert.equal(choice.eligible, false);
      assert.match(choice.detail, reason);
      return "remove";
    }), true);
    assert.equal(prompts, 1);
    assert.deepEqual(h.c.getSnapshot().working, before.filter((row) => row.key !== removed.key));
    const expected = removed === other ? staging[0].pending_rows : [
      { id: 7, track_uri: uri(3) }, { id: 8, track_uri: uri(3) },
    ];
    assert.deepEqual(h.t.getSnapshot().stagedPending, expected);
    assert.deepEqual(h.t.visiblePending(), []);
    const review = await h.c.prepareReview();
    assert.deepEqual(review.sourceReview.tasks.map((task) => task.body.track_ids), [[7, 8]]);
    assert.deepEqual(review.staging[0].pending_rows, expected);
    assert.equal(describePendingDraft(review.staging[0].pending_rows, review.desired), counts);

    assert.equal(h.c.undoOrder(), true);
    assert.deepEqual(h.c.getSnapshot().working, before);
    assert.deepEqual(h.t.snapshot(), staging);
    assert.equal(describePendingDraft(h.t.getSnapshot().stagedPending, h.c.getSnapshot().working), initial);
    assert.equal(h.c.reviewIsCurrent(), false);
  }
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("draft twins cannot supply a missing or stale Inbox addition key", async () => {
  const h = await harness();
  await h.t.initialize();
  const addCopy = () => h.c.appendTracks([track(3)], { mode: "append", origin: "catalog" });
  for (const stale of [false, true]) {
    if (!stale) assert.equal(addCopy(), true);
    assert.equal(await h.t.stagePending([7]), true);
    if (stale) {
      const { baseline, revision } = h.c.getSnapshot();
      assert.equal(h.c.replaceDraftOrder(baseline.map((row) => row.uri), { expectedRevision: revision }), true);
      assert.equal(addCopy(), true);
    }
    assert.equal(addCopy(), true);
    const before = h.c.getSnapshot().working;
    const staging = h.t.snapshot();
    assert.equal(!!staging[0].pending_rows[0].draft_occurrence_key, stale);
    await assert.rejects(h.c.requestRemoval(before.at(-1).key, assert.fail), /ambiguous/);
    assert.deepEqual(h.c.getSnapshot().working, before);
    assert.deepEqual(h.t.snapshot(), staging);
    h.c.discardLocal();
  }
});

test("a later draft order cannot turn a missing staged song into an already-present one", async () => {
  const h = await harness((path) => path.includes("/source-context?")
    ? json({ success: true, target: context().playlist, raid: null, archive: null })
    : null);
  await h.t.initialize();
  assert.equal(await h.t.stagePending([7]), true);
  const { baseline, revision } = h.c.getSnapshot();
  assert.equal(h.c.replaceDraftOrder(baseline.map((row) => row.uri), { expectedRevision: revision }), true);
  assert.equal(
    describePendingDraft(h.t.getSnapshot().stagedPending, h.c.getSnapshot().working),
    "1 find reviewed · 0 songs added to draft · 0 already present · 1 missing from draft",
  );
  await assert.rejects(h.c.prepareReview(), /missing from the draft/);
  assert.equal(h.calls.filter(({ init }) => init.method === "POST").length, 0);
});

test("inbox handoff refreshes a retained controller without replacing its draft or staged IDs", async () => {
  const first = [pending(7), { ...pending(8), track_uri: uri(4) }];
  let respond = () => json({ success: true, tracks: first });
  const h = await harness((path) => path.endsWith("/pending-raids") ? respond() : null);
  await h.t.initialize();
  assert.equal(await h.t.stagePending([7]), true);
  assert.equal(h.c.moveOccurrence(h.c.getSnapshot().working[1].key, 1), true);
  const draft = h.c.getSnapshot().working;
  const staging = h.t.snapshot();

  const delayed = Promise.withResolvers();
  respond = () => delayed.promise;
  const handoff = h.t.initialize({ inboxHandoff: true });
  await tick();
  assert.deepEqual(h.t.visiblePending(), []);
  assert.equal(await h.t.stagePending([8]), false);

  delayed.resolve(json({ success: true, tracks: [pending(7), { ...pending(9), track_uri: uri(5) }] }));
  await handoff;
  assert.deepEqual(h.t.visiblePending().map((row) => row.id), [9]);
  assert.equal(await h.t.stagePending([7]), false);
  assert.deepEqual(h.c.getSnapshot().working, draft);
  assert.deepEqual(h.t.snapshot(), staging);
  assert.equal(h.calls.filter((x) => x.path.endsWith("/pending-raids")).length, 2);
  assert.equal(h.calls.filter((x) => x.init.method === "POST").length, 0);
});
test("a retained destination must still be accessible before reading its inbox", async () => {
  let accessible = true;
  const h = await harness((path) =>
    !accessible && path === "/api/workshop/target" ? json({
      success: false, category: "error", error_code: "not_found",
      message: "That playlist is unavailable.",
    }, 404) : null,
  );
  await h.t.initialize();
  assert.equal(await h.t.stagePending([7]), true);
  const draft = h.c.getSnapshot().working;

  accessible = false;
  await h.t.initialize({ inboxHandoff: true });
  assert.equal(h.c.getSnapshot().phase, "error");
  assert.equal(h.c.getSnapshot().error.status, 404);
  assert.deepEqual(h.t.visiblePending(), []);
  assert.equal(h.calls.filter((x) => x.path.endsWith("/pending-raids")).length, 1);
  assert.deepEqual(h.c.getSnapshot().working, draft);

  accessible = true;
  await h.c.load();
  assert.equal(h.c.getSnapshot().phase, "ready");
  assert.deepEqual(h.c.getSnapshot().working, draft);
  assert.deepEqual(h.t.snapshot()[0].pending_rows.map((row) => row.id), [7]);
});
test("handoff after a confirmed dismissal supersedes a pending read started before the write", async () => {
  const delayed = Promise.withResolvers();
  let respond = () => json({ success: true, tracks: [pending()] });
  const dismissed = {
    ...operation(305, "succeeded", {
      success: true, database_status: "complete", source_status: "not_required",
      dismissed_ids: [7], dismissed_count: 1,
    }),
    kind: "pending_dismiss",
  };
  const h = await harness((path) => {
    if (path.endsWith("/pending-raids")) return respond();
    if (path.endsWith("/dismiss")) {
      return json({ success: true, operation_id: 305, operation: dismissed }, 202, {
        Location: "/api/operations/305",
      });
    }
  }, operationStore());
  await h.t.initialize();

  respond = () => delayed.promise;
  const oldRead = h.t.loadPending();
  await h.t.dismiss([7]);
  assert.equal(h.t.getSnapshot().actions[0].phase, "complete");
  respond = () => json({ success: true, tracks: [pending(9)] });
  await h.t.initialize({ inboxHandoff: true });
  delayed.resolve(json({ success: true, tracks: [pending()] }));
  await oldRead;

  assert.equal(h.calls.filter((x) => x.path.endsWith("/pending-raids")).length, 3);
  assert.deepEqual(h.t.getSnapshot().pending.value.map((row) => row.id), [9]);
  assert.equal(h.t.getSnapshot().actions[0].operationId, 305);
});
test("a pending refresh during the dismissal dialog requires a new review", async () => {
  const h = await harness(() => null);
  await h.t.initialize();
  const shown = h.t.getSnapshot();
  await h.t.loadPending();
  assert.equal(await h.t.dismissMany([7], shown), false);
  assert.match(h.t.getSnapshot().error, /review the pending tracks/i);
  assert.equal(h.calls.filter((x) => x.path.endsWith("/dismiss")).length, 0);
});
test("dismissal cannot stage rows while an unknown admission is retained; no automatic replay", async () => {
  const h = await harness((path) =>
    path.endsWith("/dismiss") ? Promise.reject(Error("lost")) : null,
  );
  await h.t.initialize();
  await h.t.loadPending();
  await h.t.dismiss([7]);
  assert.equal(h.t.getSnapshot().actions[0].phase, "unknown");
  assert.equal(await h.t.stagePending([7]), false);
  assert.equal(h.calls.filter((x) => x.path.endsWith("/dismiss")).length, 1);
});

function operationStore() {
  let snapshot = new Map();
  const listeners = new Set();
  return {
    subscribe(fn) {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
    getSnapshot: () => snapshot,
    observe() {},
    accept(operation) {
      snapshot = new Map(snapshot).set(operation.id, {
        id: operation.id,
        operation,
        observation: [
          "succeeded",
          "failed",
          "needs_attention",
          "rolled_back",
        ].includes(operation.state)
          ? "settled"
          : "watching",
        error: null,
      });
      listeners.forEach((fn) => fn());
    },
  };
}
const tick = () => new Promise((r) => setTimeout(r, 0));
// Exercise the same parent reservation and activation as the Workshop Save button.
function verifiedSave(init, id) {
  return json({ success: true, operation_id: id, operation: operation(id, "succeeded", {
    success: true, target_status: "saved", saved_track_uris: JSON.parse(init.body).track_uris,
    confirmed_batches: 1, total_batches: 1,
  }) }, 202, { Location: "/api/operations/" + id });
}
test("an authorized source chain dispatches once, and unrelated operation observations do not revise the source review", async () => {
  const store = operationStore();
  const op = {
    id: 501,
    kind: "workshop_finalize_raids",
    state: "queued",
    targets: ["target"],
    started_at: null,
    completed_at: null,
    progress: {},
    result: null,
    recovery: { available: false, action: null, reason: null },
  };
  const h = await harness(
    (path, init) =>
      path.endsWith("/commit") ? verifiedSave(init, 2001) :
      path.includes("/source-context") ? json({ success: true, target: context().playlist, raid: null, archive: null }) :
      path.endsWith("/finalize")
        ? json({ success: true, operation_id: 501, operation: op }, 202, {
            Location: "/api/operations/501",
          })
        : null,
    store,
  );
  await h.t.initialize();
  await h.t.stagePending([7]);
  const staging = h.t.snapshot(),
    desired = h.c.getSnapshot().working.map((x) => x.uri);
  const { id, sourceReview } = await h.c.prepareReview();
  await h.c.submitReviewed(id);
  await tick();
  store.accept({
    ...op,
    state: "succeeded",
    result: {
      success: true,
      resource: null,
      status: "not_required",
      message: "Promoted",
      database_status: "complete",
      promoted_count: 1,
    },
  });
  await tick();
  assert.equal(h.t.getSnapshot().retained[0].phase, "complete");
  const revision = h.c.getSnapshot().sourceRevision;
  store.accept({
    ...op,
    id: 999,
    kind: "unrelated",
    state: "succeeded",
    result: { success: true },
  });
  await tick();
  assert.equal(h.c.getSnapshot().sourceRevision, revision);
  h.t.targetConfirmed({
    operationId: 2001,
    sourceReview,
    staging,
    savedTrackUris: desired,
  });
  await tick();
  assert.equal(h.calls.filter((x) => x.path.endsWith("/finalize")).length, 1);
});

test("a retained source inspection applies Retry-After and guards direct repeat calls", async () => {
  let inspections = 0;
  const h = await harness((path, init) => {
    if (!path.endsWith("/finalize")) return null;
    assert.equal(JSON.parse(init.body).inspect_only, true);
    assert.equal(new Headers(init.headers).get("idempotency-key"), null);
    inspections++;
    return json({
      success: false,
      category: "error",
      message: "Wait before inspecting this source.",
      error_code: "rate_limited",
    }, 429, { "Retry-After": "3" });
  });
  await h.t.initialize();
  await h.t.stagePending([7]);
  const staging = h.t.snapshot(), desired = h.c.getSnapshot().working.map((x) => x.uri);
  const sourceReview = await h.t.prepareReview({
    staging, desired,
    sourceContext: { target: { id: "target", name: "Target" }, raid: null, archive: null },
  });
  h.t.targetConfirmed({
    operationId: 2001, sourceReview, staging, savedTrackUris: desired, recovered: true,
  });
  const before = h.t.getSnapshot().retained[0], began = Date.now();
  const inspecting = h.t.inspect(before.task.id);
  await h.t.inspect(before.task.id);
  await inspecting;
  assert.ok(h.t.getSnapshot().retryUntil >= began + 3000);
  await h.t.inspect(before.task.id);
  assert.equal(inspections, 1);
  assert.deepEqual(h.t.getSnapshot().retained[0], before);
});

test("a blocking operation is observed separately and can never become the original dismissal receipt", async () => {
  const h = await harness((path) =>
    path.endsWith("/dismiss")
      ? json(
          {
            success: false,
            category: "error",
            message: "Busy",
            error_code: "playlist_busy",
            operation_id: 998,
          },
          409,
        )
      : null,
  );
  await h.t.initialize();
  await h.t.dismiss([7]);
  const a = h.t.getSnapshot().actions[0];
  assert.equal(a.operationId, null);
  assert.equal(a.blockingOperationId, 998);
  assert.equal(h.t.visiblePending().length, 0);
});
test("same-key retry is disabled when the authenticated actor changes", async () => {
  const h = await harness((path) =>
    path.endsWith("/dismiss") ? Promise.reject(Error("lost")) : null,
  );
  await h.t.initialize();
  await h.t.dismiss([7]);
  const a = h.t.getSnapshot().actions[0];
  await h.changeActor("bob");
  assert.equal(await h.t.submit(a.id, true), false);
  assert.equal(h.calls.filter((x) => x.path.endsWith("/dismiss")).length, 1);
});
test("shown-only dismissal freezes 200-ID batches; failed cleanup retains confirmed IDs and leaves unsubmitted rows available", async () => {
  const store = operationStore();
  let id = 800;
  const rows = Array.from({ length: 201 }, (_, i) => ({
    ...pending(i + 1),
    track_uri: uri(i + 3),
  }));
  const h = await harness(
    (path, init) =>
      path.endsWith("/pending-raids")
        ? json({ success: true, tracks: rows })
        : path.endsWith("/dismiss")
          ? (() => {
              const selected = JSON.parse(init.body).track_ids;
              return json(
                {
                  success: true,
                  operation_id: ++id,
                  operation: {
                    id,
                    kind: "pending_dismiss",
                    state: "rolled_back",
                    targets: ["target"],
                    started_at: null,
                    completed_at: null,
                    progress: {},
                    result: {
                      success: false,
                      database_status: "complete",
                      source_status: "restored",
                      dismissed_ids: selected,
                      dismissed_count: selected.length,
                      source_removed_count: 0,
                      message: "Inbox kept, cleanup restored",
                    },
                    recovery: { available: false, action: null, reason: null },
                  },
                },
                202,
                { Location: `/api/operations/${id}` },
              );
            })()
          : null,
    store,
  );
  await h.t.initialize();
  assert.equal(await h.t.dismissMany(rows.map((x) => x.id)), false);
  const posts = h.calls.filter((x) => x.path.endsWith("/dismiss"));
  assert.equal(posts.length, 1);
  assert.equal(JSON.parse(posts[0].init.body).track_ids.length, 200);
  assert.deepEqual(JSON.parse(posts[0].init.body).reviewed_selection, {
    track_uris: rows.slice(0, 200).map((row) => row.track_uri),
    collection: null,
  });
  assert.deepEqual(
    h.t.visiblePending().map((x) => x.id),
    [201],
  );
});
test("malformed successful dismissal receipt never releases requested rows for staging", async () => {
  const store = operationStore();
  const h = await harness(
    (path) =>
      path.endsWith("/dismiss")
        ? json(
            {
              success: true,
              operation_id: 900,
              operation: {
                id: 900,
                kind: "pending_dismiss",
                state: "succeeded",
                targets: ["target"],
                started_at: null,
                completed_at: null,
                progress: {},
                result: {
                  success: true,
                  database_status: "complete",
                  source_status: "complete",
                  dismissed_ids: [99],
                  dismissed_count: 1,
                },
                recovery: { available: false, action: null, reason: null },
              },
            },
            202,
            { Location: "/api/operations/900" },
          )
        : null,
    store,
  );
  await h.t.initialize();
  await h.t.dismiss([7]);
  assert.equal(h.t.visiblePending().length, 0);
  assert.equal(await h.t.stagePending([7]), false);
});
test("an archive binding change invalidates its cached rows and late reads cannot label old tracks as the replacement", async () => {
  let archiveId = "archive";
  let release;
  let delayed = false;
  const h = await harness((path) =>
    path.endsWith("/pair")
      ? json({
          success: true,
          paired: true,
          pair: { ...pair, archive_playlist_id: archiveId },
        })
      : path.endsWith("/archive-tracks")
        ? delayed
          ? new Promise((resolve) => {
              release = resolve;
            })
          : json({
              success: true,
              tracks: [
                {
                  id: "6",
                  uri: uri(6),
                  name: "Six",
                  artists: [],
                  album_name: null,
                  album_image_url: null,
                  duration_ms: 0,
                },
              ],
              total: 1,
            })
        : null,
  );
  await h.t.initialize();
  await h.t.loadArchive();
  assert.equal(h.t.visibleArchive().length, 1);
  delayed = true;
  const old = h.t.loadArchive();
  archiveId = "replacement";
  await h.t.loadPair();
  assert.equal(h.t.getSnapshot().archive.phase, "idle");
  assert.equal(h.t.visibleArchive().length, 0);
  release(
    json({
      success: true,
      tracks: [
        {
          id: "6",
          uri: uri(6),
          name: "Six",
          artists: [],
          album_name: null,
          album_image_url: null,
          duration_ms: 0,
        },
      ],
      total: 1,
    }),
  );
  await old;
  assert.equal(h.t.visibleArchive().length, 0);
  assert.equal(await h.t.stageArchive(true), false);
});
test("source count drafts survive reads, revert known refusal, and retain an unknown write until explicit read", async () => {
  const source = {
    id: 5,
    target_playlist_id: "target",
    source_type: "external",
    source_playlist_id: "upstream",
    source_name: "Upstream",
    source_url: null,
    search_query: null,
    raid_count: 5,
    last_track_count: null,
    last_resolve_status: null,
  };
  let failure = "known";
  const h = await harness((path, init) =>
    path.endsWith("/raid-status")
      ? json({
          success: true,
          raid_status: {
            sources: [source],
            raid_link: null,
            source_count: 1,
            max_sources: 10,
            raid_count_range: [1, 100],
            drip_count_range: [1, 50],
          },
        })
      : path.endsWith("/raid-source-count")
        ? failure === "known"
          ? json(
              {
                success: false,
                category: "error",
                error_code: "invalid_count",
                message: "Refused",
              },
              400,
            )
          : Promise.reject(Error("lost"))
        : null,
  );
  await h.t.initialize();
  h.t.setSourceCountInput(5, "9");
  await h.t.loadStatus();
  assert.equal(h.t.getSnapshot().sourceCountInputs[5], "9");
  assert.equal(await h.t.updateSourceCount(5, 9), false);
  assert.equal(h.t.getSnapshot().sourceCountInputs[5], "5");
  assert.equal(await h.t.updateSourceCount(5, 75), false);
  assert.equal(
    h.calls.filter((x) => x.path.endsWith("/raid-source-count")).length,
    2,
  );
  failure = "unknown";
  h.t.setSourceCountInput(5, "8");
  assert.equal(await h.t.updateSourceCount(5, 8), false);
  assert.equal(h.t.getSnapshot().sourceCountInputs[5], "8");
  assert.equal(h.t.getSnapshot().configurationUnknown, true);
  assert.equal(await h.t.updateSourceCount(5, 8), false);
  assert.equal(
    h.calls.filter((x) => x.path.endsWith("/raid-source-count")).length,
    3,
  );
});
test("deleting a routine in the panel reads the source status again, since that names a routine", async () => {
  const { guided } = JSON.parse(JSON.stringify(routineSeed).replaceAll("target1", "target"));
  const row = { ...guided.routines[0], delete_intent: { version: 1, issued_at: 1, signature: "d".repeat(64) } };
  const h = await harness((path, init) =>
    path.includes("/routines/context")
      ? json({ ...guided, routines: [row] })
      : path === "/api/schedules/latest-results"
        ? json({ success: true, results: {} })
        : path === `/api/schedules/${row.schedule_id}` && init?.method === "DELETE"
          ? json({ success: true, schedule_id: row.schedule_id, deleted: true })
          : null,
  );
  const statusReads = () => h.calls.filter(({ path }) => path.endsWith("/raid-status")).length;
  await h.t.initialize();
  assert.equal(statusReads(), 1);
  assert.equal(await h.t.deleteRoutine(row), true);
  assert.equal(statusReads(), 2);
});
test("queued Collect holds inbox and source edits while leaving draft and Pause available; queued Add holds target editing", async () => {
  const store = operationStore();
  let kind = "raid";
  const op = {
    id: 700,
    kind: "raid_now",
    state: "queued",
    targets: ["target", "collection"],
    started_at: null,
    completed_at: null,
    progress: {},
    result: null,
    recovery: { available: false, action: null, reason: null },
  };
  const h = await harness(
    (path, init) =>
      path.endsWith("/live-context")
        ? json({
            success: true,
            context: {
              kind,
              target: { id: "target" },
              review_binding: { scope: "a".repeat(64) },
              resources: [
                {
                  resource: "target",
                  domain: "spotify",
                  access: kind === "raid" ? "read" : "write",
                },
                { resource: "collection", domain: "spotify", access: "write" },
              ],
              steps: [kind],
            },
          })
        : path.endsWith("/raid-now") || path.endsWith("/drip-now")
          ? json({ success: true, operation_id: op.id, operation: op }, 202, {
              Location: `/api/operations/${op.id}`,
            })
          : null,
    store,
  );
  await h.t.initialize();
  assert.equal(await h.t.prepareRun("raid"), true);
  await h.t.runReviewed();
  assert.equal(h.c.permission("draft").allowed, true);
  assert.equal(h.c.permission("collect").allowed, false);
  assert.equal(h.c.permission("pause").allowed, true);
  h.t.setURL("1234567890123456789012");
  assert.equal(await h.t.addURL(), false);
  assert.equal(
    h.calls.filter((x) => x.path.endsWith("/raid-add-url")).length,
    0,
  );
  store.accept({
    ...op,
    state: "succeeded",
    result: {
      success: true,
      status: "success",
      tracks_added: 0,
      tracks_total: 3,
    },
  });
  kind = "drip";
  op.kind = "drip_now";
  op.id = 701;
  assert.equal(await h.t.prepareRun("drip"), true);
  await h.t.runReviewed();
  assert.equal(h.c.permission("draft").allowed, false);
  assert.equal(h.c.permission("pause").allowed, true);
});
test("a staged Archive relink blocks removal and preserves the original restore", async () => {
  let archiveId = "archive";
  const h = await harness((path) =>
    path.endsWith("/pair")
      ? json({
          success: true,
          paired: true,
          pair: { ...pair, archive_playlist_id: archiveId },
        })
      : path.endsWith("/archive-tracks")
        ? json({
            success: true,
            tracks: [
              {
                id: "6",
                uri: uri(6),
                name: "Six",
                artists: [],
                album_name: null,
                album_image_url: null,
                duration_ms: 0,
              },
            ],
            total: 1,
          })
        : null,
  );
  await h.t.initialize();
  await h.t.loadArchive();
  await h.t.stageArchive(true);
  const before = h.c.getSnapshot().working;
  const staged = h.t.snapshot();
  archiveId = "replacement";
  await h.t.loadPair();
  await assert.rejects(h.c.requestRemoval(before[0].key, assert.fail), /Archive changed/);
  assert.deepEqual(h.c.getSnapshot().working, before);
  assert.deepEqual(h.t.snapshot(), staged);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, []);
  assert.equal(h.t.getSnapshot().archiveSource.id, "archive");
  assert.equal(h.calls.filter((x) => x.init.method === "POST").length, 0);
});
test("a full admission retry hint cannot be bypassed by another source action with a fresh key", async () => {
  const h = await harness((path) =>
    path.endsWith("/dismiss")
      ? json(
          {
            success: false,
            category: "error",
            error_code: "rate_limited",
            message: "Wait",
            retry_after: 2,
          },
          429,
        )
      : null,
  );
  await h.t.initialize();
  await h.t.dismiss([7]);
  assert.equal(await h.t.createAsset("archive", true), false);
  assert.equal(h.calls.filter((x) => x.init.method === "POST").length, 1);
});
test("a mismatched polled kind never replaces the original receipt and is reported without releasing its rows", async () => {
  const store = operationStore(),
    op = {
      id: 9991,
      kind: "pending_dismiss",
      state: "queued",
      targets: ["target"],
      started_at: null,
      completed_at: null,
      progress: {},
      result: null,
      recovery: { available: false, action: null, reason: null },
    };
  const h = await harness(
    (path) =>
      path.endsWith("/dismiss")
        ? json({ success: true, operation_id: op.id, operation: op }, 202, {
            Location: `/api/operations/${op.id}`,
          })
        : null,
    store,
  );
  await h.t.initialize();
  await h.t.dismiss([7]);
  store.accept({
    ...op,
    kind: "pair_create",
    state: "succeeded",
    result: { success: true },
  });
  assert.match(h.t.getSnapshot().actions[0].error, /identity/);
  assert.equal(h.t.getSnapshot().actions[0].operation.kind, "pending_dismiss");
  assert.equal(h.t.visiblePending().length, 0);
});
test("confirmed archive cleanup invalidates its cache and a later fresh occurrence is not hidden by an old completed task", async () => {
  const store = operationStore(),
    track = {
      id: "6",
      uri: uri(6),
      name: "Six",
      artists: [],
      album_name: null,
      album_image_url: null,
      duration_ms: 0,
    };
  let archive = [track];
  const op = {
    id: 4321,
    kind: "workshop_finalize_restore",
    state: "queued",
    targets: ["target", "archive"],
    started_at: null,
    completed_at: null,
    progress: {},
    result: null,
    recovery: { available: false, action: null, reason: null },
  };
  const h = await harness(
    (path, init) =>
      path.endsWith("/commit") ? verifiedSave(init, 123) :
      path.includes("/source-context") ? json({
        success: true, target: context().playlist, raid: null,
        archive: { id: "archive", name: "Archive", snapshot_id: "archive-1", baseline_track_uris: [uri(6)] },
      }) :
      path.endsWith("/archive-tracks")
        ? json({ success: true, tracks: archive, total: archive.length })
        : path.endsWith("/finalize-restore")
          ? json({ success: true, operation_id: op.id, operation: op }, 202, {
              Location: `/api/operations/${op.id}`,
            })
          : null,
    store,
  );
  await h.t.initialize();
  await h.t.loadArchive();
  await h.t.stageArchive(true);
  await h.c.submitReviewed((await h.c.prepareReview()).id);
  await tick();
  archive = [];
  store.accept({
    ...op,
    state: "succeeded",
    result: {
      success: true,
      resource: "archive",
      status: "complete",
      source_status: "complete",
      restored_count: 1,
      affected_count: 1,
      message: "Restored",
    },
  });
  await tick();
  assert.equal(h.t.getSnapshot().archive.value.tracks.length, 0);
  archive = [track];
  await h.t.loadArchive();
  assert.equal(h.t.visibleArchive().length, 1);
});

async function targetRunHarness(kind = "drip", currentRead = null) {
  const store = operationStore();
  const op = {
    id: 901, kind: kind === "schedule" ? "schedule_run" : "drip_now",
    state: "queued", targets: ["target", "collection"], started_at: null,
    completed_at: null, progress: {}, result: null,
    recovery: { available: false, action: null, reason: null },
  };
  const tracks = [context().tracks[1], context().tracks[0]];
  const order = tracks.map((track) => track.uri);
  const h = await harness((path) => {
    if (path.endsWith("/live-context") || path.endsWith("/run-context")) return json({success: true, context: {
      kind, target: {id: "target", name: "Target"}, review_binding: {scope: "a".repeat(64)},
      resources: [{resource: "target", domain: "spotify", access: "write"}], steps: [kind === "schedule" ? "rotate" : "drip"],
    }});
    if (path.endsWith("/drip-now") || path.endsWith("/run")) return json({success: true, operation_id: op.id, operation: op}, 202,
      {Location: `/api/operations/${op.id}`});
    if (path.endsWith("/current-state")) return currentRead ? currentRead() : json({success: true, representable: true,
      loaded_at: "2026-10-15T12:00:00Z", current_track_uris: order, current_tracks: tracks});
    return null;
  }, store);
  await h.t.initialize();
  assert.equal(await h.t.prepareRun(kind, kind === "schedule" ? 12 : undefined), true);
  await h.t.runReviewed();
  const done = { ...op, state: "succeeded", result: {success: true, operation: {aggregate_status: "complete", resources: [{
    resource: "target", status: "complete", current_track_uris: order, desired_track_uris: order, verification: "ordered",
  }], bookkeeping: []}}};
  return {...h, store, op, done, tracks, order};
}
for (const kind of ["drip", "schedule"]) {
  test(`verified ${kind === "schedule" ? "Rotate" : "Drip"} refreshes the exact target baseline only after a matching fresh read`, async () => {
    const h = await targetRunHarness(kind);
    assert.equal(h.calls.filter((call) => call.path.endsWith("/current-state")).length, 0);
    h.store.accept(h.done);
    await tick(); await tick();
    assert.deepEqual(h.c.getSnapshot().baseline.map((row) => row.uri), h.order);
    assert.deepEqual(h.c.getSnapshot().working.map((row) => row.uri), h.order);
    assert.equal(h.calls.filter((call) => call.path.endsWith("/current-state")).length, 1);
    h.store.accept({...h.done});
    await tick();
    assert.equal(h.calls.filter((call) => call.path.endsWith("/current-state")).length, 1);
  });
}

test("a live target result never adopts an external order that changed after verification", async () => {
  const h = await targetRunHarness("drip", () => json({success: true, representable: true,
    loaded_at: "2026-10-15T12:00:00Z", current_track_uris: context().tracks.map((track) => track.uri),
    current_tracks: context().tracks}));
  const baseline = h.c.getSnapshot().baseline;
  h.store.accept(h.done);
  await tick(); await tick();
  assert.deepEqual(h.c.getSnapshot().baseline, baseline);
  assert.match(h.t.getSnapshot().error, /Spotify has changed again/);
  assert.equal(h.t.getSnapshot().actions[0].operation.id, h.op.id);
});

test("a newer local edit wins a race with the live target refresh", async () => {
  let resolveRead;
  const h = await targetRunHarness("drip", () => new Promise((resolve) => { resolveRead = resolve; }));
  const baseline = h.c.getSnapshot().baseline;
  h.store.accept(h.done);
  await tick();
  assert.equal(typeof resolveRead, "function");
  assert.equal(h.c.appendTracks([context().tracks[0]], {mode: "append", origin: "catalog"}), true);
  const local = h.c.getSnapshot().working;
  resolveRead(json({success: true, representable: true, loaded_at: "2026-10-15T12:00:00Z",
    current_track_uris: h.order, current_tracks: h.tracks}));
  await tick(); await tick();
  assert.deepEqual(h.c.getSnapshot().baseline, baseline);
  assert.deepEqual(h.c.getSnapshot().working, local);
});

for (const [state, aggregate] of [["needs_attention", "unknown"], ["failed", "partial"], ["succeeded", "unknown"]]) {
  test(`live ${state}/${aggregate} retains uncertainty without a fresh baseline adoption`, async () => {
    const h = await targetRunHarness();
    const baseline = h.c.getSnapshot().baseline;
    h.store.accept({...h.done, state, result: {...h.done.result, operation: {...h.done.result.operation, aggregate_status: aggregate}}});
    await tick(); await tick();
    assert.deepEqual(h.c.getSnapshot().baseline, baseline);
    assert.equal(h.calls.filter((call) => call.path.endsWith("/current-state")).length, 0);
  });
}

test("a failed current read retains the verified live receipt without repeating its command", async () => {
  const h = await targetRunHarness("drip", () => Promise.reject(Error("offline")));
  const baseline = h.c.getSnapshot().baseline;
  h.store.accept(h.done);
  await tick(); await tick();
  assert.deepEqual(h.c.getSnapshot().baseline, baseline);
  assert.equal(h.t.getSnapshot().actions[0].phase, "complete");
  assert.match(h.t.getSnapshot().error, /completed, but its current target could not be read/);
  assert.equal(h.calls.filter((call) => call.path.endsWith("/drip-now")).length, 1);
});


async function collectReconciliationHarness() {
  const store = operationStore();
  const op = {
    id: 1001,
    kind: "raid_now",
    state: "queued",
    targets: ["target", "collection"],
    started_at: null,
    completed_at: null,
    progress: {},
    result: null,
    recovery: { available: false, action: null, reason: null },
  };
  const h = await harness((path) => {
    if (path.endsWith("/live-context")) return json({
      success: true,
      context: {
        kind: "raid",
        target: { id: "target", name: "Target" },
        review_binding: { scope: "a".repeat(64) },
        resources: [
          { resource: "target", domain: "spotify", access: "read" },
          { resource: "collection", domain: "spotify", access: "write" },
        ],
        steps: ["raid"],
      },
    });
    if (path.endsWith("/raid-now")) return json({
      success: true, operation_id: op.id, operation: op,
    }, 202, { Location: `/api/operations/${op.id}` });
    if (path.includes("/source-context?")) return json({
      success: true, target: { id: "target", name: "Target" }, raid: null, archive: null,
    });
    return null;
  }, store);
  await h.t.initialize();
  const before = h.c.getSnapshot();
  const draft = before.working.slice(1).map((row) => row.uri);
  assert.equal(h.c.replaceDraftOrder(draft, { expectedRevision: before.revision }), true);
  assert.equal(await h.t.prepareRun("raid"), true);
  assert.equal(await h.t.runReviewed(), true);
  assert.equal(h.c.permission("review").allowed, false);
  assert.equal(h.c.getSnapshot().retainedSourceWork[0].status, "accepted");
  return { ...h, store, op, draft };
}

test("completed Collect reconciles retained source work before reviewing the unchanged local draft", async () => {
  const h = await collectReconciliationHarness();
  const revision = h.c.getSnapshot().sourceRevision;
  const done = { ...h.op, state: "succeeded", result: { success: true } };
  h.store.accept(done);
  assert.equal(h.t.getSnapshot().actions[0].phase, "complete");
  assert.deepEqual(h.c.getSnapshot().retainedSourceWork, []);
  assert.equal(h.c.hasRetainedSourceWork(), false);
  assert.equal(h.c.permission("review").allowed, true);
  assert.deepEqual(h.c.getSnapshot().working.map((row) => row.uri), h.draft);
  assert.equal(h.c.getSnapshot().sourceRevision, revision);
  const review = await h.c.prepareReview();
  assert.deepEqual(review.body.track_uris, h.draft);
  assert.equal(h.c.reviewIsCurrent(), true);
  h.store.accept({ ...done, id: 2001 });
  h.store.accept({ ...done });
  assert.equal(h.c.getSnapshot().sourceRevision, revision);
  assert.equal(h.c.reviewIsCurrent(), true);
  assert.equal(h.calls.filter((call) => call.path.endsWith("/raid-now")).length, 1);
});

for (const [state, result] of [
  ["failed", { success: false }],
  ["needs_attention", { success: false }],
  ["succeeded", { success: false }],
  ["succeeded", null],
]) {
  test(`Collect ${state}/${result?.success ?? "missing"} keeps its reconciled failed source work blocking a fresh save`, async () => {
    const h = await collectReconciliationHarness();
    h.store.accept({ ...h.op, state, result });
    assert.equal(h.t.getSnapshot().actions[0].phase, "failed");
    assert.equal(h.c.getSnapshot().retainedSourceWork[0].status, "failed");
    assert.equal(h.c.getSnapshot().retainedSourceWork[0].operationId, h.op.id);
    assert.equal(h.c.permission("review").allowed, false);
    await assert.rejects(h.c.prepareReview(), /Check the earlier linked update before saving/);
    assert.deepEqual(h.c.getSnapshot().working.map((row) => row.uri), h.draft);
    assert.equal(h.calls.filter((call) => call.path.endsWith("/raid-now")).length, 1);
    assert.equal(h.calls.filter((call) => call.path.includes("/source-context?")).length, 0);
  });
}

const paired = (overrides = {}) =>
  json({ success: true, paired: true, pair: { ...pair, ...overrides } });
const unlinked = () => json({ success: true, paired: false });

test("manual Archive choice honors cancel, remove only and archive without changing settings or earlier copies", async () => {
  const h = await harness((path) =>
    path.endsWith("/pair") ? paired({ auto_archive_on_remove: false }) : null,
  );
  await h.t.initialize();
  const before = h.c.getSnapshot().working;
  const reads = h.calls.length;
  assert.equal(await h.c.requestRemoval(before[0].key, async (choice) => {
    assert.equal(choice.automatic, false);
    assert.equal(choice.eligible, true);
    return null;
  }), false);
  assert.equal(h.calls.length, reads);
  assert.deepEqual(h.c.getSnapshot().working, before);
  assert.equal(h.c.canUndoOrder(), false);
  await h.c.requestRemoval(before[0].key, async () => "remove");
  assert.deepEqual(h.c.getSnapshot().working, before.slice(1));
  assert.deepEqual(h.t.snapshot(), []);
  await h.c.requestRemoval(before[2].key, async () => "archive");
  assert.deepEqual(h.t.getSnapshot().archiveQueue, [uri(1)]);
  assert.equal(h.t.getSnapshot().archiveSource.id, "archive");
  assert.equal(h.t.getSnapshot().pair.value.auto_archive_on_remove, false);
  assert.equal(h.c.undoOrder(), true);
  assert.deepEqual(h.c.getSnapshot().working, before.slice(1));
  assert.deepEqual(h.t.snapshot(), []);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("a verified unlinked removal needs no prompt but a newly linked Archive stops it", async () => {
  let linked = false;
  const h = await harness((path) =>
    path.endsWith("/pair") ? (linked ? paired() : unlinked()) : null,
  );
  await h.t.initialize();
  const before = h.c.getSnapshot().working;
  assert.equal(await h.c.requestRemoval(before[0].key, assert.fail), true);
  assert.deepEqual(h.c.getSnapshot().working, before.slice(1));
  assert.equal(h.c.undoOrder(), true);
  linked = true;
  await assert.rejects(h.c.requestRemoval(before[0].key, assert.fail), /Archive.*changed/);
  assert.deepEqual(h.c.getSnapshot().working, before);
  assert.deepEqual(h.t.snapshot(), []);
});

test("missing or contradictory pair facts never authorize removal", async () => {
  for (const facts of [
    { paired: true, pair: null }, { paired: true }, { paired: false, pair },
    { paired: true, pair: { ...pair, auto_archive_on_remove: undefined } },
  ]) {
    const h = await harness((path) =>
      path.endsWith("/pair") ? json({ success: true, ...facts }) : null,
    );
    await h.t.initialize();
    assert.equal(h.t.getSnapshot().pair.phase, "error");
    const before = h.c.getSnapshot().working;
    await assert.rejects(h.c.requestRemoval(before[0].key, assert.fail), /Archive settings/);
    assert.deepEqual(h.c.getSnapshot().working, before);
  }
});

test("a re-pair, rename, settings change, unlink or failed confirmation read preserves the whole draft", async () => {
  const changedLink = "The linked Archive or its settings changed. Review the song again.";
  for (const [changed, reason] of [
    [() => paired({ id: 99 }), changedLink],
    [() => paired({ archive_playlist_id: "other" }), changedLink],
    [() => paired({ archive_playlist_name: "Renamed" }), changedLink],
    [() => paired({ auto_archive_on_remove: false }), changedLink],
    [unlinked, changedLink],
    [() => Promise.reject(Error("offline")), "Check the Archive settings before removing this song."],
  ]) {
    let load = paired;
    const h = await harness((path) => path.endsWith("/pair") ? load() : null);
    await h.t.initialize();
    assert.equal(await h.t.stagePending([7]), true);
    const before = h.c.getSnapshot().working;
    const staging = h.t.snapshot();
    await assert.rejects(h.c.requestRemoval(before[1].key, async (choice) => {
      assert.equal(choice.eligible, true);
      assert.equal(choice.automatic, true);
      load = changed;
      return "archive";
    }), { message: reason });
    assert.deepEqual(h.c.getSnapshot().working, before);
    assert.deepEqual(h.t.snapshot(), staging);
    assert.ok(h.calls.every(({ init }) => init.method === "GET"));
  }
});

test("a concurrent draft edit or pair refresh invalidates the open choice", async () => {
  const h = await harness();
  await h.t.initialize();
  const before = h.c.getSnapshot().working;
  for (const change of [() => h.t.loadPair(), () => h.c.moveOccurrence(before[2].key, 1)]) {
    await assert.rejects(h.c.requestRemoval(before[0].key, async () => {
      await change();
      return "archive";
    }), /changed/);
  }
  assert.deepEqual(h.c.getSnapshot().working, [before[2], before[0], before[1]]);
  assert.deepEqual(h.t.snapshot(), []);
});

test("a pending recheck blocks a second removal and abandoning the view cancels the first", async () => {
  const gate = Promise.withResolvers();
  let delay = false;
  const h = await harness(async (path) => {
    if (delay && path.endsWith("/pair")) await gate.promise;
  });
  await h.t.initialize();
  const before = h.c.getSnapshot().working;
  const abort = new AbortController();
  delay = true;
  const pending = h.c.requestRemoval(before[0].key, async () => "archive", abort.signal);
  await tick();
  assert.equal(h.t.getSnapshot().pair.phase, "loading");
  await assert.rejects(h.c.requestRemoval(before[1].key, assert.fail), /Archive settings/);
  abort.abort();
  gate.resolve();
  assert.equal(await pending, false);
  assert.deepEqual(h.c.getSnapshot().working, before);
  assert.deepEqual(h.t.snapshot(), []);
});

/** The Archive settings are read again before a removal. That read waits for `gate`, and `reply` answers it. */
async function slowRemoval(reply = () => null) {
  const gate = Promise.withResolvers();
  let opened = false;
  const h = await harness(async (path) => {
    if (!opened || !path.endsWith("/pair")) return null;
    await gate.promise;
    return reply();
  });
  await h.t.initialize();
  opened = true;
  return { ...h, gate, rows: h.c.getSnapshot().working };
}
const removeOne = ({ c, rows }, signal) => c.requestRemoval(rows[0].key, async () => "archive", signal);
const removeTwo = ({ c, rows }, signal) => {
  c.beginSelection(rows[0].key);
  c.toggleTrack(rows[1].key);
  return c.removeSelection(async () => "archive", signal);
};
const settingsUnconfirmed = /^Confirm archive settings before editing tracks/;

for (const [name, tracks, remove, edit, reason, left] of [
  ["one track", 1, removeOne, () => {}, "Removing 1 track from your draft…", [1, 2]],
  ["several tracks", 2, removeTwo, () => {}, "Removing 2 tracks from your draft…", [2]],
  ["one track after an earlier edit", 1, removeOne, ({ c, rows }) => c.moveOccurrence(rows[2].key, 0),
    "Removing 1 track from your draft…", [2, 1]],
])
  test(`removing ${name} is under way until the Archive settings are read, and leaving waits for it`, async () => {
    const h = await slowRemoval();
    edit(h);
    const before = h.c.getSnapshot();
    assert.equal(before.removing, 0);
    assert.equal(await h.c.removalOutcome(), "landed");
    // What showed the removal goes with the tracks, and gives up what it asked for.
    const shown = new AbortController();
    h.c.subscribe(() => {
      if (h.c.getSnapshot().working !== before.working) queueMicrotask(() => shown.abort());
    });
    const removal = remove(h, shown.signal);
    await tick();
    assert.equal(h.c.getSnapshot().removing, tracks);
    assert.deepEqual(h.c.getSnapshot().working, before.working);
    assert.deepEqual(h.c.permission("draft"), { allowed: false, reason });
    const leaving = h.c.removalOutcome();
    h.gate.resolve();
    assert.equal(await leaving, "landed");
    assert.deepEqual(h.c.getSnapshot().working, left.map((index) => h.rows[index]));
    assert.equal(h.c.hasDraft(), true);
    assert.equal(await removal, true);
    assert.equal(h.c.getSnapshot().removing, 0);
    assert.equal(h.c.permission("draft").allowed, true);
  });

test("looking at another track does not stop the removal of several", async () => {
  const h = await slowRemoval();
  const removal = removeTwo(h);
  await tick();
  h.c.focusTrack(h.rows[2].key);
  assert.equal(h.c.getSnapshot().selection.active, h.rows[2].key);
  h.gate.resolve();
  assert.equal(await removal, true);
  assert.deepEqual(h.c.getSnapshot().working, [h.rows[2]]);
});

test("removing one copy keeps the selection as it is when the removal lands", async () => {
  const h = await slowRemoval();
  h.c.beginSelection(h.rows[0].key);
  h.c.toggleTrack(h.rows[1].key);
  const removal = h.c.removeSelection(async () => "archive", undefined, h.rows[2].key);
  await tick();
  h.c.focusTrack(h.rows[0].key);
  const { selection } = h.c.getSnapshot();
  h.gate.resolve();
  assert.equal(await removal, true);
  assert.deepEqual(h.c.getSnapshot().selection, selection);
});

test("leaving waits three seconds for a removal, and giving it up removes nothing", async (t) => {
  for (const remove of [removeOne, removeTwo]) {
    const h = await slowRemoval();
    const abort = new AbortController();
    const removal = remove(h, abort.signal);
    await tick();
    const during = h.c.getSnapshot().removing;
    t.mock.timers.enable({ apis: ["setTimeout"] });
    let outcome;
    const leaving = h.c.removalOutcome().then((value) => { outcome = value; });
    t.mock.timers.tick(2999);
    await Promise.resolve();
    assert.equal(outcome, undefined);
    t.mock.timers.tick(1);
    await leaving;
    t.mock.timers.reset();
    assert.equal(outcome, "waiting");
    // Whoever stays still has the removal under way.
    assert.equal(h.c.getSnapshot().removing, during);
    abort.abort();
    assert.equal(h.c.getSnapshot().removing, 0);
    assert.equal(await h.c.removalOutcome(), "landed");
    assert.match(h.c.permission("draft").reason, settingsUnconfirmed);
    h.gate.resolve();
    assert.equal(await removal, false);
    assert.deepEqual(h.c.getSnapshot().working, h.rows);
    assert.deepEqual(h.t.snapshot(), []);
  }
});

test("a removal whose check fails ends as failed, and the page says what to confirm", async () => {
  for (const remove of [removeOne, removeTwo]) {
    const h = await slowRemoval(() => Promise.reject(Error("offline")));
    const removal = assert.rejects(remove(h), { message: "Check the Archive settings before removing this song." });
    await tick();
    const leaving = h.c.removalOutcome();
    h.gate.resolve();
    assert.equal(await leaving, "failed");
    await removal;
    assert.equal(h.c.getSnapshot().removing, 0);
    assert.match(h.c.permission("draft").reason, settingsUnconfirmed);
    assert.deepEqual(h.c.getSnapshot().working, h.rows);
  }
});

test("an open removal question is not a removal under way", async () => {
  const h = await slowRemoval();
  const open = h.c.getSnapshot();
  assert.equal(await h.c.requestRemoval(h.rows[0].key, async () => {
    assert.equal(h.c.getSnapshot(), open);
    assert.equal(await h.c.removalOutcome(), "landed");
    return null;
  }), false);
  assert.equal(h.c.getSnapshot(), open);
  // Nor does one begin when it is given up together with the answer.
  const abort = new AbortController();
  const removal = h.c.requestRemoval(h.rows[0].key, async () => { abort.abort(); return "archive"; }, abort.signal);
  await tick();
  assert.equal(h.c.getSnapshot().removing, 0);
  h.gate.resolve();
  assert.equal(await removal, false);
  assert.deepEqual(h.c.getSnapshot().working, h.rows);
});

test("a local duplicate cannot queue a previously declined copy or a removal with no saved deficit", async () => {
  const h = await harness();
  await h.t.initialize();
  const saved = h.c.getSnapshot().working[0];
  h.c.appendTracks([saved.track], { mode: "append", origin: "catalog" });
  const extra = h.c.getSnapshot().working.at(-1);
  for (const row of [saved, extra]) {
    await assert.rejects(h.c.requestRemoval(row.key, async () => "archive"), /choice/);
    assert.equal(await h.c.requestRemoval(row.key, async (choice) => {
      assert.equal(choice.eligible, false);
      assert.ok(choice.detail);
      return "remove";
    }), true);
  }
  assert.deepEqual(h.t.snapshot(), []);
});

test("a staged already-present Inbox find survives a saved twin and returns only on last removal", async () => {
  const h = await harness((path) => path.endsWith("/pending-raids")
    ? json({ success: true, tracks: [{ ...pending(), track_uri: uri(1) }] }) : null);
  await h.t.initialize();
  assert.equal(await h.t.stagePending([7]), true);
  const before = h.c.getSnapshot().working;
  const [inbox] = h.t.snapshot();
  await h.c.requestRemoval(before[2].key, async (choice) => {
    assert.match(choice.detail, /staging stays unchanged/);
    return "archive";
  });
  assert.deepEqual(h.t.snapshot()[0], inbox);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, [uri(1)]);
  await h.c.requestRemoval(before[0].key, async (choice) => {
    assert.match(choice.detail, /pending at the last Inbox check/);
    return "archive";
  });
  assert.deepEqual(h.t.visiblePending().map((find) => find.id), [7]);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, [uri(1), uri(1)]);
  assert.equal(h.c.undoOrder(), true);
  assert.deepEqual(h.t.snapshot()[0], inbox);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, [uri(1)]);
  assert.deepEqual(h.c.getSnapshot().working, before.slice(0, 2));
});

test("removing a staged restore or Inbox addition releases only its staging and Undo restores it", async () => {
  const h = await harness((path) => path.endsWith("/archive-tracks")
    ? json({ success: true, tracks: [track(6)], total: 1 }) : null);
  await h.t.initialize();
  await h.t.loadArchive();
  assert.equal(await h.t.stageArchive(true), true);
  assert.equal(await h.t.stagePending([7]), true);
  const before = h.c.getSnapshot().working;
  const staged = h.t.snapshot();
  for (const [index, reason, remaining] of [[3, /restore/, "raid_promotion"], [4, /Inbox/, "archive_restore"]]) {
    assert.equal(await h.c.requestRemoval(before[index].key, async (choice) => {
      assert.equal(choice.eligible, false);
      assert.match(choice.detail, reason);
      return "remove";
    }), true);
    assert.deepEqual(h.t.snapshot(), staged.filter((entry) => entry.kind === remaining));
    assert.equal(h.c.undoOrder(), true);
    assert.deepEqual(h.t.snapshot(), staged);
    assert.deepEqual(h.c.getSnapshot().working, before);
  }
  // Archive restores have no occurrence key, so a second copy is still ambiguous.
  h.c.appendTracks([track(6)], { mode: "append", origin: "catalog" });
  const twins = h.c.getSnapshot().working;
  await assert.rejects(h.c.requestRemoval(twins.at(-1).key, assert.fail), /ambiguous/);
  assert.deepEqual(h.c.getSnapshot().working, twins);
  assert.deepEqual(h.t.snapshot(), staged);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("undo removal restores the exact duplicate and cancels just its auto-archive step", async () => {
  const h = await harness();
  await h.t.initialize();
  const before = h.c.getSnapshot().working;
  assert.equal(h.c.removeOccurrence(before[2].key), false);
  await assert.rejects(h.c.requestRemoval(before[2].key, async () => "remove"), /choice/);
  assert.equal(await h.c.requestRemoval(before[2].key, async (choice) => {
    assert.deepEqual(choice, { archiveName: "Archive", automatic: true, eligible: true, detail: "" });
    return "archive";
  }), true);
  assert.deepEqual(h.c.getSnapshot().working, before.slice(0, 2));
  assert.deepEqual(h.t.getSnapshot().archiveQueue, [uri(1)]);
  h.c.undoOrder();
  assert.deepEqual(h.c.getSnapshot().working, before);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, []);
  assert.equal(h.c.hasRetainedWork(), false);
});

test("Archive removals replay with their staging and leave an earlier group move in place", async () => {
  const { c, t, calls } = await harness();
  await t.initialize();
  const [first, second, duplicate] = c.getSnapshot().working;
  assert.equal(c.beginSelection(duplicate.key), true);
  assert.equal(c.toggleTrack(second.key), true);
  assert.equal(c.moveSelection(c.previewMove(1)), true);
  c.clearSelection();
  const moved = c.getSnapshot().working;
  assert.deepEqual(moved, [second, duplicate, first]);
  assert.equal(await c.requestRemoval(duplicate.key, async () => "archive"), true);
  assert.equal(await c.requestRemoval(second.key, async () => "archive"), true);
  const queued = t.snapshot();
  assert.deepEqual(t.getSnapshot().archiveQueue, [uri(1), uri(2)]);
  assert.match(c.getSnapshot().editHistory.labels[1], /^Removed “Track 1” from #2 and set it to archive on save$/);
  for (let round = 0; round < 2; round++) {
    assert.equal(c.undoOrder(), true);
    assert.deepEqual(t.getSnapshot().archiveQueue, [uri(1)]);
    assert.equal(c.undoOrder(), true);
    assert.deepEqual(c.getSnapshot().working, moved);
    assert.deepEqual(t.snapshot(), []);
    assert.deepEqual(c.getSnapshot().staging, []);
    assert.equal(c.redoOrder(), true);
    assert.equal(c.redoOrder(), true);
    assert.deepEqual(c.getSnapshot().working, [first]);
    assert.deepEqual(t.snapshot(), queued);
    assert.deepEqual(c.getSnapshot().staging, queued);
  }
  for (let i = 0; i < 3; i++) assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, [first, second, duplicate]);
  assert.equal(c.hasDraft(), false);
  assert.deepEqual(calls.filter(({ init }) => init.method !== "GET"), []);
});

test("saving a source setting keeps staged edits undoable, and another Archive ends them", async () => {
  let archive = null;
  const { c, t } = await harness((path) => archive && path.endsWith("/pair")
    ? json({ success: true, paired: true, pair: archive }) : null);
  await t.initialize();
  const original = c.getSnapshot().working;
  assert.equal(await c.requestRemoval(original[0].key, async () => "archive"), true);
  const revision = c.getSnapshot().configRevision;
  archive = { ...pair, auto_archive_on_remove: false };
  assert.equal(await t.toggleArchive(), true);
  assert.equal(t.getSnapshot().pair.value.auto_archive_on_remove, false);
  t.setURL("not a playlist link");
  await t.addURL();
  const prompt = async () => {
    archive = { ...archive, auto_archive_on_remove: true };
    return "archive";
  };
  await assert.rejects(c.requestRemoval(original[1].key, prompt), /Archive or its settings changed/);
  assert.ok(c.getSnapshot().configRevision > revision);
  assert.equal(c.getSnapshot().editHistory.labels.length, 1);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.getSnapshot().working, original);
  assert.deepEqual(t.snapshot(), []);
  assert.equal(c.canRedoOrder(), true);
  archive = { ...archive, archive_playlist_id: "another" };
  await t.refreshConfiguration();
  assert.equal(c.canRedoOrder(), false);
  assert.deepEqual(c.getSnapshot().editHistory.labels, []);
});

test("unwatching a source keeps an edit that used the Archive", async () => {
  const source = { id: 5, target_playlist_id: "target", source_type: "external", source_playlist_id: "upstream",
    source_name: "Upstream", source_url: null, search_query: null, raid_count: 5, last_track_count: null, last_resolve_status: null };
  let sources = [source];
  const { c, t } = await harness((path) => {
    if (path.endsWith("/raid-unwatch")) sources = [];
    const { raid_status } = raidStatus();
    return path.endsWith("/raid-status")
      ? json({ success: true, raid_status: { ...raid_status, sources, source_count: sources.length } }) : null;
  });
  await t.initialize();
  const original = c.getSnapshot().working;
  assert.equal(await c.requestRemoval(original[0].key, async () => "archive"), true);
  const staged = t.snapshot();
  assert.equal(await t.unwatch(5), true);
  assert.deepEqual(t.getSnapshot().status.value.sources, []);
  assert.deepEqual(t.snapshot(), staged);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.getSnapshot().working, original);
  assert.deepEqual(t.snapshot(), []);
});

test("Archive restores and catalog additions replay with the staging they changed", async () => {
  const { c, t, calls } = await harness((path) => path.endsWith("/archive-tracks")
    ? json({ success: true, tracks: [track(6), track(7)], total: 2 }) : null);
  await t.initialize();
  await t.loadArchive();
  const original = c.getSnapshot().working;
  assert.equal(await c.requestRemoval(original[1].key, async () => "archive"), true);
  assert.equal(await t.stageArchive(true), true);
  const restored = { rows: c.getSnapshot().working, staging: t.snapshot() };
  assert.deepEqual(restored.staging.map((entry) => entry.kind), ["archive_restore", "archive_append"]);
  // Adding the removed song back cancels its Archive copy in the same edit.
  assert.equal(c.appendTracks([track(2)], { mode: "append", origin: "catalog" }), true);
  const added = { rows: c.getSnapshot().working, staging: t.snapshot() };
  assert.deepEqual(added.staging.map((entry) => entry.kind), ["archive_restore"]);
  assert.deepEqual(c.getSnapshot().editHistory.labels.slice(1), ["Added 2 tracks from the Archive", "Added “Track 2”"]);
  const matches = ({ rows, staging }) => {
    assert.equal(c.getSnapshot().working, rows);
    assert.deepEqual(t.snapshot(), staging);
    assert.deepEqual(c.getSnapshot().staging, staging);
  };
  assert.equal(c.undoOrder(), true);
  matches(restored);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, [original[0], original[2]]);
  assert.deepEqual(t.getSnapshot().stagedRestore, []);
  assert.equal(t.visibleArchive().length, 2);
  assert.equal(c.redoOrder(), true);
  matches(restored);
  assert.equal(c.redoOrder(), true);
  matches(added);
  assert.ok(calls.every(({ init }) => init.method === "GET"));
});

test("redo keeps the draft when an Archive song it would restore is gone", async () => {
  let tracks = [track(6)];
  const { c, t } = await harness((path) => path.endsWith("/archive-tracks")
    ? json({ success: true, tracks, total: tracks.length }) : null);
  await t.initialize();
  await t.loadArchive();
  assert.equal(await t.stageArchive(true), true);
  assert.equal(c.undoOrder(), true);
  const before = c.getSnapshot().working;
  tracks = [];
  await t.loadArchive();
  assert.equal(c.redoOrder(), false);
  assert.match(c.getSnapshot().notice, /^Cannot redo the addition\. The Archive changed\./);
  assert.equal(c.getSnapshot().working, before);
  assert.deepEqual(t.snapshot(), []);
  tracks = [track(6)];
  await t.loadArchive();
  assert.equal(c.redoOrder(), true);
  assert.equal(c.getSnapshot().working.at(-1).uri, uri(6));
});

test("a staged step names the action or setting it waits for, not changed songs", async () => {
  const review = Promise.withResolvers(), setting = Promise.withResolvers();
  const { c, t } = await harness((path, init) => path.endsWith("/live-context") ? review.promise
    : path.endsWith("/pair") && init.method === "PATCH" ? setting.promise : null);
  await t.initialize();
  const original = c.getSnapshot().working;
  assert.equal(await c.requestRemoval(original[0].key, async () => "archive"), true);
  const removed = c.getSnapshot().working, staged = t.snapshot();
  const refused = (reason) => {
    assert.equal(c.undoOrder(), false);
    assert.equal(c.getSnapshot().notice, `Cannot undo the removal. ${reason}`);
    assert.equal(c.getSnapshot().working, removed);
    assert.deepEqual(t.snapshot(), staged);
  };
  const running = "Another action for this playlist is still in progress. Try again when it is done.";
  // Loading the review of a run changes nothing.
  const loading = t.prepareRun("raid");
  refused(running);
  review.reject(Error("offline"));
  assert.equal(await loading, false);
  const saving = t.toggleArchive();
  refused(running);
  setting.reject(Error("lost"));
  assert.equal(await saving, false);
  refused("A change to this playlist’s setup isn’t confirmed yet. Read the current settings before trying again.");
  await t.refreshConfiguration();
  assert.equal(c.undoOrder(), true);
  assert.equal(c.getSnapshot().working, original);
  assert.deepEqual(t.snapshot(), []);
});

test("only a step that stages an Archive song again needs the loaded Archive", async () => {
  const list = () => json({ success: true, tracks: [track(6)], total: 1 });
  let read = list;
  const { c, t } = await harness((path) => path.endsWith("/archive-tracks") ? read() : null);
  await t.initialize();
  await t.loadArchive();
  assert.equal(await t.stageArchive(true), true);
  const staged = t.snapshot(), reload = Promise.withResolvers();
  read = () => reload.promise;
  const loading = t.loadArchive();
  assert.equal(t.getSnapshot().archive.phase, "loading");
  assert.equal(c.undoOrder(), true);
  const before = c.getSnapshot().working;
  const refused = () => {
    assert.equal(c.redoOrder(), false);
    assert.equal(c.getSnapshot().notice,
      "Cannot redo the addition. The Archive isn’t loaded. Refresh it before trying again.");
    assert.equal(c.getSnapshot().working, before);
    assert.deepEqual(t.snapshot(), []);
  };
  refused();
  reload.reject(Error("offline"));
  await loading;
  assert.equal(t.getSnapshot().archive.phase, "error");
  refused();
  read = list;
  await t.loadArchive();
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(t.snapshot(), staged);
});

test("returning clean reloads the playlist while returning dirty preserves the edits", async () => {
  let next = context();
  const h = await harness((path) => path === "/api/workshop/target" ? json(next) : null);
  await h.t.initialize();
  next.playlist.name = "Renamed while away";
  next.tracks.pop();
  await h.t.initialize();
  assert.equal(h.c.getSnapshot().context.playlist.name, next.playlist.name);
  assert.equal(h.c.getSnapshot().working.length, 2);
  await h.c.requestRemoval(h.c.getSnapshot().working[0].key, async () => "archive");
  next = context();
  await h.t.initialize();
  assert.deepEqual(h.c.getSnapshot().working.map(x => x.uri), [uri(2)]);
});

function interruptedSave() {
  const desired = [uri(2), uri(1)];
  return {
    key: "parent",
    operation: operation(300, "succeeded", {
      success: true, target_status: "saved", saved_track_uris: desired,
      confirmed_batches: 1, total_batches: 1,
    }),
    baseline_track_uris: [uri(1), uri(2), uri(1)],
    track_uris: desired,
    reviewed_mode: "replace",
    children: [],
    tasks: [{
      id: "child", key: "child", kind: "archive_append",
      label: "Finish archiving removed tracks", source: { id: "archive", name: "Archive" },
      selectedCount: 1, dependsOn: [],
      body: {
        source_playlist_id: "archive", target_track_uris: desired,
        track_uris: [uri(1)], baseline_track_uris: [],
      },
    }],
  };
}

const archiveOperation = {
  ...operation(301, "succeeded", {
    success: true, resource: "archive", status: "complete", message: "Archived",
    archived_count: 1, affected_count: 1, database_status: "complete",
  }),
  kind: "workshop_archive_append", targets: ["target", "archive"],
};

test("reload recovers an Archive step, sends nothing on read and uses its exact reviewed key", async () => {
  const saved = interruptedSave();
  const store = operationStore();
  const h = await harness((path) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), tracks: context().tracks.slice(1), pending_source_save: saved });
    if (path.endsWith("/pair/archive"))
      return json({ success: true, operation_id: 301, operation: archiveOperation }, 202, {
        Location: "/api/operations/301",
      });
  }, store);
  await h.t.initialize();
  await tick();
  assert.equal(h.c.getSnapshot().receipt?.status, "settled", h.c.getSnapshot().notice);
  assert.equal(h.t.getSnapshot().retained[0]?.phase, "ready");
  const posts = () => h.calls.filter(x => x.init.method === "POST");
  assert.equal(posts().length, 0);
  await h.t.runTask("child");
  assert.equal(posts().length, 1);
  assert.deepEqual(JSON.parse(posts()[0].init.body), saved.tasks[0].body);
  assert.equal(new Headers(posts()[0].init.headers).get("Idempotency-Key"), "child");
  assert.equal(new Headers(posts()[0].init.headers).get("X-Workshop-Parent"), "parent");
  assert.equal(h.t.getSnapshot().retained[0].phase, "complete");
});

test("reload reattaches a running source receipt without replaying either request", async () => {
  const saved = interruptedSave();
  saved.children.push({ key: "child", operation: { ...archiveOperation, state: "running", result: null } });
  const store = operationStore();
  const h = await harness((path) => path === "/api/workshop/target" ?
    json({ ...context(), tracks: context().tracks.slice(1), pending_source_save: saved }) : null, store);
  await h.t.initialize();
  assert.equal(h.t.getSnapshot().retained[0]?.phase, "accepted");
  store.accept(archiveOperation);
  await tick();
  assert.equal(h.t.getSnapshot().retained[0]?.phase, "complete");
  assert.equal(h.calls.filter(x => x.init.method === "POST").length, 0);
});

test("reload of a running source save waits for target proof and adopts its verified result", async () => {
  const saved = interruptedSave(), terminal = saved.operation;
  saved.operation = operation(300, "running");
  const store = operationStore();
  const h = await harness(path => path === "/api/workshop/target"
    ? json({ ...context(), pending_source_save: saved }) : null, store);
  await h.t.initialize();
  assert.equal(h.c.getSnapshot().receipt.status, "accepted");
  assert.equal(h.t.getSnapshot().retained.length, 0);
  store.accept(terminal);
  await tick();
  assert.deepEqual(h.c.getSnapshot().working.map(row => row.uri), saved.track_uris);
  assert.equal(h.t.getSnapshot().retained[0].phase, "ready");
  assert.equal(h.calls.filter(x => x.init.method === "POST").length, 0);
});

const groupIds = [1, 3, 5, 7, 9, 11, 13];
async function selectionHarness({ allPresent = false, operations = null } = {}) {
  const target = context();
  const rows = Array.from({ length: 50 }, (_, index) => ({
    ...pending(index + 1),
    track_uri: uri(index === 0 ? 1 : index + 101),
  }));
  if (allPresent)
    target.tracks.push(...groupIds.slice(1).map((id) => track(100 + id)));
  target.playlist.total_tracks = target.tracks.length;
  const live = {
    rows,
    link: {
      id: 8, target_playlist_id: "target", raid_playlist_id: "collection",
      raid_playlist_name: "Collected discoveries", drip_count: 1, drip_enabled: false,
    },
    source: {
      id: "collection", name: "Collected discoveries", snapshot_id: "version-1",
      baseline_track_uris: rows.map((row) => row.track_uri),
    },
    pendingRead: null,
    dismiss: null,
  };
  const h = await harness(async (path, init) => {
    if (path === "/api/workshop/target") return json(target);
    if (path.endsWith("/dismiss")) return live.dismiss?.(JSON.parse(init.body));
    if (path.endsWith("/pending-raids")) {
      await live.pendingRead;
      return json({ success: true, tracks: live.rows });
    }
    if (path.endsWith("/raid-status")) return json(raidStatus(live.link));
    if (path.includes("/source-context?"))
      return json({ success: true, target: target.playlist, raid: live.source, archive: null });
  }, operations);
  await h.t.initialize();
  const pick = (ids = groupIds) => {
    h.t.startSelection();
    ids.toReversed().forEach((id) => h.t.togglePending(id));
    return h.t.reviewSelection();
  };
  const writes = () => h.calls.filter(({ init }) => init.method !== "GET");
  return { ...h, live, pick, writes };
}

for (const added of [6, 0]) {
  test(`checking seven of fifty atomically stages ${added} new copies, Undo returns seven, Redo preserves links`, async () => {
    const { c, t, live, pick, calls, writes } = await selectionHarness({ allPresent: !added });
    const before = c.getSnapshot();
    const reads = calls.length;
    const review = pick();
    assert.equal(c.hasDraft(), false);
    assert.equal(c.getSnapshot(), before);
    assert.equal(calls.length, reads);
    assert.deepEqual(review.rows.map((row) => row.id), groupIds);
    assert.equal(review.additions.length, added);
    assert.equal(review.destination.id, "target");
    assert.equal(review.collection.id, "collection");
    assert.ok(Object.isFrozen(review.rows[1]));
    assert.equal(await t.dismiss([1]), false);
    assert.equal(await t.dismissMany([3, 5]), false);
    assert.equal(await t.stagePending([1]), false);
    const states = [];
    const record = () => states.push([
      c.getSnapshot().working.length,
      c.getSnapshot().staging[0]?.pending_rows.length ?? 0,
      t.getSnapshot().stagedPending.length,
      t.visiblePending().length,
    ]);
    const offCore = c.subscribe(record), offPanel = t.subscribe(record);
    live.rows = live.rows.toReversed();
    assert.equal(await t.confirmSelection(review), true);
    assert.equal(await t.confirmSelection(review), false);
    const staged = c.getSnapshot();
    const bindings = t.getSnapshot().stagedPending;
    assert.equal(c.hasDraft(), true);
    assert.equal(staged.sourceRevision, before.sourceRevision + 1);
    assert.equal(staged.revision, before.revision + 1);
    assert.equal(t.getSnapshot().pendingSelection, null);
    assert.deepEqual(staged.working.slice(0, before.working.length), before.working);
    assert.notEqual(staged.working[0].key, staged.working[2].key);
    assert.deepEqual(staged.working.slice(before.working.length).map((row) => row.uri),
      review.additions.map((row) => row.track_uri));
    assert.deepEqual(bindings.map((row) => row.id), groupIds);
    assert.equal(bindings[0].draft_occurrence_key, undefined);
    assert.deepEqual(bindings.flatMap((row) => row.draft_occurrence_key ?? []),
      staged.working.slice(before.working.length).map((row) => row.key));
    const stagedView = [before.working.length + added, 7, 7, 43];
    const plainView = [before.working.length, 0, 0, 50];
    const confirmedCalls = calls.length;
    assert.equal(c.undoOrder(), true);
    assert.equal(c.getSnapshot().working, before.working);
    assert.equal(c.hasDraft(), false);
    assert.equal(c.redoOrder(), true);
    assert.equal(c.getSnapshot().working, staged.working);
    assert.deepEqual(t.getSnapshot().stagedPending, bindings);
    assert.equal(calls.length, confirmedCalls);
    offCore();
    offPanel();
    assert.deepEqual(states, [stagedView, stagedView, plainView, plainView, stagedView, stagedView]);
    const save = await c.prepareReview();
    assert.deepEqual(save.sourceReview.tasks[0].body.track_ids, groupIds);
    assert.deepEqual(save.sourceReview.tasks[0].body.source_review.track_uris,
      review.rows.map((row) => row.track_uri));
    assert.equal(c.undoOrder(), true);
    assert.equal(c.reviewIsCurrent(), false);
    assert.equal(c.moveOccurrence(before.working[0].key, 2), true);
    assert.equal(c.canRedoOrder(), false);
    assert.deepEqual(writes(), []);
  });
}

test("a group move preserves reviewed Inbox credit through both history steps", async () => {
  const { c, t, pick, writes } = await selectionHarness();
  const baseline = c.getSnapshot().working;
  assert.equal(await t.confirmSelection(pick()), true);
  const staged = c.getSnapshot();
  const links = t.getSnapshot().stagedPending;
  const newCopy = staged.working[baseline.length];
  const duplicate = baseline[2];

  assert.equal(c.beginSelection(newCopy.key), true);
  assert.equal(c.toggleTrack(duplicate.key), true);
  const checks = c.getSnapshot().selection;
  assert.equal(c.moveSelection(c.previewMove(1)), true);
  const moved = c.getSnapshot();
  assert.deepEqual(moved.working.slice(0, 2), [duplicate, newCopy]);
  assert.equal(moved.staging, staged.staging);
  assert.equal(moved.sourceRevision, staged.sourceRevision);
  assert.deepEqual(t.getSnapshot().stagedPending, links);

  c.clearSelection();
  assert.equal(c.undoOrder(), true);
  assert.equal(c.getSnapshot().working, staged.working);
  assert.deepEqual(c.getSnapshot().selection, checks);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.getSnapshot().working, baseline);
  assert.equal(t.visiblePending().length, 50);
  assert.equal(c.redoOrder(), true);
  assert.equal(c.redoOrder(), true);
  assert.equal(c.getSnapshot().working, moved.working);
  assert.deepEqual(c.getSnapshot().selection, moved.selection);
  assert.deepEqual(t.getSnapshot().stagedPending, links);
  assert.deepEqual((await c.prepareReview()).sourceReview.tasks[0].body.track_ids, groupIds);
  assert.deepEqual(writes(), []);
});

async function sharedSourceHarness({
  findIsInSource = true, shared = true, limitedPreview = false, sourceRead, inconsistent,
  duplicateCollection = false, hiddenArchiveTwin = false, noCollection = false,
} = {}) {
  const sourceId = "collection";
  const archiveId = shared ? sourceId : "archive";
  const find = { ...pending(3), track_uri: uri(103) };
  const filler = (length) => Array.from({ length }, (_, i) => track(200 + i));
  const archiveTracks = hiddenArchiveTwin ? [track(103), ...filler(24)]
    : limitedPreview ? filler(25)
    : duplicateCollection ? [track(103), track(104)] : [track(findIsInSource ? 103 : 104)];
  const source = (id, baseline_track_uris) => ({
    id, name: "Source playlist", snapshot_id: id + "-1", baseline_track_uris,
  });
  const archiveOrder = archiveTracks.map((track) => track.uri);
  if (limitedPreview || hiddenArchiveTwin) archiveOrder.push(find.track_uri);
  const archive = source(archiveId, archiveOrder);
  const raidOrder = shared ? [...archiveOrder] : findIsInSource ? [find.track_uri] : [];
  if (duplicateCollection) raidOrder.push(find.track_uri);
  const raid = source(sourceId, raidOrder);
  const live = { raid: noCollection ? null : raid };
  if (inconsistent === "snapshot") archive.snapshot_id += "-newer";
  if (inconsistent === "order") archive.baseline_track_uris = [...archiveOrder, find.track_uri];
  const h = await harness(async (path) => {
    if (path.endsWith("/pair")) return paired({ archive_playlist_id: archiveId });
    if (path.endsWith("/raid-status")) return json(raidStatus(noCollection ? null : {
      id: 8, target_playlist_id: "target", raid_playlist_id: sourceId,
      raid_playlist_name: "Collection", drip_count: 1, drip_enabled: false,
    }));
    if (path.endsWith("/pending-raids")) return json({ success: true, tracks: [find] });
    if (path.endsWith("/archive-tracks")) return json({ success: true, tracks: archiveTracks, total: archiveOrder.length });
    if (path.includes("/source-context?")) {
      await sourceRead?.();
      return json({ success: true, target: context().playlist, raid: live.raid, archive });
    }
  });
  await h.t.initialize();
  await h.t.loadArchive();
  const select = () => {
    h.t.startSelection();
    h.t.togglePending(find.id);
    return h.t.confirmSelection(h.t.reviewSelection());
  };
  return { ...h, find, select, archiveId, live, raid };
}

for (const inboxFirst of [true, false]) {
  test(`shared-source staging works with no Inbox removal, Inbox first=${inboxFirst}`, async () => {
    const h = await sharedSourceHarness({ findIsInSource: false });
    const { c, t, find } = h;
    if (inboxFirst) {
      assert.equal(await t.stagePending([find.id]), true);
      assert.equal(await t.stageArchive(true), true);
    } else {
      assert.equal(await t.stageArchive(true), true);
      assert.equal(await h.select(), true);
      assert.equal(c.undoOrder(), true);
      assert.deepEqual(t.snapshot().map((row) => row.kind), ["archive_restore"]);
      assert.equal(c.redoOrder(), true);
    }
    const review = await c.prepareReview();
    assert.deepEqual(review.sourceReview.tasks.map((task) => [task.kind, task.body.source_review.track_uris]), [
      ["raid_promotion", []], ["archive_restore", [uri(104)]],
    ]);
    assert.ok(h.calls.every(({ init }) => init.method === "GET"));
  });
}

test("Inbox promotion and Archive restore remain reviewable for distinct physical sources", async () => {
  const h = await sharedSourceHarness({ shared: false });
  assert.equal(await h.t.stageArchive(true), true);
  assert.equal(await h.t.stagePending([h.find.id]), true);
  const review = await h.c.prepareReview();
  assert.deepEqual(review.sourceReview.tasks.map((task) => [
    task.kind, task.source.id, task.body.source_review.track_uris,
  ]), [
    ["raid_promotion", "collection", [h.find.track_uri]],
    ["archive_restore", "archive", [h.find.track_uri]],
  ]);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("the shared-source guard sees a pending removal beyond the Archive preview", async () => {
  const h = await sharedSourceHarness({ limitedPreview: true });
  assert.equal(h.t.visibleArchive().length, 25);
  assert.ok(h.t.visibleArchive().every((row) => row.uri !== h.find.track_uri));
  assert.equal(await h.t.stagePending([h.find.id]), true);
  const before = h.c.getSnapshot();
  assert.equal(await h.t.stageArchive(true), false);
  assert.match(h.t.getSnapshot().error, /same playlist/);
  assert.equal(h.c.getSnapshot(), before);
  assert.equal(h.c.canUndoOrder(), true);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("concurrent compatible Archive staging applies only the first exact restore", async () => {
  const responses = [];
  let hold = true;
  const h = await sharedSourceHarness({
    findIsInSource: false,
    sourceRead() {
      if (!hold) return;
      const pendingRead = Promise.withResolvers();
      responses.push(pendingRead);
      return pendingRead.promise;
    },
  });
  assert.equal(await h.t.stagePending([h.find.id]), true);
  const actions = [h.t.stageArchive(true), h.t.stageArchive(true)];
  await tick();
  assert.equal(responses.length, 2);
  responses.forEach((read) => read.resolve());
  assert.deepEqual((await Promise.all(actions)).sort(), [false, true]);
  hold = false;
  assert.deepEqual(h.t.getSnapshot().stagedRestore.map((song) => song.uri), [uri(104)]);
  assert.equal(h.c.getSnapshot().working.filter((row) => row.uri === uri(104)).length, 1);
  const review = await h.c.prepareReview();
  assert.deepEqual(review.sourceReview.tasks.map((task) => task.kind), ["raid_promotion", "archive_restore"]);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

for (const inconsistent of ["snapshot", "order"]) {
  test(`inconsistent shared-source ${inconsistent} blocks an Archive restore without changing history`, async () => {
    const h = await sharedSourceHarness({ findIsInSource: false, inconsistent });
    assert.equal(await h.t.stagePending([h.find.id]), true);
    const before = h.c.getSnapshot();
    assert.equal(await h.t.stageArchive(true), false);
    assert.match(h.t.getSnapshot().error, /shared playlist changed/);
    assert.equal(h.c.getSnapshot(), before);
    assert.equal(h.c.canUndoOrder(), true);
    assert.ok(h.calls.every(({ init }) => init.method === "GET"));
  });
}

test("both Inbox staging paths reject inconsistent observations of a shared Archive", async () => {
  for (const selected of [false, true]) {
    const h = await sharedSourceHarness({ findIsInSource: false, inconsistent: "order" });
    assert.equal(await h.t.stageArchive(true), true);
    const before = h.c.getSnapshot();
    assert.equal(selected ? await h.select() : await h.t.stagePending([h.find.id]), false);
    assert.match(h.t.getSnapshot().error, /shared playlist changed/);
    assert.equal(h.c.getSnapshot(), before);
    assert.deepEqual(h.t.snapshot().map((row) => row.kind), ["archive_restore"]);
    assert.ok(h.calls.every(({ init }) => init.method === "GET"));
  }
});

test("selected Inbox staging rejects shared-source proof superseded by an Archive refresh", async () => {
  const held = Promise.withResolvers();
  const started = Promise.withResolvers();
  const h = await sharedSourceHarness({
    findIsInSource: false,
    sourceRead() {
      started.resolve();
      return held.promise;
    },
  });
  assert.equal(await h.t.stageArchive(true), true);
  const before = h.c.getSnapshot();
  const confirming = h.select();
  await started.promise;
  await h.t.loadArchive();
  held.resolve();
  assert.equal(await confirming, false);
  assert.match(h.t.getSnapshot().error, /sources changed/);
  assert.equal(h.c.getSnapshot(), before);
  assert.deepEqual(h.t.snapshot().map((entry) => entry.kind), ["archive_restore"]);
  assert.deepEqual(h.t.getSnapshot().pendingSelection.map((row) => row.id), [h.find.id]);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

for (const inboxFirst of [true, false]) {
  test(`a duplicate beyond the distinct Archive preview blocks overlap, Inbox first=${inboxFirst}`, async () => {
    const h = await sharedSourceHarness({ shared: false, hiddenArchiveTwin: true });
    const { c, t, find } = h;
    const original = c.getSnapshot().working;
    assert.equal(c.moveOccurrence(original[0].key, 2), true);
    assert.equal(t.visibleArchive().length, 25);
    assert.equal(t.visibleArchive().filter((song) => song.uri === find.track_uri).length, 1);
    if (inboxFirst) assert.equal(await h.select(), true);
    else assert.equal(await t.stageArchive(true), true);
    const before = c.getSnapshot();
    const canUndo = c.canUndoOrder();
    assert.equal(inboxFirst ? await t.stageArchive(true) : await t.stagePending([find.id]), false);
    assert.match(t.getSnapshot().error, /multiple copies of a selected track/);
    assert.equal(c.getSnapshot(), before);
    assert.deepEqual(t.snapshot(), before.staging);
    assert.equal(c.canUndoOrder(), canUndo);
    if (inboxFirst) {
      assert.equal(c.undoOrder(), true);
      assert.deepEqual(c.getSnapshot().working.map((row) => row.key),
        [original[1].key, original[0].key, original[2].key]);
    }
    assert.ok(h.calls.every(({ init }) => init.method === "GET"));
  });
}

const overlappingCases = [
  {
    label: "a shared source",
    options: {},
    message: /Inbox and Archive.*same playlist.*save.*separately/i,
    actions: ["Archive bulk", "Inbox group", "Inbox one/all"],
  },
  {
    label: "an ambiguous distinct collection",
    options: { shared: false, duplicateCollection: true },
    message: /multiple copies of a selected track/,
    actions: ["Archive bulk", "Archive one", "Inbox group", "Inbox one/all"],
  },
  {
    label: "Inbox without a collection and an ambiguous Archive",
    options: { shared: false, noCollection: true, hiddenArchiveTwin: true },
    message: /multiple copies of a selected track/,
    actions: ["Archive bulk", "Inbox group", "Inbox one/all"],
  },
];
for (const { label, options, message, actions } of overlappingCases) {
  for (const second of actions) {
    test(`${label} refuses overlapping ${second} without losing edits`, async () => {
      const h = await sharedSourceHarness(options);
      const { c, t, find } = h;
      const original = c.getSnapshot().working;
      assert.equal(c.moveOccurrence(original[0].key, 2), true);
      let archiveBeforeMove;
      if (second.startsWith("Archive")) {
        const staged = options.noCollection ? await h.select() : await t.stagePending([find.id]);
        assert.equal(staged, true);
      } else {
        assert.equal(await t.stageArchive(true), true);
        archiveBeforeMove = c.getSnapshot().working;
        assert.equal(c.moveOccurrence(archiveBeforeMove[0].key, 2), true);
      }
      const before = c.getSnapshot();
      const canUndo = c.canUndoOrder();
      const steps = {
        "Archive bulk": () => t.stageArchive(true),
        "Archive one": () => t.stageArchive(false, find.track_uri),
        "Inbox group": h.select,
        "Inbox one/all": () => t.stagePending([find.id]),
      };
      assert.equal(await steps[second](), false);
      assert.match(t.getSnapshot().error, message);
      assert.equal(c.getSnapshot(), before);
      assert.deepEqual(t.snapshot(), before.staging);
      assert.equal(c.canUndoOrder(), canUndo);
      if (second === "Inbox group")
        assert.deepEqual(t.getSnapshot().pendingSelection.map((row) => row.id), [find.id]);
      if (second.startsWith("Archive")) {
        assert.equal(canUndo, true);
        assert.equal(c.undoOrder(), true);
        assert.deepEqual(t.snapshot(), []);
        assert.deepEqual(c.getSnapshot().working.map((row) => row.key),
          [original[1].key, original[0].key, original[2].key]);
        assert.equal(c.undoOrder(), true);
        assert.deepEqual(c.getSnapshot().working, original);
      } else {
        assert.equal(canUndo, true);
        assert.equal(c.undoOrder(), true);
        assert.deepEqual(c.getSnapshot().working, archiveBeforeMove);
        assert.deepEqual(t.snapshot(), before.staging);
      }
      assert.ok(h.calls.every(({ init }) => init.method === "GET"));
    });
  }
}

test("Inbox without a collection and one valid overlapping Archive copy can be reviewed", async () => {
  const h = await sharedSourceHarness({ shared: false, noCollection: true });
  assert.equal(await h.t.stageArchive(true), true);
  assert.equal(await h.select(), true);
  const review = await h.c.prepareReview();
  const [inbox, archive] = review.sourceReview.tasks;
  assert.equal(inbox.body.source_review, null);
  assert.deepEqual(inbox.body.track_ids, [h.find.id]);
  assert.deepEqual(archive.body.source_review.track_uris, [h.find.track_uri]);
  assert.equal(h.c.undoOrder(), true);
  assert.deepEqual(h.t.snapshot().map((item) => item.kind), ["archive_restore"]);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("overlap with Inbox without a collection blocks staging if a link appeared", async () => {
  const h = await sharedSourceHarness({ shared: false, noCollection: true });
  assert.equal(await h.select(), true);
  const before = h.c.getSnapshot();
  h.live.raid = h.raid;
  assert.equal(await h.t.stageArchive(true), false);
  assert.match(h.t.getSnapshot().error, /linked sources changed/);
  assert.equal(h.c.getSnapshot(), before);
  assert.equal(h.c.canUndoOrder(), true);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("a vanished find and a changed URI preserve five checks and unrelated draft work", async () => {
  const { c, t, live, pick, writes } = await selectionHarness();
  assert.equal(await t.stagePending([21]), true);
  assert.equal(await c.requestRemoval(c.getSnapshot().working[1].key, async () => "archive"), true);
  assert.equal(c.moveOccurrence(c.getSnapshot().working[0].key, 3), true);
  const before = c.getSnapshot();
  const review = pick();
  live.rows = live.rows.filter((row) => row.id !== 3);
  live.rows.find((row) => row.id === 9).track_uri = uri(901);
  assert.equal(await t.confirmSelection(review), false);
  assert.match(t.getSnapshot().error, /#3, #9/);
  assert.deepEqual(t.getSnapshot().pendingSelection.map((row) => row.id), [1, 5, 7, 11, 13]);
  assert.equal(c.getSnapshot().working, before.working);
  assert.deepEqual(t.snapshot(), before.staging);
  assert.deepEqual(t.getSnapshot().archiveQueue, [uri(2)]);
  assert.equal(c.getSnapshot().revision, before.revision);
  assert.equal(await t.confirmSelection(review), false);
  assert.equal(await t.confirmSelection(t.reviewSelection()), true);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.getSnapshot().working, before.working);
  assert.deepEqual(t.snapshot(), before.staging);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(writes(), []);
});

test("stale, cancelled and superseded reads cannot stage checks, even after access returns", async () => {
  for (const change of [
    ({ t }) => t.cancelSelectionReview(),
    ({ t }) => t.togglePending(5),
    ({ t }) => t.clearSelection(),
    ({ t }) => t.endSelection(),
    ({ t }) => t.reviewSelection(),
    ({ t }) => t.loadStatus(),
    ({ c }) => c.setLocks({}),
    ({ c }) => c.configurationChanged(),
    ({ c }) => c.moveOccurrence(c.getSnapshot().working[0].key, 2),
    ({ c }) => c.claim({ owner: "other", resource: "tracks:target", access: "write", reason: "held" }),
    async ({ changeActor, t }) => {
      await changeActor("bob");
      await changeActor("alice");
      assert.equal(t.getSnapshot().pendingSelection, null);
    },
    async ({ changeWorkspace, t }) => {
      await changeWorkspace(2);
      await changeWorkspace(1);
      assert.equal(t.getSnapshot().pendingSelection, null);
    },
  ]) {
    const h = await selectionHarness();
    const review = h.pick();
    const read = Promise.withResolvers();
    h.live.pendingRead = read.promise;
    const result = h.t.confirmSelection(review);
    assert.equal(await h.t.confirmSelection(review), false);
    await change(h);
    read.resolve();
    assert.equal(await result, false, String(change));
    assert.deepEqual(h.t.snapshot(), []);
    assert.equal(h.c.getSnapshot().working.length, 3);
    assert.deepEqual(h.writes(), []);
  }
});

test("an ambiguous collection, relink, duplicate URI or failed read refuses the complete group", async () => {
  for (const change of [
    (live) => { live.link.id++; },
    (live) => { live.source.id = "other"; },
    (live) => { live.source.baseline_track_uris.push(uri(1)); },
    (live) => { live.rows.push(live.rows[0]); },
    (live) => { live.pendingRead = Promise.reject(Error("offline")); },
  ]) {
    const { c, t, live, pick, writes } = await selectionHarness();
    const review = pick();
    change(live);
    assert.equal(await t.confirmSelection(review), false);
    assert.equal(t.getSnapshot().pendingSelection.length, 7);
    assert.equal(c.hasDraft(), false);
    assert.deepEqual(writes(), []);
  }
  const { t, live, pick } = await selectionHarness();
  live.rows[2].track_uri = uri(1);
  await t.loadPending();
  assert.equal(pick(), null);
});

test("a relink discovered during confirmation updates only the pristine Tracks per run field", async () => {
  for (const typed of [undefined, "3", "1", ""]) {
    const { c, t, live, pick, writes } = await selectionHarness();
    assert.equal(t.getSnapshot().dripInput, "1");
    if (typed !== undefined) t.setDripInput(typed);
    const review = pick();
    live.link = { ...live.link, id: live.link.id + 1, drip_count: 2 };
    assert.equal(await t.confirmSelection(review), false);
    assert.match(t.getSnapshot().error, /linked collection changed/);
    assert.equal(t.getSnapshot().status.value.raid_link.drip_count, 2);
    assert.equal(t.getSnapshot().dripInput, typed ?? "2");
    live.link = { ...live.link, drip_count: 4 };
    await t.loadStatus();
    assert.equal(t.getSnapshot().dripInput, typed ?? "4");
    assert.equal(t.getSnapshot().pendingSelection.length, 7);
    assert.equal(c.hasDraft(), false);
    assert.deepEqual(writes(), []);
  }
});

test("an unchanged Inbox refresh preserves release Undo and Redo while a different staged find stays missing", async () => {
  const { c, t, live, pick, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick()), true);
  const working = c.getSnapshot().working;
  const original = t.snapshot();
  const returning = live.rows.find((row) => row.id === 7);
  live.rows = live.rows.filter((row) => row.id !== 5 && row.id !== 7);
  await t.loadPending();
  assert.deepEqual(t.getSnapshot().missingPending, [5, 7]);
  assert.equal(t.releasePending(5), true);
  const reduced = t.snapshot();
  const revision = c.getSnapshot().configRevision;
  await t.loadPending();
  assert.deepEqual(t.getSnapshot().missingPending, [7]);
  assert.equal(c.getSnapshot().configRevision, revision);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(t.snapshot(), original);
  assert.deepEqual(t.getSnapshot().missingPending, [5, 7]);
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(t.snapshot(), reduced);
  assert.equal(c.getSnapshot().working, working);
  live.rows.push(returning);
  await t.loadPending();
  assert.equal(c.getSnapshot().configRevision, revision + 1);
  assert.deepEqual(t.getSnapshot().missingPending, []);
  assert.equal(c.undoOrder(), false);
  assert.deepEqual(t.snapshot(), reduced);
  assert.deepEqual(writes(), []);
});

for (const reassigned of [false, true]) {
  test(`release Undo is invalidated when the released ID ${reassigned ? "belongs to a different song" : "returns"}`, async () => {
    const { c, t, live, pick, writes } = await selectionHarness();
    assert.equal(await t.confirmSelection(pick()), true);
    const returning = live.rows.find((row) => row.id === 5);
    live.rows = live.rows.filter((row) => row.id !== 5 && row.id !== 7);
    await t.loadPending();
    assert.equal(t.releasePending(5), true);
    assert.equal(c.canUndoOrder(), true);
    const staging = t.snapshot();
    const { working, configRevision } = c.getSnapshot();
    live.rows.push(reassigned ? { ...returning, track_uri: uri(905) } : returning);
    await t.loadPending();
    assert.equal(c.getSnapshot().configRevision, configRevision + 1);
    assert.equal(c.canUndoOrder(), false);
    assert.equal(c.undoOrder(), false);
    assert.equal(c.getSnapshot().working, working);
    assert.deepEqual(t.snapshot(), staging);
    assert.deepEqual(t.getSnapshot().missingPending, [7]);
    assert.deepEqual(writes(), []);
  });
}

test("Save review invalidates release Undo if its raw Inbox read sees the ID return", async () => {
  const { c, t, live, pick, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick()), true);
  const returning = live.rows.find((row) => row.id === 5);
  live.rows = live.rows.filter((row) => row.id !== 5);
  await t.loadPending();
  assert.equal(t.releasePending(5), true);
  const staging = t.snapshot();
  const review = await c.prepareReview();
  assert.equal(c.canUndoOrder(), true);
  live.rows.push(returning);
  await assert.rejects(c.prepareReview(), /Released Inbox finds changed/);
  assert.equal(await c.submitReviewed(review.id), false);
  assert.equal(c.canUndoOrder(), false);
  assert.deepEqual(t.snapshot(), staging);
  assert.deepEqual(writes(), []);
});

test("a missing unsent ID blocks old and new save reviews until explicitly released, with Undo", async () => {
  const { c, t, live, pick, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick()), true);
  const working = c.getSnapshot().working;
  const original = await c.prepareReview();
  live.rows = live.rows.filter((row) => row.id !== 5);
  const recheck = c.prepareReview();
  assert.equal(await c.submitReviewed(original.id), false);
  await assert.rejects(recheck, /#5/);
  assert.equal(await c.submitReviewed(original.id), false);
  assert.deepEqual(t.getSnapshot().missingPending, [5]);
  assert.equal(t.releasePending(1), false);
  assert.equal(t.releasePending(5), true);
  assert.equal(c.getSnapshot().working, working);
  assert.deepEqual(t.getSnapshot().missingPending, []);
  const reduced = await c.prepareReview();
  assert.deepEqual(reduced.sourceReview.tasks[0].body.track_ids, [1, 3, 7, 9, 11, 13]);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(t.getSnapshot().missingPending, [5]);
  assert.equal(c.redoOrder(), true);
  assert.equal(c.getSnapshot().working, working);
  assert.deepEqual(writes(), []);
});


test("reviewed removal releases only the bound find and Undo restores it without hiding checked finds", async () => {
  const { c, t, pick, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick([1, 3, 5])), true);
  const bound = c.getSnapshot().working[3];
  assert.equal(c.appendTracks([track(103)], { mode: "append", origin: "test" }), true);
  const before = c.getSnapshot().working;
  const twin = before.at(-1);
  const staging = t.snapshot();
  const checked = () => t.getSnapshot().pendingSelection.map((row) => row.id);
  t.startSelection();
  t.togglePending(9);
  for (const [removed, reason, ids] of [
    [twin, /staging stays unchanged/, [1, 3, 5]],
    [bound, /One find was pending at the last Inbox check/, [1, 5]],
  ]) {
    const ask = (answer) => async (choice) => {
      assert.equal(choice.eligible, false);
      assert.match(choice.detail, reason);
      return answer;
    };
    const atPrompt = c.getSnapshot().working;
    assert.equal(await c.requestRemoval(removed.key, ask(null)), false);
    assert.equal(c.getSnapshot().working, atPrompt);
    assert.deepEqual(t.snapshot(), staging);
    assert.deepEqual(checked(), [9]);
    assert.equal(await c.requestRemoval(removed.key, ask("remove")), true);
    assert.deepEqual(c.getSnapshot().working, before.filter((row) => row.key !== removed.key));
    assert.deepEqual(t.getSnapshot().stagedPending, staging[0].pending_rows.filter((row) => ids.includes(row.id)));
    assert.equal(t.visiblePending().some((row) => row.id === 3), removed === bound);
    assert.deepEqual(t.getSnapshot().archiveQueue, []);
    const review = await c.prepareReview();
    const [task] = review.sourceReview.tasks;
    assert.deepEqual(task.body.track_ids, ids);
    assert.deepEqual(task.body.source_review.track_uris, ids.map((id) => uri(id === 1 ? 1 : 100 + id)));
    if (removed === bound) {
      t.togglePending(3);
      assert.deepEqual(checked(), [3, 9]);
    }
    assert.equal(c.undoOrder(), true);
    assert.deepEqual(c.getSnapshot().working, before);
    assert.deepEqual(t.snapshot(), staging);
    assert.deepEqual(checked(), [9]);
    assert.equal(c.reviewIsCurrent(), false);
  }
  assert.deepEqual(writes(), []);
});

for (const changed of ["dismissed", "replaced"]) {
  test(`removal Undo blocks when the released find was ${changed} and preserves other checks`, async () => {
    const { c, t, pick, live, writes } = await selectionHarness();
    assert.equal(await t.confirmSelection(pick([3])), true);
    const bound = c.getSnapshot().working.at(-1);
    assert.equal(await c.requestRemoval(bound.key, async () => "remove"), true);
    pick([3, 9]);
    if (changed === "dismissed") live.rows = live.rows.filter((row) => row.id !== 3);
    else live.rows.find((row) => row.id === 3).track_uri = uri(903);
    await t.loadPending();
    assert.deepEqual(t.getSnapshot().pendingSelection.map((row) => row.id), [9]);
    // An unsuccessful refresh cannot erase the previous confirmed mismatch.
    const offline = Promise.withResolvers();
    live.pendingRead = offline.promise;
    const refresh = t.loadPending();
    await tick();
    offline.reject(Error("pending offline"));
    await refresh;
    assert.equal(t.getSnapshot().pending.phase, "error");
    const { working, revision, sourceRevision } = c.getSnapshot();
    assert.equal(c.undoOrder(), false);
    assert.equal(c.getSnapshot().working, working);
    assert.equal(c.getSnapshot().revision, revision);
    assert.equal(c.getSnapshot().sourceRevision, sourceRevision);
    assert.deepEqual(t.snapshot(), []);
    assert.deepEqual(t.getSnapshot().pendingSelection.map((row) => row.id), [9]);
    assert.match(c.getSnapshot().notice, /undo.*#3.*missing or changed/i);
    assert.deepEqual(writes(), []);
  });
}

test("reviewed removal releases a known-missing link without promising the find will return", async () => {
  const { c, t, pick, live, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick([3])), true);
  const bound = c.getSnapshot().working.at(-1);
  live.rows = live.rows.filter((row) => row.id !== 3);
  await t.loadPending();
  assert.deepEqual(t.getSnapshot().missingPending, [3]);
  assert.equal(await c.requestRemoval(bound.key, async ({ detail, eligible }) => {
    assert.equal(eligible, false);
    assert.doesNotMatch(detail, /will return/);
    assert.match(detail, /missing or changed/);
    return "remove";
  }), true);
  assert.equal(c.getSnapshot().working.some((row) => row.key === bound.key), false);
  assert.equal(t.visiblePending().some((row) => row.id === 3), false);
  assert.deepEqual(t.snapshot(), []);
  assert.equal(c.undoOrder(), false);
  assert.deepEqual(writes(), []);
});

test("removing the shared copy counts only the repeated find still in the Inbox", async () => {
  let rows = [pending(7), pending(8)];
  const h = await harness((path) => path.endsWith("/pending-raids")
    ? json({ success: true, tracks: rows })
    : null);
  await h.t.initialize();
  assert.equal(await h.t.stagePending([7, 8]), true);
  const bound = h.c.getSnapshot().working.at(-1);
  rows = [pending(8)];
  await h.t.loadPending();
  assert.equal(await h.c.requestRemoval(bound.key, async ({ detail }) => {
    assert.match(detail, /One find was pending at the last Inbox check/);
    assert.match(detail, /missing or changed/);
    assert.doesNotMatch(detail, /2 finds were pending at the last Inbox check/);
    return "remove";
  }), true);
  assert.deepEqual(h.t.snapshot(), []);
  assert.deepEqual(h.t.visiblePending().map((find) => find.id), [8]);
  assert.equal(h.c.undoOrder(), false);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("removing the only bound find leaves its twin without collection cleanup until Undo", async () => {
  const { c, t, pick, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick([3])), true);
  const bound = c.getSnapshot().working.at(-1);
  assert.equal(c.appendTracks([track(103)], { mode: "append", origin: "test" }), true);
  const before = c.getSnapshot().working;
  assert.equal(await c.requestRemoval(bound.key, async () => "remove"), true);
  assert.equal(c.getSnapshot().working.at(-1).key, before.at(-1).key);
  assert.equal(t.getSnapshot().pendingSource, null);
  assert.deepEqual(t.snapshot(), []);
  assert.deepEqual((await c.prepareReview()).sourceReview.tasks, []);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, before);
  const restored = await c.prepareReview();
  assert.equal(restored.staging[0].pending_rows[0].draft_occurrence_key, bound.key);
  assert.deepEqual(restored.sourceReview.tasks[0].body.track_ids, [3]);
  assert.deepEqual(restored.sourceReview.tasks[0].body.source_review.track_uris, [uri(103)]);
  assert.deepEqual(writes(), []);
});

test("group membership lasts through the last saved twin and Undo restores its find", async () => {
  const { c, t, pick, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick([1, 3, 5])), true);
  const links = () => t.getSnapshot().stagedPending.map((row) => row.id);
  const original = c.getSnapshot().working;
  assert.equal(await c.requestRemoval(original[0].key, async () => "archive"), true);
  assert.deepEqual(links(), [1, 3, 5]);
  assert.equal(await c.requestRemoval(original[2].key, async () => "archive"), true);
  assert.deepEqual(links(), [3, 5]);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(links(), [1, 3, 5]);
  assert.deepEqual(writes(), []);
});

test("a group re-add cancels only the excess Archive append and Undo restores it", async () => {
  const { c, t, pick, writes } = await selectionHarness();
  const original = c.getSnapshot().working;
  for (const row of original) assert.equal(await c.requestRemoval(row.key, async () => "archive"), true);
  assert.deepEqual(t.getSnapshot().archiveQueue, [uri(1), uri(2), uri(1)]);
  const previous = t.snapshot();
  assert.equal(await t.confirmSelection(pick([1, 3])), true);
  assert.deepEqual(t.getSnapshot().archiveQueue, [uri(1), uri(2)]);
  const staged = t.snapshot();
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(t.snapshot(), previous);
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(t.snapshot(), staged);
  assert.deepEqual(writes(), []);
});

test("failed hold resolution publishes neither the candidate order nor the pending links", async () => {
  const { c, t, pick, writes } = await selectionHarness();
  c.setLocks((draft) => {
    if (draft.working.length > 3) throw Error("Could not match holds");
    return {};
  });
  const review = pick();
  const before = c.getSnapshot();
  assert.equal(await t.confirmSelection(review), false);
  assert.equal(c.getSnapshot(), before);
  assert.deepEqual(t.snapshot(), []);
  assert.equal(t.getSnapshot().pendingSelection.length, 7);
  assert.match(t.getSnapshot().error, /Could not match holds/);
  assert.deepEqual(writes(), []);
});

test("a failing observer and attempted reentrant edits cannot split the two Inbox projections", async (test) => {
  const { c, t, pick, writes } = await selectionHarness();
  const review = pick();
  const errors = test.mock.method(console, "error", () => {});
  const results = [];
  const fail = () => { throw Error("observer failed"); };
  t.subscribe(fail);
  c.subscribe(fail);
  t.subscribe(() => results.push(c.undoOrder(), c.moveOccurrence(c.getSnapshot().working[0].key, 2)));
  c.subscribe(() => results.push(t.stagePending([23]), c.discardLocal()));
  assert.equal(await t.confirmSelection(review), true);
  assert.deepEqual(await Promise.all(results), [false, false, false, false]);
  assert.equal(errors.mock.callCount(), 2);
  assert.equal(c.getSnapshot().working.length, 9);
  assert.deepEqual(t.snapshot(), c.getSnapshot().staging);
  assert.deepEqual(writes(), []);
});

test("failed or late pending reads cannot approve an old save or replace later staging", async () => {
  const { c, t, pick, live, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick()), true);
  const original = await c.prepareReview();
  const previous = t.snapshot();
  const read = Promise.withResolvers();
  live.pendingRead = read.promise;
  const review = c.prepareReview();
  await tick();
  read.reject(Error("pending offline"));
  await assert.rejects(review, /offline|network|unavailable/i);
  assert.equal(await c.submitReviewed(original.id), false);
  assert.deepEqual(t.snapshot(), previous);
  const late = Promise.withResolvers();
  live.pendingRead = late.promise;
  const refresh = t.loadPending();
  live.rows = [];
  assert.equal(await c.requestRemoval(c.getSnapshot().working.at(-1).key, async ({ detail }) => {
    assert.match(detail, /Inbox status is unconfirmed/);
    assert.doesNotMatch(detail, /will return/);
    return "remove";
  }), true);
  assert.equal(c.undoOrder(), true);
  late.resolve();
  await refresh;
  assert.deepEqual(t.snapshot(), previous);
  assert.deepEqual(t.getSnapshot().missingPending, []);
  assert.equal(t.getSnapshot().pending.phase, "error");
  assert.deepEqual(writes(), []);
});

test("an Inbox hold blocks save submission, and a replacement twin cannot inherit a staged key", async () => {
  const { c, t, pick, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick([3])), true);
  const review = await c.prepareReview();
  const release = c.claim({ owner: "other", resource: "inbox:target", access: "write", reason: "held" });
  assert.equal(await c.submitReviewed(review.id), false);
  assert.equal(c.undoOrder(), false);
  release();
  const bound = c.getSnapshot().working.at(-1);
  c.appendTracks([track(103)], { mode: "append", origin: "test" });
  const { working, revision } = c.getSnapshot();
  const rows = working.filter((row) => row.key !== bound.key);
  assert.equal(c.replaceDraftOrder(rows.map((row) => row.uri), { rows, expectedRevision: revision }), true);
  await assert.rejects(c.prepareReview(), /staged copy is missing/);
  assert.deepEqual(writes(), []);
});

test("twenty-one group edits evict only the oldest complete edit without reviving a dismissed row", async () => {
  const { c, t, pick, live, writes } = await selectionHarness();
  for (let id = 1; id <= 21; ++id)
    assert.equal(await t.confirmSelection(pick([id])), true);
  const final = c.getSnapshot().working;
  const bindings = t.snapshot();
  live.rows = live.rows.filter((row) => row.id !== 34);
  await t.loadPending();
  for (let i = 0; i < 20; ++i) assert.equal(c.undoOrder(), true);
  assert.equal(c.undoOrder(), false);
  assert.deepEqual(t.getSnapshot().stagedPending, [{ id: 1, track_uri: uri(1) }]);
  assert.equal(t.visiblePending().length, 48);
  for (let i = 0; i < 20; ++i) assert.equal(c.redoOrder(), true);
  assert.equal(c.redoOrder(), false);
  assert.equal(c.getSnapshot().working, final);
  assert.deepEqual(t.snapshot(), bindings);
  assert.equal(t.visiblePending().some((row) => row.id === 34), false);
  assert.deepEqual(writes(), []);
});

async function dismissalHarness(options) {
  const h = await selectionHarness({ ...options, operations: operationStore() });
  let id = 900;
  h.live.dismiss = ({ track_ids }) => {
    h.live.rows = h.live.rows.filter((row) => !track_ids.includes(row.id));
    return json({
      success: true,
      operation_id: ++id,
      operation: {
        id, kind: "pending_dismiss", state: "succeeded", targets: ["target"],
        started_at: null, completed_at: null, progress: {},
        result: {
          success: true, database_status: "complete", source_status: "complete",
          dismissed_ids: track_ids, dismissed_count: track_ids.length, changed_ids: track_ids,
          source_removed_count: track_ids.length, message: "Pending tracks dismissed.",
        },
        recovery: { available: false, action: null, reason: null },
      },
    }, 202, { Location: `/api/operations/${id}` });
  };
  const check = (ids) => {
    h.t.startSelection();
    ids.forEach((id) => h.t.togglePending(id));
    return h.t.reviewDismissal();
  };
  const checked = () => h.t.getSnapshot().pendingSelection?.map((row) => row.id);
  const posts = () => h.writes().map(({ init }) => JSON.parse(init.body));
  return { ...h, check, checked, posts };
}

test("dismissing checked finds sends exactly the reviewed ids, songs and collection once", async () => {
  const { c, t, check, checked, posts, writes } = await dismissalHarness();
  assert.equal(await t.stagePending([21]), true);
  const draft = c.getSnapshot().working;
  const staging = t.snapshot();
  const review = check([9, 3, 5, 21]);
  assert.deepEqual(review.rows.map((row) => row.id), [3, 5, 9]);
  assert.deepEqual(review.destination, { id: "target", name: context().playlist.name });
  assert.equal(review.collection, "Collected discoveries");
  assert.deepEqual(writes(), []);
  const results = await Promise.all([t.dismissSelection(review), t.dismissSelection(review)]);
  assert.deepEqual(results, [true, false]);
  assert.equal(await t.dismissSelection(review), false);
  assert.deepEqual(posts(), [{
    track_ids: [3, 5, 9],
    reviewed_selection: {
      track_uris: [uri(103), uri(105), uri(109)],
      collection: { id: 8, playlist_id: "collection" },
    },
  }]);
  assert.equal(t.getSnapshot().message, `Dismissed 3 finds for ${context().playlist.name}.`);
  assert.equal(t.getSnapshot().error, "");
  assert.deepEqual(checked(), []);
  assert.equal(t.visiblePending().length, 46);
  assert.equal(t.visiblePending().some((row) => [3, 5, 9, 21].includes(row.id)), false);
  assert.equal(c.getSnapshot().working, draft);
  assert.deepEqual(t.snapshot(), staging);
});

test("an Inbox, link or check change after the review refuses the whole dismissal", async () => {
  for (const [change, kept] of [
    [async ({ t, live }) => { live.rows = live.rows.filter((row) => row.id !== 3); await t.loadPending(); }, [5, 9]],
    [async ({ t, live }) => { live.rows.find((row) => row.id === 9).track_uri = uri(901); await t.loadPending(); }, [3, 5]],
    [async ({ t, live }) => { live.link = { ...live.link, raid_playlist_id: "other" }; await t.loadStatus(); }, [3, 5, 9]],
    [async ({ t }) => { t.togglePending(11); }, [3, 5, 9, 11]],
  ]) {
    const h = await dismissalHarness();
    const review = h.check([3, 5, 9]);
    await change(h);
    const before = h.checked();
    assert.equal(await h.t.dismissSelection(review), false, String(change));
    assert.deepEqual(h.writes(), [], String(change));
    assert.match(h.t.getSnapshot().error, /review/i);
    assert.deepEqual(h.checked(), before);
    assert.ok(before.every((id) => kept.includes(id)));
  }
});

test("a server refusal dismisses nothing, rereads the Inbox and keeps the remaining checks", async () => {
  const { t, live, check, checked, writes } = await dismissalHarness();
  const review = check([3, 5, 9]);
  live.dismiss = () => {
    live.rows = live.rows.filter((row) => row.id !== 5);
    return json({
      success: false, category: "error", error_code: "selection_changed", retryable: false,
      message: "The selected inbox tracks changed. Review the captured selection.",
    }, 409);
  };
  assert.equal(await t.dismissSelection(review), false);
  assert.equal(writes().length, 1);
  assert.deepEqual(checked(), [3, 9]);
  assert.match(t.getSnapshot().error, /^Nothing was dismissed\. Pending finds changed: #5\./);
  assert.equal(t.getSnapshot().message, "");
});

test("a busy playlist says nothing was dismissed and what to do next", async () => {
  const { t, live, check, checked, writes } = await dismissalHarness();
  const review = check([3, 5, 9]);
  live.dismiss = () => json({
    success: false, category: "error", error_code: "playlist_busy", retryable: true, operation_id: 77,
    message: "An operation is using this playlist. Try again.",
  }, 409);
  assert.equal(await t.dismissSelection(review), false);
  assert.equal(writes().length, 1);
  assert.equal(t.getSnapshot().actions[0].blockingOperationId, 77);
  assert.equal(t.getSnapshot().error, "Nothing was dismissed. An operation is using this playlist. Try again. " +
    "Reload this page to choose the finds again.");
  assert.equal(t.getSnapshot().message, "");
  assert.deepEqual(checked(), []);
});

test("a later batch the server refuses reports how many finds were dismissed", async () => {
  for (const [answer, error, kept] of [
    [{ error_code: "selection_changed", message: "The selected inbox tracks changed." },
      /^Dismissed 200 of 201 finds\. The rest were not dismissed\. The selected inbox tracks changed\.$/, [201]],
    [{ error_code: "playlist_busy", operation_id: 77, message: "An operation is using this playlist. Try again." },
      /^Dismissed 200 of 201 finds\. The rest were not dismissed\. An operation is using this playlist\./, []],
  ]) {
    const { t, live, check, checked, posts } = await dismissalHarness();
    live.rows = Array.from({ length: 201 }, (_, i) => ({ ...pending(i + 1), track_uri: uri(i + 101) }));
    await t.loadPending();
    const accept = live.dismiss;
    live.dismiss = (body) => body.track_ids.length === 200 ? accept(body)
      : json({ success: false, category: "error", retryable: false, ...answer }, 409);
    assert.equal(await t.dismissSelection(check(live.rows.map((row) => row.id))), false);
    assert.equal(posts().length, 2);
    assert.match(t.getSnapshot().error, error);
    assert.equal(t.getSnapshot().message, "");
    assert.deepEqual(checked(), kept);
  }
});

test("an unknown dismissal outcome holds the finds, drops their checks and is never repeated", async () => {
  const { t, live, check, checked, writes } = await dismissalHarness();
  const review = check([3, 5, 9]);
  live.dismiss = () => Promise.reject(Error("lost"));
  assert.equal(await t.dismissSelection(review), false);
  assert.equal(t.getSnapshot().actions[0].phase, "unknown");
  assert.equal(writes().length, 1);
  assert.deepEqual(checked(), []);
  assert.equal(t.getSnapshot().message, "");
  assert.equal(t.visiblePending().some((row) => [3, 5, 9].includes(row.id)), false);
});

test("more than 200 checked finds are sent as reviewed batches of at most 200", async () => {
  const { t, live, check, posts } = await dismissalHarness();
  live.rows = Array.from({ length: 201 }, (_, i) => ({ ...pending(i + 1), track_uri: uri(i + 101) }));
  await t.loadPending();
  const ids = live.rows.map((row) => row.id);
  assert.equal(await t.dismissSelection(check(ids)), true);
  assert.deepEqual(posts().map((body) => body.track_ids.length), [200, 1]);
  assert.deepEqual(posts()[1].reviewed_selection.track_uris, [uri(301)]);
});

test("inspected repeat removal stages just that copy, independent of checked songs", async () => {
  for (const checked of [false, true]) {
    const { c, t, calls } = await harness();
    await t.initialize();
    if (checked) assert.equal(await t.stagePending([7]), true);
    const staged = t.snapshot();
    const [, other, last] = c.getSnapshot().working;
    if (checked) c.beginSelection(other.key);
    const before = c.getSnapshot();
    assert.equal(await c.removeSelection(async choice => {
      assert.equal(choice.resetDates, before.working.length - 1);
      assert.deepEqual(choice.released, []);
      assert.deepEqual(choice.archiveKeys, [last.key]);
      return "archive";
    }, undefined, last.key), true);
    const kept = before.working.filter(row => row !== last);
    assert.deepEqual(c.getSnapshot().working, kept);
    assert.deepEqual(c.getSnapshot().selection, before.selection);
    assert.deepEqual(t.getSnapshot().archiveQueue, [last.uri]);
    assert.equal(c.undoOrder(), true);
    assert.deepEqual(c.getSnapshot().working, before.working);
    assert.deepEqual(t.snapshot(), staged);
    assert.equal(c.redoOrder(), true);
    assert.deepEqual(c.getSnapshot().working, kept);
    assert.deepEqual(t.getSnapshot().stagedPending.map(find => find.id), checked ? [7] : []);
    assert.deepEqual(t.getSnapshot().archiveQueue, [last.uri]);
    assert.ok(calls.every(({ init }) => init.method === "GET"));
  }
});

test("a new snapshot or hold invalidates the inspected removal without staging anything", async () => {
  const { c, t } = await harness(path => path === "/api/workshop/target"
    ? json({ ...context(), snapshot_id: "old" }) : null);
  await t.initialize();
  const { working, baseline } = c.getSnapshot();
  await assert.rejects(c.removeSelection(async () => {
    c.invalidateBaselineSnapshot(baseline);
    return "archive";
  }, undefined, working[2].key), /changed/);
  c.setLocks({ [working[1].key]: true });
  await assert.rejects(c.removeSelection(() => assert.fail(), undefined, working[0].key), /held/);
  assert.deepEqual(c.getSnapshot().working, working);
  assert.deepEqual(t.snapshot(), []);
  assert.equal(c.canUndoOrder(), false);
});

test("group removal stages exact copies in draft order as one undoable Archive edit", async () => {
  const h = await harness();
  await h.t.initialize();
  const { working: rows } = h.c.getSnapshot();
  h.c.beginSelection(rows[2].key);
  h.c.toggleTrack(rows[1].key);
  const before = h.c.getSnapshot();
  assert.equal(await h.c.removeSelection(async () => null), false);
  assert.equal(h.c.getSnapshot(), before);
  assert.equal(await h.c.removeSelection(async choice => {
    assert.deepEqual(choice.archiveKeys, [rows[1].key, rows[2].key]);
    assert.equal(choice.automatic, true);
    return "archive";
  }), true);
  assert.deepEqual(h.c.getSnapshot().working, [rows[0]]);
  assert.equal(h.c.getSnapshot().selection, null);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, [uri(2), uri(1)]);
  assert.equal(h.c.undoOrder(), true);
  assert.deepEqual(h.c.getSnapshot().working, rows);
  assert.deepEqual(h.c.getSnapshot().selection.keys, before.selection.keys);
  assert.deepEqual(h.t.snapshot(), []);
  assert.equal(h.c.redoOrder(), true);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, [uri(2), uri(1)]);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("group removal refuses changed checks, relinking and attempts to skip automatic Archive", async () => {
  let linked = true;
  const h = await harness(path => path.endsWith("/pair") && !linked ? unlinked() : null);
  await h.t.initialize();
  const { working: rows } = h.c.getSnapshot();
  h.c.beginSelection(rows[0].key);
  h.c.toggleTrack(rows[1].key);
  await assert.rejects(h.c.removeSelection(async () => "remove"), /choice/);
  await assert.rejects(h.c.removeSelection(async () => {
    h.c.toggleTrack(rows[1].key);
    return "archive";
  }), /selection/);
  await assert.rejects(h.c.removeSelection(async () => {
    linked = false;
    return "archive";
  }), /Archive.*changed/);
  assert.deepEqual(h.c.getSnapshot().working, rows);
  assert.deepEqual(h.t.snapshot(), []);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("group removal releases Inbox links and restores them with the exact copies on Undo", async () => {
  const h = await harness(path => path.endsWith("/pair")
    ? json({ success: true, paired: true, pair: { ...pair, auto_archive_on_remove: false } })
    : null);
  await h.t.initialize();
  assert.equal(await h.t.stagePending([7]), true);
  const rows = h.c.getSnapshot().working;
  const staging = h.t.snapshot();
  h.c.beginSelection(rows.at(-1).key);
  h.c.toggleTrack(rows[1].key);
  assert.equal(await h.c.removeSelection(async choice => {
    assert.equal(choice.automatic, false);
    assert.deepEqual(choice.released, [7]);
    assert.deepEqual(choice.archiveKeys, [rows[1].key]);
    return "remove";
  }), true);
  assert.deepEqual(h.t.snapshot(), []);
  assert.equal(h.c.undoOrder(), true);
  assert.deepEqual(h.c.getSnapshot().working, rows);
  assert.deepEqual(h.t.snapshot(), staging);
  assert.ok(h.calls.every(({ init }) => init.method === "GET"));
});

test("a missing Inbox find cannot trap unrelated tracks in an irreversible group removal", async () => {
  const { c, t, pick, live, writes } = await selectionHarness();
  assert.equal(await t.confirmSelection(pick([3])), true);
  live.rows = live.rows.filter(row => row.id !== 3);
  await t.loadPending();
  const rows = c.getSnapshot().working;
  c.beginSelection(rows.at(-1).key);
  c.toggleTrack(rows[0].key);
  await assert.rejects(c.removeSelection(() => assert.fail("no confirmation")), /#3.*missing or changed/);
  assert.equal(c.getSnapshot().working, rows);
  assert.deepEqual(t.getSnapshot().missingPending, [3]);
  assert.deepEqual(writes(), []);
});

test("group removal reviews lost Inbox additions and rechecks the finds before applying", async () => {
  const h = await harness(path => {
    if (path.endsWith("/pending-raids"))
      return json({ success: true, tracks: [pending(7), pending(8)] });
    if (path.includes("/source-context?"))
      return json({ success: true, target: context().playlist, raid: null, archive: null });
  });
  await h.t.initialize();
  assert.equal(await h.t.stagePending([8, 7]), true);
  const original = h.c.getSnapshot().working.at(-1);
  assert.equal(h.c.appendTracks([track(3)], { mode: "append", origin: "test" }), true);
  const rows = h.c.getSnapshot().working;
  const staging = h.t.snapshot();
  h.c.beginSelection(original.key);
  h.c.toggleTrack(rows[0].key);
  await assert.rejects(h.c.removeSelection(async choice => {
    assert.deepEqual(choice.released, []);
    assert.deepEqual(choice.noLongerAdded, [7]);
    await h.t.loadPending();
    return "archive";
  }), /Inbox changed/);
  assert.deepEqual(h.c.getSnapshot().working, rows);
  assert.deepEqual(h.t.snapshot(), staging);
  assert.equal(await h.c.removeSelection(async choice => {
    assert.deepEqual(choice.noLongerAdded, [7]);
    return "archive";
  }), true);
  assert.deepEqual(h.t.getSnapshot().stagedPending, [
    { id: 7, track_uri: uri(3) }, { id: 8, track_uri: uri(3) },
  ]);
  assert.equal(h.c.undoOrder(), true);
  assert.deepEqual(h.c.getSnapshot().working, rows);
  assert.deepEqual(h.t.snapshot(), staging);
});
