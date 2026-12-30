import { test } from "node:test";
import assert from "node:assert/strict";
import { createApiClient } from "../src/api/client.ts";
import { createSessionStore } from "../src/auth/session-store.ts";
import {
  uri,
  track,
  context,
  signed,
  operation,
  json,
} from "./workshop-data.mjs";
async function harness(handler = () => null, checkpoint = false) {
  const calls = [];
  let actor = "alice";
  const api = createApiClient({
    getCsrfToken: () => "csrf",
    transport: async (path, init) => {
      calls.push({ path, init });
      return (
        (await handler(path, init)) ??
        json(
          path === "/api/workshop/target"
            ? context()
            : path.includes("source-context")
              ? {
                  success: true,
                  target: { id: "target", name: "Evening Collection" },
                  raid: null,
                  archive: null,
                }
              : { success: true, sessions: [] },
        )
      );
    },
  });
  const session = createSessionStore(async () => {
    const value = signed(actor);
    if (checkpoint) value.setup.spotify_grant_scope = "a".repeat(64);
    return value;
  });
  await session.load();
  const listeners = new Set();
  let snap = new Map();
  const operations = {
    subscribe: (fn) => (listeners.add(fn), () => listeners.delete(fn)),
    getSnapshot: () => snap,
    accept: (op) => {
      snap = new Map(snap).set(op.id, {
        id: op.id,
        operation: op,
        observation: "watching",
        error: null,
      });
      listeners.forEach((fn) => fn());
    },
    observe: () => {},
  };
  const { createWorkshopController } =
    await import("../src/pages/workshop/core/controller.ts");
  const c = createWorkshopController(api, session, "alice", "target", {
    operations,
    key: () => "frozen-key", checkpoint,
  });
  await c.load();
  return {
    c,
    calls,
    session,
    changeActor: async (v) => {
      actor = v;
      await session.refresh();
    },
    finish: (op) => {
      snap = new Map(snap).set(op.id, {
        id: op.id,
        operation: op,
        observation: "settled",
        error: null,
      });
      listeners.forEach((fn) => fn());
    },
  };
}
test("a busy Workshop commit stays refused without adopting the blocking operation", async () => {
  const h = await harness((path) =>
    path.endsWith("/commit")
      ? json(
          {
            success: false,
            error_code: "playlist_busy",
            message: "This playlist is busy.",
            category: "error",
            operation_id: 7777,
          },
          409,
        )
      : null,
  );
  h.c.removeOccurrence(h.c.getSnapshot().working[1].key);
  await h.c.submitReviewed((await h.c.prepareReview()).id);
  assert.equal(h.c.getSnapshot().receipt.status, "refused");
  assert.equal(h.c.getSnapshot().receipt.operationId, null);
  assert.equal(h.c.getSnapshot().receipt.busyId, 7777);
  h.finish({
    ...operation(7777, "succeeded", {
      success: true,
      target_status: "saved",
      saved_track_uris: [uri(1), uri(1)],
      message: "Another request saved its playlist.",
    }),
    kind: "shuffle",
  });
  const receipt = h.c.getSnapshot().receipt;
  assert.equal(receipt.status, "refused");
  assert.equal(receipt.operationId, null);
  assert.equal(receipt.operation, null);
  assert.equal(receipt.result, null);
  assert.deepEqual(
    h.c.getSnapshot().baseline.map((row) => row.uri),
    [uri(1), uri(2), uri(1)],
  );
  assert.equal(h.c.hasDraft(), true);
});
test("Workshop operation observations must match the reviewed kind and target", async () => {
  for (const mismatch of [
    { kind: "shuffle" },
    { targets: ["another-playlist"] },
  ]) {
    const h = await harness((path) =>
      path.endsWith("/commit")
        ? json(
            { success: true, operation_id: 2001, operation: operation() },
            202,
          )
        : null,
    );
    h.c.removeOccurrence(h.c.getSnapshot().working[1].key);
    await h.c.submitReviewed((await h.c.prepareReview()).id);
    h.finish({
      ...operation(2001, "succeeded", {
        success: true,
        target_status: "saved",
        saved_track_uris: [uri(1), uri(1)],
        message: "A mismatched operation succeeded.",
      }),
      ...mismatch,
    });
    assert.equal(h.c.getSnapshot().receipt.operation.kind, "workshop_commit");
    assert.equal(h.c.getSnapshot().receipt.operation.state, "queued");
    assert.equal(h.c.getSnapshot().receipt.result, null);
    assert.deepEqual(
      h.c.getSnapshot().baseline.map((row) => row.uri),
      [uri(1), uri(2), uri(1)],
    );
    assert.equal(h.c.hasDraft(), true);
  }
});
test("locks block moving held rows/landing on held positions but removal remains allowed", async () => {
  const { c } = await harness();
  const rows = c.getSnapshot().working;
  c.setLocks({ [rows[1].key]: true });
  assert.equal(c.moveOccurrence(rows[0].key, 2), false);
  assert.equal(c.moveOccurrence(rows[1].key, 3), false);
  assert.equal(c.removeOccurrence(rows[1].key), true);
  assert.deepEqual(
    c.getSnapshot().working.map((o) => o.uri),
    [uri(1), uri(1)],
  );
});
test("stale previews and reviews cannot overwrite a newer draft or lock configuration", async () => {
  let release;
  const h = await harness((path) =>
    path.includes("source-context") ? new Promise((r) => (release = r)) : null,
  );
  const { c } = h;
  const input = c.getPreviewInput();
  c.moveOccurrence(c.getSnapshot().working[0].key, 3);
  assert.equal(c.applyPreview(input, [uri(1), uri(1), uri(2)]), false);
  const preparation = c.prepareReview();
  c.removeOccurrence(c.getSnapshot().working[0].key);
  release(
    json({
      success: true,
      target: { id: "target", name: "Evening Collection" },
      raid: null,
      archive: null,
    }),
  );
  await assert.rejects(preparation, /changed/i);
  assert.equal(c.getSnapshot().review, null);
});
test("review is deeply frozen; duplicate activation dispatches one exact queued body", async () => {
  let release;
  const { c, calls } = await harness((path) =>
    path.endsWith("/commit") ? new Promise((r) => (release = r)) : null,
  );
  c.moveOccurrence(c.getSnapshot().working[0].key, 3);
  const review = await c.prepareReview();
  assert.ok(Object.isFrozen(review.body.track_uris));
  const first = c.submitReviewed(review.id);
  await c.submitReviewed(review.id);
  assert.equal(calls.filter((r) => r.path.endsWith("/commit")).length, 1);
  release(
    json({ success: true, operation_id: 2001, operation: operation() }, 202),
  );
  await first;
  assert.equal(c.getSnapshot().receipt.operationId, 2001);
  assert.deepEqual(
    JSON.parse(calls.find((r) => r.path.endsWith("/commit")).init.body),
    {
      baseline_track_uris: [uri(1), uri(2), uri(1)],
      track_uris: [uri(2), uri(1), uri(1)],
      sources: [1, 2, 0],
      baseline_added_at: ["first", "2026-01-01T00:00:00Z", "second"],
      reviewed_mode: "move",
    },
  );
});
test("review explains why the same song needs two saves and retains the draft", async () => {
  const { c, calls } = await harness((path) =>
    path === "/api/workshop/target"
      ? json({ ...context(), tracks: [track(1)], snapshot_id: "first-version" })
      : null,
  );
  c.removeOccurrence(c.getSnapshot().working[0].key);
  c.appendTracks([track(1)], { mode: "append", origin: "catalog" });
  const review = await c.prepareReview();
  assert.equal(review.preflight.error, "same_uri_replacement");
  assert.match(review.preflight.message, /save the removal before adding it again/);
  assert.equal(await c.submitReviewed(review.id), false);
  assert.equal(c.hasDraft(), true);
  assert.equal(calls.some((call) => call.path.endsWith("/commit")), false);
});
test("lost admission retains same frozen key/body, read match does not settle it, actor change forbids retry", async () => {
  let attempt = 0;
  const { c, calls, changeActor } = await harness((path) =>
    path.endsWith("/commit")
      ? ++attempt === 1
        ? Promise.reject(Error("connection lost"))
        : json(
            { success: true, operation_id: 2001, operation: operation() },
            202,
          )
      : path.endsWith("current-state")
        ? json({
            success: true,
            representable: true,
            current_track_uris: [uri(2), uri(1), uri(1)],
            current_tracks: [track(2), track(1), track(1)],
            loaded_at: "2026-01-01Z",
          })
        : null,
  );
  c.moveOccurrence(c.getSnapshot().working[0].key, 3);
  await c.submitReviewed((await c.prepareReview()).id);
  assert.equal(c.getSnapshot().receipt.status, "unknown");
  await c.checkCurrent();
  assert.equal(c.adoptCurrent(c.getSnapshot().observation.id), false);
  assert.equal(await c.retryExactRequest(), false);
  const sent = calls.filter((r) => r.path.endsWith("/commit"));
  assert.equal(sent.length, 1);
  assert.equal(sent[0].init.headers.get("Idempotency-Key"), "frozen-key");
  await changeActor("bob");
  assert.equal(await c.retryExactRequest(), false);
  assert.equal(await c.checkSaveStatus(c.getSnapshot().receipt.review.id, new AbortController().signal), null);
  assert.equal(c.permission("save").allowed, false);
});
test("verified target plus failed history preserves rich facts and blocks new writes", async () => {
  const h = await harness((path) =>
    path.endsWith("/commit")
      ? json({ success: true, operation_id: 2001, operation: operation() }, 202)
      : null,
  );
  const { c } = h;
  c.removeOccurrence(c.getSnapshot().working[1].key);
  await c.submitReviewed((await c.prepareReview()).id);
  h.finish(
    operation(2001, "needs_attention", {
      success: false,
      target_status: "saved",
      saved_track_uris: [uri(1), uri(1)],
      message: "History confirmation failed",
      confirmed_batches: 1,
      total_batches: 1,
      bookkeeping: { history: "failed" },
    }),
  );
  assert.equal(c.getSnapshot().receipt.result.target_status, "saved");
  assert.equal(
    c.getSnapshot().receipt.result.facts.bookkeeping.history,
    "failed",
  );
  assert.equal(c.permission("save").allowed, false);
  assert.equal(c.getSnapshot().baseline.length, 3);
});
test("failed second inspection clears prior adoption; discard preserves the draft during an unknown save", async () => {
  let reads = 0;
  const { c } = await harness((path) =>
    path.endsWith("current-state")
      ? ++reads === 1
        ? json({
            success: true,
            representable: true,
            current_track_uris: [],
            current_tracks: [],
            loaded_at: "now",
          })
        : json(
            {
              success: false,
              error_code: "read_failed",
              message: "Unavailable",
              category: "error",
            },
            503,
          )
      : path.endsWith("/commit")
        ? Promise.reject(Error("lost"))
        : null,
  );
  c.removeOccurrence(c.getSnapshot().working[0].key);
  await c.checkCurrent();
  assert.ok(c.getSnapshot().observation);
  await c.checkCurrent();
  assert.equal(c.getSnapshot().observation, null);
  await c.submitReviewed((await c.prepareReview()).id);
  assert.equal(c.discardLocal(), false);
  assert.equal(c.getSnapshot().working.length, 2);
  assert.equal(c.getSnapshot().receipt.status, "unknown");
});
test("source-only staging is dirty and cannot be declared saved by a target-only commit", async () => {
  const { c, calls } = await harness();
  let staged = [
    {
      kind: "archive_append",
      source_playlist_id: "archive",
      track_uris: [uri(1)],
      baseline_track_uris: [],
    },
  ];
  let invalidate;
  const off = c.registerSourceCoordinator({
    snapshot: () => staged,
    discard: () => {
      staged = [];
    },
    subscribe: (fn) => ((invalidate = fn), () => {}),
  });
  assert.equal(c.hasDraft(), true);
  await assert.rejects(c.prepareReview(), /source/i);
  assert.equal(calls.filter((r) => r.path.endsWith("/commit")).length, 0);
  c.discardLocal();
  assert.equal(c.hasDraft(), false);
  off();
});
test("a lost named draft response is reconciled by the durable write receipt", async () => {
  let saved = null,
    applied = null,
    posts = 0;
  const { c } = await harness((path, init) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), snapshot_id: "certified-v1" });
    if (path.endsWith("/sessions") && init.method === "POST") {
      posts++;
      const body = JSON.parse(init.body);
      saved = {
        id: 17,
        revision: crypto.randomUUID(),
        playlist_id: "target",
        ...body,
        track_count: body.track_uris.length,
        created_at: null,
        updated_at: null,
      };
      throw Error("lost reply");
    }
    if (path.includes("/sessions") && init.method === "GET")
      return json({ success: true, sessions: [saved], applied_write_id: applied });
    return null;
  });
  assert.equal(await c.saveDraft("Evening"), false);
  assert.equal(c.getSnapshot().draftsUnknown, true);
  assert.equal(await c.saveDraft("Another"), false);
  assert.equal(posts, 1);
  await c.loadDrafts();
  assert.equal(c.getSnapshot().draftsUnknown, true, "the receipt proves the request");
  const writeId = saved.draft_write_id;
  saved.draft_write_id = crypto.randomUUID(); // A second writer already changed the draft.
  applied = writeId;
  await c.loadDrafts();
  assert.equal(c.getSnapshot().draftsUnknown, false);
  assert.equal(c.getSnapshot().drafts[0].id, 17);
  assert.equal(posts, 1);
});
test("a named draft that never arrives can be retried exactly and leaves other drafts readable", async () => {
  const posts = [],
    another = {
      id: 13,
      revision: crypto.randomUUID(),
      playlist_id: "target",
      session_name: "Earlier",
      track_uris: [uri(2)],
      track_count: 1,
      created_at: null,
      updated_at: null,
    };
  const { c } = await harness((path, init) => {
    if (path === "/api/workshop/target")
      return json({ ...context(), snapshot_id: "certified-v1" });
    if (path.endsWith("/sessions") && init.method === "POST") {
      posts.push(init.body);
      if (posts.length === 1) throw Error("the request never arrived");
      const body = JSON.parse(init.body);
      return json({
        success: true,
        draft_write_id: body.draft_write_id,
        session: {
          ...another, ...body, id: 14, revision: crypto.randomUUID(), track_count: body.track_uris.length,
        },
      });
    }
    if (path.endsWith("/sessions/13")) return json({ success: true, session: another });
    if (path.includes("/sessions") && init.method === "GET")
      return json({ success: true, sessions: [another], applied_write_id: null });
    return null;
  });
  assert.equal(await c.saveDraft("Interrupted"), false);
  await c.loadDrafts();
  assert.equal(c.getSnapshot().draftsUnknown, true);
  assert.equal(await c.loadNamedDraft(another.id, true), true);
  assert.deepEqual(c.getSnapshot().working.map((row) => row.uri), [uri(2)]);
  assert.equal(await c.retryDraftWrite(), true);
  assert.equal(posts.length, 2);
  assert.equal(posts[0], posts[1]);
  assert.equal(c.getSnapshot().draftsUnknown, false);
  assert.equal(c.getSnapshot().drafts.find((draft) => draft.id === 14).track_count, 3);
  assert.deepEqual(c.getSnapshot().working.map((row) => row.uri), [uri(2)]);
});
test("snapshot restore shares frozen queue while refusing an independent dirty draft", async () => {
  const review = {
    version: 1,
    kind: "snapshot_restore",
    label: "Restore saved snapshot now",
    target: { id: "target", name: "Evening Collection" },
    snapshot: { id: 3, created_at: "2026-01-01Z" },
    resources: [
      {
        resource: "target",
        resource_name: "Evening Collection",
        role: "target",
        domain: "spotify",
        access: "write",
        mutation_type: "track_membership",
        field: null,
      },
    ],
    steps: [],
    required_bookkeeping: ["session_history"],
    review_binding: {
      version: 1,
      scope: "a".repeat(64),
      before_order: "b".repeat(64),
      history: null,
    },
    current: {
      track_count: 3,
      track_uris: [uri(1), uri(2), uri(1)],
      loaded_at: "now",
    },
    action: {
      snapshot_id: 3,
      desired_track_uris: [uri(2)],
      summary: { added_count: 0, removed_count: 2, order_changed: false },
    },
  };
  const { c, calls, finish } = await harness((path) =>
    path.endsWith("/restore-context")
      ? json({ success: true, context: review })
      : path.endsWith("/restore")
        ? json(
            {
              success: true,
              operation_id: 2001,
              operation: { ...operation(), kind: "snapshot_restore" },
            },
            202,
          )
        : null,
  );
  c.removeOccurrence(c.getSnapshot().working[0].key);
  await assert.rejects(c.prepareSnapshotRestore(3), /independent local draft/i);
  c.discardLocal();
  const r = await c.prepareSnapshotRestore(3);
  await c.submitReviewed(r.id);
  const sent = calls.find((c) => c.path.endsWith("/restore"));
  assert.deepEqual(JSON.parse(sent.init.body), {
    reviewed_scope: "a".repeat(64),
    reviewed_before_order: "b".repeat(64),
  });
  assert.equal(c.getSnapshot().receipt.operationId, 2001);
  assert.equal(c.permission("snapshot-delete", "3").allowed, true);
  for (const phase of ["queued", "running", "needs_attention"]) {
    if (phase !== "queued")
      finish({ ...operation(2001, phase), kind: "snapshot_restore" });
    assert.equal(c.getSnapshot().receipt.operation.state, phase);
    assert.equal(c.permission("snapshot-read").allowed, true);
    assert.equal(c.permission("snapshot-create").allowed, false);
    assert.equal(c.permission("snapshot-delete", "4").allowed, false);
    assert.equal(c.permission("snapshot-delete", "3").allowed, phase === "queued");
  }
});
test("snapshot local CRUD claims stay resource scoped while Pause and unrelated routines remain available", async () => {
  const { c } = await harness();
  const release = c.claim({
    owner: "live",
    resource: "tracks:target",
    access: "write",
    reason: "Live target action in progress.",
  });
  assert.equal(c.permission("draft").allowed, false);
  assert.equal(c.permission("collect").allowed, true);
  assert.equal(c.permission("routine", "other").allowed, true);
  assert.equal(c.permission("pause").allowed, true);
  release();
  assert.equal(c.permission("draft").allowed, true);
});
test("a complete confirmed save advances this baseline only with exact desired order", async () => {
  const h = await harness((path) =>
    path === "/api/workshop/target"
      ? json({ ...context(), snapshot_id: "initial-revision" })
      : path.endsWith("/commit")
        ? json(
            { success: true, operation_id: 2001, operation: operation() },
            202,
          )
        : null,
  );
  const { c } = h;
  assert.equal(c.getSnapshot().baselineSnapshotId, "initial-revision");
  c.removeOccurrence(c.getSnapshot().working[1].key);
  await c.submitReviewed((await c.prepareReview()).id);
  h.finish(
    operation(2001, "succeeded", {
      success: true,
      target_status: "saved",
      saved_track_uris: [uri(1), uri(1)],
      message: "Saved",
      error_code: null,
      requires_refresh: false,
      retryable: false,
      confirmed_batches: 1,
      total_batches: 1,
      bookkeeping: { history: "confirmed" },
    }),
  );
  assert.deepEqual(
    c.getSnapshot().baseline.map((o) => o.uri),
    [uri(1), uri(1)],
  );
  assert.equal(c.hasDraft(), false);
  assert.equal(c.getSnapshot().baselineSnapshotId, undefined);
});
test("a save whose snapshot was not stored allows the next save", async () => {
  const h = await harness((path) =>
    path.endsWith("/commit")
      ? json({ success: true, operation_id: 2001, operation: operation() }, 202)
      : null,
  );
  const { c } = h;
  c.removeOccurrence(c.getSnapshot().working[1].key);
  await c.submitReviewed((await c.prepareReview()).id);
  assert.equal(c.permission("save").allowed, false);
  h.finish(
    operation(2001, "succeeded", {
      success: true,
      target_status: "saved",
      saved_track_uris: [uri(1), uri(1)],
      message: "Saved without a snapshot",
      confirmed_batches: 1,
      total_batches: 1,
      bookkeeping: { history: "confirmed", snapshot: "failed" },
    }),
  );
  assert.equal(c.getSnapshot().receipt.message, "Saved without a snapshot");
  c.removeOccurrence(c.getSnapshot().working[0].key);
  assert.deepEqual(c.permission("save"), { allowed: true, reason: "" });
});
test("a queued visibility change holds metadata only and never replaces an edited track draft", async () => {
  const review = {
    version: 1,
    kind: "privacy",
    label: "Make public",
    target: { id: "target", name: "Evening Collection" },
    resources: [
      {
        resource: "target",
        resource_name: "Evening Collection",
        role: "target",
        domain: "spotify",
        access: "write",
        mutation_type: "metadata",
        field: "public",
      },
    ],
    required_bookkeeping: [],
    review_binding: {
      version: 1,
      scope: "a".repeat(64),
      before_order: null,
      history: null,
    },
    current: { public: false, loaded_at: "2026-01-01T12:00:00Z" },
    action: { public: true },
  };
  const h = await harness((path) =>
    path.endsWith("live-context")
      ? json({ success: true, context: review })
      : path.endsWith("toggle-visibility")
        ? json(
            {
              success: true,
              operation_id: 2001,
              operation: { ...operation(), kind: "visibility" },
            },
            202,
          )
        : null,
  );
  const { c } = h;
  await c.submitReviewed((await c.prepareVisibility(true)).id);
  assert.equal(c.permission("metadata").allowed, false);
  assert.equal(c.permission("draft").allowed, true);
  c.removeOccurrence(c.getSnapshot().working[1].key);
  assert.equal(c.discardLocal(), true);
  assert.equal(c.getSnapshot().receipt.status, "accepted");
  c.removeOccurrence(c.getSnapshot().working[1].key);
  h.finish({
    ...operation(2001, "succeeded", { success: true, public: true }),
    kind: "visibility",
  });
  assert.equal(c.getSnapshot().context.playlist.public, true);
  assert.equal(c.getSnapshot().working.length, 2);
  assert.equal(c.getSnapshot().baseline.length, 3);
});
test("a malformed terminal success cannot unlock a fresh save or advance the baseline", async () => {
  const h = await harness((path) =>
    path.endsWith("/commit")
      ? json({ success: true, operation_id: 2001, operation: operation() }, 202)
      : null,
  );
  const { c } = h;
  c.removeOccurrence(c.getSnapshot().working[1].key);
  await c.submitReviewed((await c.prepareReview()).id);
  h.finish(
    operation(2001, "succeeded", {
      success: true,
      target_status: "saved",
      saved_track_uris: [uri(2)],
      message: "Saved",
      confirmed_batches: 1,
      total_batches: 1,
    }),
  );
  assert.equal(c.getSnapshot().baseline.length, 3);
  assert.equal(c.permission("save").allowed, false);
});
test("a saved URI order with contradictory observed tracks cannot advance the baseline", async () => {
  const h = await harness((path) =>
    path.endsWith("/commit")
      ? json({ success: true, operation_id: 2001, operation: operation() }, 202)
      : null,
  );
  const { c } = h;
  c.removeOccurrence(c.getSnapshot().working[1].key);
  await c.submitReviewed((await c.prepareReview()).id);
  h.finish(
    operation(2001, "succeeded", {
      success: true,
      target_status: "saved",
      confirmed_batches: 1,
      total_batches: 1,
      saved_track_uris: [uri(1), uri(1)],
      current_track_uris: [uri(1), uri(1)],
      current_tracks: [track(1), track(2)],
      representable: true,
      loaded_at: "2026-01-01T00:00:00Z",
    }),
  );
  assert.equal(c.getSnapshot().baseline.length, 3);
  assert.equal(c.permission("save").allowed, false);
});
test("snapshot restore adopts only verified resource order plus returned occurrence DTOs and confirmed history", async () => {
  const { verifiedRestore } =
    await import("../src/pages/workshop/core/client.ts");
  const r = {
    kind: "snapshot_restore",
    target: { id: "target" },
    desired: [{ uri: uri(2) }],
  };
  const op = operation(2001, "succeeded", {
    success: true,
    playlist: {
      id: "target",
      tracks: [(({ artist_urls, ...rest }) => rest)(track(2))],
    },
    operation: {
      kind: "snapshot_restore",
      aggregate_status: "complete",
      resources: [
        {
          resource: "target",
          status: "complete",
          current_track_uris: [uri(2)],
        },
      ],
      bookkeeping: [{ kind: "session_history", status: "complete" }],
    },
  });
  assert.deepEqual(verifiedRestore(op, r).track_uris, [uri(2)]);
  assert.equal(verifiedRestore(op, r).snapshot_id, undefined);
  op.result.snapshot_id = "restored-revision";
  assert.equal(verifiedRestore(op, r).snapshot_id, "restored-revision");
  const wrong = structuredClone(op);
  wrong.result.operation.resources[0].current_track_uris = [uri(1)];
  assert.equal(verifiedRestore(wrong, r), null);
  const noHistory = structuredClone(op);
  noHistory.result.operation.bookkeeping = [];
  assert.equal(verifiedRestore(noHistory, r), null);
});
test("saved-draft read cannot discard source staging that arrived after it began", async () => {
  let release;
  const { c } = await harness((path) =>
    path === "/api/workshop/sessions/1"
      ? new Promise((r) => (release = r))
      : null,
  );
  let invalidate,
    staged = [];
  c.registerSourceCoordinator({
    snapshot: () => staged,
    discard: () => {
      staged = [];
    },
    subscribe: (fn) => ((invalidate = fn), () => {}),
  });
  const load = c.loadNamedDraft(1, true);
  staged = [
    {
      kind: "archive_restore",
      source_playlist_id: "archive",
      track_uris: [uri(2)],
    },
  ];
  invalidate();
  release(
    json({
      success: true,
      session: {
        id: 1,
        playlist_id: "target",
        session_name: "Saved",
        revision: crypto.randomUUID(),
        track_uris: [uri(1)],
        track_count: 1,
        created_at: null,
        updated_at: null,
      },
    }),
  );
  assert.equal(await load, false);
  assert.equal(c.getSnapshot().staging.length, 1);
});
test("current and named-draft rate limits retain the full hint and do not repeat requests during it", async () => {
  const { c, calls } = await harness((path) =>
    path.endsWith("/current-state") || path.endsWith("/sessions")
      ? json(
          {
            success: false,
            error_code: "rate_limited",
            message: "Wait before trying again.",
            category: "error",
            retry_after: 30,
          },
          429,
          { "Retry-After": "60" },
        )
      : null,
  );
  await c.checkCurrent();
  assert.ok(c.getSnapshot().retryUntil >= Date.now() + 59000);
  await c.checkCurrent();
  assert.equal(
    calls.filter((x) => x.path.endsWith("/current-state")).length,
    1,
  );
  await c.saveDraft("Another");
  assert.equal(calls.filter((x) => x.path.endsWith("/sessions")).length, 0);
});
test("a server error after an unsafe admission remains unknown and cannot mint a fresh save", async () => {
  const { c } = await harness((path) =>
    path.endsWith("/commit")
      ? json(
          {
            success: false,
            error_code: "internal_error",
            message: "Reply unavailable.",
            category: "error",
          },
          500,
        )
      : null,
  );
  c.removeOccurrence(c.getSnapshot().working[0].key);
  await c.submitReviewed((await c.prepareReview()).id);
  assert.equal(c.getSnapshot().receipt.status, "unknown");
  assert.equal(c.permission("save").allowed, false);
});
test("manual moves preserve legacy source/destination lock checks and permit crossing, while preview holds every index", async () => {
  const { c } = await harness();
  c.removeOccurrence(c.getSnapshot().working[2].key);
  c.appendTracks([track(3)], { mode: "append", origin: "test" });
  const rows = c.getSnapshot().working;
  c.setLocks({ [rows[1].key]: true });
  assert.equal(c.moveOccurrence(rows[0].key, 3), true);
  assert.deepEqual(
    c.getSnapshot().working.map((r) => r.uri),
    [uri(2), uri(3), uri(1)],
  );
  const input = c.getPreviewInput();
  assert.equal(c.applyPreview(input, [uri(3), uri(2), uri(1)]), false);
});
test("a preview keeps each duplicate's own row instead of matching rows by URI", async () => {
  const { c } = await harness();
  const [a, b, d] = c.getSnapshot().working; // [A, B, A again]
  const input = c.getPreviewInput();
  assert.equal(
    c.applyPreview(input, [uri(1), uri(1), uri(2)], [2, 0, 1]),
    true,
  );
  assert.deepEqual(
    c.getSnapshot().working.map((r) => r.key),
    [d.key, a.key, b.key],
  );
});
test("a preview that moves the held copy of a duplicate onto the other copy is refused", async () => {
  const { c } = await harness();
  const [a, , d] = c.getSnapshot().working;
  c.setLocks({ [a.key]: true });
  const input = c.getPreviewInput();
  assert.deepEqual(input.locked_positions, { 0: uri(1) });
  const before = c.getSnapshot().working.map((r) => r.key);
  // The URIs satisfy the held slot, but the row there is the other copy.
  assert.equal(
    c.applyPreview(input, [uri(1), uri(2), uri(1)], [2, 1, 0]),
    false,
  );
  assert.deepEqual(
    c.getSnapshot().working.map((r) => r.key),
    before,
  );
  assert.equal(
    c.applyPreview(input, [uri(1), uri(1), uri(2)], [0, 2, 1]),
    true,
  );
  assert.equal(c.getSnapshot().working[0].key, a.key);
  assert.equal(c.getSnapshot().working[1].key, d.key);
});
test("a preview without row identity still leaves the held copy in its slot", async () => {
  const { c } = await harness();
  const [, , d] = c.getSnapshot().working;
  c.setLocks({ [d.key]: true });
  const input = c.getPreviewInput();
  assert.equal(c.applyPreview(input, [uri(2), uri(1), uri(1)]), true);
  assert.equal(c.getSnapshot().working[2].key, d.key);
});
test("a URI-only preview reserves the later pinned copy before assigning the other copy", async () => {
  const { c } = await harness();
  c.appendTracks([track(3)], { mode: "append", origin: "catalog" });
  const [free, b, held, d] = c.getSnapshot().working;
  c.setLocks({ [held.key]: true });
  const order = [b, d, held, free];
  assert.equal(
    c.applyPreview(
      c.getPreviewInput(),
      order.map((r) => r.uri),
    ),
    true,
  );
  assert.deepEqual(
    c.getSnapshot().working.map((r) => r.key),
    order.map((r) => r.key),
  );
});
test("a settled blocking ID cannot adopt another action as this refused Workshop save", async () => {
  const t = await harness((path) =>
    path.endsWith("/commit")
      ? json(
          {
            success: false,
            error_code: "conflict",
            message: "Another request owns this target",
            category: "error",
            operation_id: 9,
          },
          409,
        )
      : null,
  );
  t.c.removeOccurrence(t.c.getSnapshot().working[0].key);
  const reviewed = await t.c.prepareReview();
  await t.c.submitReviewed(reviewed.id);
  t.finish(
    operation(9, "succeeded", {
      success: true,
      target_status: "saved",
      confirmed_batches: 1,
      total_batches: 1,
      requires_refresh: false,
      retryable: false,
      saved_track_uris: reviewed.desired.map((r) => r.uri),
    }),
  );
  assert.equal(t.c.getSnapshot().baseline.length, 3);
  assert.equal(t.c.getSnapshot().receipt.status, "refused");
  assert.equal(t.c.permission("review").allowed, true);
});

test("undo and redo replay the exact move and shuffle, including identical copies", async () => {
  const { c, calls } = await harness((path) => path === "/api/workshop/target"
    ? json({ ...context(), tracks: [track(1), track(2), track(1)], snapshot_id: "same-copy" })
    : null);
  const original = c.getSnapshot().working;
  c.moveOccurrence(original[2].key, 2);
  const prior = c.getSnapshot().working;
  const input = c.getPreviewInput();
  // Only the two identical copies trade places.
  assert.equal(c.applyPreview(input, input.track_uris, [1, 0, 2]), true);
  const shuffled = c.getSnapshot().working;
  assert.deepEqual(shuffled, [original[2], original[0], original[1]]);
  assert.equal(c.getCommitPreflight().error, "indistinguishable_occurrences");
  const review = await c.prepareReview();
  assert.equal(await c.submitReviewed(review.id), false);
  const size = calls.length;
  assert.equal(c.getSnapshot().orderUndo.kind, "shuffle");
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, prior);
  assert.equal(c.getSnapshot().review, null);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.undoOrder(), false);
  assert.deepEqual(c.getSnapshot().working, original);
  assert.equal(c.hasDraft(), false);
  assert.equal(c.getSnapshot().orderRedo.kind, "move");
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, prior);
  assert.equal(c.getSnapshot().orderRedo.kind, "shuffle");
  assert.equal(c.redoOrder(), true);
  assert.equal(c.redoOrder(), false);
  assert.deepEqual(c.getSnapshot().working, shuffled);
  assert.match(c.getSnapshot().notice, /Spotify cannot verify a swap/);
  assert.equal(c.getSnapshot().revision, review.revision + 4);
  assert.equal(c.hasDraft(), true);
  assert.equal(calls.length, size);
});

test("21 moves evict only the oldest whole edit and keep 20 steps in both directions", async () => {
  const { c, calls } = await harness();
  const size = calls.length;
  const start = c.getSnapshot().revision;
  const states = [c.getSnapshot().working];
  for (let i = 1; i <= 21; i++) {
    c.moveOccurrence(c.getSnapshot().working[0].key, 3);
    states.push(c.getSnapshot().working);
  }
  for (let i = 20; i >= 1; i--) {
    assert.equal(c.undoOrder(), true);
    assert.deepEqual(c.getSnapshot().working, states[i]);
  }
  assert.equal(c.undoOrder(), false);
  assert.equal(c.hasDraft(), true);
  for (let i = 2; i <= 21; i++) {
    assert.equal(c.redoOrder(), true);
    assert.deepEqual(c.getSnapshot().working, states[i]);
  }
  assert.equal(c.redoOrder(), false);
  assert.equal(c.getSnapshot().revision, start + 61);
  assert.equal(calls.length, size);
});

test("only an applied change after undo replaces the future", async () => {
  const { c, calls } = await harness();
  const size = calls.length;
  const [a, b, twin] = c.getSnapshot().working;
  c.moveOccurrence(twin.key, 2);
  c.moveOccurrence(b.key, 1);
  c.undoOrder();
  const { working, revision } = c.getSnapshot();
  const input = c.getPreviewInput();
  assert.equal(c.moveOccurrence(a.key, 1), true);
  assert.equal(c.moveOccurrence("missing", 2), false);
  assert.equal(c.appendTracks([track(2)], { mode: "append-missing", origin: "test" }), true);
  assert.equal(c.applyPreview(input, input.track_uris, [0, 1, 2]), true);
  assert.equal(c.applyPreview(input, input.track_uris, [0, 0, 2]), false);
  assert.equal(c.applyPreview(input, [uri(2), uri(1), uri(1)]), false);
  assert.equal(c.getSnapshot().revision, revision);
  assert.deepEqual(c.getSnapshot().working, working);
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, [b, a, twin]);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.moveOccurrence(a.key, 3), true);
  assert.equal(c.redoOrder(), false);
  assert.deepEqual(c.getSnapshot().working, [twin, b, a]);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, working);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.hasDraft(), false);
  assert.equal(calls.length, size);
});
test("configuration changes invalidate a review while keeping its draft reorder undoable", async () => {
  const { c, calls } = await harness();
  const original = c.getSnapshot().working;
  c.moveOccurrence(original[2].key, 1);
  const review = await c.prepareReview();
  assert.equal(c.reviewIsCurrent(), true);

  c.configurationChanged();

  assert.equal(c.reviewIsCurrent(), false);
  assert.equal(await c.submitReviewed(review.id), false);
  assert.equal(calls.some(({ path }) => path.endsWith("/commit")), false);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, original);
});
test("a held destination and a rejected shuffle preserve redo, while a valid shuffle branches", async () => {
  const { c, calls } = await harness();
  const size = calls.length;
  const [a, held, twin] = c.getSnapshot().working;
  c.setLocks({ [held.key]: true });
  c.moveOccurrence(a.key, 3);
  c.undoOrder();
  const input = c.getPreviewInput();
  assert.equal(c.moveOccurrence(twin.key, 2), false);
  assert.equal(c.applyPreview(input, [uri(2), uri(1), uri(1)], [1, 0, 2]), false);
  assert.equal(c.getSnapshot().orderRedo.kind, "move");
  assert.equal(c.applyPreview(input, input.track_uris, [2, 1, 0]), true);
  assert.equal(c.redoOrder(), false);
  assert.deepEqual(c.getSnapshot().working, [twin, held, a]);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, [twin, held, a]);
  assert.equal(calls.length, size);
});

test("neither direction crosses a lock, staging, baseline, editor or session boundary", async () => {
  for (const mutate of [
    (c) => c.setLocks({}),
    (c) => c.discardLocal(),
    (c) => c.clearOrderUndo(),
    (c) => c.invalidateBaselineSnapshot(c.getSnapshot().baseline),
    (c) => c.replaceDraftOrder([uri(2)], { expectedRevision: c.getSnapshot().revision }),
    (_, change) => change("another"),
    (c) =>
      c.registerSourceCoordinator({
        snapshot: () => [
          {
            kind: "raid_promotion",
            source_playlist_id: null,
            pending_rows: [{ id: 91, track_uri: uri(1) }],
          },
        ],
        subscribe: () => () => {},
        discard: () => {},
      }),
  ]) {
    const { c, changeActor } = await harness();
    c.moveOccurrence(c.getSnapshot().working[2].key, 1);
    c.moveOccurrence(c.getSnapshot().working[0].key, 2);
    c.undoOrder();
    assert.equal(c.canUndoOrder(), true);
    assert.equal(c.canRedoOrder(), true);
    await mutate(c, changeActor);
    assert.equal(c.undoOrder(), false);
    assert.equal(c.redoOrder(), false);
    assert.equal(c.getSnapshot().orderUndo, null);
    assert.equal(c.getSnapshot().orderRedo, null);
  }
});

test("leaving with only redo clears it and expires a pending preview on the retained controller", async () => {
  const { c } = await harness();
  c.moveOccurrence(c.getSnapshot().working[0].key, 2);
  c.undoOrder();
  const input = c.getPreviewInput();
  c.clearOrderUndo();
  assert.equal(c.redoOrder(), false);
  assert.equal(c.applyPreview(input, input.track_uris, [2, 1, 0]), false);
  assert.equal(c.hasDraft(), false);
});

test("a move, two removals and a shuffle step back to just after the move, then forward one at a time", async () => {
  const { c, calls } = await harness((path) => path === "/api/workshop/target"
    ? json({ ...context(), tracks: [track(1), track(2), track(1), track(3), track(4)] }) : null);
  const size = calls.length;
  const [a, b, twin, d, e] = c.getSnapshot().working;
  const revision = c.getSnapshot().revision;
  const states = [c.getSnapshot().working];
  const record = () => states.push(c.getSnapshot().working);
  c.moveOccurrence(e.key, 1);
  record();
  // The two copies share a Spotify track. Only the second one leaves.
  assert.equal(c.removeOccurrence(twin.key), true);
  record();
  assert.equal(c.removeOccurrence(b.key), true);
  record();
  const input = c.getPreviewInput();
  assert.equal(c.applyPreview(input, [...input.track_uris].reverse(), [2, 1, 0]), true);
  record();
  assert.deepEqual(states.at(-1), [d, a, e]);
  assert.deepEqual(c.getSnapshot().editHistory, {
    labels: [
      "Moved “Track 4” from #5 to #1",
      "Removed “Track 1” from #4",
      "Removed “Track 2” from #3",
      "Shuffled the order",
    ],
    applied: 4,
    fromSaved: true,
  });
  for (const index of [3, 2, 1]) {
    assert.equal(c.undoOrder(), true);
    assert.equal(c.getSnapshot().working, states[index]);
    assert.equal(c.getSnapshot().editHistory.applied, index);
  }
  assert.deepEqual(c.getSnapshot().working, [e, a, b, twin, d]);
  assert.equal(c.getSnapshot().notice, "Removal undone. 1 more edit to undo.");
  assert.equal(c.getSnapshot().orderRedo.kind, "remove");
  for (const index of [2, 3, 4]) {
    assert.equal(c.redoOrder(), true);
    assert.equal(c.getSnapshot().working, states[index]);
  }
  assert.equal(c.redoOrder(), false);
  for (const index of [3, 2, 1, 0]) {
    assert.equal(c.undoOrder(), true);
    assert.equal(c.getSnapshot().working, states[index]);
  }
  assert.equal(c.undoOrder(), false);
  assert.equal(c.hasDraft(), false);
  assert.equal(c.getSnapshot().revision, revision + 14);
  assert.equal(calls.length, size);
});

test("a removal or an addition after undo starts a new branch from the current point", async () => {
  for (const [branch, label] of [
    [(c) => c.removeOccurrence(c.getSnapshot().working[0].key), /^Removed “Track 2” from #1$/],
    [(c) => c.appendTracks([track(3)], { mode: "append", origin: "catalog" }), /^Added “Track 3”$/],
    [(c) => c.appendTracks([track(3), track(4)], { mode: "append", origin: "external" }), /^Added 2 tracks from another playlist$/],
  ]) {
    const { c, calls } = await harness();
    const size = calls.length;
    const [a] = c.getSnapshot().working;
    c.moveOccurrence(a.key, 2);
    const moved = c.getSnapshot().working;
    c.moveOccurrence(a.key, 3);
    c.undoOrder();
    assert.equal(branch(c), true);
    const branched = c.getSnapshot().working;
    assert.equal(c.redoOrder(), false);
    const { labels, applied } = c.getSnapshot().editHistory;
    assert.equal(applied, 2);
    assert.match(labels[1], label);
    assert.equal(c.undoOrder(), true);
    assert.equal(c.getSnapshot().working, moved);
    assert.equal(c.redoOrder(), true);
    assert.equal(c.getSnapshot().working, branched);
    assert.equal(calls.length, size);
  }
});

test("history says whether its first edit started from the playlist on Spotify", async () => {
  const { c } = await harness();
  const move = () => c.moveOccurrence(c.getSnapshot().working[0].key, 3);
  move();
  c.setLocks({});
  assert.deepEqual(c.getSnapshot().editHistory, { labels: [], applied: 0, fromSaved: false });
  move();
  assert.equal(c.getSnapshot().editHistory.fromSaved, false);
  c.discardLocal();
  for (let i = 0; i < 20; i++) move();
  assert.equal(c.getSnapshot().editHistory.fromSaved, true);
  move();
  assert.equal(c.getSnapshot().editHistory.labels.length, 20);
  assert.equal(c.getSnapshot().editHistory.fromSaved, false);
});

test("draft resource claims block both directions while unrelated claims leave them usable", async () => {
  const { c } = await harness();
  c.moveOccurrence(c.getSnapshot().working[0].key, 2);
  c.moveOccurrence(c.getSnapshot().working[0].key, 3);
  c.undoOrder();
  const before = c.getSnapshot().working;
  const claim = (resource) => c.claim({ owner: "test", resource, access: "write", reason: "Busy" });
  const releaseOther = claim("tracks:other");
  assert.equal(c.canUndoOrder(), true);
  assert.equal(c.canRedoOrder(), true);
  releaseOther();
  const preview = c.getPreviewInput();
  const release = claim("tracks:target");
  assert.equal(c.undoOrder(), false);
  assert.equal(c.redoOrder(), false);
  assert.deepEqual(c.getSnapshot().working, before);
  release();
  assert.equal(c.applyPreview(preview, [...preview.track_uris].reverse(), [2, 1, 0]), false);
  assert.equal(c.redoOrder(), true);
});

test("a review cannot submit after undo and redo to the same order", async () => {
  const { c, calls } = await harness();
  c.moveOccurrence(c.getSnapshot().working[0].key, 2);
  const review = await c.prepareReview();
  const size = calls.length;
  c.undoOrder();
  c.redoOrder();
  assert.deepEqual(c.getSnapshot().working, review.desired);
  assert.equal(await c.submitReviewed(review.id), false);
  assert.equal(c.canUndoOrder(), true);
  assert.equal(calls.length, size);
});

test("submission clears both directions immediately, even on refusal or a lost reply", async () => {
  for (const outcome of ["refused", "unknown"]) {
    let resolve;
    const pending = new Promise((done) => { resolve = done; });
    const { c, calls } = await harness((path) => path.endsWith("/commit") ? pending : null);
    c.moveOccurrence(c.getSnapshot().working[0].key, 2);
    c.moveOccurrence(c.getSnapshot().working[0].key, 3);
    c.undoOrder();
    const input = c.getPreviewInput();
    const review = await c.prepareReview();
    assert.equal(c.canUndoOrder(), true);
    assert.equal(c.canRedoOrder(), true);
    const submitted = c.submitReviewed(review.id);
    assert.equal(c.getSnapshot().receipt.status, "submitting");
    assert.equal(c.getSnapshot().orderUndo, null);
    assert.equal(c.getSnapshot().orderRedo, null);
    resolve(outcome === "refused" ? json({
      success: false, error_code: "playlist_busy", category: "error",
      message: "Busy.", operation_id: 7777,
    }, 409) : new Response("lost reply"));
    await submitted;
    assert.equal(c.getSnapshot().receipt.status, outcome);
    assert.equal(c.undoOrder(), false);
    assert.equal(c.redoOrder(), false);
    assert.equal(c.applyPreview(input, [...input.track_uris].reverse(), [2, 1, 0]), false);
    assert.deepEqual(c.getSnapshot().working, review.desired);
    assert.equal(calls.filter(({ path }) => path.endsWith("/commit")).length, 1);
  }
});

test("terminal admissions settle exactly once, including a read after loss", async (t) => {
  for (const state of ["succeeded", "failed", "needs_attention"]) {
    for (const lost of [true, false]) {
      let attempts = 0;
      const op = operation(301, state, {
        confirmed_batches: 1, total_batches: 1,
        success: state === "succeeded",
        target_status: state === "succeeded" ? "saved" : state === "failed" ? "not_written" : "partial",
        saved_track_uris: [uri(2), uri(1)],
      });
      const {c, finish, calls} = await harness(path => {
        if (path.includes("/request-status?")) return json({success: true, status: "accepted", operation_id: op.id});
        if (path.endsWith("/operations/301")) return json({success: true, operation: op});
        if (path.endsWith("/current-state")) return json({
          success: true, representable: true, recovery_blocked: false,
          current_tracks: context().tracks, current_track_uris: context().tracks.map(row => row.uri),
          loaded_at: "2026-01-01Z",
        });
        if (!path.endsWith("/commit")) return null;
        if (++attempts === 1 && lost) throw Error("lost admission");
        return json({success: true, operation_id: op.id, operation: op}, 202);
      }, lost);
      if (lost) {
        const proof = { actor: "alice", workspaceId: 1, grantScope: "a".repeat(64), consentEpoch: 1 };
        t.after(c.checkpoints.connect(proof, () => proof));
        await c.checkpoints.recheck();
      }
      assert.equal(c.removeOccurrence(c.getSnapshot().working[0].key), true);
      await c.submitReviewed((await c.prepareReview()).id);
      if (lost) {
        assert.equal(c.discardLocal(), false);
        const id = c.getSnapshot().receipt.review.id;
        const { signal } = new AbortController();
        assert.equal(await c.retryExactRequest(), false);
        assert.equal(await c.checkSaveStatus(id + 1, signal), null);
        assert.equal((await c.checkSaveStatus(id, signal))?.id, op.id);
        assert.equal(await c.checkSaveStatus(id, signal), null);
        assert.equal(calls.filter(x => x.path.includes("/request-status?")).length, 1);
      }
      const settled = c.getSnapshot();
      assert.equal(settled.receipt.status, "settled");
      assert.equal(settled.receipt.operation.state, state);
      assert.equal(settled.baseline.length, state === "succeeded" ? 2 : 3);
      finish(settled.receipt.operation);
      assert.equal(c.getSnapshot().revision, settled.revision);
      assert.equal(attempts, 1);
      assert.equal(calls.filter(x => x.path.includes("/operations/")).length, lost ? 1 : 0);
    }
  }
});

async function longDraft() {
  const playlist = context();
  playlist.tracks = Array.from({ length: 555 }, (_, i) => track(i === 23 ? 5 : i + 1));
  playlist.playlist.total_tracks = playlist.tracks.length;
  return harness((path) => path === "/api/workshop/target" ? json(playlist) : null);
}

test("placement checks the proposed copies before Apply without changing an earlier edit", async () => {
  const { c, calls } = await harness((path) => path === "/api/workshop/target"
    ? json({ ...context(), tracks: [track(1), track(2), track(1), track(3)], snapshot_id: "copies" })
    : null);
  const original = c.getSnapshot().working;
  c.moveOccurrence(original[3].key, 2);
  c.beginSelection(original[2].key);
  const before = c.getSnapshot();
  const reads = calls.length;
  const crossing = c.previewMove(1);
  assert.equal(crossing.preflight.error, "indistinguishable_occurrences");
  assert.equal(c.previewMove(2).preflight.mode, "move");
  assert.equal(c.getSnapshot(), before);
  assert.equal(calls.length, reads);
  assert.equal(c.moveSelection(crossing), true);
  const review = await c.prepareReview();
  assert.deepEqual(review.preflight, crossing.preflight);
  assert.equal(await c.submitReviewed(review.id), false);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, before.working);
  assert.equal(calls.length, reads);
});

test("one group edit preserves copy identity, selection and source projection through history", async () => {
  const { c, calls } = await longDraft();
  const before = c.getSnapshot().working;
  const key = (n) => before[n - 1].key;
  const effects = [];
  const stage = [{
    kind: "raid_promotion", source_playlist_id: null,
    pending_rows: [{ id: 7, track_uri: uri(5) }],
  }];
  c.registerSourceCoordinator({
    snapshot: () => stage,
    subscribe: () => () => {},
    discard: () => effects.push("discard"),
    manualDraftMutation: () => effects.push("mutation"),
  });
  const { staging, revision, sourceRevision } = c.getSnapshot();
  assert.deepEqual(staging, stage);
  const reads = calls.length;
  assert.equal(c.beginSelection(key(90)), true);
  assert.equal(c.toggleTrack(key(24)), true);
  assert.equal(c.toggleTrack(key(20)), true);
  assert.equal(c.toggleTrack(key(30), true), true);
  const selected = c.getSnapshot().selection;
  assert.deepEqual(selected.keys, [...before.slice(19, 30).map((r) => r.key), key(90)]);
  assert.ok(Object.isFrozen(selected.keys));
  const plan = c.previewMove(251);
  assert.ok(Object.isFrozen(plan.rows));
  assert.equal(plan.before.key, key(262));
  assert.equal(plan.after.key, key(263));
  const frames = [];
  const off = c.subscribe(() => frames.push(c.getSnapshot()));
  assert.equal(c.moveSelection(plan), true);
  off();
  const moved = c.getSnapshot();
  assert.deepEqual(frames, [moved]);
  assert.equal(moved.revision, revision + 1);
  assert.equal(moved.working[4].key, key(5));
  assert.equal(moved.working[254].key, key(24));
  assert.equal(moved.working[4].uri, moved.working[254].uri);
  assert.deepEqual(moved.selection, { keys: selected.keys, anchor: key(20), active: key(20) });
  assert.equal(c.moveSelection(plan), false);
  assert.equal(c.moveSelection(c.previewMove(251)), false);
  c.clearSelection();
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, before);
  assert.deepEqual(c.getSnapshot().selection, selected);
  assert.equal(c.undoOrder(), false);
  assert.equal(c.moveSelection(c.previewMove(545)), false);
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, moved.working);
  assert.deepEqual(c.getSnapshot().selection, moved.selection);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.moveSelection(c.previewMove(1)), true);
  assert.equal(c.redoOrder(), false);
  assert.equal(c.getSnapshot().staging, staging);
  assert.equal(c.getSnapshot().sourceRevision, sourceRevision);
  assert.deepEqual(effects, []);
  assert.equal(calls.length, reads);
});

test("a held range or destination rejects the whole group, crossing leaves the hold intact", async () => {
  const { c } = await longDraft();
  const before = c.getSnapshot().working;
  const key = (n) => before[n - 1].key;
  c.setLocks({ [key(150)]: true, [key(255)]: true });
  assert.equal(c.beginSelection(key(150)), false);
  assert.equal(c.beginSelection(key(20)), true);
  assert.equal(c.toggleTrack(key(31), true), true);
  const selected = c.getSnapshot().selection;
  assert.equal(c.toggleTrack(key(150)), false);
  assert.equal(c.toggleTrack(key(152), true), false);
  assert.equal(c.toggleTrack("absent"), false);
  assert.equal(c.getSnapshot().selection, selected);
  assert.match(c.previewMove(251).error, /held/);
  assert.equal(c.moveSelection(c.previewMove(251)), false);
  assert.equal(c.canUndoOrder(), false);
  const crossing = c.previewMove(200);
  assert.equal(crossing.shiftedHolds, 1);
  assert.equal(c.moveSelection(crossing), true);
  assert.equal(c.getSnapshot().working[137].key, key(150));
  assert.equal(c.getSnapshot().locks[key(150)], true);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, before);
  c.setLocks({ [key(20)]: true });
  assert.deepEqual(c.getSnapshot().selection.keys, selected.keys.slice(1));
  assert.equal(c.getSnapshot().selection.anchor, null);
  assert.equal(c.canRedoOrder(), false);
});

test("a baseline snapshot invalidation removes a newly held copy from the group", async () => {
  const { c } = await harness((path) =>
    path === "/api/workshop/target" ? json({ ...context(), snapshot_id: "version-1" }) : null,
  );
  const { baseline, working: [a, b] } = c.getSnapshot();
  c.setLocks(({ baselineSnapshotId }) => baselineSnapshotId ? {} : { [a.key]: true });
  assert.equal(c.beginSelection(a.key), true);
  const preview = c.previewMove(2);
  c.invalidateBaselineSnapshot(baseline);
  const { selection, locks } = c.getSnapshot();
  assert.equal(locks[a.key], true);
  assert.deepEqual(selection, { keys: [], anchor: null, active: b.key });
  assert.equal(c.moveSelection(preview), false);
  assert.equal(c.canUndoOrder(), false);
});

test("an inspected move leaves checks alone and refuses a crossing or a blocked order", async () => {
  const { c } = await harness();
  const [a, b, twin] = c.getSnapshot().working;
  c.beginSelection(twin.key);
  const move = c.previewMove(2, a.key);
  assert.equal(c.moveSelection(move), true);
  assert.deepEqual(c.getSnapshot().working, [b, a, twin]);
  assert.deepEqual(c.getSnapshot().selection.keys, [twin.key]);
  assert.equal(c.undoOrder(), true);
  assert.equal(c.moveSelection(move), false);
  c.setLocks({ [b.key]: true });
  assert.match(c.previewMove(3, a.key).error, /shift a held/);
  assert.match(c.previewMove(3, b.key).error, /held/);
  const ambiguous = await harness(path => path === "/api/workshop/target"
    ? json({ ...context(), tracks: [track(1), track(2), track(1)] }) : null);
  const [first, other] = ambiguous.c.getSnapshot().working;
  assert.match(ambiguous.c.previewMove(2, first.key).error, /matching or missing/);
  assert.match(ambiguous.c.previewMove(3, other.key).error, /version/);
  assert.equal(ambiguous.c.canUndoOrder(), false);
});

test("cleanup requires the draft and save to agree on every held copy even at apply time", async () => {
  const { c } = await harness();
  const [first, middle, last] = c.getSnapshot().working;
  let saved = 2;
  c.setLocks({ [last.key]: true }, undefined, () => [saved]);
  const preview = c.previewMove(1, middle.key);
  assert.equal(preview.changed, true);
  saved = 0;
  assert.equal(c.moveSelection(preview), false);
  assert.match(c.previewMove(1, middle.key).error, /unresolved holds/);
  await assert.rejects(c.removeSelection(() => assert.fail(), undefined, first.key), /unresolved holds/);
  assert.deepEqual(c.getSnapshot().working, [first, middle, last]);
  assert.equal(c.canUndoOrder(), false);
});

test("group placement rejects stale checks, drafts, permissions, holds and source work without a partial edit", async () => {
  for (const change of [
    (c) => c.clearSelection(),
    (c, key) => { c.toggleTrack(key); c.toggleTrack(key); },
    (c) => c.setLocks({}),
    (c) => c.configurationChanged(),
    (c) => c.invalidateBaselineSnapshot(c.getSnapshot().baseline),
    (c, key) => c.moveOccurrence(key, 1),
    (c) => c.claim({ owner: "busy", resource: "tracks:target", access: "write", reason: "Busy" })(),
    (c) => c.registerSourceCoordinator({
      snapshot: () => [{
        kind: "raid_promotion", source_playlist_id: null,
        pending_rows: [{ id: 7, track_uri: uri(1) }],
      }],
      subscribe: () => () => {},
      discard: () => {},
    }),
    (_, __, changeActor) => changeActor("another"),
  ]) {
    const { c, calls, changeActor } = await harness();
    const [a, b] = c.getSnapshot().working;
    c.beginSelection(a.key);
    const plan = c.previewMove(2);
    const inspected = c.previewMove(1, b.key);
    assert.equal(inspected.changed, true);
    assert.equal(plan.changed, true);
    await change(c, b.key, changeActor);
    const before = c.getSnapshot(), size = calls.length;
    assert.equal(c.moveSelection(inspected), false);
    assert.equal(c.isMoveCurrent(plan), false);
    assert.equal(c.moveSelection(plan), false);
    assert.equal(c.getSnapshot(), before);
    assert.equal(calls.length, size);
  }
});

test("a group move clears its old review and isolates throwing and reentrant observers", async (t) => {
  const { c } = await harness();
  const [a, b] = c.getSnapshot().working;
  c.moveOccurrence(b.key, 1);
  const review = await c.prepareReview();
  assert.ok(review);
  c.beginSelection(a.key);
  const plan = c.previewMove(1);
  const log = t.mock.method(console, "error", () => {});
  const attempts = [];
  c.subscribe(() => { throw Error("view"); });
  c.subscribe(() => attempts.push(c.undoOrder(), c.moveOccurrence(b.key, 2), c.discardLocal()));
  assert.equal(c.moveSelection(plan), true);
  assert.equal(c.getSnapshot().review, null);
  assert.deepEqual(c.getSnapshot().working, plan.rows);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(attempts, [false, false, false, false, false, false]);
  assert.equal(log.mock.callCount(), 2);
});

test("shuffle and move history restore their own checks even after a new selection", async () => {
  const { c, calls } = await harness();
  const [a, b, d] = c.getSnapshot().working;
  c.beginSelection(d.key);
  assert.equal(c.moveSelection(c.previewMove(1)), true);
  const group = c.getSnapshot().selection;
  c.toggleTrack(b.key);
  const shuffle = c.getSnapshot().selection;
  const preview = c.getPreviewInput();
  assert.equal(c.applyPreview(preview, [b.uri, a.uri, d.uri], [2, 1, 0]), true);
  const size = calls.length;
  c.clearSelection();
  c.beginSelection(a.key);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().selection, shuffle);
  assert.deepEqual(c.getSnapshot().working, [d, a, b]);
  assert.equal(c.undoOrder(), true);
  assert.deepEqual(c.getSnapshot().working, [a, b, d]);
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(c.getSnapshot().selection, group);
  assert.equal(c.redoOrder(), true);
  assert.deepEqual(c.getSnapshot().selection, shuffle);
  assert.deepEqual(c.getSnapshot().working, [b, a, d]);
  assert.equal(calls.length, size);
});
