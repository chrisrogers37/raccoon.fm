import test from "node:test";
import assert from "node:assert/strict";
import { createApiClient } from "../src/api/client.ts";
import {
  assertReview,
  libraryAdmission,
  loadReview,
  preference,
  resultFacts,
} from "../src/pages/library/api.ts";
const id = "alice",
  intent = {
    kind: "shuffle",
    form: { algorithm: "BasicShuffle", keep_first: "1" },
  };
const review = {
  version: 1,
  kind: "shuffle",
  label: "Shuffle",
  target: { id, name: "Alice mix" },
  resources: [
    {
      resource: id,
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
    algorithm: { id: "BasicShuffle", name: "Basic" },
    params: { keep_first: 1 },
  },
};
test("fresh review binds playlist, action, algorithm and exact canonical option values", () => {
  assertReview(review, id, intent);
  for (const bad of [
    { ...review, target: { id: "bob", name: "Bob" } },
    { ...review, kind: "undo" },
    { ...review, action: { ...review.action, params: { keep_first: 2 } } },
    { ...review, review_binding: { ...review.review_binding, scope: "bogus" } },
  ])
    assert.throws(() => assertReview(bad, id, intent));
});
test("shuffle confirms only a complete frozen order using the review key", async () => {
  const calls = [];
  const api = createApiClient({
    getCsrfToken: () => "csrf",
    transport: async (path, init) => {
      calls.push({ path, init });
      return Response.json({ success: true, context: review });
    },
  });
  await loadReview(api, id, intent);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, "/api/playlist/alice/live-context");
  assert.equal(JSON.parse(calls[0].init.body).exact_order, true);
  const order = review.action.order;
  const command = libraryAdmission(id, intent, review, order.request_key);
  assert.deepEqual(command.body, { encoding: "json", value: { preview_ref: order.preview_ref, confirmed: true } });
  assert.equal(command.expected.kind, "workshop_commit");
  assert.throws(() => libraryAdmission(id, intent, review, "other-key"));
  for (const position_mapping of [[1, 2, 3], [1, 1, 2], [1, 2], [2, 3, 1], [1, 2, 4]]) {
    const value = { ...review, action: { ...review.action, order: { ...order, position_mapping } } };
    assert.throws(() => assertReview(value, id, intent));
  }
  const noChange = structuredClone(review);
  noChange.action.order = { track_count: 3, pinned_count: 0, pinned_positions: [], move_count: 0,
    position_mapping: [], changes_spotify: false };
  assertReview(noChange, id, intent);
  assert.throws(() => libraryAdmission(id, intent, noChange, "unused"));
});
test("an undo review may say how many rows move, and only as a count", () => {
  const undo = (facts) => ({
    ...review,
    kind: "undo",
    review_binding: { ...review.review_binding, before_order: "b".repeat(64), history: "c".repeat(64) },
    current: { track_count: 2, track_uris: ["one", "two"], loaded_at: "2026-01-01T00:00:00Z" },
    action: {
      current_index: 1, selected_index: 0, desired_track_uris: ["two", "one"],
      summary: { added_count: 0, removed_count: 0, order_changed: true }, ...facts,
    },
  });
  assertReview(undo({}), id, { kind: "undo" });
  assertReview(undo({ move_count: 1, takes_minutes: true }), id, { kind: "undo" });
  assert.throws(() => assertReview(undo({ move_count: "1" }), id, { kind: "undo" }));
});
test("a restore review names every track that goes and binds the snapshot it was read for", () => {
  const restore = { kind: "snapshot_restore" };
  const digest = "b".repeat(64);
  const saved = {
    ...review,
    kind: "snapshot_restore",
    review_binding: { ...review.review_binding, before_order: digest },
    snapshot: { id: 17, created_at: "2025-12-24T21:14:00+00:00", saved_before: "routine",
      unsaved_change_since: true },
    current: { track_count: 2, track_uris: ["one", "two"], loaded_at: "2026-01-01T00:00:00Z" },
    action: {
      desired_track_uris: ["one"],
      removed_tracks: [{ name: "Two", artists: ["Bob"] }],
      summary: { added_count: 0, removed_count: 1, order_changed: false },
    },
  };
  assertReview(saved, id, restore);
  assert.deepEqual(libraryAdmission(id, restore, saved, "key").body.value, {
    reviewed_scope: "a".repeat(64), reviewed_before_order: digest,
  });
  assert.throws(() => libraryAdmission(id, restore, review, "key"), /fresh review/);
  for (const bad of [
    { ...saved, snapshot: null },
    { ...saved, snapshot: { ...saved.snapshot, saved_before: null } },
    { ...saved, snapshot: { ...saved.snapshot, unsaved_change_since: undefined } },
    { ...saved, snapshot: { ...saved.snapshot, created_at: "yesterday" } },
    { ...saved, action: { ...saved.action, removed_tracks: [] } },
    { ...saved, action: { ...saved.action, removed_tracks: [{ name: "Two" }] } },
    { ...saved, review_binding: { ...saved.review_binding, before_order: null } },
  ])
    assert.throws(() => assertReview(bad, id, restore));
});
test("DB preference writes reject unexpected queue admission instead of treating it as saved", async () => {
  const api = createApiClient({
    getCsrfToken: () => "csrf",
    transport: async () => Response.json({ success: true, count: 2 }),
  });
  assert.equal(
    (await preference(api, "order", { playlist_ids: ["alice", "bob"] })).count,
    2,
  );
});
test("result display retains unknown and per-resource/bookkeeping facts without inventing verification", () => {
  assert.deepEqual(resultFacts(null).resources, []);
  const facts = resultFacts({
    message: "Needs review",
    operation: {
      resources: [
        {
          resource: "alice",
          status: "unknown",
          verification: "ordered",
          affected_count: null,
          error_code: "verification_failed",
        },
      ],
      bookkeeping: [
        { kind: "session_history", status: "failed", affected_count: 0 },
      ],
    },
  });
  assert.equal(facts.resources[0].status, "unknown");
  assert.equal(facts.resources[0].count, null);
  assert.equal(facts.bookkeeping[0].name, "Saved playlist history");
});
test("a review refuses mismatched resource domains, required history, malformed scalar options and load timestamps", () => {
  for (const value of [
    {
      ...review,
      resources: [
        { ...review.resources[0], mutation_type: "metadata", field: "public" },
      ],
    },
    { ...review, required_bookkeeping: [] },
    { ...review, current: { ...review.current, loaded_at: "not a timestamp" } },
    { ...review, action: { ...review.action, params: { keep_first: [1] } } },
  ])
    assert.throws(() => assertReview(value, id, intent));
});
test("read-only inspection preserves mismatch facts on normalized HTTP502 and verifies exact duplicate order, never inferring a shuffle intent", async () => {
  const { inspectCurrent } = await import("../src/pages/library/api.ts");
  const calls = [];
  let current = [
    "spotify:track:alice",
    "spotify:track:alice",
    "spotify:track:bob",
  ];
  const api = createApiClient({
    getCsrfToken: () => "csrf",
    transport: async (path, init) => {
      const body = JSON.parse(init.body);
      calls.push({ path, body });
      const match =
        JSON.stringify(body.desired_track_uris) === JSON.stringify(current);
      return Response.json(
        {
          success: match,
          inspection_only: true,
          message: match
            ? "Current order matches."
            : "Current contents do not establish the earlier outcome.",
          category: match ? "success" : "error",
          ...(match ? {} : { error_code: "upstream_error" }),
          operation: {
            kind: "track_inspection",
            aggregate_status: match ? "complete" : "unknown",
            error_code:
              !Object.hasOwn(body, "desired_track_uris")
                ? "intent_unavailable"
                : match
                  ? null
                  : "intent_not_observed",
            resources: [
              {
                resource: "alice",
                status: match ? "not_required" : "unknown",
                current_track_uris: current,
              },
            ],
          },
        },
        { status: match ? 200 : 502 },
      );
    },
  });
  assert.equal(
    (
      await inspectCurrent(api, "alice", {
        kind: "tracks",
        desired_track_uris: null,
      })
    ).status,
    "unavailable",
  );
  assert.equal(
    (
      await inspectCurrent(api, "alice", {
        kind: "tracks",
        desired_track_uris: [
          "spotify:track:alice",
          "spotify:track:bob",
          "spotify:track:alice",
        ],
      })
    ).status,
    "mismatch",
  );
  const matched = await inspectCurrent(api, "alice", {
    kind: "tracks",
    desired_track_uris: current,
  });
  assert.equal(matched.status, "match");
  assert.equal(calls.length, 3);
  assert.equal(calls[0].path, "/api/playlist/alice/inspect-live");
  assert.deepEqual(
    matched.raw.operation.resources[0].current_track_uris,
    current,
  );
});
test("a privacy inspection cannot verify a missing intent even if an invalid response claims a null match", async () => {
  const { inspectCurrent } = await import("../src/pages/library/api.ts");
  const api = createApiClient({
    getCsrfToken: () => "csrf",
    transport: async () =>
      Response.json({
        success: true,
        inspection_only: true,
        message: "Invalid null match",
        public: null,
        operation: {
          kind: "privacy",
          aggregate_status: "complete",
          resources: [
            {
              resource: "alice",
              status: "not_required",
              current_metadata: { public: null },
            },
          ],
        },
      }),
  });
  assert.equal(
    (
      await inspectCurrent(api, "alice", {
        kind: "privacy",
        desired_public: null,
      })
    ).status,
    "failed",
  );
});
