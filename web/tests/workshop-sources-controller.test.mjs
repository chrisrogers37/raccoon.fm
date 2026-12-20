import { test } from "node:test";
import assert from "node:assert/strict";
import { createApiClient } from "../src/api/client.ts";
import { createSessionStore } from "../src/auth/session-store.ts";
import { createWorkshopController } from "../src/pages/workshop/core/controller.ts";
import { createSourcesController } from "../src/pages/workshop/sources/controller.ts";
import { describePendingDraft } from "../src/pages/workshop/sources/model.ts";
import { context, signed, json, operation, track, uri } from "./workshop-data.mjs";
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
  let actor = "alice";
  const session = createSessionStore(async () => signed(actor));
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
  assert.equal(h.t.stagePending([7]), true);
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
  assert.equal(h.t.stagePending([7, 8]), false);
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
  assert.equal(h.t.stagePending([8, 7, 8]), true);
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
    assert.equal(h.t.stagePending([7, 8]), true);
    assert.equal(h.t.stagePending([13, 12, 11, 10, 9]), true);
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
  assert.equal(h.t.stagePending([8, 7]), true);
  const original = h.c.getSnapshot().working.at(-1);
  assert.deepEqual(h.t.getSnapshot().stagedPending, [
    { id: 7, track_uri: uri(3), draft_occurrence_key: original.key },
    { id: 8, track_uri: uri(3) },
  ]);
  const initial = "2 finds reviewed · 1 song added to draft · 1 already present";
  assert.equal(describePendingDraft(h.t.getSnapshot().stagedPending, h.c.getSnapshot().working), initial);

  assert.equal(h.c.appendTracks([track(3)], { mode: "append", origin: "test" }), true);
  const other = h.c.getSnapshot().working.at(-1);
  assert.equal(h.c.removeOccurrence(original.key), true);
  assert.equal(h.c.getSnapshot().working.at(-1).key, other.key);
  const review = await h.c.prepareReview();
  assert.deepEqual(review.sourceReview.tasks[0].body.track_ids, [7, 8]);
  assert.equal(
    describePendingDraft(review.staging[0].pending_rows, review.desired),
    "2 finds reviewed · 0 songs added to draft · 2 already present",
  );

  assert.equal(h.c.undoOrder(), true);
  assert.equal(describePendingDraft(h.t.getSnapshot().stagedPending, h.c.getSnapshot().working), initial);
  assert.equal(h.c.reviewIsCurrent(), false);
  assert.equal(h.calls.filter(({ init }) => init.method === "POST").length, 0);
});

test("a later draft order cannot turn a missing staged song into an already-present one", async () => {
  const h = await harness((path) => path.includes("/source-context?")
    ? json({ success: true, target: context().playlist, raid: null, archive: null })
    : null);
  await h.t.initialize();
  assert.equal(h.t.stagePending([7]), true);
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
  assert.equal(h.t.stagePending([7]), true);
  assert.equal(h.c.moveOccurrence(h.c.getSnapshot().working[1].key, 1), true);
  const draft = h.c.getSnapshot().working;
  const staging = h.t.snapshot();

  const delayed = Promise.withResolvers();
  respond = () => delayed.promise;
  const handoff = h.t.initialize({ inboxHandoff: true });
  await tick();
  assert.deepEqual(h.t.visiblePending(), []);
  assert.equal(h.t.stagePending([8]), false);

  delayed.resolve(json({ success: true, tracks: [pending(7), { ...pending(9), track_uri: uri(5) }] }));
  await handoff;
  assert.deepEqual(h.t.visiblePending().map((row) => row.id), [9]);
  assert.equal(h.t.stagePending([7]), false);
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
  assert.equal(h.t.stagePending([7]), true);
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
test("dismissal cannot stage rows while an unknown admission is retained; no automatic replay", async () => {
  const h = await harness((path) =>
    path.endsWith("/dismiss") ? Promise.reject(Error("lost")) : null,
  );
  await h.t.initialize();
  await h.t.loadPending();
  await h.t.dismiss([7]);
  assert.equal(h.t.getSnapshot().actions[0].phase, "unknown");
  assert.equal(h.t.stagePending([7]), false);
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
    (path) =>
      path.endsWith("/finalize")
        ? json({ success: true, operation_id: 501, operation: op }, 202, {
            Location: "/api/operations/501",
          })
        : null,
    store,
  );
  await h.t.initialize();
  h.t.stagePending([7]);
  const staging = h.t.snapshot(),
    desired = h.c.getSnapshot().working.map((x) => x.uri);
  const sourceReview = await h.t.prepareReview({
    staging,
    desired,
    sourceContext: {
      target: { id: "target", name: "Target" },
      raid: null,
      archive: null,
    },
  });
  h.t.targetConfirmed({
    operationId: 2001,
    sourceReview,
    staging,
    savedTrackUris: desired,
  });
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
  assert.equal(h.t.stagePending([7]), false);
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
  assert.equal(h.t.stageArchive(true), false);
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
test("manual removal during a staged archive relink keeps every removed saved copy on the original unresolved staging", async () => {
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
  h.t.stageArchive(true);
  archiveId = "replacement";
  await h.t.loadPair();
  h.c.removeOccurrence(h.c.getSnapshot().working[0].key);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, [uri(1)]);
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
    (path) =>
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
  h.t.stageArchive(true);
  const staging = h.t.snapshot(),
    desired = h.c.getSnapshot().working.map((x) => x.uri),
    sourceReview = await h.t.prepareReview({
      staging,
      desired,
      sourceContext: {
        target: { id: "target", name: "Target" },
        raid: null,
        archive: {
          id: "archive",
          name: "Archive",
          snapshot_id: "archive-1",
          baseline_track_uris: [uri(6)],
        },
      },
    });
  h.t.targetConfirmed({
    operationId: 123,
    sourceReview,
    staging,
    savedTrackUris: desired,
  });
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
    await assert.rejects(h.c.prepareReview(), /retained source work/);
    assert.deepEqual(h.c.getSnapshot().working.map((row) => row.uri), h.draft);
    assert.equal(h.calls.filter((call) => call.path.endsWith("/raid-now")).length, 1);
    assert.equal(h.calls.filter((call) => call.path.includes("/source-context?")).length, 0);
  });
}

test("undo removal restores the exact duplicate and cancels just its auto-archive step", async () => {
  const h = await harness();
  await h.t.initialize();
  const before = h.c.getSnapshot().working;
  h.c.removeOccurrence(before[2].key);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, [uri(1)]);
  h.c.undoOrder();
  assert.deepEqual(h.c.getSnapshot().working, before);
  assert.deepEqual(h.t.getSnapshot().archiveQueue, []);
  assert.equal(h.c.hasRetainedWork(), false);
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
  h.c.removeOccurrence(h.c.getSnapshot().working[0].key);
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
