import { test } from "node:test";
import assert from "node:assert/strict";
import {
  matchPendingRows,
  prepareTasks,
  removeArchiveCopy,
  cancelArchiveCopies,
  confirmedDismissal,
  sourceResult,
  unwatchMessage,
} from "../src/pages/workshop/sources/model.ts";
import { uri } from "./workshop-data.mjs";
test("matching reviewed pending rows preserves display order and deduplicates repeated requests", () => {
  const first = { id: 7, track_uri: uri(1) };
  const second = { id: 8, track_uri: uri(1) };
  const other = { id: 9, track_uri: uri(2) };
  assert.deepEqual(
    matchPendingRows([first, other, second], [second, first, { ...first }]),
    [first, second],
  );
  assert.deepEqual(matchPendingRows([first], []), []);
});

test("matching reviewed pending rows rejects stale and ambiguous identities", () => {
  const first = { id: 7, track_uri: uri(1) };
  const second = { id: 8, track_uri: uri(2) };
  const changed = { ...second, track_uri: uri(3) };
  assert.equal(matchPendingRows([first], [first, second]), null);
  assert.equal(matchPendingRows([first, first], [first, second]), null);
  assert.equal(matchPendingRows([first, first], [first]), null);
  assert.equal(matchPendingRows([first, changed], [first, second]), null);
  assert.equal(matchPendingRows([second, changed], [second]), null);
  assert.equal(matchPendingRows([second], [second, changed]), null);
});

test("unwatching names the routine only if the last source takes it along", () => {
  const source = { id: 6, source_name: null, search_query: "new instrumental", source_playlist_id: null };
  assert.equal(
    unwatchMessage(source, { id: 4, job_type: "raid_and_shuffle" }),
    "Unwatch new instrumental (#6). This is the last source. The routine “Collect and shuffle” (#4) will be deleted with it. Existing inbox tracks remain.",
  );
  for (const [others, text] of [
    ["continue", "The routines linked with it go on without it."],
    ["changed", "The routines linked with it stay stopped, because one of them was changed after they were linked. " +
      "“Let them go on” in Routines starts them again."],
    ["unusable", "The routines linked with it stay stopped, because one of them can't run the way it is set up now."],
    ["no_source", "The routines linked with it stop, because one of them collects too and has no source left."],
  ])
    assert.equal(
      unwatchMessage(source, { id: 4, job_type: "raid_and_shuffle", others }).endsWith(
        `will be deleted with it. ${text} Existing inbox tracks remain.`),
      true, others,
    );
  assert.equal(
    unwatchMessage({ ...source, source_name: "Night discoveries" }, null),
    "Unwatch Night discoveries (#6). Shared routines may change; existing inbox tracks remain.",
  );
  const linked = { unwatch: "3 linked routines use this too. They go on with the change." };
  assert.equal(
    unwatchMessage(source, null, linked),
    `Unwatch new instrumental (#6). ${linked.unwatch} Existing inbox tracks remain.`,
  );
  // The deleted one is linked: its own sentence is enough. It isn't: the linked ones lose the source as well.
  assert.doesNotMatch(unwatchMessage(source, { id: 4, job_type: "raid", others: "continue" }, linked), /use this too/u);
  assert.match(
    unwatchMessage(source, { id: 4, job_type: "raid", others: null }, linked), /deleted with it\. 3 linked routines/u);
});

const staging = [
  {
    kind: "raid_promotion",
    source_playlist_id: "shared",
    pending_rows: [{ id: 7, track_uri: uri(1) }],
  },
  {
    kind: "archive_restore",
    source_playlist_id: "shared",
    track_uris: [uri(2)],
  },
  {
    kind: "archive_append",
    source_playlist_id: "shared",
    track_uris: [uri(3), uri(3)],
    baseline_track_uris: [],
  },
];
test("source review freezes exact IDs, full duplicate order and same-resource removal dependencies", () => {
  let key = 0;
  const work = prepareTasks(
    staging,
    [uri(1), uri(2)],
    {
      target: { id: "target", name: "Target" },
      raid: { id: "shared", name: "Source", snapshot_id: "shared-1", baseline_track_uris: [uri(2), uri(4), uri(4)] },
      archive: {
        id: "shared",
        name: "Archive",
        snapshot_id: "shared-1",
        baseline_track_uris: [uri(2), uri(4), uri(4)],
      },
    },
    () => `key-${++key}`,
  );
  assert.deepEqual(work.tasks[0].body.track_ids, [7]);
  assert.deepEqual(work.tasks[0].body.source_review, { snapshot_id: "shared-1", track_uris: [] });
  assert.deepEqual(work.tasks[1].body.source_review, { snapshot_id: "shared-1", track_uris: [uri(2)] });
  assert.deepEqual(work.tasks[2].body.baseline_track_uris, [uri(4), uri(4)]);
  assert.deepEqual(
    work.tasks[2].dependsOn,
    work.tasks.slice(0, 2).map((x) => x.id),
  );
  assert.deepEqual(work.tasks[2].body.track_uris, [uri(3), uri(3)]);
  assert.ok(Object.isFrozen(work.tasks[2].body.track_uris));
});
test("source review refuses a missing staged URI and never silently follows replacement binding", () => {
  const context = {
    target: { id: "target", name: "Target" },
    raid: { id: "replacement", name: "Replacement" },
    archive: null,
  };
  assert.throws(
    () => prepareTasks(staging.slice(0, 1), [uri(1)], context),
    /changed|original/i,
  );
  assert.throws(
    () =>
      prepareTasks(staging.slice(0, 1), [], {
        ...context,
        raid: { id: "shared", name: "Source" },
      }),
    /missing/i,
  );
});
test("review refuses a single archive or collection selection when the source has another copy", () => {
  const source = { id: "shared", name: "Source", snapshot_id: "shared-1", baseline_track_uris: [uri(1), uri(2), uri(2), uri(1)] };
  const context = { target: { id: "target", name: "Target" }, raid: source, archive: source };
  for (const entry of staging.slice(0, 2)) {
    assert.throws(() => prepareTasks([entry], [uri(1), uri(2)], context), /multiple copies/);
  }
});

test("archive queue counts saved removed occurrences and append-back cancels only excess copies", () => {
  let queue = removeArchiveCopy([], uri(1), 1, 2);
  queue = removeArchiveCopy(queue, uri(1), 0, 2);
  assert.deepEqual(queue, [uri(1), uri(1)]);
  assert.deepEqual(removeArchiveCopy(queue, uri(1), 0, 2), queue);
  assert.deepEqual(cancelArchiveCopies(queue, uri(1), 1, 2), [uri(1)]);
  assert.deepEqual(removeArchiveCopy(queue, uri(2), 0, 0), queue);
});
test("dismissal consumes exact proven IDs even on cleanup failure; unknown receipt never guesses requested identities", () => {
  assert.deepEqual(
    confirmedDismissal(
      {
        database_status: "complete",
        dismissed_ids: [2, 4],
        dismissed_count: 2,
        source_status: "failed",
      },
      [2, 4, 6],
    ),
    [2, 4],
  );
  assert.equal(
    confirmedDismissal(
      {
        database_status: "unknown",
        dismissed_ids: null,
        dismissed_count: null,
      },
      [2],
    ),
    null,
  );
  assert.throws(
    () =>
      confirmedDismissal(
        {
          database_status: "complete",
          dismissed_ids: [99],
          dismissed_count: 1,
        },
        [2],
      ),
    /identity/i,
  );
});
test("inconclusive inspection never upgrades saved source failure or accepts success without exact resource", () => {
  const task = { source: { id: "source", name: "Source" } };
  assert.equal(
    sourceResult(task, { success: true, resource: "other", status: "complete" })
      .status,
    "unknown",
  );
  assert.equal(
    sourceResult(task, {
      success: false,
      resource: "source",
      status: "unknown",
      source_status: "complete",
      database_status: "pending",
      error_code: "database_update_pending",
      retryable: true,
    }).retryable,
    false,
  );
  assert.equal(
    sourceResult(task, {
      success: false,
      resource: "source",
      status: "unknown",
      retryable: true,
    }).retryable,
    false,
  );
  assert.equal(
    sourceResult(task, {
      success: false,
      resource: "source",
      status: "failed",
      source_status: "unknown",
      retryable: true,
    }).retryable,
    false,
  );
});
test("explicit unknown source or database facts cannot be projected as a completed source task", () => {
  const task = { source: { id: "source", name: "Source" } };
  for (const facts of [
    { source_status: "unknown" },
    { database_status: "unknown" },
    { database_status: "failed" },
  ])
    assert.equal(
      sourceResult(task, {
        success: true,
        resource: "source",
        status: "complete",
        ...facts,
      }).status,
      "unknown",
    );
});
