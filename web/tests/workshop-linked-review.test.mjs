import test from "node:test";
import assert from "node:assert/strict";
import { selectedStep, stepEffect } from "../src/pages/workshop/sources/linked-review.ts";

const selection = { id: "append", targetOperationId: 100, operationId: null };
const task = {
  id: selection.id, key: "original", kind: "archive_append",
  source: { id: "past", name: "Old favorites" },
  body: { track_uris: ["same", "same"] },
};
const item = { targetOperationId: 100, task };
const action = { id: task.id, key: task.key, kind: "workshop_archive_append", operationId: 101 };

test("a linked review binds the task to the original save, never a child ID or matching playlist", () => {
  const state = {
    retained: [{ ...item, task: { ...task, id: "restore" } }, item],
    actions: [action],
  };
  assert.equal(selectedStep(state, selection), item);
  assert.equal(selectedStep(state, { ...selection, operationId: 101 }), item);
  assert.equal(selectedStep(state, { ...selection, operationId: 102 }), null);
  assert.equal(selectedStep({ ...state, actions: [] }, selection), item);
  assert.equal(selectedStep(state, { ...selection, targetOperationId: 101 }), null);
  assert.equal(selectedStep(state, { ...selection, id: "gone" }), null);
  assert.equal(selectedStep({ ...state, retained: [item, item] }, selection), null);
  for (const actions of [[action, action], [{ ...action, key: "replacement" }], [{ ...action, kind: "other" }]]) {
    assert.equal(selectedStep({ ...state, actions }, selection), null);
  }
});

test("review states the original playlist effect, counting repeated copies and actual removals", () => {
  assert.equal(stepEffect(task), "Add 2 tracks to the end of Old favorites on Spotify.");
  const inbox = { ...task, kind: "raid_promotion", body: { source_review: { track_uris: [] } } };
  assert.match(stepEffect(inbox), /No tracks to remove from Old favorites/);
  assert.equal(stepEffect({ ...inbox, source: null }), "Mark the selected Inbox finds as added.");
  assert.equal(stepEffect({
    ...task, kind: "archive_restore", body: { source_review: { track_uris: ["one"] } },
  }), "Remove 1 matching track from Old favorites on Spotify.");
});
