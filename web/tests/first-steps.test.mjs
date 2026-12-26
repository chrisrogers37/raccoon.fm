import test from "node:test";
import assert from "node:assert/strict";
import { signedInHome } from "../src/pages/public/home.ts";

const setup = { spotify_connected: false, spotify_app: "none", spotify_app_pending: false };
const account = { state: "active", connected: false, broken: false, reconnect_ready: true };
const home = (more = {}, status = account) => {
  let reads = 0;
  const read = async () => {
    reads += 1;
    if (status instanceof Error) throw status;
    return status;
  };
  return signedInHome({ ...setup, ...more }, read).then((path) => [path, reads]);
};

test("a signed-in person without a Spotify app goes to the step that sets one up", async () => {
  assert.deepEqual(await home(), ["/setup/3", 1]);
  assert.deepEqual(await home({ spotify_connected: true, spotify_app: "ok" }), ["/library", 0]);
});

test("whoever could not start a connection there goes to Settings, so nobody is sent in a circle", async () => {
  // The session has no app any more as soon as a disconnect starts, but a new connection is refused until it is done.
  assert.deepEqual(await home({}, { ...account, reconnect_ready: false }), ["/settings", 1]);
  // A closed account is reopened in Settings.
  for (const state of ["closing", "closed", "purge_due"])
    assert.deepEqual(await home({}, { ...account, state }), ["/settings", 1], state);
  assert.deepEqual(await home({}, new Error("offline")), ["/settings", 1]);
});

test("an app without a connection is reconnected in Settings", async () => {
  for (const more of [{ spotify_app: "unchecked", spotify_app_pending: true }, { spotify_app: "ok" }, { spotify_app: "broken" }])
    assert.deepEqual(await home(more), ["/settings", 0]);
});
