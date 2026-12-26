import { test, expect } from "@playwright/test";
import { checks, start, open, close, panel } from "./helpers";
import { workshopContext, workshopTrack } from "../../src/fixtures/workshop";
import { nextFrame } from "../next-frame";
checks();
test("move and shuffle replay the same copies with one preview and no writes", async ({ page }) => {
  const calls = await start(page);
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const rows = page.locator("[data-occurrence]");
  const order = () => rows.evaluateAll((items) => items.map((row) => row.getAttribute("data-occurrence")));
  await expect(rows).toHaveCount(3);
  const [first, middle, last] = await order();
  await rows.last().locator("[data-row-actions]").click();
  await button("Move up").press("Enter");
  await nextFrame(page);
  await button("Close actions").press("Enter");
  const moved = [first, last, middle];
  const shuffled = [...moved].reverse();
  await button("Preview shuffle").click();
  await expect(button("Undo shuffle")).toBeVisible();
  expect(await order()).toEqual(shuffled);
  await button("Undo shuffle").press("Enter");
  await expect(button("Undo move")).toBeFocused();
  await expect(button("Redo shuffle")).toBeInViewport({ ratio: 1 });
  await expect(button("Review changes")).toBeInViewport({ ratio: 1 });
  expect(await order()).toEqual(moved);
  await page.keyboard.press("Enter");
  await expect(button("Redo move")).toBeFocused();
  await expect(button("Review changes")).toBeDisabled();
  expect(await order()).toEqual([first, middle, last]);
  await page.keyboard.press("Enter");
  await expect(button("Redo shuffle")).toBeFocused();
  expect(await order()).toEqual(moved);
  await page.keyboard.press("Enter");
  await expect(button("Undo shuffle")).toBeFocused();
  expect(await order()).toEqual(shuffled);
  await button("Undo shuffle").click();
  await rows.first().locator("[data-row-actions]").click();
  await button("Move down").press("Enter");
  await expect(button("Redo shuffle")).toHaveCount(0);
  expect(await order()).toEqual([last, first, middle]);
  expect(calls.filter((call) => call.method !== "GET").map((call) => call.path))
    .toEqual(["/api/workshop/target/preview-shuffle"]);
});

test("a move, two removals and a shuffle step back and forward by button and keyboard", async ({ page }) => {
  const calls = await start(page);
  const context = workshopContext();
  context.tracks = Array.from({ length: 8 }, (_, i) => workshopTrack(i + 1));
  context.playlist.total_tracks = context.tracks.length;
  context.algorithms = [{
    class_name: "BasicShuffle", name: "Basic", description: "Shuffle tracks.", parameters: {},
  }];
  await page.route("**/api/workshop/target", (route) => route.fulfill({ json: context }));
  await page.reload();
  const rows = page.locator("[data-occurrence]");
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const order = () => rows.evaluateAll((items) => items.map((item) => item.getAttribute("data-occurrence")!));
  const remove = async (index: number) => {
    const count = await rows.count();
    await rows.nth(index).locator("[data-row-actions]").click();
    await button("Remove from draft").click();
    await expect(rows).toHaveCount(count - 1);
    await page.keyboard.press("Escape");
  };
  await expect(rows).toHaveCount(8);
  const states = [await order()];
  await expect(button("Edit history")).toHaveCount(0);

  await rows.nth(3).locator("[data-row-actions]").click();
  await button("Move up").click();
  await expect(rows.nth(2)).toHaveAttribute("data-occurrence", states[0]![3]!);
  await page.keyboard.press("Escape");
  states.push(await order());
  await remove(5);
  states.push(await order());
  await remove(0);
  states.push(await order());
  await button("Preview shuffle").click();
  await expect.poll(order).not.toEqual(states[3]);
  states.push(await order());

  await button("Undo shuffle").click();
  await expect.poll(order).toEqual(states[3]);
  await expect(button("Undo removal")).toBeFocused();
  // Fields keep their own Undo.
  const search = page.getByRole("searchbox", { name: /Find song/ });
  await search.fill("x");
  await search.press("Control+z");
  expect(await order()).toEqual(states[3]);
  await search.fill("");
  await button("Undo removal").focus();
  await page.keyboard.press("Control+z");
  await expect.poll(order).toEqual(states[2]);
  await page.keyboard.press("Meta+z");
  await expect.poll(order).toEqual(states[1]);
  await expect(button("Undo move")).toBeVisible();

  const opener = button("Edit history");
  await opener.click();
  const steps = panel(page).getByRole("listitem");
  await expect(steps).toHaveCount(5);
  await expect(steps.nth(0)).toContainText("The playlist as saved on Spotify");
  await expect(steps.nth(1)).toHaveText(/^Moved “.+” from #4 to #3Draft is here$/);
  await expect(steps.nth(2)).toHaveText(/^Removed “.+” from #6Undone$/);
  await expect(steps.nth(3)).toHaveText(/^Removed “.+” from #1Undone$/);
  await expect(steps.nth(4)).toHaveText(/^Shuffled the orderUndone$/);
  await expect(panel(page).locator('[aria-current="step"]')).toHaveCount(1);
  if (test.info().project.name.includes("360")) {
    // The panel covers the draft here, so its keys must not change hidden rows.
    await page.keyboard.press("Control+Shift+z");
    await expect(steps.nth(1)).toContainText("Draft is here");
  }
  await page.keyboard.press("Escape");
  await expect(opener).toBeFocused();
  expect(await order()).toEqual(states[1]);

  await page.keyboard.press("Control+Shift+Z");
  await expect.poll(order).toEqual(states[2]);
  await page.keyboard.press("Control+y");
  await expect.poll(order).toEqual(states[3]);
  await expect(button("Redo shuffle")).toBeVisible();
  // A new edit from here replaces the shuffle that was undone.
  await remove(0);
  await expect(button("Redo shuffle")).toHaveCount(0);
  for (const expected of [states[3], states[2], states[1], states[0]]) {
    await page.keyboard.press("Control+z");
    await expect.poll(order).toEqual(expected);
  }
  await expect(button("Discard draft changes")).toHaveCount(0);
  expect(calls.filter(({ method, path }) => method !== "GET" && !path.endsWith("/preview-shuffle"))).toEqual([]);
});

test("a busy Workshop save displays refusal without the other operation's result", async ({ page }, info) => {
  await start(page);
  let blockerObserved = false;
  await page.route("**/api/workshop/target/commit", route => route.fulfill({
    status: 409, contentType: "application/json", body: JSON.stringify({
      success: false, error_code: "playlist_busy", category: "error",
      message: "This playlist is busy.", operation_id: 7777,
    }),
  }));
  await page.route("**/api/operations/7777", route => {
    blockerObserved = true;
    return route.fulfill({status: 200, contentType: "application/json", body: JSON.stringify({
      success: true, operation: {
        id: 7777, kind: "workshop_commit", state: "succeeded", targets: ["target"],
        started_at: null, completed_at: null, progress: {},
        result: {success: true, message: "Another request's completed result."},
        recovery: {available: false, action: null, reason: null},
      },
    })});
  });
  await page.locator("[data-occurrence]").first().getByRole("button", {name: /^Actions/}).click();
  await page.getByRole("button", {name: "Remove from draft", exact: true}).click();
  await page.getByRole("button", {name: "Review changes", exact: true}).click();
  await page.getByRole("button", {name: "Save to Spotify", exact: true}).click();
  const receipt = page.getByRole("region", {name: "Retained operation", exact: true});
  await expect.poll(() => blockerObserved).toBe(true);
  await receipt.getByText("Operation details", {exact:true}).click();
  await expect(receipt.getByText("refused", {exact: true})).toBeVisible();
  await expect(receipt.getByText("Blocking operation", {exact: true})).toBeVisible();
  await expect(receipt.getByText("Operation result details", {exact: true})).toHaveCount(0);
  await expect(receipt).not.toContainText("Another request's completed result.");
  await info.attach("busy-refusal", {body: await page.screenshot(), contentType: "image/png"});
});
test("opening the snapshot form retries a failed list only once", async ({ page }) => {
  await start(page);
  let reads = 0;
  await page.route("**/api/playlist/target/snapshots?*", async route => {
    reads++;
    await route.fulfill({
      status: reads === 1 || reads > 2 ? 503 : 200,
      contentType: "application/json",
      body: JSON.stringify(reads === 2 ? {success: true, snapshots: []} : {
        success: false, error_code: "read_failed", category: "error",
        message: reads === 1 ? "Snapshot list unavailable." : "Unexpected repeated list request.",
      }),
    });
  });
  await open(page, "Snapshots");
  await expect(panel(page)).toContainText("Snapshot list unavailable.");
  expect(reads).toBe(1);
  await page.getByRole("button", {name: "Take snapshot", exact: true}).click();
  await expect(page.getByRole("textbox", {name: "Snapshot description"})).toBeFocused();
  await expect(panel(page)).toContainText("No snapshots yet.");
  expect(reads).toBe(2);
});
test("all seven dynamic algorithms retain controls and preview only the local duplicate draft", async ({
  page,
}) => {
  const calls = await start(page);
  await open(page, "Shuffle options");
  const select = page.getByRole("combobox", {
    name: "Shuffle algorithm",
    exact: true,
  });
  await expect(select.locator("option")).toHaveCount(7);
  for (const option of await select.locator("option").all()) {
    await select.selectOption((await option.getAttribute("value")) ?? "");
    await expect(
      panel(page).getByRole("button", { name: "Preview shuffle", exact: true }),
    ).toBeVisible();
  }
  await select.selectOption("BasicShuffle");
  await page
    .getByRole("spinbutton", { name: "Number of tracks to keep at start" })
    .fill("1");
  await close(page);
  await open(page, "Shuffle options");
  await expect(
    page.getByRole("spinbutton", { name: "Number of tracks to keep at start" }),
  ).toHaveValue("1");
  await panel(page)
    .getByRole("button", { name: "Preview shuffle", exact: true })
    .click();
  await expect
    .poll(() => calls.filter((c) => c.path.endsWith("preview-shuffle")).length)
    .toBe(1);
  await expect(
    page
      .getByText("Draft changes are local until you review and save.")
      .first(),
  ).toBeAttached();
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(0);
  const body = JSON.parse(
    calls.find((c) => c.path.endsWith("preview-shuffle"))!.body!,
  );
  expect(body.tracks.map((t: { added_at: string }) => t.added_at)).toEqual([
    "2026-01-01T12:00:00Z",
    "2026-01-01T12:00:00Z",
    "2026-02-01T12:00:00Z",
  ]);
});
test("the narrow editing bar shows immediate lock effects and keeps enlarged move controls separate", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 800 });
  await start(page);
  await page.locator("[data-row-actions]").nth(1).click();
  const hint = page.getByText("Applies now", { exact: true });
  await expect(hint).toBeInViewport({ ratio: 1 });
  await expect(hint).toHaveCSS("clip-path", "none");
  await page.evaluate(() => {
    document.styleSheets[0]!.insertRule("html { font-size: 200% !important; }");
  });
  await page.getByRole("button", { name: "Move down", exact: true }).click();
  const input = page.getByLabel("Move to position");
  await expect(input).toHaveValue("3");
  const layout = await input.evaluate((el) => {
    const prefix = el.previousElementSibling!.getBoundingClientRect();
    const field = el.getBoundingClientRect();
    const move = el.closest("form")!.querySelector("button")!.getBoundingClientRect();
    return {
      prefixClear: prefix.right <= field.left + parseFloat(getComputedStyle(el).paddingLeft),
      separate: field.right <= move.left || field.bottom <= move.top,
    };
  });
  expect(layout).toEqual({ prefixClear: true, separate: true });
});
test("distinct-date copies use ordinary lock cycling and an unknown reply requires GET without repeating POST", async ({
  page,
}) => {
  const calls = await start(page, "workshop-tools-lock-lost");
  const first = page.locator("[data-occurrence]").first();
  const sibling = page.locator("[data-occurrence]").nth(2);
  await expect(sibling).toContainText("First Light");
  await first.getByRole("button", { name: /^Actions for / }).click();
  await page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true })
    .click();
  await expect(
    page.locator("#workshop-selection").getByText("The lock change may have completed.", { exact: false }),
  ).toBeVisible();
  await expect(
    page.locator("#workshop-selection").getByRole("button", { name: "Refresh locks", exact: true }),
  ).toBeVisible();
  await page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true })
    .dispatchEvent("click");
  expect(calls.filter((c) => c.path.endsWith("/locks/toggle"))).toHaveLength(1);
  const sent = JSON.parse(
    calls.find((c) => c.path.endsWith("/locks/toggle"))!.body!,
  );
  expect(sent.position).toBe(0);
  expect(sent.added_at).toBe("2026-01-01T12:00:00Z");
  expect(sent).not.toHaveProperty("expected_snapshot_id");
  await page.locator("#workshop-selection").getByRole("button", { name: "Refresh locks", exact: true })
    .click();
  await expect(
    page.locator("#workshop-selection").getByRole("button", { name: "Lock permanently", exact: true }),
  ).toBeVisible();
  // The original row alone is held; the sibling copy stays movable.
  await expect(first.getByRole("button", { name: /^Drag / })).toBeDisabled();
  await expect(sibling.getByRole("button", { name: /^Drag / })).toBeEnabled();
  await page.locator("#workshop-selection").getByRole("button", { name: "Lock permanently", exact: true })
    .click();
  await expect(
    page.locator("#workshop-selection").getByRole("button", { name: "Unlock", exact: true }),
  ).toBeVisible();
  await page.locator("#workshop-selection").getByRole("button", { name: "Unlock", exact: true }).click();
  await expect(
    page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true }),
  ).toBeVisible();
  expect(calls.filter((c) => c.path.endsWith("/locks/toggle"))).toHaveLength(3);
});
test("a stale same-date pin preserves the draft until same-tab Reload and uses the new snapshot", async ({ page }) => {
  await start(page, "workshop-tools-same-date");
  const original = workshopTrack(1);
  const tracks = [workshopTrack(2), original, workshopTrack(1, "2026-01-01T07:00:00-05:00")];
  const timeOrigin = await page.evaluate(() => performance.timeOrigin);
  const sent: unknown[] = [];
  let pin: Record<string, unknown> | null = null;
  await page.route("**/api/workshop/target/current-state", (route) =>
    route.fulfill({ json: {
      success: true, representable: true, loaded_at: "2026-02-02T12:00:00Z",
      snapshot_id: "current-revision", current_tracks: tracks,
      current_track_uris: tracks.map((track) => track.uri),
    } }),
  );
  await page.route("**/api/workshop/target/locks", (route) =>
    route.fulfill({ json: { success: true, locks: pin ? [pin] : [] } }),
  );
  await page.route("**/api/workshop/target/locks/toggle", (route) => {
    const body = route.request().postDataJSON();
    sent.push(body);
    if (sent.length === 1) {
      return route.fulfill({ status: 409, json: {
        success: false, error_code: "stale_pin_baseline", category: "error",
        message: "The selected copy could not be confirmed.",
      } });
    }
    pin = {
      id: 1, spotify_playlist_id: "target", track_uri: body.track_uri,
      position: body.position, added_at: body.added_at, lock_tier: "standard",
      occurrence_snapshot_id: body.expected_snapshot_id,
      created_at: "2026-02-02T12:00:00Z", expires_at: "2099-01-01T00:00:00Z",
    };
    return route.fulfill({ json: { success: true, lock: pin } });
  });

  const rows = page.locator("[data-occurrence]");
  await rows.nth(1).getByRole("button", { name: /^Actions/ }).click();
  await page.locator("#workshop-selection").getByRole("button", { name: "Remove from draft", exact: true }).click();
  const openRow = async (position: number) => {
    const row = rows.nth(position);
    await row.getByRole("button", { name: /^Actions/ }).click();
    return page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true });
  };
  const stale = await openRow(0);
  await stale.click();
  await expect(stale).toBeDisabled();
  await expect(page.locator("#workshop-selection")).toContainText("Check current Spotify, then Reload from Spotify");
  await stale.dispatchEvent("click");
  expect(sent).toEqual([{
    track_uri: original.uri, position: 0, added_at: original.added_at,
    expected_snapshot_id: "fixture-target-initial",
  }]);
  await expect(rows).toHaveCount(2);

  await page.locator("#workshop-selection").getByRole("button", { name: "Open Spotify comparison" }).click();
  const reload = panel(page).getByRole("button", { name: "Reload from Spotify", exact: true });
  await reload.click();
  const confirmation = page.getByRole("dialog", { name: "Reload from Spotify?" });
  await confirmation.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(rows).toHaveCount(2);
  await reload.click();
  await confirmation.getByRole("button", { name: "Discard edits and reload", exact: true }).click();
  await close(page);
  await expect(rows).toHaveCount(3);
  await expect(rows.first()).toContainText("Night Drive");
  await (await openRow(1)).click();
  await expect(rows.nth(1)).toContainText("Held");
  expect(sent[1]).toEqual({
    track_uri: original.uri, position: 1, added_at: original.added_at,
    expected_snapshot_id: "current-revision",
  });
  expect(await page.evaluate(() => performance.timeOrigin)).toBe(timeOrigin);
});
test("Refresh locks cannot make a stale same-date pin safe to change by ID", async ({ page }) => {
  await start(page, "workshop-tools-same-date");
  await open(page, "Track locks");
  await expect(panel(page)).toContainText("No tracks are held.");

  const copy = workshopTrack(1, "2026-01-01T07:00:00-05:00");
  let pinTier = "standard";
  let pinSnapshotId = "fixture-target-initial";
  await page.route("**/api/workshop/target/locks", (route) =>
    route.fulfill({ json: { success: true, locks: [{
      id: 42, spotify_playlist_id: "target", track_uri: copy.uri,
      position: 2, added_at: copy.added_at, lock_tier: pinTier,
      occurrence_snapshot_id: pinSnapshotId,
      created_at: "2026-02-02T12:00:00Z",
      expires_at: pinTier === "super" ? null : "2099-01-01T00:00:00Z",
    }] } }),
  );
  const sent: unknown[] = [];
  await page.route("**/api/workshop/target/locks/toggle", (route) => {
    sent.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: {
      success: false, error_code: "stale_pin_baseline", category: "error",
      message: "The selected copy could not be confirmed.",
    } });
  });

  const refresh = panel(page).getByRole("button", { name: "Refresh locks", exact: true });
  await refresh.click();
  const upgrade = panel(page).getByRole("button", { name: "Lock permanently", exact: true });
  await upgrade.click();
  await expect(panel(page)).toContainText("The selected copy could not be confirmed.");
  expect(sent).toEqual([{
    track_uri: copy.uri, position: 2, lock_id: 42, added_at: copy.added_at,
    expected_snapshot_id: "fixture-target-initial",
  }]);

  pinTier = "super";
  pinSnapshotId = "external-revision";
  await refresh.click();
  await expect(panel(page).getByRole("button", { name: "Remove this lock", exact: true })).toBeEnabled();
  await expect(panel(page).getByRole("button", { name: "Unlock", exact: true })).toHaveCount(0);
  await expect(panel(page)).toContainText("Check current Spotify, then Reload from Spotify");
  await close(page);
  const oldRow = page.locator("[data-occurrence]").nth(2);
  await oldRow.getByRole("button", { name: /^Actions/ }).click();
  await expect(page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true })).toBeDisabled();
  await expect(page.locator("#workshop-selection").getByRole("button", { name: "Open Spotify comparison" })).toBeEnabled();
  expect(sent).toHaveLength(1);
});
test("an unresolved dated lock can be removed without unlocking the other lock", async ({ page }) => {
  await start(page, "workshop-tools-same-date");
  await open(page, "Track locks");
  await expect(panel(page)).toContainText("No tracks are held.");
  const dated = workshopTrack(1);
  const other = workshopTrack(2);
  const unresolved = {
    id: 42, spotify_playlist_id: "target", track_uri: dated.uri, position: 0,
    added_at: dated.added_at,
    lock_tier: "super", created_at: null, expires_at: null,
  };
  const held = {
    id: 43, spotify_playlist_id: "target", track_uri: other.uri, position: 1,
    added_at: other.added_at, lock_tier: "super", created_at: null, expires_at: null,
  };
  let locks = [unresolved, held];
  await page.route("**/api/workshop/target/locks", (route) =>
    route.fulfill({ json: { success: true, locks } }),
  );
  await page.route("**/api/workshop/target/locks/42", (route) => {
    expect(route.request().method()).toBe("DELETE");
    expect(route.request().postData()).toBeNull();
    locks = [held];
    return route.fulfill({ json: { success: true, count: 1 } });
  });
  await panel(page).getByRole("button", { name: "Refresh locks", exact: true }).click();
  const unresolvedCard = panel(page).getByRole("listitem").filter({ hasText: dated.name });
  const heldCard = panel(page).getByRole("listitem").filter({ hasText: other.name });
  await expect(unresolvedCard).toContainText("Pinned copy unconfirmed.");
  await expect(unresolvedCard.getByRole("button", { name: "Unlock", exact: true })).toHaveCount(0);
  await expect(heldCard.getByRole("button", { name: "Unlock", exact: true })).toBeVisible();
  await expect(heldCard.getByRole("button", { name: "Remove this lock", exact: true })).toHaveCount(0);
  await unresolvedCard.getByRole("button", { name: "Remove this lock", exact: true }).click();
  await expect(unresolvedCard).toHaveCount(0);
  await expect(panel(page).getByRole("heading", { name: "Active track locks" })).toBeFocused();
  await expect(heldCard.getByRole("button", { name: "Unlock", exact: true })).toBeEnabled();
  await close(page);
  const rows = page.locator("[data-occurrence]");
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(1)).toContainText("Held");
  await expect(rows.first().getByRole("button", { name: /^Drag/ })).toBeEnabled();
});
test("overlapping dated and legacy pins only offer removal by their own saved IDs", async ({ page }) => {
  const calls = await start(page);
  const older = workshopTrack(1);
  const newer = workshopTrack(1, "2026-02-01T12:00:00Z");
  const other = workshopTrack(2);
  const current = [newer, other, older];
  const dated = {
    id: 41, spotify_playlist_id: "target", track_uri: older.uri, position: 0,
    added_at: older.added_at, lock_tier: "super", created_at: null, expires_at: null,
  };
  const legacy = { ...dated, id: 42, position: 2, added_at: null, created_at: "2026-01-15T12:00:00Z" };
  const unrelated = { ...dated, id: 43, track_uri: other.uri, position: 1, added_at: other.added_at };
  let locks = [dated, legacy, unrelated];
  const removed: number[] = [];
  await page.route("**/api/workshop/target/current-state", (route) =>
    route.fulfill({ json: {
      success: true, representable: true, loaded_at: "2026-02-02T12:00:00Z",
      snapshot_id: "external-revision", current_tracks: current,
      current_track_uris: current.map((track) => track.uri),
    } }),
  );
  await page.route("**/api/workshop/target/locks", (route) =>
    route.fulfill({ json: { success: true, locks } }),
  );
  await page.route("**/api/workshop/target/locks/42", (route) => {
    expect(route.request().method()).toBe("DELETE");
    removed.push(42);
    locks = [dated, unrelated];
    return route.fulfill({ json: { success: true, count: 1 } });
  });
  await page.getByRole("button", { name: "Playlist tools", exact: true }).click();
  await page.getByRole("button", { name: "Compare draft with Spotify", exact: true }).click();
  await panel(page).getByRole("button", { name: "Reload from Spotify", exact: true }).click();
  await page.getByRole("dialog", { name: "Reload from Spotify?" })
    .getByRole("button", { name: "Discard edits and reload", exact: true }).click();
  await close(page);

  const disputedRow = page.locator("[data-occurrence]").nth(2);
  await expect(disputedRow.getByRole("button", { name: /^Drag/ })).toBeEnabled();
  await disputedRow.getByRole("button", { name: /^Actions/ }).click();
  const rowAction = page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true });
  await expect(rowAction).toBeDisabled();
  await rowAction.dispatchEvent("click");
  await open(page, "Track locks");
  const cards = panel(page).getByRole("listitem").filter({ hasText: older.name });
  await expect(cards.getByRole("button", { name: "Unlock", exact: true })).toHaveCount(0);
  await expect(cards.getByRole("button", { name: "Remove this lock", exact: true })).toHaveCount(2);
  await cards.filter({ hasText: "Saved position 3." })
    .getByRole("button", { name: "Remove this lock", exact: true }).click();
  await expect(cards).toHaveCount(1);
  await expect(cards.getByRole("button", { name: "Unlock", exact: true })).toBeEnabled();
  expect(removed).toEqual([42]);
  expect(calls.filter((call) => call.path.endsWith("/locks/toggle"))).toHaveLength(0);
  await close(page);
  await expect(disputedRow).toContainText("Held");
  await expect(page.locator("[data-occurrence]").nth(1)).toContainText("Held");
});
test("incomplete sibling dates preserve preview holds and disable an unanchored tier change", async ({ page }, info) => {
  const calls = await start(page);
  const dated = workshopTrack(1);
  const other = workshopTrack(2);
  const sibling = workshopTrack(1, "2026-02-01T12:00:00Z");
  const snapshotId = "fixture-target-initial";
  let pin = {
    id: 42, spotify_playlist_id: "target", track_uri: dated.uri, position: 0,
    added_at: dated.added_at, lock_tier: "standard", created_at: null,
    expires_at: "2099-01-01T00:00:00Z", occurrence_snapshot_id: undefined as string | undefined,
  };
  await open(page, "Track locks");
  await expect(panel(page)).toContainText("No tracks are held.");
  await page.route("**/api/workshop/target/locks", (route) =>
    route.fulfill({ json: { success: true, locks: [pin] } }),
  );
  await panel(page).getByRole("button", { name: "Refresh locks", exact: true }).click();
  await expect(panel(page).getByRole("button", { name: "Lock permanently", exact: true })).toBeEnabled();
  await close(page);

  const partial = [dated, other, { ...sibling, added_at: null }];
  await page.route("**/api/workshop/target/current-state", (route) =>
    route.fulfill({ json: {
      success: true, representable: true, loaded_at: "2026-02-02T12:00:00Z",
      snapshot_id: snapshotId, current_tracks: partial,
      current_track_uris: partial.map((track) => track.uri),
    } }),
  );
  const toggles: unknown[] = [];
  await page.route("**/api/workshop/target/locks/toggle", (route) => {
    toggles.push(route.request().postDataJSON());
    pin = { ...pin, lock_tier: "super" };
    return route.fulfill({ json: { success: true, lock: pin } });
  });
  await page.getByRole("button", { name: "Playlist tools", exact: true }).click();
  await page.getByRole("button", { name: "Compare draft with Spotify", exact: true }).click();
  await panel(page).getByRole("button", { name: "Reload from Spotify", exact: true }).click();
  await page.getByRole("dialog", { name: "Reload from Spotify?" })
    .getByRole("button", { name: "Discard edits and reload", exact: true }).click();
  await close(page);

  const row = page.locator("[data-occurrence]").first();
  await expect(row).toContainText("Held");
  await row.getByRole("button", { name: /^Actions/ }).click();
  const rowAction = page.locator("#workshop-selection").getByRole("button", { name: "Lock permanently", exact: true });
  await expect(rowAction).toBeDisabled();
  await expect(page.locator("#workshop-selection")).toContainText("Reload from Spotify to refresh the dates");
  await rowAction.dispatchEvent("click");
  await open(page, "Track locks");
  const cardAction = panel(page).getByRole("button", { name: "Lock permanently", exact: true });
  await expect(cardAction).toBeDisabled();
  await expect(panel(page).getByRole("button", { name: "Remove this lock", exact: true })).toBeEnabled();
  await cardAction.dispatchEvent("click");
  expect(toggles).toEqual([]);
  await close(page);

  await open(page, "Shuffle options");
  await panel(page).getByRole("button", { name: "Preview shuffle", exact: true }).click();
  await expect.poll(() => calls.filter((call) => call.path.endsWith("/preview-shuffle")).length).toBe(1);
  const preview = JSON.parse(calls.find((call) => call.path.endsWith("/preview-shuffle"))!.body!);
  expect(preview.locked_positions).toEqual({ 0: dated.uri });
  if (info.project.name === "tools-360") await expect(panel(page)).toHaveCount(0);
  else await close(page);

  pin = { ...pin, occurrence_snapshot_id: snapshotId };
  await open(page, "Track locks");
  await panel(page).getByRole("button", { name: "Refresh locks", exact: true }).click();
  await expect(cardAction).toBeEnabled();
  await cardAction.click();
  await expect(panel(page).getByRole("button", { name: "Unlock", exact: true })).toBeEnabled();
  expect(toggles).toEqual([{
    track_uri: dated.uri, position: 0, lock_id: pin.id, added_at: dated.added_at,
    expected_snapshot_id: snapshotId,
  }]);
});
test("Reload and Newest First keep the pinned dated copy through save in the same document", async ({ page }) => {
  const calls = await start(page);
  const original = workshopTrack(1);
  const newer = workshopTrack(1, "2026-02-01T12:00:00Z");
  const other = workshopTrack(2);
  const reloaded = [other, original, newer];
  const saved = [newer, original, other];
  const timeOrigin = await page.evaluate(() => performance.timeOrigin);
  const rows = page.locator("[data-occurrence]");
  const originalActions = rows.first();
  await originalActions.getByRole("button", { name: /^Actions/ }).click();
  await page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true }).click();
  await expect(page.locator("#workshop-selection").getByRole("button", { name: "Lock permanently", exact: true })).toBeEnabled();
  await expect(originalActions.getByRole("button", { name: /^Drag/ })).toBeDisabled();

  let current = reloaded;
  const observed = () => ({
    representable: true,
    loaded_at: "2026-02-02T12:00:00Z",
    current_tracks: current,
    current_track_uris: current.map((t) => t.uri),
  });
  let lockReads = 0;
  await page.route("**/api/workshop/target/locks", (route) => {
    lockReads++;
    return route.fulfill({ json: { success: true, locks: [{
      id: 1, spotify_playlist_id: "target", track_uri: original.uri,
      position: 1, lock_tier: "standard", added_at: original.added_at,
      created_at: "2026-02-02T12:00:00Z", expires_at: "2099-01-01T00:00:00Z",
    }] } });
  });
  await page.route("**/api/workshop/target/current-state", (route) =>
    route.fulfill({ json: { success: true, ...observed() } }),
  );
  await page.route("**/api/operations/2001", (route) => {
    current = saved;
    return route.fulfill({ json: { success: true, operation: {
      id: 2001, kind: "workshop_commit", state: "succeeded", targets: ["target"],
      started_at: null, completed_at: null, progress: {},
      recovery: { available: false, action: null, reason: null },
      result: {
        success: true, target_status: "saved", message: "Playlist saved to Spotify.",
        confirmed_batches: 1, total_batches: 1, saved_track_uris: saved.map((t) => t.uri),
        ...observed(),
      },
    } } });
  });

  await page.getByRole("button", { name: "Playlist tools", exact: true }).click();
  await page.getByRole("button", { name: "Compare draft with Spotify", exact: true }).click();
  await panel(page).getByRole("button", { name: "Reload from Spotify", exact: true }).click();
  await page.getByRole("dialog", { name: "Reload from Spotify?" })
    .getByRole("button", { name: "Discard edits and reload", exact: true }).click();
  await close(page);
  await expect(rows.first()).toContainText("Night Drive");
  await expect(rows.nth(1)).toContainText("Held");
  await expect(rows.nth(2).getByRole("button", { name: /^Drag/ })).toBeEnabled();
  expect(lockReads).toBe(1);

  await open(page, "Shuffle options");
  await panel(page).getByRole("combobox", { name: "Shuffle algorithm", exact: true })
    .selectOption("NewestFirstShuffle");
  await panel(page).getByRole("spinbutton", { name: /^Window size/ }).fill("1");
  await panel(page).getByRole("button", { name: "Preview shuffle", exact: true }).click();
  await expect(rows.last()).toContainText("Night Drive");
  const preview = JSON.parse(calls.find((call) => call.path.endsWith("/preview-shuffle"))!.body!);
  expect(preview.algorithm).toBe("NewestFirstShuffle");
  expect(preview.jitter).toBe("1");
  expect(preview.locked_positions).toEqual({ 1: original.uri });
  expect(preview.tracks.map((t: { added_at: string }) => t.added_at))
    .toEqual(reloaded.map((t) => t.added_at));
  await page.getByRole("button", { name: "Review changes", exact: true }).click();
  await panel(page).getByRole("button", { name: "Save to Spotify", exact: true }).click();
  await expect(panel(page).getByRole("region", { name: "Retained operation" }))
    .toContainText("Playlist saved to Spotify.");
  const commit = JSON.parse(calls.find((call) => call.path.endsWith("/commit"))!.body!);
  expect(commit.sources).toEqual([2, 1, 0]);
  expect(commit.baseline_added_at).toEqual(reloaded.map((t) => t.added_at));
  expect(commit.track_uris).toEqual(saved.map((t) => t.uri));
  await panel(page).getByRole("button", { name: "Check current Spotify", exact: true }).click();
  await expect(panel(page)).toContainText("Current order matches this draft.");
  await close(page);
  await expect(rows.nth(1)).toContainText("Held");
  await expect(rows.first().getByRole("button", { name: /^Drag/ })).toBeEnabled();
  expect(lockReads).toBe(2);
  expect(await page.evaluate(() => performance.timeOrigin)).toBe(timeOrigin);
});
test("catalog pagination preserves exact IDs and adding twice never duplicates or sends a Spotify write", async ({
  page,
}) => {
  const calls = await start(page);
  await open(page, "Add tracks");
  await page
    .getByRole("searchbox", { name: "Track, artist or album" })
    .fill("night");
  await page
    .getByRole("button", { name: "Search tracks", exact: true })
    .click();
  await expect(panel(page).locator(".sh-tools-track")).toHaveCount(10);
  const result = panel(page).locator(".sh-tools-track").first();
  const artwork = await result.locator(".sh-artwork-frame").boundingBox();
  expect(artwork!.height).toBeCloseTo(artwork!.width, 0);
  await result
    .getByRole("button", { name: "Add to draft", exact: true })
    .click();
  await expect(
    result.getByRole("button", { name: "Already in draft", exact: true }),
  ).toHaveAttribute("aria-disabled", "true");
  await page
    .getByRole("button", { name: "Load more tracks", exact: true })
    .click();
  await expect(panel(page).locator(".sh-tools-track")).toHaveCount(13);
  await close(page);
  await expect(page.locator("[data-occurrence]")).toHaveCount(4);
  const added = page.locator("[data-occurrence]").last();
  await added.getByRole("button", { name: /^Actions for / }).click();
  await expect(
    page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true }),
  ).toBeDisabled();
  await expect(page.locator("#workshop-selection").getByText("Save this track to the playlist first.")).toBeVisible();
  expect(calls.filter((c) => c.path.endsWith("/locks/toggle"))).toHaveLength(0);
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(0);
  expect(
    JSON.parse(calls.filter((c) => c.path === "/api/workshop/search")[1]!.body!)
      .offset,
  ).toBe(10);
});
test("an extra copy requires a separate action and keeps two distinct draft rows", async ({ page }) => {
  const calls = await start(page);
  await open(page, "Add tracks");
  await page.getByRole("searchbox", { name: "Track, artist or album" }).fill("night");
  await page.getByRole("button", { name: "Search tracks", exact: true }).click();
  const result = panel(page).locator(".sh-tools-track").first();
  await result.getByRole("button", { name: "Add to draft", exact: true }).click();
  await expect(result.getByRole("button", { name: "Already in draft" })).toBeDisabled();
  await result.getByRole("button", { name: "Add another copy" }).click();
  await expect(result.getByRole("status")).toHaveText("2 copies in draft");
  await close(page);
  const rows = page.locator("[data-occurrence]");
  await expect(rows).toHaveCount(5);
  expect(await rows.nth(3).getAttribute("data-occurrence")).not.toBe(await rows.nth(4).getAttribute("data-occurrence"));
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(0);
});

test("duplicate playlist names select exact source; restricted null count offers deliberate catalog fallback", async ({
  page,
}) => {
  const calls = await start(page);
  await open(page, "Import playlist");
  await page
    .getByRole("textbox", { name: "Playlist link, ID or name" })
    .fill("Night Signals");
  await page
    .getByRole("button", { name: "Load playlist", exact: true })
    .click();
  await expect(panel(page).locator("[data-source-id]")).toHaveCount(2);
  await panel(page)
    .locator('[data-source-id="sourceA"]')
    .getByRole("button", { name: "Load Night Signals", exact: true })
    .click();
  await expect(
    panel(page).locator('[data-loaded-source="sourceA"]'),
  ).toContainText("Count unavailable");
  await expect(
    panel(page).getByRole("button", {
      name: "Add missing tracks to draft",
      exact: true,
    }),
  ).toHaveCount(0);
  await page
    .getByRole("button", { name: "Search the catalog instead", exact: true })
    .click();
  await expect(
    page.getByRole("searchbox", { name: "Track, artist or album" }),
  ).toHaveValue("Night Signals");
  expect(calls.filter((c) => c.path === "/api/workshop/search")).toHaveLength(
    0,
  );
  await close(page, true);
  await panel(page)
    .getByRole("button", { name: "Load Night Signals", exact: true })
    .last()
    .click();
  await expect(
    panel(page).locator('[data-loaded-source="sourceB"]'),
  ).toBeVisible();
  const imported = panel(page).locator(".sh-tools-track");
  await expect(imported).toHaveCount(3);
  for (const [slot, date] of [[3, "2026-01-01"], [5, "2026-02-01"]] as const) {
    const position = `Source position ${slot}`;
    const copy = imported.filter({ hasText: position });
    const time = copy.locator("time");
    await expect(time).toBeVisible();
    await expect(time).toHaveAttribute("datetime", `${date}T12:00:00.000Z`);
    await expect(copy.getByRole("button", { name: "Add to draft" }))
      .toHaveAccessibleDescription(`${position} ${await time.innerText()}`);
  }
  await expect(imported.first().getByRole("button", { name: "Add another copy" }))
    .toHaveAccessibleDescription(/^Import row 1 Added .+ UTC$/);
  await page
    .getByRole("button", { name: "Add missing tracks to draft", exact: true })
    .click();
  await close(page);
  await expect(page.locator("[data-occurrence]")).toHaveCount(4);
  expect(
    calls
      .filter((c) => c.path.endsWith("load-external-playlist"))
      .map((c) => JSON.parse(c.body!)),
  ).toContainEqual({ url: "sourceB" });
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(0);
});
test("snapshot cache keeps duplicate occurrences, manual form retains focus, exact delete requires confirmation", async ({
  page,
}) => {
  const calls = await start(page);
  await open(page, "Snapshots");
  const card = panel(page).locator('[data-snapshot-id="31"]');
  await card.getByRole("button", { name: "View tracks", exact: true }).click();
  await expect(card.locator(".sh-tools-snapshot-tracks li")).toHaveCount(3);
  await card.getByRole("button", { name: "Hide tracks", exact: true }).click();
  await card.getByRole("button", { name: "View tracks", exact: true }).click();
  expect(calls.filter((c) => c.path === "/api/snapshots/31")).toHaveLength(1);
  await page
    .getByRole("button", { name: "Take snapshot", exact: true })
    .click();
  await expect(
    page.getByRole("textbox", { name: "Snapshot description" }),
  ).toBeFocused();
  await page
    .getByRole("textbox", { name: "Snapshot description" })
    .fill("Keep repeated first light");
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Take snapshot", exact: true }),
  ).toBeFocused();
  await page
    .getByRole("button", { name: "Take snapshot", exact: true })
    .click();
  await expect(
    page.getByRole("textbox", { name: "Snapshot description" }),
  ).toHaveValue("Keep repeated first light");
  await page
    .getByRole("button", { name: "Save snapshot", exact: true })
    .click();
  await expect(panel(page).locator('[data-snapshot-id="32"]')).toBeVisible();
  const created = panel(page).locator('[data-snapshot-id="32"]');
  await created.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText(
    "Spotify does not change.",
  );
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(0);
  await created.getByRole("button", { name: "Delete", exact: true }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Delete snapshot", exact: true })
    .click();
  await expect(created).toHaveCount(0);
  await expect(
    page.getByRole("heading", { name: "Snapshot timeline", exact: true }),
  ).toBeFocused();
  expect(calls.filter((c) => c.method === "DELETE").map((c) => c.path)).toEqual(
    ["/api/snapshots/32"],
  );
  expect(
    JSON.parse(
      calls.find((c) => c.method === "POST" && c.path.endsWith("/snapshots"))!
        .body!,
    ).track_uris,
  ).toHaveLength(3);
});
test("only the captured snapshot can be deleted while its restore is queued", async ({ page }) => {
  const calls = await start(page);
  await page.route("**/api/operations/3001", route => route.fulfill({
    json: {
      success: true,
      operation: {
        id: 3001, kind: "snapshot_restore", state: "queued", targets: ["target"],
        started_at: null, completed_at: null, progress: {}, result: null,
        recovery: { available: false, action: null, reason: null },
      },
    },
  }));
  await open(page, "Snapshots");
  const source = panel(page).locator('[data-snapshot-id="31"]');
  const other = panel(page).locator('[data-snapshot-id="30"]');
  await source.getByRole("button", { name: "Restore now", exact: true }).click();
  await page.getByRole("button", { name: "Restore snapshot now", exact: true }).click();
  await expect(panel(page)).toContainText("3001 · queued");
  await close(page);
  await open(page, "Snapshots");
  await expect(page.getByRole("button", { name: "Take snapshot", exact: true })).toBeDisabled();
  await expect(other.getByRole("button", { name: "Delete", exact: true })).toBeDisabled();
  await source.getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Delete snapshot" }).click();
  await expect(source).toHaveCount(0);
  await expect(other).toBeVisible();
  expect(calls.filter(c => c.method === "DELETE").map(c => c.path)).toEqual(["/api/snapshots/31"]);
  expect(calls.filter(c => c.path.endsWith("/restore"))).toHaveLength(1);
});
test("unknown snapshot create retains description and never repeats POST when timeline is refreshed", async ({
  page,
}) => {
  const calls = await start(page, "workshop-tools-snapshot-lost");
  await open(page, "Snapshots");
  await page
    .getByRole("button", { name: "Take snapshot", exact: true })
    .click();
  await page
    .getByRole("textbox", { name: "Snapshot description" })
    .fill("Unknown identity");
  await page
    .getByRole("button", { name: "Save snapshot", exact: true })
    .dblclick();
  await expect(
    panel(page).getByText("This snapshot may have been saved.", {
      exact: false,
    }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Refresh snapshots", exact: true })
    .click();
  await expect(
    page.getByRole("textbox", { name: "Snapshot description" }),
  ).toHaveValue("Unknown identity");
  await expect(
    page.getByRole("button", { name: "Save snapshot", exact: true }),
  ).toHaveAttribute("aria-disabled", "true");
  expect(
    calls.filter((c) => c.method === "POST" && c.path.endsWith("/snapshots")),
  ).toHaveLength(1);
});
test("active lock read failure blocks editing until explicit retry and supports keyboard tier actions", async ({
  page,
}) => {
  const calls = await start(page, "workshop-tools-lock-error");
  await expect(
    page
      .locator("#main-content")
      .getByText("The active locks could not be loaded."),
  ).toBeVisible();
  await expect(
    page
      .locator("[data-occurrence]")
      .first()
      .getByRole("button", { name: /^Drag / }),
  ).toBeDisabled();
  await page
    .getByRole("button", { name: "Retry active lock read", exact: true })
    .click();
  await expect(
    page
      .locator("[data-occurrence]")
      .first()
      .getByRole("button", { name: /^Drag / }),
  ).toBeEnabled();
  const actions = page
    .locator("[data-occurrence]")
    .first()
    .getByRole("button", { name: /^Actions for / });
  await actions.focus();
  await page.keyboard.press("Enter");
  const lock = page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true });
  await lock.focus();
  await page.keyboard.press("Enter");
  const rows = page.locator("[data-occurrence]");
  await expect(rows.first()).toContainText("Held");
  await expect(rows.nth(2)).not.toContainText("Held");
  await page.keyboard.press("Escape");
  await expect(actions).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button", { name: "Close actions", exact: true })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(rows).toHaveCount(3);
  await expect(rows.first()).toContainText("Held");
  await expect(actions).toBeFocused();
  const siblingActions = rows.nth(2).getByRole("button", { name: /^Actions for / });
  await siblingActions.focus();
  await page.keyboard.press("Enter");
  const siblingLock = page.locator("#workshop-selection").getByRole("button", { name: "Lock for 30 days", exact: true });
  await expect(siblingLock).toBeEnabled();
  await siblingLock.focus();
  await page.keyboard.press("Enter");
  await expect(rows.nth(2)).toContainText("Held");
  await page.keyboard.press("Escape");
  await expect(siblingActions).toBeFocused();
  const toggles = calls.filter((call) => call.path.endsWith("/locks/toggle"));
  expect(toggles.map((call) => JSON.parse(call.body!))).toEqual([
    { track_uri: workshopTrack(1).uri, position: 0, added_at: "2026-01-01T12:00:00Z" },
    { track_uri: workshopTrack(1).uri, position: 2, added_at: "2026-02-01T12:00:00Z" },
  ]);
  await open(page, "Shuffle options");
  await panel(page)
    .getByRole("button", { name: "Preview shuffle", exact: true })
    .click();
  await expect
    .poll(() => calls.filter((c) => c.path.endsWith("/preview-shuffle")).length)
    .toBe(1);
  expect(
    JSON.parse(calls.find((c) => c.path.endsWith("/preview-shuffle"))!.body!)
      .locked_positions,
  ).toEqual({
    "0": "spotify:track:0000000000000000000001",
    "2": "spotify:track:0000000000000000000001",
  });
});
test("late preview with changed options is discarded and panel closure restores its trigger", async ({
  page,
}) => {
  await start(page, "workshop-tools-preview-stale");
  let finishRead!: () => void;
  const changed = new Promise<void>(resolve => { finishRead = resolve; });
  await page.route("**/preview-shuffle", async route => {
    await changed;
    await route.fallback();
  });
  await open(page, "Shuffle options");
  await panel(page)
    .getByRole("button", { name: "Preview shuffle", exact: true })
    .click();
  await page
    .getByRole("spinbutton", { name: "Number of tracks to keep at start" })
    .fill("2");
  finishRead();
  await expect(
    panel(page).getByText("The draft, locks or options changed.", {
      exact: false,
    }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(
    page.getByRole("button", { name: "Shuffle options", exact: true }),
  ).toBeFocused();
  await expect(page.locator("[data-occurrence] h3")).toHaveText([
    "First Light",
    "Night Drive",
    "First Light",
  ]);
});
test("invalid preview permutation is refused and snapshot view read failure has an explicit cache retry", async ({
  page,
}) => {
  await start(page, "workshop-tools-preview-invalid");
  await open(page, "Shuffle options");
  await panel(page)
    .getByRole("button", { name: "Preview shuffle", exact: true })
    .click();
  await expect(
    panel(page).getByText("The draft, locks or options changed.", {
      exact: false,
    }),
  ).toBeVisible();
  await close(page);
  await expect(page.locator("[data-occurrence] h3")).toHaveText([
    "First Light",
    "Night Drive",
    "First Light",
  ]);
});
test("manual snapshot preserves an empty draft rather than substituting Spotify order", async ({
  page,
}) => {
  const calls = await start(page);
  for (let i = 0; i < 3; i++) {
    const row = page.locator("[data-occurrence]").first();
    await row.getByRole("button", { name: /^Actions for / }).click();
    await page.locator("#workshop-selection").getByRole("button", { name: "Remove from draft", exact: true })
      .click();
  }
  await expect(page.locator("[data-occurrence]")).toHaveCount(0);
  await open(page, "Snapshots");
  await page
    .getByRole("button", { name: "Take snapshot", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Save draft snapshot", exact: true })
    .click();
  await expect(panel(page).locator('[data-snapshot-id="32"]')).toContainText(
    "0 tracks",
  );
  const empty = panel(page).locator('[data-snapshot-id="32"]');
  await expect(empty.getByRole("button", { name: "Restore now" })).toBeDisabled();
  await expect(empty).toContainText("Empty snapshots can’t be restored.");
  expect(
    JSON.parse(
      calls.find((c) => c.method === "POST" && c.path.endsWith("/snapshots"))!
        .body!,
    ).track_uris,
  ).toEqual([]);
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(0);
});
test("a failed or closed preview keeps the draft until a verified snapshot replaces it", async ({ page }) => {
  const calls = await start(page);
  const rows = page.locator("[data-occurrence]");
  await rows.first().getByRole("button", { name: /^Actions for / }).click();
  await page.getByRole("button", { name: "Remove from draft", exact: true }).click();
  const restore = () =>
    panel(page).locator('[data-snapshot-id="31"]').getByRole("button", { name: "Restore now", exact: true }).click();
  await page.route("**/snapshots/31/restore-context", route => route.fulfill({
    status: 503,
    json: { success: false, category: "error", error_code: "unavailable", message: "Preview unavailable." },
  }), {times: 1});
  await open(page, "Snapshots");
  await restore();
  await expect(panel(page)).toContainText("Preview unavailable.");
  await expect(rows).toHaveCount(2);
  await restore();
  await expect(panel(page)).toContainText("Closing this review keeps them.");
  await close(page);
  await expect(rows).toHaveCount(2);
  expect(calls.filter(c => c.path.endsWith("/restore"))).toHaveLength(0);
  await open(page, "Snapshots");
  await restore();
  await page.getByRole("button", { name: "Restore snapshot now", exact: true }).click();
  await page.getByRole("button", { name: "Restore and replace draft", exact: true }).click();
  await expect(
    panel(page)
      .getByRole("region", { name: "Retained operation", exact: true })
      .getByRole("status")
      .first(),
  ).toContainText("Snapshot restored. Undo history confirmed.");
  expect(
    calls.filter((c) => c.path === "/api/snapshots/31/restore"),
  ).toHaveLength(1);
  expect(
    calls
      .filter((c) => c.path.startsWith("/api/operations/"))
      .every((c) => c.path === "/api/operations/3001"),
  ).toBe(true);
  await close(page);
  await expect(page.locator("[data-occurrence] h3")).toHaveText([
    "First Light",
    "First Light",
    "Night Drive",
  ]);
});
test("lost restore admission keeps the exact request and only deliberate same-key retry sends another POST", async ({
  page,
}) => {
  const calls = await start(page, "workshop-tools-restore-lost");
  await open(page, "Snapshots");
  await panel(page)
    .locator('[data-snapshot-id="31"]')
    .getByRole("button", { name: "Restore now", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Restore snapshot now", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "Retry this exact request", exact: true }),
  ).toBeVisible();
  await page.waitForTimeout(300);
  expect(
    calls.filter((c) => c.path === "/api/snapshots/31/restore"),
  ).toHaveLength(1);
  await page
    .getByRole("button", { name: "Retry this exact request", exact: true })
    .click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Retry exact request", exact: true })
    .click();
  await expect(
    panel(page)
      .getByRole("region", { name: "Retained operation", exact: true })
      .getByRole("status")
      .first(),
  ).toContainText("Snapshot restored. Undo history confirmed.");
  const posts = calls.filter((c) => c.path === "/api/snapshots/31/restore");
  expect(posts).toHaveLength(2);
  expect(posts[0]!.key).toBe(posts[1]!.key);
  expect(posts[0]!.body).toBe(posts[1]!.body);
  expect(posts[0]!.key).toBeTruthy();
});
test("privacy uses the shared metadata review and leaves an edited local track draft intact", async ({
  page,
}) => {
  const calls = await start(page);
  const row = page.locator("[data-occurrence]").first();
  await row.getByRole("button", { name: /^Actions for / }).click();
  await page.locator("#workshop-selection").getByRole("button", { name: "Remove from draft", exact: true })
    .click();
  await open(page, "Playlist details");
  await page
    .getByRole("button", { name: "Review making playlist public", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Review visibility", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Change visibility", exact: true })
    .click();
  await expect(
    panel(page)
      .getByRole("region", { name: "Retained operation", exact: true })
      .getByRole("status")
      .first(),
  ).toContainText("Playlist visibility updated.");
  await close(page);
  await open(page, "Playlist details");
  await expect(
    page.getByRole("button", {
      name: "Review making playlist private",
      exact: true,
    }),
  ).toBeVisible();
  await close(page);
  await expect(page.locator("[data-occurrence]")).toHaveCount(2);
  expect(
    calls.filter((c) => c.path.endsWith("/toggle-visibility")),
  ).toHaveLength(1);
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(0);
});
test.describe("visual evidence", () => {
  test("Dusk tools evidence and keyboard focus at the actual viewport", async ({
    page,
  }, info) => {
    const { mkdir, writeFile } = await import("node:fs/promises");
    const root = new URL("../../../evidence/workshop-tools/", import.meta.url);
    await mkdir(root, { recursive: true });
    await start(page);
    await page.evaluate(() => document.fonts.ready);
    const firstActions = await page
      .locator("[data-occurrence]")
      .first()
      .getByRole("button", { name: /^Actions/ })
      .boundingBox();
    const footer = await page
      .locator(".sh-workshop-draft-footer")
      .boundingBox();
    expect(firstActions!.y + firstActions!.height).toBeLessThanOrEqual(
      footer!.y,
    );
    await page.screenshot({
      path: new URL(`${info.project.name}-workshop.png`, root).pathname,
      fullPage: true,
    });
    await page.getByRole("button", { name: "Playlist tools", exact: true }).click();
    const options = page.getByRole("button", {
      name: "Shuffle options",
      exact: true,
    });
    await options.focus();
    await page.keyboard.press("Enter");
    await expect(
      panel(page).getByRole("heading", {
        name: "Shuffle options",
        exact: true,
      }),
    ).toBeFocused();
    await page.screenshot({
      path: new URL(`${info.project.name}-algorithms.png`, root).pathname,
    });
    await page.waitForTimeout(350);
    await page.keyboard.press("Escape");
    await expect(options).toBeFocused();
    await close(page);
    await open(page, "Add tracks");
    await page
      .getByRole("searchbox", { name: "Track, artist or album" })
      .fill("After hours");
    await page
      .getByRole("button", { name: "Search tracks", exact: true })
      .click();
    await expect(panel(page).locator(".sh-tools-track")).toHaveCount(10);
    await page.screenshot({
      path: new URL(`${info.project.name}-catalog.png`, root).pathname,
    });
    await page.waitForTimeout(350);
    await close(page);
    await open(page, "Snapshots");
    await panel(page)
      .locator('[data-snapshot-id="31"]')
      .getByRole("button", { name: "View tracks", exact: true })
      .click();
    await expect(
      panel(page).locator(".sh-tools-snapshot-tracks li"),
    ).toHaveCount(3);
    await page.screenshot({
      path: new URL(`${info.project.name}-snapshots.png`, root).pathname,
    });
    await writeFile(
      new URL(`${info.project.name}-snapshot-ax.yaml`, root),
      await page.locator("main").ariaSnapshot(),
    );
    await page.waitForTimeout(350);
    await close(page);
    await open(page, "Playlist details");
    await page.screenshot({
      path: new URL(`${info.project.name}-details.png`, root).pathname,
    });
    await page.waitForTimeout(350);
  });
});

test("the direct shuffle shortcut previews once without saving", async ({page}) => {
  const calls = await start(page);
  const preview = page.getByRole("button", {name:"Preview shuffle", exact:true});
  await expect(preview).toHaveAccessibleDescription(/Changes this draft only/);
  await preview.click();
  await expect.poll(() => calls.filter(c => c.path.endsWith("/preview-shuffle")).length).toBe(1);
  await expect(page.getByRole("button", {name:"Review changes", exact:true})).toBeEnabled();
  expect(calls.some(c => c.path.endsWith("/commit"))).toBe(false);
});

test("both shuffle controls explain why drafts with fewer than two tracks cannot shuffle", async ({ page }) => {
  const calls = await start(page);
  const rows = page.locator("[data-occurrence]");
  const removeLast = async () => {
    await rows.last().getByRole("button", { name: /^Actions for / }).click();
    await page.getByRole("button", { name: "Remove from draft", exact: true }).click();
  };
  const quickPreview = page.getByRole("button", { name: "Preview shuffle", exact: true });
  const checkFeedback = async (reason: string) => {
    await expect(quickPreview).toBeDisabled();
    await expect(quickPreview).toHaveAccessibleDescription(reason);
    await expect(page.getByText(reason, { exact: true })).toBeVisible();
    await open(page, "Shuffle options");
    const toolPreview = panel(page).getByRole("button", { name: "Preview shuffle", exact: true });
    await expect(toolPreview).toBeDisabled();
    await expect(toolPreview).toHaveAccessibleDescription(reason);
    await expect(panel(page).getByText(reason, { exact: true })).toBeVisible();
    await close(page);
  };

  await removeLast();
  await removeLast();
  await expect(rows).toHaveCount(1);
  await checkFeedback("A shuffle needs at least two tracks.");
  await removeLast();
  await expect(rows).toHaveCount(0);
  await checkFeedback("Add tracks before previewing a shuffle.");
  expect(calls.some(({ path }) => path.endsWith("/preview-shuffle"))).toBe(false);
});

test("an oversized shuffle with a repeated song warns at preview and blocks Save", async ({ page }) => {
  const calls = await start(page);
  const context = workshopContext();
  context.snapshot_id = "reviewed-large-playlist";
  context.tracks = Array.from({ length: 555 }, (_, i) => workshopTrack(i + 1));
  context.tracks[554] = workshopTrack(1, "2026-02-01T12:00:00Z");
  context.playlist.total_tracks = context.tracks.length;
  context.algorithms = [{
    class_name: "BasicShuffle",
    name: "Basic",
    description: "Shuffle tracks.",
    parameters: {},
  }];
  await page.route("**/api/workshop/target", route => route.fulfill({ json: context }));
  await page.route("**/api/workshop/target/preview-shuffle", route => route.fulfill({
    json: {
      success: true,
      shuffled_uris: context.tracks.map((row) => row.uri).reverse(),
      shuffled_sources: context.tracks.map((_, i) => i).reverse(),
      algorithm_name: "Basic",
    },
  }));
  await page.reload();
  await expect(page.getByRole("heading", { name: "Evening Collection", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Preview shuffle", exact: true }).click();
  const notice = page.locator(".sh-workshop-notice");
  await expect(notice).toContainText(/Shuffle preview applied.*too many Spotify requests/);
  await page.getByRole("button", { name: "Review changes", exact: true }).click();
  await expect(panel(page).getByRole("alert")).toContainText("too many Spotify requests");
  await expect(panel(page).getByRole("button", { name: "Save to Spotify", exact: true })).toBeDisabled();
  await close(page);
  await page.getByRole("button", { name: "Undo shuffle", exact: true }).click();
  await expect(notice.filter({ hasText: "too many Spotify requests" })).toHaveCount(0);
  expect(calls.some((call) => call.path.endsWith("/commit"))).toBe(false);
});

test("a removal that would move a locked track is explained in review before anything is sent", async ({
  page,
}, info) => {
  const calls = await start(page);
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const rows = page.locator("ol[aria-label='Draft tracks'] > [data-occurrence]");
  const selection = page.locator("#workshop-selection");
  await rows.nth(2).getByRole("button", { name: /^Actions for / }).click();
  await selection.getByRole("button", { name: "Lock for 30 days", exact: true }).click();
  await expect(selection.getByRole("button", { name: "Lock permanently", exact: true })).toBeVisible();
  // Rows 1 and 3 are copies of one song, so remove the song between them.
  await rows.nth(1).getByRole("button", { name: /^Actions for / }).click();
  await selection.getByRole("button", { name: "Remove from draft", exact: true }).click();
  await expect(rows).toHaveCount(2);

  await button("Review changes").click();
  const reason = panel(page).getByRole("alert").filter({ hasText: "locked track" });
  await expect(reason).toHaveText(
    "This save cannot keep every locked track in place. Undo the change, or use Unlock all tracks now in Track locks.",
  );
  await reason.scrollIntoViewIfNeeded();
  await expect(reason).toBeInViewport({ ratio: 1 });
  await expect(button("Save to Spotify")).toBeDisabled();
  await info.attach("locked-track-refusal", { body: await page.screenshot(), contentType: "image/png" });
  expect(calls.filter((call) => call.path.endsWith("/commit"))).toEqual([]);

  await close(page);
  await expect(rows).toHaveCount(2);
  await button("Undo removal").click();
  await rows.nth(1).getByRole("button", { name: /^Actions for / }).click();
  await selection.getByRole("button", { name: "Move up", exact: true }).click();
  await button("Review changes").click();
  await expect(panel(page).getByRole("button", { name: "Save to Spotify", exact: true })).toBeEnabled();
  await expect(reason).toHaveCount(0);
});
