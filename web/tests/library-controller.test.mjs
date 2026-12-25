import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createApiClient } from "../src/api/client.ts";
import { createLibraryController } from "../src/pages/library/controller.ts";
import { hasUnsavedOptions } from "../src/pages/library/model.ts";
import { noteShuffleMethod, onShuffleMethod } from "../src/pages/library/shuffle-methods.ts";
import { createOperationStore } from "../src/operations/store.ts";
const initial = JSON.parse(
  await readFile(
    new URL("../fixtures/valid/library-context.json", import.meta.url),
    "utf8",
  ),
);
const signed = JSON.parse(
  await readFile(
    new URL("../fixtures/valid/session-signed-in.json", import.meta.url),
    "utf8",
  ),
);
const wait = () => new Promise((resolve) => setTimeout(resolve, 0));
const op = (id = 1, state = "queued") => ({
  id,
  kind: "workshop_commit",
  state,
  targets: ["alice-mix"],
  started_at: null,
  completed_at: null,
  progress: {},
  result: null,
  recovery: { available: false, action: null, reason: null },
});
const restoreReview = {
  version: 1,
  kind: "snapshot_restore",
  label: "Restore previous saved version now",
  target: { id: "alice-mix", name: "Alice mix" },
  resources: [
    {
      resource: "alice-mix", resource_name: "Alice mix", role: "target", domain: "spotify",
      access: "write", mutation_type: "track_membership", field: null,
    },
  ],
  required_bookkeeping: ["session_history"],
  review_binding: { version: 1, scope: "a".repeat(64), before_order: "c".repeat(64), history: null },
  snapshot: { id: 17, created_at: "2025-12-24T21:14:00+00:00", saved_before: "shuffle",
    unsaved_change_since: false },
  current: { track_count: 3, track_uris: ["one", "two", "three"], loaded_at: "2026-01-01T00:00:00Z" },
  action: {
    desired_track_uris: ["two", "one"],
    removed_tracks: [{ name: "Three", artists: ["Claire"] }],
    summary: { added_count: 0, removed_count: 1, order_changed: true },
  },
};
function review(body) {
  if (body.kind === "snapshot_restore") return restoreReview;
  return {
    version: 1,
    kind: body.kind,
    label: "Shuffle now",
    target: { id: "alice-mix", name: "Alice mix" },
    resources: [
      {
        resource: "alice-mix",
        resource_name: "Alice mix",
        role: "target",
        domain: "spotify",
        access: "write",
        mutation_type: "track_order",
        field: null,
      },
    ],
    required_bookkeeping: ["session_history"],
    review_binding: {
      version: 1,
      scope: "a".repeat(64),
      before_order: null,
      history: null,
    },
    current: { track_count: 3, loaded_at: "2026-01-01T00:00:00Z" },
    action: {
      order: {
        move_count: 1, track_count: 3, pinned_count: 1, pinned_positions: [1],
        position_mapping: [1, 3, 2], changes_spotify: true, preview_ref: "e".repeat(64),
        request_key: "b".repeat(64), expires_at: "2036-01-01T12:10:00Z",
      },
      algorithm: { id: body.form.algorithm, name: "Basic" },
      params: { keep_first: Number(body.form.keep_first) },
    },
  };
}
function setup(handler, context = initial) {
  let actor = signed.user.id;
  const calls = [];
  const session = {
    getSnapshot: () => ({
      status: "ready",
      session: { ...signed, user: { ...signed.user, id: actor } },
    }),
  };
  const api = createApiClient({
    getCsrfToken: () => "csrf",
    transport: async (path, init) => {
      calls.push({ path, init });
      if (path === "/api/library" || path === "/api/library?refresh=1")
        return typeof context === "function"
          ? context(path, init)
          : Response.json(context);
      if (path.endsWith("/live-context"))
        return Response.json({
          success: true,
          context: review(JSON.parse(init.body)),
        });
      return handler(path, init);
    },
  });
  const operations = createOperationStore(api, {
    intervalMs: 0,
    wait: async () => {},
    maxReadRetries: 0,
  });
  const c = createLibraryController(api, session, signed.user.id, {
    key: () => "original-key",
    operations,
  });
  return {
    api,
    c,
    calls,
    actor: (value) => {
      actor = value;
    },
  };
}
test("load coalesces StrictMode reads and cancel review never dispatches a Spotify action", async () => {
  const t = setup(() => {
    throw Error("unexpected");
  });
  await Promise.all([t.c.load(), t.c.load()]);
  assert.equal(t.calls.length, 1);
  const id = await t.c.begin("alice-mix", "shuffle");
  await wait();
  assert.equal(t.c.getSnapshot().receipts.get(id).status, "ready");
  t.c.closeReview(id);
  await t.c.dispatch(id);
  assert.equal(
    t.calls.filter((x) => x.path === "/api/shuffle/alice-mix").length,
    0,
  );
});
test("editing a reviewed draft makes it stale; dispatch does not POST", async () => {
  const t = setup(() => {
    throw Error("unexpected");
  });
  await t.c.load();
  const id = await t.c.begin("alice-mix", "shuffle");
  await wait();
  t.c.editParameter("alice-mix", "keep_first", "2");
  await t.c.dispatch(id);
  assert.equal(t.c.stale(t.c.getSnapshot().receipts.get(id)), true);
  assert.equal(t.calls.filter((x) => x.path.includes("/shuffle/")).length, 0);
});
test("unknown admission blocks new work; explicit retry reuses exact frozen body/key and same actor; no automatic POST replay", async () => {
  let attempts = 0;
  const t = setup(async (path, init) => {
    if (path.startsWith("/api/operations/"))
      return Response.json({ success: true, operation: op(1, "succeeded") });
    attempts++;
    if (attempts === 1) throw Error("lost reply");
    return Response.json(
      { success: true, operation_id: 1, operation: op() },
      { status: 202 },
    );
  });
  await t.c.load();
  const id = await t.c.begin("alice-mix", "shuffle");
  await wait();
  await t.c.dispatch(id);
  assert.equal(attempts, 1);
  assert.equal(t.c.getSnapshot().receipts.get(id).status, "unknown");
  await assert.rejects(t.c.begin("alice-mix", "shuffle"));
  t.c.editParameter("alice-mix", "keep_first", "2");
  await wait();
  assert.equal(attempts, 1);
  t.actor("different-account");
  await t.c.dispatch(id, true);
  assert.equal(attempts, 1);
  t.actor(signed.user.id);
  await t.c.dispatch(id, true);
  await wait();
  const writes = t.calls.filter((x) => x.path === "/api/shuffle/alice-mix");
  assert.equal(writes.length, 2);
  for (const x of writes) {
    assert.equal(x.init.headers.get("Idempotency-Key"), "b".repeat(64));
    assert.deepEqual(JSON.parse(x.init.body), { preview_ref: "e".repeat(64), confirmed: true });
  }
  assert.equal(t.c.getSnapshot().receipts.get(id).operationId, 1);
  assert.equal(t.c.blocked(), false);
});
test("a rotated login preserves the uncertain shuffle, stops retry and guards only that playlist", async () => {
  let calls = 0;
  const t = setup(async () => {
    if (++calls === 1) throw Error("reply lost");
    return Response.json({
      success: false, category: "error", message: "Check Activity.", retryable: false,
      error_code: "shuffle_scope_changed",
    }, { status: 409 });
  });
  await t.c.load();
  const id = await t.c.begin("alice-mix", "shuffle");
  await wait();
  await t.c.dispatch(id);
  await t.c.dispatch(id, true);
  const receipt = t.c.getSnapshot().receipts.get(id);
  assert.equal(receipt.status, "unknown");
  assert.equal(receipt.key, "b".repeat(64));
  assert.match(receipt.error, /Activity/);
  assert.equal(t.c.blocked("alice-mix"), true);
  assert.equal(t.c.blocked("other"), false);
  await t.c.dispatch(id, true);
  assert.equal(calls, 2);
});
test("only proven non-admission after expiry releases a lost shuffle request", async () => {
  let attempts = 0;
  const t = setup(async () => {
    if (++attempts === 1) throw Error("dropped on the way to the server");
    return Response.json({
      success: false, category: "error", message: "Review again.", retryable: false,
      error_code: attempts === 2 ? "session_changed" : "shuffle_not_admitted",
    }, { status: 409 });
  });
  await t.c.load();
  const id = await t.c.begin("alice-mix", "shuffle");
  await wait();
  await t.c.dispatch(id);
  await t.c.dispatch(id, true);
  assert.equal(t.c.getSnapshot().receipts.get(id).status, "unknown");
  assert.equal(t.c.blocked(), true);
  await t.c.dispatch(id, true);
  assert.equal(t.c.getSnapshot().receipts.get(id).status, "refused");
  assert.equal(t.c.blocked(), false);
  assert.equal(attempts, 3);
});
test("synchronous duplicate dispatch guard allows one command, accepted work survives panel closure", async () => {
  let release;
  const t = setup(async (path) => {
    if (path.startsWith("/api/operations/"))
      return Response.json({ success: true, operation: op(1, "succeeded") });
    await new Promise((resolve) => {
      release = resolve;
    });
    return Response.json(
      { success: true, operation_id: 1, operation: op() },
      { status: 202 },
    );
  });
  await t.c.load();
  const id = await t.c.begin("alice-mix", "shuffle");
  await wait();
  const sending = t.c.dispatch(id);
  await t.c.dispatch(id);
  assert.equal(
    t.calls.filter((x) => x.path === "/api/shuffle/alice-mix").length,
    1,
  );
  release();
  await sending;
  t.c.closeReview(id);
  await wait();
  assert.equal(
    t.c.operations.getSnapshot().get(1).operation.state,
    "succeeded",
  );
});
test("order writes serialize/coalesce latest IDs; Hidden never enters body, known refusal preserves unsaved state", async () => {
  let release,
    orderCalls = 0;
  const value = structuredClone(initial);
  value.sections.playlists = [
    { ...value.sections.favorites[0], id: "bob", pinned: false },
    { ...value.sections.favorites[0], id: "claire", pinned: false },
    { ...value.sections.favorites[0], id: "dave", pinned: false },
  ];
  const t = setup(async (path) => {
    if (path.endsWith("/order")) {
      orderCalls++;
      if (orderCalls === 1)
        await new Promise((resolve) => {
          release = resolve;
        });
      return Response.json({ success: true, count: 4 });
    }
    throw Error("unexpected");
  });
  await t.c.load();
  t.c.getSnapshot().context.sections.playlists = value.sections.playlists;
  t.c.move("bob", 3);
  t.c.move("claire", 3);
  t.c.move("dave", 3);
  assert.equal(orderCalls, 1);
  release();
  await wait();
  await wait();
  assert.equal(orderCalls, 2);
  const writes = t.calls
    .filter((x) => x.path.endsWith("/order"))
    .map((x) => JSON.parse(x.init.body).playlist_ids);
  assert.deepEqual(writes[0], ["alice-mix", "claire", "dave", "bob"]);
  assert.deepEqual(writes[1], ["alice-mix", "bob", "claire", "dave"]);
  assert.equal(t.c.getSnapshot().orderDirty, false);
});
test("unknown preference blocks further toggles until a fresh authoritative GET; rejected toggle never moves a row", async () => {
  let writes = 0;
  const t = setup(async () => {
    writes++;
    throw Error("lost response");
  });
  await t.c.load();
  await t.c.toggle("alice-mix", "hidden");
  assert.equal(t.c.getSnapshot().preferenceUnknown, true);
  assert.equal(t.c.getSnapshot().context.sections.favorites.length, 1);
  await t.c.toggle("alice-mix", "hidden");
  assert.equal(writes, 1);
  await t.c.load(true);
  assert.equal(t.c.getSnapshot().preferenceUnknown, false);
});
/** Whether the page would ask before leaving because of changed options. */
const unsaved = ({ c }) =>
  hasUnsavedOptions(c.getSnapshot().drafts, c.getSnapshot().context);
test("a playlist's method is saved as shown, and the default brings its row back", async () => {
  const writes = [];
  const t = setup(async (path, init) => {
    writes.push([init.method, path, init.body && JSON.parse(init.body)]);
    return Response.json({ success: true });
  });
  const path = "/api/playlist-preferences/alice-mix/shuffle-method";
  const method = { algorithm: "BasicShuffle", params: { keep_first: 2 } };
  const row = () => t.c.getSnapshot().context.sections.favorites[0];
  const shown = () => t.c.getSnapshot().drafts.get("alice-mix").values.BasicShuffle.keep_first;
  const told = [];
  onShuffleMethod(t.api, signed.user.id, (id, saved) => told.push([id, saved.algorithm]));
  await t.c.load();
  t.c.editParameter("alice-mix", "keep_first", "2");
  assert.equal(unsaved(t), true);
  assert.equal(await t.c.remember("alice-mix"), true);
  assert.deepEqual(writes, [["PUT", path, method]]);
  assert.deepEqual(row().shuffle_method, method);
  assert.equal(shown(), "2");
  assert.equal(unsaved(t), false);
  assert.equal(t.c.getSnapshot().notice, "Saved the shuffle method for Alice mix.");
  assert.equal(await t.c.forget("alice-mix"), true);
  assert.deepEqual(writes.at(-1), ["DELETE", path, undefined]);
  assert.equal(row().shuffle_method.algorithm, null);
  assert.equal(shown(), "1");
  assert.equal(unsaved(t), false);
  assert.equal(t.c.getSnapshot().notice, "Alice mix is back to your default.");
  assert.deepEqual(told, [["alice-mix", "BasicShuffle"], ["alice-mix", null]]);
});
test("an option typed while the Library saves or clears a method stays", async () => {
  let answer;
  const t = setup(() => new Promise((resolve) => { answer = () => resolve(Response.json({ success: true })); }));
  const typing = async (write, value) => {
    const done = write("alice-mix");
    t.c.editParameter("alice-mix", "keep_first", value);
    while (!answer) await new Promise((resolve) => setTimeout(resolve));
    answer();
    answer = undefined;
    assert.equal(await done, true);
    return t.c.getSnapshot().drafts.get("alice-mix").values.BasicShuffle.keep_first;
  };
  await t.c.load();
  noteShuffleMethod(t.api, signed.user.id, "alice-mix", { algorithm: "BasicShuffle", params: { keep_first: 2 } });
  t.c.editParameter("alice-mix", "keep_first", "3");
  // Back to what was saved before: it reads as untouched, but somebody typed it.
  assert.equal(await typing(t.c.remember, "2"), "2");
  assert.equal(await typing(t.c.forget, "3"), "3");
  assert.equal(unsaved(t), true);
});
test("a method saved on another page reaches untouched controls and leaves edited ones", async () => {
  const t = setup(() => { throw Error("unexpected"); });
  const method = (keep_first) => ({ algorithm: "BasicShuffle", params: { keep_first } });
  const row = () => t.c.getSnapshot().context.sections.favorites[0];
  const shown = () => t.c.getSnapshot().drafts.get("alice-mix").values.BasicShuffle.keep_first;
  await t.c.load();
  noteShuffleMethod(t.api, signed.user.id, "alice-mix", method(2));
  assert.deepEqual(row().shuffle_method, method(2));
  assert.equal(shown(), "2");
  t.c.editParameter("alice-mix", "keep_first", "3");
  noteShuffleMethod(t.api, signed.user.id, "alice-mix", method(0));
  assert.deepEqual(row().shuffle_method, method(0));
  assert.equal(shown(), "3");
});
test("Refresh follows a default or a method saved elsewhere but keeps controls that were changed", async () => {
  const context = structuredClone(initial);
  const t = setup(() => { throw Error("unexpected"); }, () => Response.json(context));
  const method = (keep_first) => ({ algorithm: "BasicShuffle", params: { keep_first } });
  const refreshed = async () => {
    await t.c.load(true);
    return t.c.getSnapshot().drafts.get("alice-mix").values.BasicShuffle.keep_first;
  };
  await t.c.load();
  context.shuffle_defaults = method(3);
  assert.equal(await refreshed(), "3");
  context.sections.favorites[0].shuffle_method = method(2);
  assert.equal(await refreshed(), "2");
  assert.equal(unsaved(t), false);
  t.c.editParameter("alice-mix", "keep_first", "3");
  context.sections.favorites[0].shuffle_method = method(0);
  assert.equal(await refreshed(), "3");
  assert.equal(unsaved(t), true);
});
/** Alice mix as after signing in again: no session history, one snapshot. */
function signedInAgain() {
  const context = structuredClone(initial);
  Object.assign(context.sections.favorites[0], { can_undo: false, can_restore: true });
  return context;
}
test("without session history the row restores the reviewed snapshot once, then has Undo again", async () => {
  const writes = [];
  const t = setup(async (path, init) => {
    if (path.startsWith("/api/operations/"))
      return Response.json({ success: true, operation: {
        ...op(1, "succeeded"), kind: "snapshot_restore",
        result: { success: true, playlist: { id: "alice-mix", total_tracks: 2 }, playlist_state: { current_index: 1 } },
      } });
    writes.push([path, JSON.parse(init.body), init.headers.get("Idempotency-Key")]);
    return Response.json(
      { success: true, operation_id: 1, operation: { ...op(), kind: "snapshot_restore" } },
      { status: 202 },
    );
  }, signedInAgain());
  const row = () => t.c.getSnapshot().context.sections.favorites[0];
  await t.c.load();
  const id = await t.c.begin("alice-mix", "snapshot_restore");
  await wait();
  assert.deepEqual(JSON.parse(t.calls.at(-1).init.body), { kind: "snapshot_restore" });
  assert.deepEqual(writes, []);
  await Promise.all([t.c.dispatch(id), t.c.dispatch(id)]);
  await wait();
  assert.deepEqual(writes, [[
    "/api/snapshots/17/restore",
    { reviewed_scope: "a".repeat(64), reviewed_before_order: "c".repeat(64) },
    "original-key",
  ]]);
  assert.deepEqual([row().can_undo, row().can_restore, row().track_count], [true, false, 2]);
});
test("a saved version that is the playlist already is reviewed but never sent", async () => {
  const t = setup((path) => {
    if (path !== "/api/playlist/alice-mix/live-context") throw Error("unexpected");
  }, signedInAgain());
  const { action } = restoreReview;
  restoreReview.action = {
    ...action, removed_tracks: [], summary: { added_count: 0, removed_count: 0, order_changed: false },
  };
  try {
    await t.c.load();
    const id = await t.c.begin("alice-mix", "snapshot_restore");
    await wait();
    assert.equal(t.c.getSnapshot().receipts.get(id).status, "ready");
    await t.c.dispatch(id);
    assert.equal(t.calls.filter((call) => call.path.includes("/snapshots/")).length, 0);
  } finally {
    restoreReview.action = action;
  }
});
test("a 500 on a preference toggle is unknown and blocks further toggles", async () => {
  let writes = 0;
  const t = setup(async () => {
    writes++;
    return Response.json(
      {
        success: false,
        error_code: "internal_error",
        message: "Failed to update pin state",
        category: "error",
      },
      { status: 500 },
    );
  });
  await t.c.load();
  await t.c.toggle("alice-mix", "pinned");
  assert.equal(t.c.getSnapshot().preferenceUnknown, true);
  await t.c.toggle("alice-mix", "pinned");
  assert.equal(writes, 1);
});
test("preference rate limit preserves full retry hint and blocks another unsafe request until eligible", async () => {
  let writes = 0;
  const t = setup(async () => {
    writes++;
    return Response.json(
      {
        success: false,
        error_code: "rate_limited",
        message: "Wait before saving.",
        category: "error",
        retry_after: 60,
      },
      { status: 429, headers: { "Retry-After": "90" } },
    );
  });
  await t.c.load();
  const start = Date.now();
  await t.c.toggle("alice-mix", "hidden");
  assert.ok(t.c.getSnapshot().preferenceRetryUntil >= start + 90000);
  await t.c.toggle("alice-mix", "hidden");
  await t.c.reset();
  assert.equal(writes, 1);
});
test("a terminal failed receipt with unknown or partial resource outcome still blocks fresh Spotify writes", async () => {
  for (const aggregate of ["unknown", "partial"]) {
    const t = setup(async (path) =>
      path.startsWith("/api/operations/")
        ? Response.json({
            success: true,
            operation: {
              ...op(1, "failed"),
              result: {
                success: false,
                operation: {
                  aggregate_status: aggregate,
                  resources: [{ status: "unknown" }],
                },
              },
            },
          })
        : Response.json(
            { success: true, operation_id: 1, operation: op() },
            { status: 202 },
          ),
    );
    await t.c.load();
    const id = await t.c.begin("alice-mix", "shuffle");
    await wait();
    await t.c.dispatch(id);
    await wait();
    assert.equal(t.c.blocked(), true);
    await assert.rejects(t.c.begin("alice-mix", "shuffle"));
  }
});

test("a refused order save keeps shown order and dirty state; only explicit retry saves the retained order", async () => {
  let posts = 0;
  const value = structuredClone(initial);
  value.sections.playlists = [
    { ...value.sections.favorites[0], id: "bob", pinned: false },
    { ...value.sections.favorites[0], id: "claire", pinned: false },
  ];
  const t = setup(
    async () =>
      ++posts === 1
        ? Response.json(
            {
              success: false,
              error_code: "not_saved",
              message: "Order not saved.",
              category: "error",
            },
            { status: 400 },
          )
        : Response.json({ success: true, count: 3 }),
    value,
  );
  await t.c.load();
  t.c.move("bob", 2);
  await wait();
  assert.equal(t.c.getSnapshot().orderDirty, true);
  assert.equal(t.c.getSnapshot().context.sections.playlists[0].id, "claire");
  assert.equal(posts, 1);
  await wait();
  assert.equal(posts, 1);
  await t.c.retryOrder();
  assert.equal(posts, 2);
  assert.equal(t.c.getSnapshot().orderDirty, false);
  assert.deepEqual(
    JSON.parse(t.calls.filter((x) => x.path.endsWith("/order"))[1].init.body),
    { playlist_ids: ["alice-mix", "claire", "bob"] },
  );
});

test("inspection is a duplicate-guarded read, retains exact observations and never reconciles unknown queue admission", async () => {
  let inspections = 0;
  const t = setup(async (path) => {
    if (path.endsWith("/inspect-live")) {
      inspections++;
      return Response.json(
        {
          success: false,
          error_code: "upstream_error",
          category: "error",
          inspection_only: true,
          message: "Earlier outcome remains unknown.",
          operation: {
            kind: "track_inspection",
            aggregate_status: "unknown",
            error_code: "intent_unavailable",
            resources: [
              {
                resource: "alice-mix",
                status: "unknown",
                current_track_uris: ["spotify:track:alice"],
              },
            ],
          },
        },
        { status: 502 },
      );
    }
    throw Error("lost admission");
  });
  await t.c.load();
  const id = await t.c.begin("alice-mix", "shuffle");
  await wait();
  await t.c.dispatch(id);
  await Promise.all([t.c.inspect(id), t.c.inspect(id)]);
  assert.equal(inspections, 1);
  assert.equal(
    t.c.getSnapshot().receipts.get(id).inspections[0].status,
    "unavailable",
  );
  assert.equal(t.c.getSnapshot().receipts.get(id).status, "unknown");
  assert.equal(t.c.blocked(), true);
  assert.equal(
    t.calls.filter((call) => call.path.includes("/shuffle/")).length,
    1,
  );
  t.c.closeReview(id);
  assert.equal(t.c.getSnapshot().receipts.get(id).inspections.length, 1);
});
test("Reset waiting for order cannot pass an order response loss; authoritative Refresh is required first", async () => {
  let rejectOrder;
  const value = structuredClone(initial);
  value.sections.playlists = [
    { ...value.sections.favorites[0], id: "bob", pinned: false },
    { ...value.sections.favorites[0], id: "claire", pinned: false },
  ];
  let resetPosts = 0;
  const t = setup(async (path) => {
    if (path.endsWith("/order"))
      return new Promise((resolve, reject) => {
        rejectOrder = reject;
      });
    if (path.endsWith("/reset")) {
      resetPosts++;
      return Response.json({ success: true, count: 3 });
    }
    throw Error("unexpected");
  }, value);
  await t.c.load();
  t.c.move("bob", 2);
  const resetting = t.c.reset();
  rejectOrder(Error("lost order response"));
  await resetting;
  assert.equal(t.c.getSnapshot().preferenceUnknown, true);
  assert.equal(resetPosts, 0);
});

test("pending Refresh blocks every new preference mutation until its authoritative read finishes", async () => {
  let reads = 0,
    release,
    writes = 0;
  const t = setup(
    async () => {
      writes++;
      throw Error("lost preference");
    },
    async () =>
      ++reads === 2
        ? new Promise((resolve) => {
            release = () => resolve(Response.json(initial));
          })
        : Response.json(initial),
  );
  await t.c.load();
  const refreshing = t.c.load(true);
  await t.c.toggle("alice-mix", "hidden");
  await t.c.reset();
  assert.equal(writes, 0);
  assert.equal(t.c.getSnapshot().preferenceUnknown, false);
  release();
  await refreshing;
  await t.c.toggle("alice-mix", "hidden");
  assert.equal(writes, 1);
  assert.equal(t.c.getSnapshot().preferenceUnknown, true);
});
test("a refresh begun before a verified worker projection cannot overwrite that newer playlist state", async () => {
  let reads = 0,
    releaseRead,
    releaseOperation;
  const t = setup(
    async (path) =>
      path.startsWith("/api/operations/")
        ? new Promise((resolve) => {
            releaseOperation = () =>
              resolve(
                Response.json({
                  success: true,
                  operation: {
                    ...op(1, "succeeded"),
                    result: {
                      success: true,
                      playlist: { id: "alice-mix", total_tracks: 10 },
                      playlist_state: { current_index: 0 },
                    },
                  },
                }),
              );
          })
        : Response.json(
            { success: true, operation_id: 1, operation: op() },
            { status: 202 },
          ),
    async () =>
      ++reads === 2
        ? new Promise((resolve) => {
            releaseRead = () => resolve(Response.json(initial));
          })
        : Response.json(initial),
  );
  await t.c.load();
  const id = await t.c.begin("alice-mix", "shuffle");
  await wait();
  await t.c.dispatch(id);
  const refreshing = t.c.load(true);
  releaseOperation();
  await wait();
  assert.equal(t.c.getSnapshot().context.sections.favorites[0].track_count, 10);
  releaseRead();
  await refreshing;
  assert.equal(t.c.getSnapshot().context.sections.favorites[0].track_count, 10);
  assert.match(t.c.getSnapshot().error, /changed while refreshing/i);
});
