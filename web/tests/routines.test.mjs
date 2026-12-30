import test from "node:test";
import assert from "node:assert/strict";
import {
  parseNavigation,
  normalizeRow,
  confirmDeletion,
  deletionReview,
  repairReview,
  activationBody,
  stageChange,
  readContinuation,
  makeContinuation,
  operationLabel,
  listDeepLink,
  safeAvailableDetail,
  parseSetup,
  countInputs,
  changeTimingKind,
  newRoutineDraft,
} from "../src/pages/routines/model.ts";
import { deviceTimeZone, formatNextRun, nextRunDisplay, runTime } from "../src/pages/routines/timingDisplay.ts";
import { basicShuffle, scheduleLabel, sameRules } from "../src/pages/routines/futureRuns.ts";
import { createRoutinesFixtures } from "../src/fixtures/routines.ts";
import { createLibraryFixtures } from "../src/fixtures/library.ts";
import signedIn from "../fixtures/valid/session-signed-in.json" with { type: "json" };
import routinesSeed from "../fixtures/routines/initial.json" with { type: "json" };
import { createApiClient } from "../src/api/client.ts";
import { createRoutineClient } from "../src/pages/routines/client.ts";
import {
  clearRoutineContinuation,
  STARTER_DRAFT_KEY,
  STARTER_PENDING_KEY,
  starterStorageFallback,
} from "../src/auth/browser-storage.ts";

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

const newYork = "America/New_York";
const losAngeles = "America/Los_Angeles";
const fridaySlot = "2026-12-18T09:00:00-05:00";
const fridayNow = Date.parse("2026-12-18T13:59:00Z");

const nextRunLabel = (...args) => nextRunDisplay(...args).label;

function weeklyShuffle(slot = fridaySlot) {
  const row = structuredClone(routinesSeed.list.routines[0]);
  const schedule = { schedule_type: "cron", schedule_value: "0 9 * * fri", timezone: newYork };
  Object.assign(row.schedule, schedule);
  Object.assign(row.definition, schedule);
  row.timing = {
    ...schedule, kind: "weekly", weekday: "fri", time: "09:00", effective_timezone: newYork,
    text: "Every Friday at 09:00 America/New_York", legacy: false, explanation: null,
  };
  row.registration.next_run_at = slot;
  row.registration.effective_timezone = newYork;
  return row;
}

test("a weekly shuffle shows the worker slot in New York, then 6 AM Los Angeles for a 9 AM run", () => {
  const row = weeklyShuffle();
  const slotUtc = "2026-12-18T14:00:00Z";
  const routineTime = formatNextRun(slotUtc, newYork);
  const localTime = formatNextRun(slotUtc, losAngeles);
  assert.equal(nextRunDisplay(row, fridayNow).expiresAt, Date.parse(slotUtc));
  assert.equal(nextRunLabel(row, fridayNow, losAngeles), `${routineTime}\nYour time: ${localTime}`);
  assert.equal(nextRunLabel(row, fridayNow, newYork), routineTime);
  assert.equal(nextRunLabel(row, fridayNow, "America/Toronto"), routineTime);
  const deviceZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  assert.equal(nextRunLabel(row, fridayNow), nextRunLabel(row, fridayNow, deviceZone));
});

test("a new routine starts in the time zone of the device", (t) => {
  const zone = t.mock.method(Intl.DateTimeFormat.prototype, "resolvedOptions", () => ({ timeZone: newYork }));
  assert.equal(deviceTimeZone(), newYork);
  assert.equal(newRoutineDraft().timing.timezone, newYork);
  // Each new draft is its own object and asks again.
  zone.mock.mockImplementation(() => ({ timeZone: losAngeles }));
  assert.equal(newRoutineDraft().timing.timezone, losAngeles);
  zone.mock.mockImplementation(() => ({ timeZone: undefined }));
  assert.equal(deviceTimeZone(), "UTC");
});

test("another kind of timing keeps the time zone", (t) => {
  t.mock.method(Intl.DateTimeFormat.prototype, "resolvedOptions", () => ({ timeZone: losAngeles }));
  const kept = (timing) => changeTimingKind(timing, "weekly").timezone;
  assert.equal(kept({ kind: "interval", timezone: newYork }), newYork);
  assert.equal(kept({ kind: "interval", timezone: "UTC" }), "UTC");
  // A saved routine from before the zones runs in the one the scheduler uses for it.
  assert.equal(kept({ kind: "interval", timezone: null, effective_timezone: "UTC" }), "UTC");
  assert.equal(kept({ kind: "interval", timezone: " " }), losAngeles);
  assert.deepEqual(changeTimingKind({ kind: "daily", time: "18:00", timezone: newYork }, "advanced"), {
    kind: "advanced", interval: "daily", time: "09:00", weekday: "mon", expression: "0 9 * * *", timezone: newYork,
  });
});

test("the local equivalent uses the offset and date at the worker's slot, including DST changes", () => {
  const midnight = "2026-12-18T00:30:00-05:00";
  assert.equal(nextRunLabel(weeklyShuffle(midnight), Date.parse("2026-12-18T00:00:00Z"), losAngeles),
    `${formatNextRun(midnight, newYork)}\nYour time: ${formatNextRun(midnight, losAngeles)}`);

  const phoenix = "America/Phoenix";
  const before = "2026-03-08T01:59:00-08:00";
  const after = "2026-03-08T03:00:00.000000-07:00";
  const row = weeklyShuffle(before);
  row.timing.effective_timezone = row.registration.effective_timezone = losAngeles;
  const now = Date.parse("2026-03-08T09:58:00Z");
  assert.equal(nextRunLabel(row, now, phoenix),
    `${formatNextRun(before, losAngeles)}\nYour time: ${formatNextRun(before, phoenix)}`);
  row.registration.next_run_at = after;
  assert.equal(nextRunDisplay(row, now).expiresAt, Date.parse("2026-03-08T10:00:00Z"));
  assert.equal(nextRunLabel(row, now, phoenix), formatNextRun(after, losAngeles));
});

test("a run's time is in its routine's zone, and an unreadable one is left out", () => {
  const started = "2026-12-25T09:00:00.123456+00:00";
  assert.equal(runTime(started, newYork), formatNextRun(started, newYork));
  assert.match(runTime(started, newYork), /4:00/);
  // The text names its zone, so the viewer's own is not mistaken for the routine's.
  for (const zone of [undefined, null, "Nowhere/Unknown"])
    assert.equal(runTime(started, zone), formatNextRun(started));
  for (const missing of [null, undefined, 7, "", "2026-12-25", "2026-12-25T09:00:00"])
    assert.equal(runTime(missing, newYork), null);
});

test("the slot expires at the scheduled instant and asks for a refresh", () => {
  const row = weeklyShuffle();
  const instant = Date.parse(fridaySlot);
  assert.equal(nextRunDisplay(row, instant).expiresAt, undefined);
  assert.equal(nextRunLabel(row, instant, losAngeles), "Time passed. Refresh for an update.");
  assert.equal(nextRunLabel(row, instant + 1000, losAngeles), "Time passed. Refresh for an update.");
});

test("next run requires a valid offset-bearing worker slot and a known routine timezone", () => {
  for (const slot of [null, "2026-12-18", "2026-12-18T14:00:00", "2026-02-31T14:00:00Z",
    "2026-12-18T24:00:00Z", "2026-12-18T14:00:00+27:30", "not a timestamp"]) {
    const row = weeklyShuffle(slot);
    assert.equal(nextRunDisplay(row, fridayNow).expiresAt, undefined, String(slot));
    assert.equal(nextRunLabel(row, fridayNow, losAngeles), "Unavailable", String(slot));
  }
  const row = weeklyShuffle();
  for (const zone of [null, "", "Invalid/Routine"]) {
    row.timing.effective_timezone = row.registration.effective_timezone = zone;
    assert.equal(nextRunLabel(row, fridayNow, losAngeles), "Unavailable", String(zone));
  }
});

test("paused or unregistered routines and linked children cannot advertise a worker slot", () => {
  const row = weeklyShuffle();
  const fixtures = [
    [{ ...row, state: "paused" }, "Paused"],
    [{ ...row, registration: { ...row.registration, status: "workspace_paused" } }, "Workspace paused"],
    [{ ...row, registration: { ...row.registration, status: "unavailable" } }, "Unavailable"],
    [{ ...row, state: "needs_attention" }, "Unavailable"],
    [{ ...row, schedule: { ...row.schedule, is_enabled: false } }, "Unavailable"],
    [{ ...row, schedule: { ...row.schedule, target_playlist_id: null } }, "Unavailable"],
    [{ ...row, graph: { role: "linked", reason: null } }, "Unavailable"],
    [{ ...row, graph: { role: "anchor", reason: "graph_unverified" } }, "Unavailable"],
  ];
  for (const [hidden, label] of fixtures) {
    assert.equal(nextRunDisplay(hidden, fridayNow).expiresAt, undefined);
    assert.equal(nextRunLabel(hidden, fridayNow, losAngeles), label);
  }
  assert.equal(nextRunDisplay({ ...row, graph: { role: "anchor", reason: null } }, fridayNow).expiresAt, Date.parse(fridaySlot));
});

test("starter pending and due states keep their own explanations when there is no slot", () => {
  const row = weeklyShuffle(null);
  row.state = "needs_attention";
  row.registration.status = "unavailable";
  row.registration.starter_timing = { state: "pending", scheduled_for: null };
  assert.equal(nextRunLabel(row, fridayNow, losAngeles), "Waiting for scheduler registration");
  row.state = "active";
  row.registration.status = "registered";
  row.registration.starter_timing = { state: "due", scheduled_for: fridaySlot };
  assert.equal(nextRunLabel(row, fridayNow, losAngeles), "Catching up");
  row.registration.starter_timing.state = "missed";
  assert.equal(nextRunLabel(row, fridayNow, losAngeles), "Unavailable");
  row.registration.next_run_at = fridaySlot;
  assert.equal(nextRunDisplay(row, fridayNow).expiresAt, Date.parse(fridaySlot));
  row.state = "workspace_paused";
  assert.equal(nextRunLabel(row, fridayNow, losAngeles), "Workspace paused");
});

test("future rules count unlocked songs, distinguish defaults and never invent a scheduled slot", () => {
  const rule = routinesSeed.list.routines[0].definition;
  assert.match(basicShuffle(rule), /first unlocked song in place/);
  assert.equal(basicShuffle({...rule, job_type: "raid_and_shuffle"}), null);
  const inherited = {...rule, algorithm_params: {}};
  const explicit = {...rule, algorithm_params: {keep_first: 0}};
  assert.match(basicShuffle(inherited), /Default/);
  assert.doesNotMatch(basicShuffle(explicit), /Default/);
  assert.equal(sameRules(inherited, explicit), false);
  assert.equal(sameRules(rule, structuredClone(rule)), true);
  const weekly = {...rule, schedule_type: "cron", schedule_value: "0 9 * * fri", timezone: "America/New_York"};
  assert.equal(scheduleLabel(weekly), "Every Friday at 09:00 · America/New_York");
  assert.equal(scheduleLabel({...weekly, advanced_cron: true}), "Custom schedule · 0 9 * * fri · America/New_York");
  assert.equal(scheduleLabel({...weekly, timezone: null}), "Every Friday at 09:00 · Scheduler time zone");
  assert.equal(scheduleLabel({...weekly, timezone: null}, { timing: { legacy: true, effective_timezone: "UTC" } }),
    "Every Friday at 09:00 · Scheduler time zone (UTC)");
  assert.equal(sameRules(weekly, {...weekly, timezone: "UTC"}), false);
  assert.match(scheduleLabel({...weekly, schedule_value: "0 9 * * mon-fri"}), /0 9 \* \* mon-fri/);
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
test("run reviews keep short server windows and accept older response formats", async () => {
  const context = { review_binding: { scope: "a".repeat(64) }, resources: [] };
  const client = createRoutineClient(createApiClient({
    transport: async () => Response.json({ success: true, context }),
  }));
  assert.equal((await client.runReview(1)).localDeadline, undefined);
  context.run_once = { expires_at: "2026-01-01T00:00:07Z" };
  assert.equal((await client.runReview(1)).localDeadline, Date.parse(context.run_once.expires_at));
  context.run_once.request_started_at = "2026-01-01T00:00:00Z";
  const start = Date.now();
  const review = await client.runReview(1);
  assert.ok(review.localDeadline >= start + 7000 && review.localDeadline <= Date.now() + 7000);
  assert.deepEqual(review.run_once, context.run_once);
  context.run_once.expires_at = "invalid";
  await assert.rejects(client.runReview(1), { name: "ProtocolError" });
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
  let body;
  await createRoutineClient({ request: async (_, options) => {
    body = options.json;
    return { status: "completed", data: { deleted: true, schedule_id: row.schedule_id } };
  } }).remove(row, "delete_all");
  assert.equal(body.linked, "delete_all");
});
const chain = (...kinds) => kinds.map((job_type, index) => ({
  schedule_id: 12 + index, definition: { job_type },
  schedule: { is_enabled: true, target_playlist_name: "Evening Mix" },
  timing: { text: "Every day at 4:00 AM", effective_timezone: "America/New_York" },
  graph: { role: index ? "linked" : "anchor", anchor_id: 12, position: index + 1, reason: null },
}));
test("deleting a linked routine offers to let the others go on, or to delete all", () => {
  const rows = chain("raid", "raid_and_drip", "shuffle");
  // The list is not in the order in which they run.
  const review = deletionReview(rows[0], [rows[2], rows[0], rows[1], { ...rows[1], schedule_id: 90, graph: undefined }]);
  assert.match(review.message, /^Collect \(#12\) is linked with Collect and add \(#13\) and Shuffle \(#14\)\./);
  assert.deepEqual(review.choices, [
    { value: "continue", label: "The others go on without it", confirmLabel: "Delete routine",
      help: "Every day at 4:00 AM · America/New_York: Collect and add (#13), then Shuffle (#14)." },
    { value: "delete_all", label: "Delete all of them", confirmLabel: "Delete all 3 routines",
      help: "All 3 routines and their legacy history are deleted." },
  ]);
  const [last] = deletionReview(rows[0], rows.slice(0, 2)).choices;
  assert.equal(last.help,
    "Collect and add (#13) goes on as an ordinary routine: Every day at 4:00 AM · America/New_York.");
});
test("a paused routine among the others is said, because linked ones all wait for it", () => {
  const rows = chain("raid", "raid_and_drip", "shuffle");
  rows[2].schedule.is_enabled = false;
  assert.match(deletionReview(rows[0], rows).choices[0].help,
    /Shuffle \(#14\) is paused, so none of them runs until you resume it\.$/);
  assert.match(deletionReview(rows[0], [rows[0], rows[2]]).choices[0].help, /It stays paused\.$/);
});
test("if the others stay stopped, the question says why and what to do", () => {
  const rows = chain("raid", "raid_and_drip", "shuffle"), first = (others) => {
    rows[0].graph.others = others;
    return deletionReview(rows[0], rows).choices[0];
  };
  const goesOn = first(undefined);  // an older server doesn't send it
  assert.deepEqual(first("continue"), goesOn);
  assert.deepEqual(first("changed"), {
    value: "continue", label: "The others stay, but stopped", confirmLabel: "Delete routine",
    help: "Collect and add (#13) and Shuffle (#14) stay stopped, because one of them was changed after they were linked. " +
      "“Let them go on” starts them again afterwards.",
  });
  assert.equal(first("unusable").help,
    "Collect and add (#13) and Shuffle (#14) stay stopped, because one of them can't run the way it is set up now.");
});
test("only a routine that others are linked with asks for a choice", async () => {
  const [row, other] = chain("raid", "shuffle"), asked = [];
  const dialog = {
    confirm: async (review) => (asked.push(["confirm", review.message]), true),
    choose: async (review) => (asked.push(["choose", review.choices.length]), "delete_all"),
  };
  assert.deepEqual(await confirmDeletion(dialog, row, [row, other]), { linked: "delete_all" });
  assert.deepEqual(await confirmDeletion(dialog, { ...row, graph: undefined }, [row, other]), {});
  // All others are gone already: there is nothing to choose.
  assert.deepEqual(await confirmDeletion(dialog, row, [row]), {});
  assert.deepEqual(asked.map(([kind]) => kind), ["choose", "confirm", "confirm"]);
  assert.match(asked[1][1], /^Delete routine #12 and its legacy history\? The Spotify playlist/);
  const no = { confirm: async () => false, choose: async () => null };
  assert.equal(await confirmDeletion(no, row, [row, other]), null);
  assert.equal(await confirmDeletion(no, row, [row]), null);
});
test("the repair shows what each routine does now, because it approves that", async () => {
  const rows = chain("raid", "raid_and_drip", "shuffle").slice(1);
  rows[0].graph.does = ["Collect up to 5 tracks from src1", "Add up to 3 tracks from New finds"];
  rows[1].graph.does = ["Shuffle the playlist"];
  // The list is not in the order in which they run.
  assert.deepEqual(repairReview(rows[1], [rows[1], rows[0]]), {
    title: "Let them go on?", confirmLabel: "Let them go on",
    message: "These routines go on as they are now, one after the other. Evening Mix, Every day at 4:00 AM · America/New_York:",
    routines: [
      { id: 13, name: "Collect and add (#13)", does: ["Collect up to 5 tracks from src1", "Add up to 3 tracks from New finds"] },
      { id: 14, name: "Shuffle (#14)", does: ["Shuffle the playlist"] },
    ],
  });
  rows[1].schedule.is_enabled = false;
  assert.equal(repairReview(rows[0], rows).message, "These routines go on as they are now, one after the other. " +
    "Shuffle (#14) is paused, so none of them runs until you resume it. Evening Mix, Every day at 4:00 AM · America/New_York:");
  assert.equal(repairReview(rows[0], [rows[0]]).message,
    "Collect and add (#13) goes on as an ordinary routine. Evening Mix, Every day at 4:00 AM · America/New_York:");
  const sent = [];
  const client = createRoutineClient({ request: async (path, options) => {
    sent.push([path, options.method, options.json]);
    return { status: "completed", data: { success: true } };
  } });
  const row = { ...rows[0], schedule_revision: "a".repeat(64) };
  await assert.rejects(client.closeLinks(row), /Reload routines/);
  assert.equal(sent.length, 0);
  const close_intent = { version: 1, issued_at: 1, signature: "c".repeat(64) };
  await client.closeLinks({ ...row, graph: { ...row.graph, close_intent } });
  assert.deepEqual(sent, [["/api/schedules/13/close-links", "POST",
    { expected_revision: row.schedule_revision, intent: close_intent, confirmed: true }]]);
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
  const unread = (unread_sources) => ({ ...detail, steps: [{ ...detail.steps[0], resources: [], unread_sources }] });
  assert.ok(safeAvailableDetail(unread(["Morning Radio"]), 4));
  assert.equal(safeAvailableDetail(unread("Morning Radio"), 4), null);
  const unsaved = (missing_snapshot) => ({ ...detail, steps: [{ ...detail.steps[0], resources: [], missing_snapshot }] });
  assert.ok(safeAvailableDetail(unsaved(""), 4));
  assert.equal(safeAvailableDetail(unsaved(7), 4), null);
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
