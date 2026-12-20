import test from "node:test";
import assert from "node:assert/strict";
import {
  parseNavigation,
  normalizeRow,
  deletionMessage,
  activationBody,
  stageChange,
  readContinuation,
  makeContinuation,
  operationLabel,
  listDeepLink,
  safeAvailableDetail,
  parseSetup,
  countInputs,
} from "../src/pages/routines/model.ts";
import { createRoutinesFixtures } from "../src/fixtures/routines.ts";
import { createLibraryFixtures } from "../src/fixtures/library.ts";
import signedIn from "../fixtures/valid/session-signed-in.json" with { type: "json" };
import routinesSeed from "../fixtures/routines/initial.json" with { type: "json" };
import { createApiClient } from "../src/api/client.ts";
import { createRoutineClient } from "../src/pages/routines/client.ts";
import {
  clearRoutineContinuation,
  readRoutineStorage,
  ROUTINE_CONTINUATION_KEY,
  STARTER_DRAFT_KEY,
  STARTER_PENDING_KEY,
  starterStorageFallback,
  writeRoutineStorage,
} from "../src/auth/browser-storage.ts";

test("existing tab data survives the rename and is cleared under both versions on sign-out", (t) => {
  const records = new Map([
    ["shuffify:react-routine-continuation:v1", "previous choices"],
    ["shuffify:starter-draft:v1", "previous draft"],
    ["shuffify:starter-pending:v1", "previous pending"],
    ["unrelated", "other data"],
  ]);
  const savedWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: { sessionStorage: {
      getItem: key => records.get(key) ?? null,
      setItem: (key, value) => records.set(key, value),
      removeItem: key => records.delete(key),
    } },
  });
  t.after(() => {
    if (savedWindow) Object.defineProperty(globalThis, "window", savedWindow);
    else delete globalThis.window;
  });

  assert.equal(readRoutineStorage(ROUTINE_CONTINUATION_KEY), "previous choices");
  assert.equal(readRoutineStorage(STARTER_PENDING_KEY), "previous pending");
  writeRoutineStorage(ROUTINE_CONTINUATION_KEY, "updated choices");
  assert.equal(records.has("shuffify:react-routine-continuation:v1"), false);
  assert.equal(records.get(ROUTINE_CONTINUATION_KEY), "updated choices");
  clearRoutineContinuation();
  assert.deepEqual([...records], [["unrelated", "other data"]]);
});

test("sign-out clears both in-document starter records when storage is blocked", (t) => {
  const savedWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      get sessionStorage() {
        throw new Error("Storage blocked");
      },
    },
  });
  t.after(() => {
    starterStorageFallback.clear();
    if (savedWindow) Object.defineProperty(globalThis, "window", savedWindow);
    else delete globalThis.window;
  });
  starterStorageFallback.set(STARTER_DRAFT_KEY, "draft");
  starterStorageFallback.set(STARTER_PENDING_KEY, "pending");
  clearRoutineContinuation();
  assert.equal(starterStorageFallback.size, 0);
});

test("deep links accept exact positive IDs and finite origin codes only", () => {
  assert.deepEqual(parseNavigation("?schedule_id=12&from=routines"), {
    scheduleId: 12,
    origin: "routines",
  });
  for (const value of ["0", "-1", "１２", "1.1", "9007199254740993", "x"])
    assert.throws(() => parseNavigation("?schedule_id=" + value));
  assert.throws(() => parseNavigation("?origin=https://outside.invalid"));
});
test("row state normalization reads the state code only and checks exact identities", () => {
  const row = {
    schedule_id: 7,
    schedule: { id: 7, target_playlist_id: "target" },
    definition: { target_playlist_id: "target" },
    schedule_revision: "a".repeat(64),
    timing: {},
    registration: {},
    state: "paused",
  };
  assert.equal(normalizeRow(row).state, "paused");
  assert.equal(normalizeRow(row).state_label, "Paused");
  assert.throws(() =>
    normalizeRow({ ...row, schedule: { ...row.schedule, id: 8 } }),
  );
  for (const value of [
    { ...row, state: "Paused" },
    { ...row, state: "Paused", state_code: "paused" },
    { ...row, state: "maybe" },
    { ...row, state: "deleted" },
  ])
    assert.throws(() => normalizeRow(value));
});
test("the routines client prioritizes only a requested exact card and validates its proof", async () => {
  const paths = [];
  const client = createRoutineClient(createApiClient({
    transport: async (path) => {
      paths.push(path);
      return Response.json(routinesSeed.list);
    },
  }));
  await client.list();
  await client.list(21);
  assert.deepEqual(paths, ["/api/routines", "/api/routines?routine_id=21"]);
  const row = routinesSeed.list.routines[0];
  const progress = { state: "verified", execution_id: 41, changed_positions: 2 };
  assert.deepEqual(normalizeRow({ ...row, starter_progress: progress }).starter_progress, progress);
  assert.throws(() => normalizeRow({
    ...row, starter_progress: { ...progress, execution_id: null },
  }), { name: "ProtocolError" });
});
test("the three routine proof readers send a checked grant and omit it for legacy callers", async () => {
  const backend = createRoutinesFixtures("routines-happy");
  for (const grant of [undefined, "b".repeat(64)]) {
    const headers = new Map();
    const api = createApiClient({
      transport: async (path, init) => {
        headers.set(path, new Headers(init.headers).get("X-Spotify-Grant-Scope"));
        return backend(path, init.method, init);
      },
    });
    const client = createRoutineClient(api, grant);
    await client.latest();
    await client.runReview(1);
    await client.history(1);
    assert.deepEqual([...headers], [
      ["/api/schedules/latest-results", grant ?? null],
      ["/api/schedules/1/run-context", grant ?? null],
      ["/api/schedules/1/history", grant ?? null],
    ]);
  }
});
test("an activation reply's state is its code, a deleted replay's included", async () => {
  const activate = (fields) =>
    createRoutineClient(
      createApiClient({
        getCsrfToken: () => "fixture",
        transport: async () =>
          Response.json({
            success: true,
            accepted: true,
            replayed: true,
            schedule_id: 7,
            accepted_at: "2026-11-20T00:00:00Z",
            schedule: null,
            ...fields,
          }),
      }),
    ).activate("target", { schedule_id: 7 });
  const deleted = await activate({ state: "deleted" });
  assert.equal(deleted.state, "deleted");
  await assert.rejects(activate({ state: "Deleted" }), {
    name: "ProtocolError",
  });
});
test("activation sends the exact normalized definition and signed intent with original request key", () => {
  const request = {
    request_key: "stable",
    definition: { job_type: "shuffle" },
    schedule_id: 7,
    expected_revision: "a".repeat(64),
    create_another: false,
  };
  const review = {
    definition: { job_type: "shuffle", algorithm_params: { keep_first: 2 } },
    intent: { signed: "authored" },
    dependency_revision: "b".repeat(64),
    schedule_revision: "a".repeat(64),
    candidate_schedule_ids: [],
  };
  const result = activationBody(request, review);
  assert.deepEqual(result.definition, review.definition);
  assert.deepEqual(result.intent, review.intent);
  assert.equal(result.request_key, "stable");
  assert.throws(() =>
    activationBody(request, { ...review, schedule_revision: "c".repeat(64) }),
  );
  assert.throws(() =>
    activationBody(
      { ...request, schedule_id: null, expected_revision: null },
      { ...review, schedule_revision: null, candidate_schedule_ids: [5] },
    ),
  );
});
test("setup stages one change per subject, retaining unrelated draft and server acknowledgment boundary", () => {
  const first = stageChange([], { op: "set_drip", drip_count: 3 });
  assert.deepEqual(stageChange(first, { op: "set_drip", drip_count: 4 }), [
    { op: "set_drip", drip_count: 4 },
  ]);
  assert.equal(
    stageChange(first, { op: "pair_archive", playlist_id: "archive" }).length,
    2,
  );
});
test("continuation is bounded and bound to signed-in owner/target/exact edit revision, without signed intent", () => {
  const draft = {
    job_type: "shuffle",
    algorithm_name: "BasicShuffle",
    algorithm_params: { keep_first: 1 },
    timing: { kind: "interval", interval: "daily", timezone: "UTC" },
  };
  const value = makeContinuation(
    "owner",
    "target",
    7,
    "a".repeat(64),
    "routines",
    draft,
    1000,
  );
  assert.equal(
    readContinuation(JSON.stringify(value), "owner", "target", 1500).scheduleId,
    7,
  );
  assert.equal(
    readContinuation(JSON.stringify(value), "other", "target", 1500),
    null,
  );
  assert.equal(
    readContinuation(JSON.stringify(value), "owner", "target", 2000000),
    null,
  );
  assert.equal("intent" in value, false);
});
test("delete confirms the displayed revision and intent and checks the receipt's exact ID", async () => {
  const fixture = createRoutinesFixtures("routines-happy");
  const writes = [];
  const grant = "b".repeat(64);
  const client = createRoutineClient(createApiClient({
    getCsrfToken: () => "fixture-csrf-token",
    transport: async (path, init) => {
      if (init.method === "DELETE") writes.push([path, init]);
      return fixture(path, init.method, init);
    },
  }), grant);
  const row = (await client.list()).routines[0];
  assert.match(deletionMessage({ ...row, graph: { role: "linked" } }), /remaining routines/);
  await assert.rejects(client.remove({ ...row, delete_intent: undefined }), /Reload routines/);
  assert.equal(writes.length, 0);
  await client.remove(row);
  assert.equal(writes.length, 1);
  const [[path, init]] = writes;
  assert.equal(path, `/api/schedules/${row.schedule_id}`);
  assert.equal(new Headers(init.headers).get("X-Spotify-Grant-Scope"), grant);
  assert.deepEqual(JSON.parse(init.body), {
    expected_revision: row.schedule_revision, confirmed: true, intent: row.delete_intent,
  });
  const mismatch = createRoutineClient({
    request: async () => ({ status: "completed", data: { deleted: true, schedule_id: row.schedule_id + 1 } }),
  });
  await assert.rejects(mismatch.remove(row), /could not be confirmed/);
});
test("run request is sent once and carries only reviewed scope and a stable key; queued result stays distinct", async () => {
  const fixture = createRoutinesFixtures("routines-happy");
  const calls = [];
  const api = createApiClient({
    getCsrfToken: () => "fixture-csrf-token",
    transport: async (path, init) => {
      calls.push([path, init]);
      return (
        (await fixture(String(path), init.method, init)) ??
        new Response("{}", { status: 404 })
      );
    },
  });
  const client = createRoutineClient(api);
  const result = await client.run(1, "a".repeat(64), "same-intent");
  assert.equal(result.status, "accepted");
  assert.equal(calls.length, 1);
  assert.equal(
    new Headers(calls[0][1].headers).get("Idempotency-Key"),
    "same-intent",
  );
  assert.deepEqual(JSON.parse(calls[0][1].body), {
    reviewed_scope: "a".repeat(64),
  });
});
test("operation labels preserve Collect and combined declared behavior", () => {
  assert.equal(operationLabel("raid"), "Collect");
  assert.equal(operationLabel("raid_and_drip"), "Collect and add");
});

test("Activity exact History links and card hashes preserve identity", () => {
  assert.equal(listDeepLink("?routine_id=2&view=history", ""), 2);
  assert.equal(listDeepLink("", "#routine-11"), 11);
  assert.throws(() => listDeepLink("?routine_id=２", ""));
});
test("unsafe nested details never become inferred verified facts", () => {
  const detail = {
    detail_status: "available",
    version: 1,
    execution_id: 4,
    steps: [
      { step: "drip", status: "unknown", resources: [null], bookkeeping: [] },
    ],
  };
  assert.equal(safeAvailableDetail(detail, 4), null);
  assert.equal(safeAvailableDetail({ ...detail, steps: [] }, 4), null);
});
test("a repeated accepted run intent returns its original ID", async () => {
  const fixture = createRoutinesFixtures("routines-happy");
  const api = createApiClient({
    getCsrfToken: () => "fixture",
    transport: (path, init) => fixture(String(path), init.method, init),
  });
  const client = createRoutineClient(api),
    first = await client.run(1, "a".repeat(64), "request");
  const second = await client.run(1, "a".repeat(64), "request");
  assert.equal(first.operation.id, second.operation.id);
});


test("composed fixture dispatch preserves a foreign FormData admission and exact replay", async () => {
  const routines = createRoutinesFixtures("library-unknown");
  const library = createLibraryFixtures("library-unknown");
  const transport = async (path, method, init) => {
    const reply = await routines(path, method, init) ?? await library(path, method, init);
    if (!reply) throw Error(`Unhandled fixture request: ${method} ${path}`);
    return reply;
  };
  const form = new FormData();
  form.set("algorithm", "BasicShuffle");
  form.set("keep_first", "1");
  const fields = [...form.entries()];
  const request = {
    body: form,
    headers: {
      "X-CSRFToken": signedIn.csrf_token,
      "Idempotency-Key": "retained-library-request",
    },
  };
  await assert.rejects(transport("/api/shuffle/alice-mix", "POST", request), /Lost admission response/);
  const accepted = await transport("/api/shuffle/alice-mix", "POST", request);
  assert.equal(accepted.status, 202);
  const receipt = await accepted.json();
  assert.equal(receipt.operation.id, 101);
  assert.equal(receipt.operation.kind, "shuffle");
  assert.deepEqual(receipt.operation.targets, ["alice-mix"]);
  assert.deepEqual([...form.entries()], fields);
  let observed;
  for (let index = 0; index < 3; index++) {
    observed = await (await transport("/api/operations/101", "GET", {})).json();
  }
  assert.equal(observed.operation.id, receipt.operation.id);
  assert.equal(observed.operation.state, "succeeded");
  await assert.rejects(transport("/api/not-a-route", "POST", request), /Unhandled fixture request/);
  await assert.rejects(routines("/api/playlist/target/routines/review", "POST", { body: "{" }), SyntaxError);
});
test("the setup pages take each count input's min and max from the context's limits", () => {
  const limits = { max_sources: 10, raid_count: [1, 7], drip_count: [2, 9] };
  assert.deepEqual(countInputs(parseSetup({ ...routinesSeed.setup, limits })), {
    source: { min: 1, max: 7 },
    drip: { min: 2, max: 9 },
  });
  for (const malformed of [
    undefined,
    { raid_count: [1, 7] },
    { raid_count: [7, 1], drip_count: [2, 9] },
    { raid_count: [1, "7"], drip_count: [2, 9] },
    { raid_count: [1, 7, 9], drip_count: [2, 9] },
  ])
    assert.throws(() => parseSetup({ ...routinesSeed.setup, limits: malformed }), /incomplete/u);
});
