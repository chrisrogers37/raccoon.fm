import { test } from "node:test";
import assert from "node:assert/strict";

test("session bootstrap is single flight and never consumes a notice twice", async () => {
  const { createSessionStore } = await import("../src/auth/session-store.ts");
  let calls = 0;
  const session = {
    success: true,
    signed_in: false,
    user: null,
    workspace: null,
    setup: null,
    notice: {
      code: "login_failed",
      category: "error",
      message: "Please reconnect.",
    },
  };
  const store = createSessionStore(async () => {
    calls++;
    return session;
  });
  await Promise.all([store.load(), store.load()]);
  assert.equal(calls, 1);
  assert.equal(store.getSnapshot().status, "ready");
  store.consumeNotice();
  assert.equal(store.getSnapshot().session.notice, null);
  await store.load();
  assert.equal(calls, 1);
});

test("a fresh proof read supersedes older revalidation and an abandoned read cannot publish", async () => {
  const { createSessionStore } = await import("../src/auth/session-store.ts");
  const { default: session } = await import("../fixtures/valid/session-signed-in.json", { with: { type: "json" } });
  const reads = [];
  const store = createSessionStore((signal) => new Promise((resolve) => reads.push({ signal, resolve })));
  const initial = store.load();
  reads.shift().resolve(session);
  await initial;

  const older = store.revalidateOrThrow();
  assert.equal(store.revalidateOrThrow(), older);
  const grant = new AbortController();
  const fresh = store.revalidate(grant.signal);
  const [olderRead, freshRead] = reads.splice(0);
  assert.equal(freshRead.signal, grant.signal);
  const replacement = { ...session, csrf_token: "replacement" };
  freshRead.resolve(replacement);
  assert.equal(await fresh, replacement);
  olderRead.resolve(session);
  assert.equal(await older, null);
  assert.equal(store.getSnapshot().session, replacement);

  let mounted = true;
  const abandoned = store.revalidate(grant.signal, () => mounted);
  mounted = false;
  reads.shift().resolve(session);
  assert.equal(await abandoned, null);
  assert.equal(store.getSnapshot().session, replacement);
});

test("a disposed proof read cannot replace managed CSRF provenance", async () => {
  const { createServices } = await import("../src/app/services.ts");
  const { default: session } = await import("../fixtures/valid/session-signed-in.json", { with: { type: "json" } });
  const response = (value, status = 200) => new Response(JSON.stringify(value), { status });
  const fresh = { ...session, csrf_token: "renewed" };
  const ignored = {
    ...session,
    csrf_token: "ignored",
    setup: { ...session.setup, spotify_grant_scope: "c".repeat(64) },
  };
  const proofReply = Promise.withResolvers();
  const replies = [
    response(session),
    proofReply.promise,
    response({
      success: false,
      error_code: "session_verification_expired",
      message: "Session verification expired.",
      category: "error",
    }, 400),
    response(fresh),
    response({ success: true, saved: true }),
  ];
  const calls = [];
  const services = createServices(async (path, init) => {
    calls.push([init.method, path, new Headers(init.headers).get("X-CSRFToken")]);
    return replies.shift();
  });
  await services.session.load();
  assert.equal(services.api.getConfirmedGrantScope(session.user.id), session.setup.spotify_grant_scope);
  assert.equal(services.api.getConfirmedGrantScope("another actor"), undefined);

  let mounted = true;
  const controller = new AbortController();
  const proof = services.session.revalidate(controller.signal, () => mounted);
  assert.deepEqual(calls[1], ["GET", "/api/session", null]);
  mounted = false;
  proofReply.resolve(response(ignored));
  assert.equal(await proof, null);
  assert.deepEqual(services.session.getSnapshot(), { status: "ready", session });
  assert.equal(services.api.getConfirmedGrantScope(session.user.id), session.setup.spotify_grant_scope);

  const saved = await services.api.request("/api/settings", { method: "POST", json: {} });
  assert.deepEqual(saved, { status: "completed", data: { success: true, saved: true } });
  assert.deepEqual(services.session.getSnapshot(), { status: "ready", session: fresh });
  assert.deepEqual(calls, [
    ["GET", "/api/session", null],
    ["GET", "/api/session", null],
    ["POST", "/api/settings", session.csrf_token],
    ["GET", "/api/session", null],
    ["POST", "/api/settings", fresh.csrf_token],
  ]);
});

test("task transitions reject reentry while an asynchronous close guard is pending", async () => {
  const { createTransitionGate } =
    await import("../src/components/tasks/task-state.ts");
  const gate = createTransitionGate();
  let release;
  const waiting = gate.run(
    () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  );
  assert.equal(await gate.run(() => true), false);
  release(true);
  assert.equal(await waiting, true);
  assert.equal(await gate.run(() => true), true);
});

test("task scroll restoration is explicit, actor scoped, and absent for ordinary tasks", async () => {
  const { createTaskScrollCache } =
    await import("../src/components/tasks/task-state.ts");
  assert.equal(typeof createTaskScrollCache, "function");
  const cache = createTaskScrollCache();
  cache.save("alice:playlist:history", { scroll: 431, pageScroll: 120 });
  assert.deepEqual(cache.read("alice:playlist:history"), {
    scroll: 431,
    pageScroll: 120,
  });
  assert.deepEqual(cache.read("bob:playlist:history"), {
    scroll: 0,
    pageScroll: 0,
  });
  assert.deepEqual(cache.read(), { scroll: 0, pageScroll: 0 });
  const view = cache.read("alice:playlist:history");
  view.scroll = 0;
  assert.equal(cache.read("alice:playlist:history").scroll, 431);
});

test("rereading keeps the session ready, publishes the new answer and leaves it alone on failure", async () => {
  const { createSessionStore } = await import("../src/auth/session-store.ts");
  const reads = [];
  const store = createSessionStore(() => new Promise((resolve, reject) => reads.push({ resolve, reject })));
  const loading = store.load();
  reads[0].resolve({ signed_in: true });
  await loading;
  const states = [];
  store.subscribe(() => states.push(store.getSnapshot().status));

  const failed = store.reread();
  reads[1].reject(new Error("offline"));
  await assert.rejects(failed, /offline/);
  assert.equal(store.getSnapshot().session.signed_in, true);

  // A later read still in flight does not discard this answer.
  const reread = store.reread();
  const later = store.revalidate();
  reads[2].resolve({ signed_in: false });
  await reread;
  assert.equal(store.getSnapshot().session.signed_in, false);
  reads[3].resolve({ signed_in: false });
  await later;
  assert.deepEqual([...new Set(states)], ["ready"]);
});

test("the startup order sweep is silent where browser storage is missing", async () => {
  const { sweepStoredOrders } = await import("../src/pages/workshop/core/checkpoint-store.ts");
  assert.equal(await sweepStoredOrders(), undefined);
});
