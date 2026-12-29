// Run from web/ with node --test tests/workshop-checkpoint-browser/checkpoints.mjs
// after installing the Playwright Chromium headless shell.
import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

let browser, server, origin;
const week = 7 * 24 * 60 * 60 * 1000;
const start = Date.UTC(2026, 11, 19);

before(async () => {
  // A private Vite origin serves only test imports, without loading an app route.
  server = await createServer({
    mode: "fixture", configFile: false, appType: "custom",
    server: { host: "127.0.0.1", port: 0, strictPort: true, hmr: false },
    optimizeDeps: { noDiscovery: true },
  });
  await server.listen();
  origin = server.resolvedUrls.local[0];
  browser = await chromium.launch({ chromiumSandbox: true, ...(process.env.GITHUB_ACTIONS ? { channel: "chrome" } : {}) });
});

after(async () => {
  await browser?.close();
  await server?.close();
});

async function isolated(t) {
  const context = await browser.newContext();
  t.after(() => context.close());
  const unexpected = [];
  await context.route("**/*", route => {
    const url = route.request().url();
    if (url === origin) return route.fulfill({ contentType: "text/html", body: "<!doctype html>" });
    if (url.startsWith(origin + "src/") || url.startsWith(origin + "tests/")) return route.continue();
    unexpected.push(url);
    return route.abort();
  });
  t.after(() => assert.deepEqual(unexpected, []));
  return context;
}

async function tab(context, changes = {}, size = 555) {
  const page = await context.newPage();
  await page.goto(origin);
  await page.evaluate(async ({ changes, size, start }) => {
    const { checkpointStore } = await import("/src/pages/workshop/core/checkpoint-store.ts");
    const { occurrences, moveOccurrence, commitSources } = await import("/src/pages/workshop/core/occurrences.ts");
    const { track } = await import("/tests/workshop-data.mjs");
    const songs = Array.from({ length: size }, (_, i) => track(i + 1));
    songs[1] = track(1, "2026-02-01T00:00:00Z");
    const baseline = occurrences(songs);
    const proof = {
      actor: "fixture-owner", workspaceId: 93, grantScope: "a".repeat(64), consentEpoch: 1,
      ...changes,
    };
    window.active = proof;
    window.time = start;
    window.createStore = (check = () => active) => checkpointStore(active, check, () => time);
    window.connectEditor = async (connect = true) => {
      const { createCheckpointSession } = await import("/src/pages/workshop/core/checkpoint-session.ts");
      const state = { baseline, working: baseline, baselineSnapshotId: "fixture-snapshot",
        staging: [], sourceError: "", retainedSourceWork: [], receipt: null, revision: 0 };
      Date.now = () => time;
      const editor = createCheckpointSession("fixture-target", () => state, () => state.working !== baseline);
      window.openEditor = () => { window.closeEditor = editor.connect(proof, () => active); };
      if (connect) window.openEditor();
      window.editor = editor;
      window.cleanEditor = () => { state.working = baseline; };
      window.edit = (index = 2) => {
        state.working = moveOccurrence(baseline, baseline[index].key, 1);
        state.revision++;
        editor.capture(false, baseline[index].key);
      };
      window.fenceEditor = (key, independent = async () => false) => {
        const desired = state.working.map(row => row.uri);
        return editor.fence(key, { track_uris: desired }, desired, () => true, independent);
      };
    };
    window.store = createStore();
    window.read = (id = "fixture-target", snapshot = "fixture-snapshot", adapter = store) =>
      adapter.read(id, baseline, snapshot);
    window.traceCheckpointRead = async ({ onProof, onCommit, run = () => read() } = {}) => {
      const transaction = IDBDatabase.prototype.transaction;
      const digest = crypto.subtle.digest;
      const events = [];
      let transactions = 0;
      IDBDatabase.prototype.transaction = function (...args) {
        const tx = transaction.apply(this, args);
        const number = ++transactions;
        events.push(`transaction ${number} started`);
        tx.addEventListener("complete", () => {
          events.push(`transaction ${number} committed`);
          onCommit?.(number, events);
        });
        return tx;
      };
      crypto.subtle.digest = async function (algorithm, bytes) {
        const output = await digest.call(this, algorithm, bytes);
        const [, , , order, sources] = JSON.parse(new TextDecoder().decode(bytes));
        if (Array.isArray(order) && Array.isArray(sources)) {
          events.push("occurrence digest finished");
          onProof?.(events);
        }
        return output;
      };
      try {
        const reply = await run(events);
        events.push("read returned");
        return { reply, events };
      } finally {
        IDBDatabase.prototype.transaction = transaction;
        crypto.subtle.digest = digest;
      }
    };
    window.write = (version, id = "fixture-target", moves = 14) => {
      let working = baseline;
      for (let i = 1; i < moves; i++) working = moveOccurrence(working, working.at(-1).key, 3);
      working = moveOccurrence(working, baseline[1].key, 1);
      return store.write(id, version, {
        baseline, working, snapshot: "fixture-snapshot", coverage: "complete", staging: [],
        request: "fixture-request", credential: "fixture-credential",
      });
    };
    window.inspect = async (id) => {
      const { rows, ...header } = await read(id);
      return rows ? { ...header, sources: commitSources(baseline, rows).sources } : header;
    };
    window.openCheckpointDb = () => {
      const request = indexedDB.open("raccoon.fm.workshop.checkpoints");
      return new Promise((resolve, reject) => {
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
    };
    window.dump = async () => {
      const db = await openCheckpointDb();
      const all = {};
      const tx = db.transaction(["orders", "consent"]);
      for (const name of ["orders", "consent"]) {
        const store = tx.objectStore(name);
        const values = store.getAll();
        const keys = store.getAllKeys();
        values.onsuccess = () => all[name] = values.result;
        keys.onsuccess = () => all[name + "Keys"] = keys.result;
      }
      await new Promise((resolve, reject) => { tx.oncomplete = resolve; tx.onabort = reject; });
      db.close();
      return all;
    };
  }, { changes, size, start });
  return page;
}

async function optIn(page) {
  assert.deepEqual(await page.evaluate(() => store.optIn()), { kind: "enabled" });
  const result = await page.evaluate(() => inspect());
  assert.equal(result.kind, "empty");
  return result.version;
}

test("off by default, same-login reopen restores 14 moves, other browsers and logins stay isolated", async t => {
  const context = await isolated(t);
  const first = await tab(context);
  assert.deepEqual(await first.evaluate(() => store.visit()), { kind: "off" });
  assert.deepEqual(await first.evaluate(() => inspect()), { kind: "off" });
  assert.deepEqual(await first.evaluate(() => write({ revision: 0 })), { kind: "off" });
  assert.deepEqual(await first.evaluate(() => dump()), { orders: [], consent: [], ordersKeys: [], consentKeys: [] });
  const version = await optIn(first);
  const written = await first.evaluate(v => write(v), version);
  assert.equal(written.kind, "committed");
  await first.close();

  const reopened = await tab(context);
  assert.deepEqual(await reopened.evaluate(() => store.visit()), { kind: "enabled" });
  const result = await reopened.evaluate(() => inspect());
  assert.equal(result.kind, "order");
  assert.deepEqual(result.version, written.version);
  assert.deepEqual(result.sources, [
    1, 0, ...Array.from({ length: 13 }, (_, i) => i + 542),
    ...Array.from({ length: 540 }, (_, i) => i + 2),
  ]);
  const raw = await reopened.evaluate(() => dump());
  assert.equal(raw.orders.length, 1);
  assert.doesNotMatch(JSON.stringify(raw), /fixture-|a{64}|Example Artist|Example Album|Track 1|2026-02/);
  assert.match(raw.ordersKeys[0][0], /^[a-f0-9]{64}$/u);
  assert.match(raw.ordersKeys[0][1], /^[a-f0-9]{64}$/u);
  for (const change of [{ actor: "bob" }, { workspaceId: 94 }, { grantScope: "b".repeat(64) }, { grantScope: null }]) {
    const other = await tab(context, change);
    assert.deepEqual(await other.evaluate(() => inspect()), { kind: "off" });
    if (change.grantScope !== null) await optIn(other);
    await other.close();
  }
  const elsewhere = await tab(await isolated(t));
  await optIn(elsewhere);
  assert.deepEqual(await reopened.evaluate(() => inspect()), result);
});

test("two tabs race on one revision, then Delete now blocks stale writes and leaves another playlist intact", async t => {
  const context = await isolated(t);
  const a = await tab(context);
  const b = await tab(context);
  const startVersion = await optIn(a);
  const fromB = await b.evaluate(() => inspect());
  const results = await Promise.all([
    a.evaluate(v => write(v), startVersion),
    b.evaluate(v => write(v, "fixture-target", 2), fromB.version),
  ]);
  assert.deepEqual(results.map(r => r.kind).sort(), ["committed", "conflict"]);
  const winner = await a.evaluate(() => inspect());
  assert.equal(winner.sources[2], results[0].kind === "committed" ? 542 : 554);
  const newer = await b.evaluate(v => write(v, "fixture-target", 3), winner.version);
  assert.equal(newer.kind, "committed");
  assert.equal((await a.evaluate(() => dump())).orders.length, 1);
  assert.equal((await a.evaluate(v => store.deleteNow("fixture-target", v), winner.version)).kind, "conflict");
  const other = await a.evaluate(() => inspect("another-playlist"));
  assert.equal((await a.evaluate(v => write(v, "another-playlist"), newer.version)).kind, "conflict");
  assert.equal((await a.evaluate(v => write(v, "another-playlist"), other.version)).kind, "committed");
  assert.equal((await a.evaluate(v => store.deleteNow("fixture-target", v), newer.version)).kind, "committed");
  for (const stale of [startVersion, winner.version, newer.version])
    assert.equal((await b.evaluate(v => write(v), stale)).kind, "conflict");
  assert.equal((await b.evaluate(() => inspect())).kind, "empty");
  assert.equal((await b.evaluate(() => inspect("another-playlist"))).kind, "order");
  assert.equal((await a.evaluate(() => dump())).orders.filter(entry => entry.order).length, 1);
});

test("expiry runs on the next visit exactly seven days after the last edit, unaffected by reads", async t => {
  const context = await isolated(t);
  const a = await tab(context);
  const version = await optIn(a);
  const first = await a.evaluate(v => write(v), version);
  await a.evaluate(() => { time += 12345; });
  const second = await a.evaluate(v => write(v), first.version);
  assert.equal(second.kind, "committed");
  await a.close();
  const b = await tab(context);
  await b.evaluate(offset => { time += offset; }, week + 12344);
  const before = await b.evaluate(() => inspect());
  assert.equal(before.editedAt, start + 12345);
  await b.evaluate(() => { time++; });
  assert.equal((await b.evaluate(() => store.visit())).kind, "enabled");
  const raw = await b.evaluate(() => dump());
  assert.equal(raw.orders[0].order, null);
  assert.doesNotMatch(JSON.stringify(raw), /spotify:track|fingerprint|editedAt/);
  assert.equal((await b.evaluate(v => write(v), before.version)).kind, "conflict");
  assert.equal((await b.evaluate(() => inspect())).kind, "empty");
});

test("sign-out suspends immediately, fences outstanding work and requires a new consent epoch", async t => {
  const context = await isolated(t);
  const a = await tab(context);
  const b = await tab(context);
  const version = await optIn(a);
  const first = await a.evaluate(v => write(v), version);
  // Hold B's asynchronous encode outside the transaction until A has signed out.
  await b.evaluate(v => {
    const digest = crypto.subtle.digest.bind(crypto.subtle);
    let release;
    const paused = new Promise(resolve => { release = resolve; });
    crypto.subtle.digest = async (...args) => { await paused; return digest(...args); };
    window.resume = release;
    window.pending = write(v);
  }, first.version);
  assert.deepEqual(await a.evaluate(async () => {
    active = null;
    const clearing = store.signOut();
    return [await inspect(), await clearing];
  }), [{ kind: "off" }, { kind: "cleared" }]);
  assert.deepEqual(await b.evaluate(() => { resume(); return pending; }), { kind: "off" });
  assert.deepEqual(await b.evaluate(() => store.optIn()), { kind: "off" });
  assert.deepEqual((await b.evaluate(() => dump())).orders, []);
  const next = await tab(context, { consentEpoch: 2 });
  const enabled = await optIn(next);
  assert.equal((await next.evaluate(v => write(v), first.version)).kind, "conflict");
  assert.equal((await next.evaluate(v => write(v), enabled)).kind, "committed");
  assert.deepEqual(await b.evaluate(() => store.signOut()), { kind: "conflict" });
  assert.equal((await next.evaluate(() => inspect())).kind, "order");
  await next.evaluate(() => { active = { ...active, workspaceId: 999 }; });
  assert.deepEqual(await next.evaluate(() => inspect()), { kind: "off" });
});

test("a failed sign-out fence suspends existing and rebuilt adapters in its document", async t => {
  const context = await isolated(t);
  const a = await tab(context);
  const version = await optIn(a);
  await a.evaluate(v => write(v), version);
  const failed = await a.evaluate(async () => {
    window.sibling = createStore();
    const put = IDBObjectStore.prototype.put;
    IDBObjectStore.prototype.put = () => { throw new Error("Simulated fence failure"); };
    try { return await store.signOut(); }
    finally { IDBObjectStore.prototype.put = put; }
  });
  assert.equal(failed.kind, "unavailable");
  assert.deepEqual(await a.evaluate(() => inspect()), { kind: "off" });
  assert.deepEqual(await a.evaluate(() => read(undefined, undefined, sibling)), { kind: "off" });
  assert.deepEqual(await a.evaluate(() => read(undefined, undefined, createStore())), { kind: "off" });
  assert.deepEqual(await a.evaluate(() => createStore().optIn()), { kind: "off" });
  assert.equal((await a.evaluate(() => dump())).orders.length, 1);
  assert.deepEqual(await a.evaluate(() => store.signOut()), { kind: "cleared" });
  assert.deepEqual((await a.evaluate(() => dump())).orders, []);
  assert.deepEqual(await a.evaluate(() => {
    active = { ...active, consentEpoch: 2 };
    return createStore().optIn();
  }), { kind: "enabled" });
});

test("a failed sign-out purge leaves other tabs fenced, and retry clears the bytes", async t => {
  const context = await isolated(t);
  const a = await tab(context);
  const b = await tab(context);
  const version = await optIn(a);
  const safe = await a.evaluate(v => write(v), version);
  const failed = await a.evaluate(async () => {
    const remove = IDBObjectStore.prototype.delete;
    IDBObjectStore.prototype.delete = () => { throw new Error("Simulated deletion failure"); };
    try { return await store.signOut(); }
    finally { IDBObjectStore.prototype.delete = remove; }
  });
  assert.equal(failed.kind, "purge-failed");
  assert.equal((await b.evaluate(() => dump())).orders.length, 1);
  assert.deepEqual(await b.evaluate(() => inspect()), { kind: "off" });
  assert.deepEqual(await b.evaluate(v => write(v), safe.version), { kind: "off" });
  assert.deepEqual(await b.evaluate(() => store.optIn()), { kind: "off" });
  assert.deepEqual(await a.evaluate(() => store.signOut()), { kind: "cleared" });
  assert.deepEqual((await b.evaluate(() => dump())).orders, []);
});

test("a staged-only transition retains the earlier verified order through a tab close and blocks later moves", async t => {
  const context = await isolated(t);
  const a = await tab(context);
  const version = await optIn(a);
  const safe = await a.evaluate(v => write(v), version);
  const marker = await a.evaluate(v => store.markIncomplete("fixture-target", v), safe.version);
  assert.equal(marker.kind, "committed");
  await a.close();
  const next = await tab(context);
  const earlier = await next.evaluate(() => inspect());
  assert.equal(earlier.coverage, "incomplete");
  assert.equal(earlier.sources[0], 1);
  assert.equal((await next.evaluate(v => write(v), safe.version)).kind, "conflict");
  assert.equal((await next.evaluate(v => write(v), marker.version)).kind, "incomplete");
  assert.deepEqual(await next.evaluate(() => inspect()), earlier);
});

test("a staged-only marker or changed baseline permits conditional deletion without exposing rows", async t => {
  const a = await tab(await isolated(t));
  const version = await optIn(a);
  await a.evaluate(v => store.markIncomplete("fixture-target", v), version);
  const marker = await a.evaluate(() => read());
  assert.equal(marker.kind, "staged-only");
  assert.equal(Object.hasOwn(marker, "rows"), false);
  const deleted = await a.evaluate(v => store.deleteNow("fixture-target", v), marker.version);
  const written = await a.evaluate(v => write(v), deleted.version);
  const changed = await a.evaluate(() => read("fixture-target", "new-snapshot"));
  assert.deepEqual(changed, { kind: "unverified", version: written.version });
  assert.equal((await a.evaluate(v => store.deleteNow("fixture-target", v), changed.version)).kind, "committed");
  assert.equal((await a.evaluate(() => inspect())).kind, "empty");
});

test("Delete now discards a corrupt checkpoint only at the current version and fences stale writes", async t => {
  const a = await tab(await isolated(t));
  const initial = await optIn(a);
  const saved = await a.evaluate(version => write(version), initial);
  const key = (await a.evaluate(() => dump())).ordersKeys[0];
  await a.evaluate(async key => {
    const db = await openCheckpointDb();
    try {
      const tx = db.transaction("orders", "readwrite");
      const orders = tx.objectStore("orders");
      const get = orders.get(key);
      get.onsuccess = () => orders.put({
        ...get.result, order: { ...get.result.order, sources: ["malformed"] },
      }, key);
      await new Promise((resolve, reject) => {
        tx.oncomplete = resolve;
        tx.onabort = () => reject(tx.error);
      });
    } finally {
      db.close();
    }
  }, key);
  const reply = await a.evaluate(() => read());
  assert.deepEqual(reply, { kind: "unverified", version: saved.version });
  assert.equal((await a.evaluate(v => store.deleteNow("fixture-target", v), initial)).kind, "conflict");
  assert.equal((await a.evaluate(v => write(v), reply.version)).kind, "invalid");
  assert.equal((await a.evaluate(v => store.deleteNow("fixture-target", v), reply.version)).kind, "committed");
  assert.equal((await a.evaluate(v => write(v), reply.version)).kind, "conflict");
  assert.equal((await a.evaluate(() => read())).kind, "empty");
  assert.equal((await a.evaluate(() => dump())).orders[0].order, null);
});

test("clock rollback blocks recovery and writes while allowing conditional deletion", async t => {
  const a = await tab(await isolated(t));
  const initial = await optIn(a);
  const saved = await a.evaluate(version => write(version), initial);
  const { reply, events } = await a.evaluate(() => traceCheckpointRead({
    onProof(events) { time -= 1000; events.push("clock changed"); },
  }));
  assert.deepEqual(events, [
    "transaction 1 started", "transaction 1 committed", "occurrence digest finished",
    "clock changed", "transaction 2 started", "transaction 2 committed", "read returned",
  ]);
  assert.deepEqual(reply, { kind: "unverified", version: saved.version });
  assert.deepEqual(await a.evaluate(() => read()), reply);
  assert.equal((await a.evaluate(v => store.deleteNow("fixture-target", v), initial)).kind, "conflict");
  assert.equal((await a.evaluate(v => write(v), reply.version)).kind, "invalid");
  assert.equal((await a.evaluate(v => store.deleteNow("fixture-target", v), reply.version)).kind, "committed");
  assert.equal((await a.evaluate(v => write(v), reply.version)).kind, "conflict");
  assert.equal((await a.evaluate(() => read())).kind, "empty");
});

test("a clock change at the final transaction prevents disclosure", async t => {
  const a = await tab(await isolated(t));
  const initial = await optIn(a);
  const saved = await a.evaluate(version => write(version), initial);
  for (const [offset, expected] of [
    [-1000, { kind: "unverified", version: saved.version }],
    [week, { kind: "conflict" }],
  ]) {
    const { reply, events } = await a.evaluate(({ offset, start }) => {
      time = start;
      return traceCheckpointRead({
        onCommit(number, events) {
          if (number === 2) {
            time += offset;
            events.push("clock changed");
          }
        },
      });
    }, { offset, start });
    assert.deepEqual(events, [
      "transaction 1 started", "transaction 1 committed", "occurrence digest finished",
      "transaction 2 started", "transaction 2 committed", "clock changed", "read returned",
    ]);
    assert.deepEqual(reply, expected);
  }
  assert.equal((await a.evaluate(() => read())).kind, "empty");
});

test("sign-out between the final access and read promise continuations hides the order", async t => {
  const a = await tab(await isolated(t));
  const initial = await optIn(a);
  assert.equal((await a.evaluate(version => write(version), initial)).kind, "committed");
  const result = await a.evaluate(async () => {
    let withdrawal, signOutQueued = false;
    const traced = await traceCheckpointRead({
      run(events) {
        const adapter = createStore(() => {
          if (events.at(-1) === "transaction 2 committed" && !signOutQueued) {
            signOutQueued = true;
            events.push("sign-out queued by final access check");
            queueMicrotask(() => {
              events.push("sign-out started");
              withdrawal = store.signOut();
            });
          }
          return active;
        });
        return read(undefined, undefined, adapter);
      },
    });
    return { ...traced, cleared: await withdrawal };
  });
  assert.deepEqual(result.events, [
    "transaction 1 started", "transaction 1 committed", "occurrence digest finished",
    "transaction 2 started", "transaction 2 committed",
    "sign-out queued by final access check", "sign-out started", "read returned",
  ]);
  assert.deepEqual(result.reply, { kind: "off" });
  assert.deepEqual(result.cleared, { kind: "cleared" });
});

test("aborting checkpoint 14 keeps checkpoint 13, and missing storage or locks never falls back", async t => {
  const context = await isolated(t);
  const a = await tab(context);
  const version = await optIn(a);
  const safe = await a.evaluate(async version => {
    for (let step = 1; step <= 13; step++) {
      version = (await write(version, "fixture-target", step)).version;
    }
    return version;
  }, version);
  assert.equal(safe.revision, 13);
  const before = await a.evaluate(() => inspect());
  const result = await a.evaluate(async v => {
    const put = IDBObjectStore.prototype.put;
    IDBObjectStore.prototype.put = function (...args) {
      const request = put.apply(this, args);
      request.onsuccess = () => this.transaction.abort();
      return request;
    };
    try { return await write(v, "fixture-target", 14); }
    finally { IDBObjectStore.prototype.put = put; }
  }, safe);
  assert.equal(result.kind, "unavailable");
  assert.deepEqual(await a.evaluate(() => inspect()), before);
  for (const feature of ["locks", "indexedDB"]) {
    const b = await tab(context);
    const unavailable = await b.evaluate(async feature => {
      Object.defineProperty(feature === "locks" ? navigator : window, feature, { value: undefined });
      return [await inspect(), await store.optIn(), sessionStorage.length, localStorage.length];
    }, feature);
    assert.deepEqual(unavailable, [{ kind: "unavailable" }, { kind: "unavailable" }, 0, 0]);
  }
});

test("10,000 rows fit one bounded record and preserve the selected copy in a fresh tab", async t => {
  const context = await isolated(t);
  const a = await tab(context, {}, 10_000);
  const version = await optIn(a);
  const cdp = await context.newCDPSession(a);
  const before = await cdp.send("Runtime.getHeapUsage");
  assert.equal((await a.evaluate(v => write(v), version)).kind, "committed");
  const after = await cdp.send("Runtime.getHeapUsage");
  const { usageBreakdown } = await cdp.send("Storage.getUsageAndQuota", { origin });
  const idb = usageBreakdown.find(entry => entry.storageType === "indexeddb");
  t.diagnostic(`Chromium origin IndexedDB usage ${idb?.usage} bytes, JS heap samples ${before.usedSize} → ${after.usedSize} bytes`);
  const bytes = await a.evaluate(async () => new TextEncoder().encode(JSON.stringify((await dump()).orders[0])).length);
  t.diagnostic(`10,000-row IndexedDB record, JSON equivalent ${bytes} UTF-8 bytes`);
  assert.ok(bytes > 0 && bytes < 450_000);
  await a.close();
  const b = await tab(context, {}, 10_000);
  const { sources } = await b.evaluate(() => inspect());
  assert.equal(sources.length, 10_000);
  assert.deepEqual(sources.slice(0, 3), [1, 0, 9987]);
});

test("a save fence survives tab close, protects the earlier order, and settles only its exact revision", async t => {
  const context = await isolated(t);
  const a = await tab(context, {}, 3);
  const empty = await optIn(a);
  const { version: saved } = await a.evaluate(v => write(v), empty);
  const { version: incomplete } = await a.evaluate(v => store.markIncomplete("fixture-target", v), saved);
  const proof = { key: "fixture-request-id", digest: "f".repeat(64) };
  const marked = await a.evaluate(({ incomplete, proof }) =>
    store.fence("fixture-target", incomplete, proof), { incomplete, proof });
  assert.equal(marked.kind, "committed");
  await a.close();

  const b = await tab(context, {}, 3);
  const entry = await b.evaluate(() => read(undefined, "different-spotify-snapshot"));
  assert.deepEqual(entry, { kind: "submission", version: marked.version, submission: proof });
  const refused = await b.evaluate(async ({ entry, incomplete }) => [
    await store.deleteNow("fixture-target", entry.version),
    await store.resolveSubmission("fixture-target", incomplete, true),
    await store.resolveSubmission("fixture-target", entry.version, false),
  ], { entry, incomplete });
  assert.deepEqual(refused.slice(0, 2), [{ kind: "conflict" }, { kind: "conflict" }]);
  assert.equal(refused[2].kind, "committed");
  const earlier = await b.evaluate(() => inspect());
  assert.equal(earlier.coverage, "incomplete");
  assert.deepEqual(earlier.sources, [1, 0, 2]);
  const settled = await b.evaluate(async ({ earlier, proof }) => {
    const fenced = await store.fence("fixture-target", earlier.version, proof);
    return store.resolveSubmission("fixture-target", fenced.version, true);
  }, { earlier, proof });
  assert.equal(settled.kind, "committed");
  assert.equal((await b.evaluate(() => inspect())).kind, "empty");
});

test("an editor drops its in-memory fence after another tab settles that revision", async t => {
  const context = await isolated(t);
  const a = await tab(context, {}, 3);
  await optIn(a);
  await a.evaluate(() => connectEditor());
  await a.waitForFunction(() => editor.getSnapshot().mode === "ready");
  await a.evaluate(() => edit());
  await a.waitForFunction(() => editor.getSnapshot().mode === "kept");
  assert.equal(await a.evaluate(() => fenceEditor("original")), true);

  const b = await tab(context, {}, 3);
  const pending = await b.evaluate(() => read());
  assert.equal(pending.submission.key, "original");
  const settled = await b.evaluate(({ version }) =>
    store.resolveSubmission("fixture-target", version, true), pending);
  assert.equal(settled.kind, "committed");
  // The durable change reaches this editor while its old receipt is pending.
  await a.waitForFunction(() => editor.getSnapshot().mode === "warning");
  await a.evaluate(() => {
    cleanEditor();
    editor.resolve("original", true);
  });
  await a.waitForFunction(() => editor.getSnapshot().mode === "ready");
  await a.evaluate(() => edit());
  await a.waitForFunction(() => editor.getSnapshot().mode === "kept");
  assert.equal(await a.evaluate(() => fenceEditor("second")), true);
  assert.equal((await b.evaluate(() => read())).submission.key, "second");
});

test("storage loss after consent protects a witnessed copy and allows a witnessed empty slot", async t => {
  for (const kept of [false, true]) {
    const context = await isolated(t);
    const page = await tab(context, {}, 3);
    await optIn(page);
    await page.evaluate(() => connectEditor());
    await page.waitForFunction(() => editor.getSnapshot().mode === "ready");
    if (kept) {
      await page.evaluate(() => edit());
      await page.waitForFunction(() => editor.getSnapshot().mode === "kept");
    }
    assert.deepEqual(await page.evaluate(async () => {
      Object.defineProperty(window, "indexedDB", { value: undefined });
      const calls = [];
      const verify = async reason => { calls.push(reason); return true; };
      const first = await fenceEditor("first-probe", verify);
      const warned = editor.getSnapshot().storageUnavailable === true;
      const retry = await fenceEditor("retry-probe", verify);
      return { first, warned, retry, calls };
    }), { first: false, warned: !kept, retry: !kept, calls: kept ? [] : ["unavailable-storage"] });
  }
});

test("a marker replacement during independent preflight blocks a second dispatch", async t => {
  const context = await isolated(t);
  const a = await tab(context, {}, 3);
  const empty = await optIn(a);
  const { version: order } = await a.evaluate(version => write(version), empty);
  const original = { key: "original", digest: "a".repeat(64), orderDigest: "b".repeat(64) };
  const { version: marker } = await a.evaluate(({ order, original }) =>
    store.fence("fixture-target", order, original), { order, original });

  const b = await tab(context, {}, 3);
  await b.evaluate(() => connectEditor());
  await b.waitForFunction(() => editor.getSnapshot().mode === "review");
  await b.evaluate(() => {
    edit();
    window.preflight = false;
    window.dispatch = fenceEditor("independent", () => new Promise(resolve => {
      window.allow = resolve;
      window.preflight = true;
    }));
  });
  await b.waitForFunction(() => preflight);
  const changed = await a.evaluate(async marker => {
    const { version } = await store.resolveSubmission("fixture-target", marker, false);
    return store.fence("fixture-target", version, { key: "replacement", digest: "c".repeat(64) });
  }, marker);
  assert.equal(changed.kind, "committed");
  assert.equal(await b.evaluate(() => { allow(true); return dispatch; }), false);
  assert.equal((await a.evaluate(() => read())).submission.key, "replacement");
});

test("an editor waits for initial recovery authority and saves normally after verified consent is off", async t => {
  const context = await isolated(t);
  const page = await tab(context, {}, 3);
  const empty = await optIn(page);
  await page.evaluate(() => connectEditor(false));
  assert.equal(await page.evaluate(() => editor.awaitingAuthority()), true);
  assert.equal(await page.evaluate(() => fenceEditor("pending-authority")), false);
  await page.evaluate(() => openEditor());
  await page.waitForFunction(() => editor.getSnapshot().mode === "ready");
  assert.equal(await page.evaluate(() => editor.awaitingAuthority()), false);
  assert.equal(await page.evaluate(() => fenceEditor("empty-slot")), true);
  await page.evaluate(() => new Promise((resolve, reject) => {
    const request = indexedDB.deleteDatabase("raccoon.fm.workshop.checkpoints");
    request.onsuccess = () => resolve();
    request.onerror = () => reject(request.error);
  }));
  await page.evaluate(() => editor.recheck());
  assert.equal(await page.evaluate(() => editor.getSnapshot().mode), "off");
  assert.equal(await page.evaluate(() => fenceEditor("consent-is-off")), true);
  assert.equal(empty.revision, 0);
});

test("a tab with cached consent off checks another tab's fence before a save", async t => {
  const context = await isolated(t);
  const a = await tab(context, {}, 3);
  await a.evaluate(async () => {
    Object.defineProperty(window, "BroadcastChannel", { value: undefined });
    await connectEditor();
  });
  await a.waitForFunction(() => editor.getSnapshot().mode === "off");
  const b = await tab(context, {}, 3);
  await optIn(b);
  await b.evaluate(() => connectEditor());
  await b.waitForFunction(() => editor.getSnapshot().mode === "ready");
  await b.evaluate(() => edit());
  await b.waitForFunction(() => editor.getSnapshot().mode === "kept");
  assert.equal(await b.evaluate(() => fenceEditor("original-in-other-tab")), true);

  assert.equal(await a.evaluate(async () => {
    edit();
    return fenceEditor("duplicate", async () => { throw new Error("The order must match before preflight"); });
  }), false);
  assert.equal((await b.evaluate(() => read())).submission.key, "original-in-other-tab");
});



test("a conclusive refusal while recovery is suspended settles after authority returns", async t => {
  const context = await isolated(t);
  const page = await tab(context, {}, 3);
  await optIn(page);
  await page.evaluate(() => connectEditor());
  await page.waitForFunction(() => editor.getSnapshot().mode === "ready");
  await page.evaluate(() => edit());
  await page.waitForFunction(() => editor.getSnapshot().mode === "kept");
  assert.equal(await page.evaluate(() => fenceEditor("before-hide")), true);

  await page.evaluate(() => {
    closeEditor();
    editor.resolve("before-hide", false);
  });
  assert.equal((await page.evaluate(() => read())).submission.key, "before-hide");
  await page.evaluate(() => openEditor());
  await page.waitForFunction(() => editor.getSnapshot().mode === "kept");
  assert.deepEqual((await page.evaluate(() => inspect())).sources, [2, 0, 1]);
  assert.equal(await page.evaluate(() => fenceEditor("fresh-review")), true);
  assert.equal((await page.evaluate(() => read())).submission.key, "fresh-review");
});

test("a stalled recovery check releases editing without permitting an unchecked save", async t => {
  const context = await isolated(t);
  const page = await tab(context, {}, 3);
  await optIn(page);
  await page.evaluate(async () => {
    await connectEditor(false);
    editor.suspendAuthority();
  });
  assert.equal(await page.evaluate(() => editor.awaitingAuthority()), true);
  await page.waitForFunction(() => !editor.awaitingAuthority());
  await page.evaluate(() => edit());
  assert.equal(await page.evaluate(() => fenceEditor("still-unchecked")), false);
  await page.evaluate(() => openEditor());
  await page.waitForFunction(() => editor.getSnapshot().mode === "ready");
  assert.equal((await page.evaluate(() => inspect())).kind, "empty");
});

test("clock rollback hides rows without hiding a live submission fence", async t => {
  const context = await isolated(t);
  const a = await tab(context, {}, 3);
  await optIn(a);
  await a.evaluate(() => connectEditor());
  await a.waitForFunction(() => editor.getSnapshot().mode === "ready");
  await a.evaluate(() => edit());
  await a.waitForFunction(() => editor.getSnapshot().mode === "kept");
  assert.equal(await a.evaluate(() => fenceEditor("pending-save")), true);

  const b = await tab(context, {}, 3);
  await b.evaluate(async () => {
    time--;
    await connectEditor();
  });
  await b.waitForFunction(() => editor.getSnapshot().mode === "review");
  assert.equal((await b.evaluate(() => read())).submission.key, "pending-save");
  assert.equal(await b.evaluate(async () => {
    edit();
    return fenceEditor("same-order", async () => { throw new Error("Matching orders cannot preflight"); });
  }), false);
});

test("suspending after a fence put prevents dispatch and releases the marker on return", async t => {
  const context = await isolated(t);
  const page = await tab(context, {}, 3);
  await optIn(page);
  await page.evaluate(() => connectEditor());
  await page.waitForFunction(() => editor.getSnapshot().mode === "ready");
  await page.evaluate(() => edit());
  await page.waitForFunction(() => editor.getSnapshot().mode === "kept");

  const timing = await page.evaluate(async () => {
    window.originalProof = active;
    const key = "unsent-suspended-save";
    const put = IDBObjectStore.prototype.put;
    const events = [];
    let committed;
    IDBObjectStore.prototype.put = function (value, ...args) {
      const request = put.call(this, value, ...args);
      if (this.name === "orders" && value.submission?.key === key) {
        request.addEventListener("success", () => {
          events.push("put succeeded");
          active = null;
          closeEditor();
          events.push("authority suspended");
        });
        committed = new Promise(resolve => this.transaction.addEventListener("complete", () => {
          events.push("fence committed");
          resolve();
        }));
      }
      return request;
    };
    try {
      if (await fenceEditor(key)) events.push("dispatched");
      else editor.resolve(key, false);
      await committed;
      return events;
    } finally {
      IDBObjectStore.prototype.put = put;
    }
  });
  assert.deepEqual(timing, ["put succeeded", "authority suspended", "fence committed"]);
  assert.deepEqual(await page.evaluate(() => read()), { kind: "off" });

  const other = await tab(context, { grantScope: "b".repeat(64) }, 3);
  await optIn(other);
  assert.equal((await other.evaluate(() => inspect())).kind, "empty");

  await page.evaluate(() => {
    active = originalProof;
    // The view has said "kept" since before the suspension, so only a change from here on counts.
    window.shown = "";
    editor.subscribe(() => { shown = editor.getSnapshot().mode; });
    openEditor();
  });
  await page.waitForFunction(() => shown === "kept", null, { timeout: 2000 });
  assert.deepEqual((await page.evaluate(() => inspect())).sources, [2, 0, 1]);
  assert.equal(await page.evaluate(() => fenceEditor("fresh-review")), true);
  assert.equal((await page.evaluate(() => read())).submission.key, "fresh-review");
});

test("sign-out clears every sign-in's orders and an open tab cannot write one back", async t => {
  const context = await isolated(t);
  const earlier = await tab(context, { grantScope: "b".repeat(64) });
  await earlier.evaluate(async v => write(v), await optIn(earlier));
  const open = await tab(context);
  const written = await open.evaluate(async v => write(v), await optIn(open));
  assert.equal(written.kind, "committed");
  await open.evaluate(async () => {
    const db = await openCheckpointDb();
    const tx = db.transaction("consent", "readwrite");
    tx.objectStore("consent").put("unreadable", "damaged");
    await new Promise(resolve => { tx.oncomplete = resolve; });
    db.close();
  });
  const closing = await tab(context);
  await closing.evaluate(async () => {
    const { clearStoredOrders } = await import("/src/pages/workshop/core/checkpoint-store.ts");
    await clearStoredOrders();
  });
  assert.deepEqual(await open.evaluate(v => write(v), written.version), { kind: "off" });
  assert.deepEqual(await open.evaluate(() => store.optIn()), { kind: "off" });
  const raw = await open.evaluate(() => dump());
  assert.deepEqual(raw.orders, []);
  assert.deepEqual(raw.consent.filter(row => row.activation), []);
});

test("an interrupted order keeps its original edit time and reaches the next Save fence first", async t => {
  const page = await tab(await isolated(t), {}, 3);
  await optIn(page);
  await page.evaluate(() => connectEditor());
  await page.waitForFunction(() => editor.getSnapshot().mode === "ready");
  const result = await page.evaluate(async () => {
    edit();
    const pending = editor.getSnapshot().message;
    closeEditor();
    time += 12345;
    openEditor();
    const admitted = await fenceEditor("after-reconnect");
    const { orders } = await dump();
    return { pending, admitted, slot: orders[0] };
  });
  assert.match(result.pending, /Wait before reloading/);
  assert.equal(result.admitted, true);
  assert.equal(result.slot.submission.key, "after-reconnect");
  assert.equal(result.slot.editedAt, start);
  assert.deepEqual(result.slot.order.sources, [2, 0, 1]);
});

test("an interrupted order cannot revive expired work or replace another tab's order", async t => {
  for (const scenario of ["expired", "newer", "revoked", "mixed"]) {
    const context = await isolated(t);
    const a = await tab(context, {}, 3);
    const version = await optIn(a);
    await a.evaluate(() => connectEditor());
    await a.waitForFunction(() => editor.getSnapshot().mode === "ready");
    await a.evaluate(mixed => {
      edit();
      if (mixed) editor.capture(false, undefined, true);
      closeEditor();
    }, scenario === "mixed");
    if (scenario === "newer") {
      const b = await tab(context, {}, 3);
      assert.equal((await b.evaluate(v => write(v), version)).kind, "committed");
    } else if (scenario === "expired") {
      await a.evaluate(offset => { time += offset; }, week);
    } else if (scenario === "revoked") {
      await a.evaluate(() => store.signOut());
    }
    const before = await a.evaluate(() => dump());
    await a.evaluate(() => { openEditor(); return editor.recheck(); });
    assert.deepEqual(await a.evaluate(() => dump()), before);
    assert.notEqual(await a.evaluate(() => editor.getSnapshot().mode), "kept");
  }
});

test("a suspended write over a kept draft resumes only the latest order of duplicate copies", async t => {
  const page = await tab(await isolated(t), {}, 3);
  await optIn(page);
  await page.evaluate(() => connectEditor());
  await page.waitForFunction(() => editor.getSnapshot().mode === "ready");
  await page.evaluate(() => edit());
  await page.waitForFunction(() => editor.getSnapshot().mode === "kept");
  const lock = "raccoon.fm.workshop.checkpoints";
  await page.evaluate(name => new Promise(held => {
    navigator.locks.request(name, () => new Promise(release => {
      window.release = release;
      held();
    }));
  }), lock);
  await page.evaluate(() => { edit(); edit(1); });
  await page.waitForFunction(async name => (await navigator.locks.query()).pending.some(l => l.name === name), lock);
  assert.equal(await page.evaluate(() => editor.getSnapshot().mode), "saving");
  await page.evaluate(async name => {
    const proof = active;
    closeEditor();
    active = null;
    release();
    // Let the interrupted transaction recheck the suspended proof.
    await navigator.locks.request(name, () => {});
    active = proof;
    openEditor();
    await editor.recheck();
  }, lock);
  assert.deepEqual((await page.evaluate(() => inspect())).sources, [1, 0, 2]);
  assert.equal(await page.evaluate(() => editor.canLeave(3)), true);
});

test("only an explicitly resumed earlier order can be replaced after an interruption", async t => {
  for (const resume of [false, true]) {
    const page = await tab(await isolated(t), {}, 3);
    const version = await optIn(page);
    const saved = await page.evaluate(v => write(v), version);
    const marker = await page.evaluate(v => store.markIncomplete("fixture-target", v), saved.version);
    await page.evaluate(() => connectEditor());
    await page.waitForFunction(() => editor.getSnapshot().mode === "offer");
    const order = await page.evaluate(async confirmed => {
      if (confirmed) editor.adopt(editor.getSnapshot().entry, 0);
      edit();
      closeEditor();
      openEditor();
      await editor.recheck();
      return inspect();
    }, resume);
    assert.equal(order.coverage, resume ? "complete" : "incomplete");
    assert.deepEqual(order.sources, resume ? [2, 0, 1] : [1, 0, 2]);
    assert.equal(order.version.revision, marker.version.revision + Number(resume));
  }
});
