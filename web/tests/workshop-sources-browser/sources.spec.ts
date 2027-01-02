import { test, expect, type Page, type Route } from "@playwright/test";
import { checks, start, open, close, panel } from "./helpers";
import { workshopContext, workshopTrack } from "../../src/fixtures/workshop";
import { createWorkshopSourcesFixtures } from "../../src/fixtures/workshop-sources";
import signed from "../../fixtures/valid/session-signed-in.json" with { type: "json" };
import { deferred } from "../proof-visibility";
checks();
async function confirmArchive(page: Page) {
  const dialog = page.getByRole("dialog", { name: /^Remove #/ });
  await expect(dialog).toContainText("Saving will add 1 song to Evening archive.");
  await dialog.getByRole("button", { name: "Remove and archive", exact: true }).click();
  await expect(page.locator("[data-occurrence]")).toHaveCount(2);
}

for (const automatic of [true, false]) {
  test(`single removal reviews the exact copy and keeps Archive automatic=${automatic} local until Save`, async ({ page }) => {
    const calls = await start(page);
    if (!automatic) {
      await page.route("**/api/playlist/target/pair", (route) =>
        route.request().method() === "GET" ? route.fulfill({ json: {
          success: true, paired: true, pair: {
            id: 9, production_playlist_id: "target", archive_playlist_id: "archive",
            archive_playlist_name: "Evening archive", auto_archive_on_remove: false,
          },
        } }) : route.fallback(),
      );
      await page.reload();
    }
    const rows = page.locator("[data-occurrence]");
    const keys = () => rows.evaluateAll((items) => items.map((item) => item.getAttribute("data-occurrence")));
    await expect(rows).toHaveCount(3);
    const original = await keys();
    await rows.last().locator("[data-row-actions]").click();
    const remove = page.getByRole("button", { name: "Remove from draft", exact: true });
    await remove.click();
    const dialog = page.getByRole("dialog", { name: "Remove #3 · First Light?" });
    const cancel = dialog.getByRole("button", { name: "Cancel" });
    const only = dialog.getByRole("button", { name: "Remove only" });
    const archive = dialog.getByRole("button", { name: "Remove and archive" });
    await expect(cancel).toBeFocused();
    await expect(dialog).toContainText("Evening archive");
    await expect(dialog).toContainText("1 song");
    await expect(dialog).toContainText("Changes stay in this draft until you save.");
    await expect(only).toHaveCount(automatic ? 0 : 1);
    await page.keyboard.press("Shift+Tab");
    await expect(archive).toBeFocused();
    if (automatic) await page.keyboard.press("Escape");
    else await cancel.click();
    await expect(remove).toBeFocused();
    expect(await keys()).toEqual(original);
    const undo = page.getByRole("button", { name: "Undo removal" });
    await expect(undo).toHaveCount(0);
    if (!automatic) {
      await remove.click();
      await only.click();
      await expect(rows).toHaveCount(2);
      await open(page, "Archive");
      await expect(panel(page)).not.toContainText("queued for the next save");
      await close(page);
      await undo.click();
      await expect(rows).toHaveCount(3);
      await rows.last().locator("[data-row-actions]").click();
    }
    await remove.click();
    await archive.click();
    await expect(rows).toHaveCount(2);
    expect(await keys()).toEqual(original.slice(0, 2));
    await expect(rows.last().locator("[data-row-actions]")).toBeFocused();
    await open(page, "Archive");
    await expect(panel(page)).toContainText("1 removed copy queued for the next save.");
    await close(page);
    await undo.click();
    await expect(rows).toHaveCount(3);
    expect(await keys()).toEqual(original);
    await open(page, "Archive");
    await expect(panel(page)).not.toContainText("queued for the next save");
    await close(page);
    await page.getByRole("button", { name: "Redo removal" }).click();
    expect(await keys()).toEqual(original.slice(0, 2));
    await open(page, "Archive");
    await expect(panel(page)).toContainText("1 removed copy queued for the next save.");
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  });
}

test("removing an unsaved restore explains zero eligible songs and Undo reinstates the restore", async ({ page }) => {
  const calls = await start(page);
  await open(page, "Archive");
  await panel(page).getByRole("button", { name: "Add to draft", exact: true }).first().click();
  await close(page);
  const rows = page.locator("[data-occurrence]");
  await expect(rows).toHaveCount(4);
  await rows.last().locator("[data-row-actions]").click();
  await page.getByRole("button", { name: "Remove from draft" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("0 songs are eligible for Evening archive.");
  await expect(dialog).toContainText("cancels its staged restore");
  await expect(dialog.getByRole("button", { name: "Remove and archive" })).toHaveCount(0);
  await dialog.getByRole("button", { name: "Remove only" }).click();
  await expect(rows).toHaveCount(3);
  await page.getByRole("button", { name: "Undo removal" }).click();
  await expect(rows).toHaveCount(4);
  await open(page, "Archive");
  await expect(panel(page)).toContainText("staged for restoration");
  await expect(panel(page)).not.toContainText("queued for the next save");
  expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
});

test("unlinked removal skips the prompt and a newly linked Archive stops a stale removal", async ({ page }) => {
  const calls = await start(page, "workshop-sources-unlinked");
  const rows = page.locator("[data-occurrence]");
  const remove = page.getByRole("button", { name: "Remove from draft" });
  await rows.first().locator("[data-row-actions]").click();
  await remove.click();
  await expect(rows).toHaveCount(2);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.getByRole("button", { name: "Undo removal" }).click();
  await expect(rows).toHaveCount(3);
  await page.route("**/api/playlist/target/pair", (route) =>
    route.fulfill({ json: { success: true, paired: true, pair: {
      id: 11, production_playlist_id: "target", archive_playlist_id: "new",
      archive_playlist_name: "New archive", auto_archive_on_remove: true,
    } } }),
  );
  await rows.first().locator("[data-row-actions]").click();
  await remove.click();
  await expect(page.getByRole("alert")).toContainText("Archive or its settings changed");
  await expect(rows).toHaveCount(3);
  await remove.click();
  await expect(page.getByRole("dialog")).toContainText("New archive");
  await page.keyboard.press("Escape");
  expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
});

/** From now on the Archive settings, read again before every removal, wait for the returned answer. */
async function slowSettings(page: Page, reply = (route: Route) => route.fallback()) {
  const answer = deferred();
  await page.route("**/api/playlist/target/pair", async (route) => {
    await answer.promise;
    await reply(route);
  });
  return answer;
}
const unreadable = (route: Route) => route.fulfill({ status: 500, json: {
  success: false, category: "error", error_code: "fixture_error", message: "The settings could not be read.",
} });
async function removeFirst(page: Page) {
  await page.locator("[data-occurrence]").first().locator("[data-row-actions]").click();
  await page.getByRole("button", { name: "Remove from draft", exact: true }).click();
}
async function removeTwo(page: Page, first: number) {
  const rows = page.locator("[data-occurrence]");
  await page.getByRole("button", { name: "Select tracks", exact: true }).click();
  await rows.nth(first).getByRole("checkbox").check();
  await rows.nth(first + 1).getByRole("checkbox").check();
  await page.getByRole("button", { name: "Remove…", exact: true }).click();
  await page.getByRole("dialog", { name: "Remove 2 tracks?" })
    .getByRole("button", { name: "Remove from draft", exact: true }).click();
}
async function toLibrary(page: Page) {
  // The menu stays open when leaving was stopped.
  const menu = page.locator(".sh-app-menu:not([open]) summary");
  if (await menu.isVisible()) await menu.click();
  await page.getByRole("link", { name: "Library", exact: true }).filter({ visible: true }).click();
}
/** Leaving begins to wait one render after the tap, and for three seconds. This is well inside, and nothing on the page shows it. */
const leavingWaits = (page: Page) => page.waitForTimeout(1000);
const removing = (page: Page, tracks: string) =>
  page.getByRole("status").filter({ hasText: `Removing ${tracks} from your draft…` });

for (const [name, tracks, earlier] of [
  ["one track", 1, 0], ["several tracks", 2, 0], ["one track after an earlier edit", 1, 1],
] as const)
  test(`removing ${name} and leaving right away asks about the draft`, async ({ page }) => {
    const calls = await start(page, "workshop-sources-unlinked");
    const rows = page.locator("[data-occurrence]");
    const button = (name: string) => page.getByRole("button", { name, exact: true });
    if (earlier) await removeFirst(page);
    await expect(rows).toHaveCount(3 - earlier);
    const settings = await slowSettings(page);
    if (tracks === 1) await removeFirst(page);
    else await removeTwo(page, 0);
    await expect(removing(page, tracks === 1 ? "1 track" : "2 tracks")).toBeVisible();
    await expect(page.getByText(/Confirm archive settings before editing tracks/)).toHaveCount(0);
    if (tracks === 1) {
      // The actions of the song cover the line about the draft. Closing them doesn’t stop the removal.
      await button("Close actions").click();
      await expect(page.getByText("Draft changes", { exact: true })).toBeVisible();
      await expect(removing(page, "1 track")).toBeVisible();
    }
    await expect(rows).toHaveCount(3 - earlier);
    await toLibrary(page);
    settings.resolve();
    const draft = page.getByRole("dialog", { name: "Keep your local draft?" });
    await expect(draft).toBeVisible();
    await expect(rows).toHaveCount(3 - earlier - tracks);
    await draft.getByRole("button", { name: "Stay", exact: true }).click();
    await expect(draft).toHaveCount(0);
    await expect(page).toHaveURL(/\/workshop\/target$/);
    await expect(rows).toHaveCount(3 - earlier - tracks);
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  });

test("leaving an edited draft during a removal without an answer asks about the removal, then about the draft", async ({ page }) => {
  const calls = await start(page, "workshop-sources-unlinked");
  const rows = page.locator("[data-occurrence]");
  await removeFirst(page);
  await expect(rows).toHaveCount(2);
  const settings = await slowSettings(page);
  await removeFirst(page);
  await toLibrary(page);
  const removal = page.getByRole("dialog", { name: "Leave this page?" });
  const draft = page.getByRole("dialog", { name: "Keep your local draft?" });
  await expect(removal).toContainText("The removal from your draft isn’t finished yet. If you leave now, it won’t happen.");
  await expect(draft).toHaveCount(0);
  await removal.getByRole("button", { name: "Stay", exact: true }).click();
  await expect(removal).toHaveCount(0);
  await expect(draft).toHaveCount(0);
  await expect(page).toHaveURL(/\/workshop\/target$/);
  await expect(removing(page, "1 track")).toBeVisible();
  await expect(rows).toHaveCount(2);

  await toLibrary(page);
  await removal.getByRole("button", { name: "Leave page", exact: true }).click();
  // The draft as it is now: the earlier edit, without the removal.
  await expect(draft).toContainText("Your draft has unsaved changes.");
  await expect(removal).toHaveCount(0);
  await expect(rows).toHaveCount(2);
  await draft.getByRole("button", { name: "Stay", exact: true }).click();
  await expect(draft).toHaveCount(0);
  await expect(removing(page, "1 track")).toBeVisible();
  // Nobody left, so the removal still happens.
  settings.resolve();
  await expect(rows).toHaveCount(1);
  await expect(removing(page, "1 track")).toHaveCount(0);
  expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
});

test("leaving after a removal that failed says so, and the draft keeps the removal before it", async ({ page }) => {
  await start(page, "workshop-sources-unlinked");
  const rows = page.locator("[data-occurrence]");
  await removeFirst(page);
  await expect(rows).toHaveCount(2);
  const settings = await slowSettings(page, unreadable);
  await removeFirst(page);
  await toLibrary(page);
  await leavingWaits(page);
  settings.resolve();
  const removal = page.getByRole("dialog", { name: "Leave this page?" });
  await expect(removal).toContainText("The last removal from your draft didn’t go through. The draft is as it was before.");
  await expect(rows).toHaveCount(2);
  await removal.getByRole("button", { name: "Stay", exact: true }).click();
  await expect(removal).toHaveCount(0);
  await expect(page).toHaveURL(/\/workshop\/target$/);
  await expect(rows).toHaveCount(2);
  // Nothing is under way any more, so the next question is the one about the draft.
  await toLibrary(page);
  await expect(page.getByRole("dialog", { name: "Keep your local draft?" })).toBeVisible();
  await expect(removal).toHaveCount(0);
  await expect(rows).toHaveCount(2);
});

test("nothing in the list or the bar stops the removal of several tracks", async ({ page }) => {
  await start(page, "workshop-sources-unlinked");
  const rows = page.locator("[data-occurrence]");
  const bar = page.getByRole("region", { name: "Selected tracks" });
  const settings = await slowSettings(page);
  await removeTwo(page, 0);
  await expect(bar.getByText("Removing 2 tracks from your draft…", { exact: true })).toBeVisible();
  await expect(bar.getByRole("button", { name: "Show 2 selected tracks" })).toBeDisabled();
  await expect(bar.getByRole("button", { name: "Clear selection" })).toBeDisabled();
  await rows.last().locator("[data-row-actions]").press("Escape");
  await rows.last().locator("[data-row-actions]").click();
  await expect(bar.getByText("Removing 2 tracks from your draft…", { exact: true })).toBeVisible();
  settings.resolve();
  await expect(rows).toHaveCount(1);
  await expect(bar).toHaveCount(0);
});

for (const scrolled of [false, true])
  test(`after a failed check of several tracks the bar says so and works again${scrolled ? ", also scrolled down" : ""}`, async ({ page }) => {
    if (scrolled) await page.setViewportSize({ width: page.viewportSize()!.width, height: 480 });
    await start(page, "workshop-sources-unlinked");
    const rows = page.locator("[data-occurrence]");
    const bar = page.getByRole("region", { name: "Selected tracks" });
    const settings = await slowSettings(page, unreadable);
    if (scrolled) await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await removeTwo(page, scrolled ? 1 : 0);
    await expect(bar.getByText("Removing 2 tracks from your draft…", { exact: true })).toBeInViewport();
    settings.resolve();
    await expect(bar.getByRole("alert")).toBeInViewport();
    await expect(bar.getByRole("alert")).toContainText("Check the Archive settings");
    await expect(bar.getByRole("button", { name: "Show 2 selected tracks" })).toBeFocused();
    await expect(bar.getByText("Removing 2 tracks from your draft…", { exact: true })).toHaveCount(0);
    await expect(rows).toHaveCount(3);
    await bar.getByRole("button", { name: "Show 2 selected tracks" }).click();
    await bar.getByRole("button", { name: "Back to selection" }).click();
    await bar.getByRole("button", { name: "Clear selection" }).click();
    await expect(bar).toHaveCount(0);
  });

test("a playlist tapped while leaving waits for a removal does not come back with the next leave", async ({ page }) => {
  await start(page, "workshop-sources-unlinked");
  const settings = await slowSettings(page);
  await removeFirst(page);
  await page.getByRole("button", { name: "Switch playlist" }).click();
  const other = page.locator('.sh-picker-choice a[href="/workshop/chooseA"]');
  await expect(other).toBeVisible();
  // The second tap comes while the first still waits, before anything covers the page.
  await page.locator('.sh-app-links a[href="/library"]').first().dispatchEvent("click");
  await leavingWaits(page);
  await other.dispatchEvent("click");
  await page.getByRole("dialog", { name: "Leave this page?" }).getByRole("button", { name: "Stay", exact: true }).click();
  settings.resolve();
  await expect(page.locator("[data-occurrence]")).toHaveCount(2);
  await close(page);
  await toLibrary(page);
  await expect(page.getByRole("dialog", { name: "Keep your local draft?" })).toContainText("before you leave this playlist");
});

for (const unresolved of [true, false])
test("Activity opens the original save and preserves a newer draft " + (unresolved ? "with Archive uncertain" : "without linked steps"), async ({ page, context }, info) => {
  const calls = await start(page, unresolved ? "workshop-sources-append-unknown" : "workshop-sources");
  const rows = page.locator("[data-occurrence]");
  await rows.first().locator("[data-row-actions]").click();
  if (unresolved) {
    await page.getByRole("button", { name: "Remove from draft", exact: true }).click();
    await confirmArchive(page);
  } else await page.getByRole("button", { name: "Move down", exact: true }).click();
  await page.getByRole("button", { name: "Review changes", exact: true }).click();
  await panel(page).getByRole("button", { name: "Save to Spotify", exact: true }).click();
  await expect(panel(page).getByText("Saved to Spotify", { exact: true })).toBeVisible();
  const uncertain = "We couldn’t confirm whether 1 track reached Evening archive. Don’t add it again.";
  if (unresolved) await expect(panel(page).getByText(uncertain)).toBeVisible();
  await close(page);
  if (unresolved) await expect(page.getByText("Linked update pending", { exact: true })).toBeVisible();
  const first = await rows.first().getAttribute("data-occurrence");
  await rows.first().locator("[data-row-actions]").click();
  await page.getByRole("button", { name: "Move down", exact: true }).click();
  await expect(rows.nth(1)).toHaveAttribute("data-occurrence", first!);
  await page.getByRole("button", { name: "Review save results" }).click();

  await expect(panel(page).getByText(/Your current draft has edits/)).toBeVisible();
  if (unresolved) {
    await expect(panel(page).getByText(uncertain)).toBeVisible();
    await page.screenshot({ path: info.outputPath("earlier-save.png") });
    await panel(page).getByRole("button", { name: "Review Archive update" }).click();
    await expect(panel(page).getByRole("button", { name: /Finish|Run reviewed|Check the same|Review failed/ })).toHaveCount(0);
    await expect(panel(page).getByRole("link", { name: /source operation #6002/ })).toHaveAttribute("href", "/activity#run-6002");
    await close(page, true);
  }

  // The new tab uses the real Activity route with its own isolated API reads.
  const reads: string[] = [];
  await context.route("**/api/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/session" && route.request().method() === "GET")
      return route.fulfill({ json: signed });
    reads.push(`${route.request().method()} ${path}`);
    if (path !== "/api/activity/feed/run/6001") return route.abort();
    return route.fulfill({ json: {
      success: true, workspace_id: 1, show_spotify_history: true, grant_generation: 1,
      entry: {
        id: 98, operation_id: 6001, type: "workshop_commit", title: "Saved in Workshop",
        description: "Evening Collection was saved.", occurred_at: "2026-01-01T12:00:00Z",
        run: null, activity: null, state: null, href: null, history: [],
      },
    } });
  });
  const link = panel(page).getByRole("link", { name: /View this save in Activity .*new tab/ });
  await expect(link).toHaveAttribute("href", "/activity#run-6001");
  const popup = page.waitForEvent("popup");
  await link.click();
  const activity = await popup;
  await expect(activity.locator("#entry-98")).toBeFocused();
  await expect(activity.getByRole("button", { name: "View operation #6001" })).toBeVisible();
  await activity.close();
  expect(reads).toEqual(["GET /api/activity/feed/run/6001"]);
  await expect(link).toBeVisible();
  await close(page);
  await expect(rows.nth(1)).toHaveAttribute("data-occurrence", first!);
  if (unresolved) await expect(page.getByRole("button", { name: "Review changes", exact: true })).toBeDisabled();
  else await expect(page.getByRole("button", { name: "Undo move", exact: true })).toBeEnabled();
  expect(calls.filter(call => call.method === "POST").map(call => call.path))
    .toEqual(["/api/workshop/target/commit", ...(unresolved ? ["/api/playlist/target/pair/archive"] : [])]);
});

test("one common Save freezes source review and finishes target before its exact pending cleanup", async ({
  page,
}) => {
  const calls = await start(page);
  await open(page, "Inbox");
  const row = panel(page).locator('[data-pending-id="11"]');
  await row.getByRole("button", { name: "Add to draft", exact: true }).click();
  await expect(row).toHaveCount(0);
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await close(page);
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  await expect(
    panel(page).getByText("Finish pending tracks", { exact: false }),
  ).toBeVisible();
  await panel(page)
    .getByRole("button", { name: "Save to Spotify", exact: true })
    .click();
  await expect
    .poll(
      () =>
        calls.filter((c) => c.path.endsWith("/pending-raids/finalize")).length,
    )
    .toBe(1);
  const writes = calls.filter((c) => c.method === "POST");
  expect(writes.findIndex((c) => c.path.endsWith("/commit"))).toBeLessThan(
    writes.findIndex((c) => c.path.endsWith("/finalize")),
  );
  const task = JSON.parse(
    writes.find((c) => c.path.endsWith("/finalize"))!.body!,
  );
  expect(task.track_ids).toEqual([11]);
  expect(task.source_playlist_id).toBe("collection");
  expect(task.target_track_uris).toHaveLength(4);
  await close(page);
  await open(page, "Inbox");
  await expect(
    panel(page).getByRole("heading", {
      name: "Saved source work",
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    panel(page).getByText("Source task completed.", { exact: true }).first(),
  ).toBeVisible();
  expect(calls.filter((c) => c.path.endsWith("/finalize"))).toHaveLength(1);
});
test("unknown dismissal holds exact row, survives panel close and retries only its frozen key", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-dismiss-lost");
  await open(page, "Inbox");
  await panel(page)
    .locator('[data-pending-id="11"]')
    .getByRole("button", { name: "Dismiss now", exact: true })
    .click();
  await expect(
    panel(page).getByRole("button", {
      name: "Check the same request",
      exact: true,
    }),
  ).toBeVisible();
  expect(calls.filter((c) => c.path.endsWith("/dismiss"))).toHaveLength(1);
  await close(page);
  await open(page, "Inbox");
  await panel(page)
    .getByRole("button", { name: "Check the same request", exact: true })
    .click();
  await expect(
    panel(page).getByText("Pending tracks dismissed.", { exact: true }).first(),
  ).toBeVisible();
  const posts = calls.filter((c) => c.path.endsWith("/dismiss"));
  expect(posts).toHaveLength(2);
  expect(posts[0]!.key).toBe(posts[1]!.key);
  expect(posts[0]!.body).toBe(posts[1]!.body);
  await expect(panel(page).locator('[data-pending-id="11"]')).toHaveCount(0);
});

test("explicit Finish review replaces only the failed source key and releases its frozen dependent", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-finalize-failed");
  const row = page.locator("[data-occurrence]").first();
  await row.getByRole("button", { name: /^Actions for / }).click();
  await page.locator("#workshop-selection").getByRole("button", { name: "Remove from draft", exact: true })
    .click();
  await confirmArchive(page);
  await open(page, "Archive");
  await panel(page)
    .getByRole("button", { name: "Add to draft", exact: true })
    .first()
    .click();
  await close(page);
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  await expect(
    panel(page).getByText("Finish archiving removed tracks", { exact: false }),
  ).toBeVisible();
  await panel(page)
    .getByRole("button", { name: "Save to Spotify", exact: true })
    .click();
  await expect
    .poll(
      () => calls.filter((x) => x.path.endsWith("/finalize-restore")).length,
    )
    .toBe(1);
  // A dependent append and a failed removal share both the parent and Archive.
  const append = panel(page).getByRole("button", { name: "Review Archive update" });
  await append.click();
  await expect(panel(page).getByRole("heading", { name: "Review Archive update" })).toBeFocused();
  await expect(panel(page).getByRole("article")).toHaveCount(1);
  await expect(panel(page).getByRole("article")).toContainText("Playlist ID · archive");
  await expect(panel(page).getByText(/Finish the earlier removal first/)).toBeVisible();
  await expect(panel(page).getByRole("button", { name: "Finish updating Archive" })).toHaveCount(0);
  await close(page, true);
  await expect(append).toBeFocused();
  const removal = panel(page).getByRole("button", { name: "Review Archive removal" });
  await removal.click();
  await expect(panel(page).getByRole("article")).toHaveCount(1);
  await expect(panel(page).getByRole("article")).toContainText("Remove 1 matching track from Evening archive");
  await expect(panel(page).getByRole("link", { name: /View save #6001/ }))
    .toHaveAttribute("href", "/activity#run-6001");
  await expect(panel(page).getByRole("link", { name: /source operation #6002/ }))
    .toHaveAttribute("href", "/activity#run-6002");
  await expect(
    panel(page).getByRole("button", {
      name: "Review failed cleanup again",
      exact: true,
    }),
  ).toBeVisible();
  expect(calls.filter((x) => x.path.endsWith("/pair/archive"))).toHaveLength(0);
  await panel(page)
    .getByRole("button", { name: "Review failed cleanup again", exact: true })
    .click();
  await expect(panel(page).getByText(/This saved step is no longer available/)).toBeVisible();
  await expect(panel(page).getByRole("link", { name: /earlier source operation #6002/ }))
    .toHaveAttribute("href", "/activity#run-6002");
  await expect(panel(page).getByRole("button", { name: /Finish|Run reviewed/ })).toHaveCount(0);
  await close(page, true);
  await removal.click();
  await expect(
    panel(page).getByRole("button", {
      name: "Review failed cleanup again",
      exact: true,
    }),
  ).toHaveCount(0);
  expect(
    calls.filter((x) => x.path.endsWith("/finalize-restore")),
  ).toHaveLength(1);
  await panel(page)
    .getByRole("button", { name: "Finish Archive removal", exact: true })
    .click();
  await expect
    .poll(
      () => calls.filter((x) => x.path.endsWith("/finalize-restore")).length,
    )
    .toBe(2);
  const retry = calls.filter((x) => x.path.endsWith("/finalize-restore"));
  expect(retry[0]!.body).toBe(retry[1]!.body);
  expect(retry[0]!.key).not.toBe(retry[1]!.key);
  await expect(
    panel(page).getByText("Source task completed.", { exact: true }).first(),
  ).toBeVisible();
  await close(page, true);
  await append.click();
  await panel(page)
    .getByRole("button", { name: "Finish updating Archive", exact: true })
    .click();
  await expect
    .poll(() => calls.filter((x) => x.path.endsWith("/pair/archive")).length)
    .toBe(1);
});
test("archive bootstrap failure holds manual editing until explicit settings read succeeds", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-pair-error");
  const row = page.locator("[data-occurrence]").first();
  await row.getByRole("button", { name: /^Actions/ }).click();
  await expect(
    page.locator("#workshop-selection").getByRole("button", { name: "Remove from draft", exact: true }),
  ).toBeDisabled();
  await page
    .getByRole("button", { name: "Retry archive settings read", exact: true })
    .click();
  await expect(
    page.getByRole("button", {
      name: "Retry archive settings read",
      exact: true,
    }),
  ).toHaveCount(0);
  await row.getByRole("button", { name: /^Actions/ }).click();
  await expect(
    page.locator("#workshop-selection").getByRole("button", { name: "Remove from draft", exact: true }),
  ).toBeEnabled();
  expect(calls.filter((x) => x.method === "POST")).toHaveLength(0);
});
test("single and bulk archive restore preserve duplicate rows while a unique row can be restored", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-duplicate-archive");
  await open(page, "Archive");
  await expect(panel(page).locator("[data-archive-row]")).toHaveCount(3);
  const add = panel(page).getByRole("button", { name: "Add to draft", exact: true });
  await add.first().click();
  await expect(panel(page).getByText(/track has multiple copies/)).toBeVisible();
  await panel(page).getByRole("button", { name: "Add all to draft", exact: true }).click();
  await expect(panel(page).getByText(/archive has duplicate tracks/)).toBeVisible();
  await expect(panel(page).locator("[data-archive-row]")).toHaveCount(3);
  await add.nth(1).click();
  await close(page);
  await expect(page.locator("[data-occurrence]")).toHaveCount(4);
  await page.getByRole("button", { name: "Review changes", exact: true }).click();
  await expect(panel(page).getByText("1 track will be removed from Evening archive.")).toBeVisible();
  await panel(page).getByRole("button", { name: "Save to Spotify", exact: true }).click();
  await expect.poll(() => calls.filter((x) => x.path.endsWith("/finalize-restore")).length).toBe(1);
  const body = JSON.parse(calls.find((x) => x.path.endsWith("/finalize-restore"))!.body!);
  const selected = ["spotify:track:0000000000000000000007"];
  expect(body.track_uris).toEqual(selected);
  expect(body.source_review).toEqual({ snapshot_id: "archive-1", track_uris: selected });
  await close(page);
  await open(page, "Archive");
  await expect(
    panel(page).getByRole("article").filter({ hasText: "Finish archive restorations" })
      .getByText("Source task completed.", { exact: true }).first(),
  ).toBeVisible();
  const remaining = panel(page).locator("[data-archive-row]");
  await expect(remaining).toHaveCount(2);
  await expect(remaining.nth(0)).toHaveAttribute("data-archive-row", /0006-0$/);
  await expect(remaining.nth(1)).toHaveAttribute("data-archive-row", /0006-1$/);
});

test("staged archive keeps its old identity across relink and changes only after an explicit new review", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-relink");
  await open(page, "Archive");
  await panel(page)
    .getByRole("button", { name: "Add to draft", exact: true })
    .first()
    .click();
  await panel(page)
    .getByRole("button", { name: "Archive setup", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "Refresh archive setup", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "Refresh archive setup", exact: true })
    .click();
  await expect(
    panel(page).getByText(
      /Staged work still names Evening archive \(archive\)/,
    ),
  ).toBeVisible();
  await close(page);
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  await expect(
    panel(page)
      .getByText(/linked source changed/i)
      .first(),
  ).toBeVisible();
  expect(calls.filter((x) => x.path.endsWith("/commit"))).toHaveLength(0);
  await close(page);
  await open(page, "Archive");
  await panel(page)
    .getByRole("button", { name: "Archive setup", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "Review new archive", exact: true })
    .click();
  const dialog = page.getByRole("dialog", {
    name: "Review new archive",
    exact: true,
  });
  await expect(dialog).toContainText("replacement");
  await dialog
    .getByRole("button", { name: "Use reviewed archive", exact: true })
    .click();
  await close(page);
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "Save to Spotify", exact: true })
    .click();
  await expect
    .poll(
      () => calls.filter((x) => x.path.endsWith("/finalize-restore")).length,
    )
    .toBe(1);
  expect(
    JSON.parse(calls.find((x) => x.path.endsWith("/finalize-restore"))!.body!)
      .source_playlist_id,
  ).toBe("replacement");
});
test("opening an Archive step with a lost reply cannot resend it or invent a child operation", async ({ page }) => {
  const calls = await start(page);
  let attempts = 0;
  await page.route("**/api/playlist/target/pair/archive", route => {
    attempts++;
    return route.fulfill({ status: 502, body: "Lost reply" });
  });
  await page.locator("[data-occurrence]").first().locator("[data-row-actions]").click();
  await page.getByRole("button", { name: "Remove from draft", exact: true }).click();
  await confirmArchive(page);
  await page.getByRole("button", { name: "Review changes", exact: true }).click();
  await panel(page).getByRole("button", { name: "Save to Spotify", exact: true }).click();
  await panel(page).getByRole("button", { name: "Review Archive update" }).click();
  await expect(panel(page).getByText(/couldn’t confirm whether 1 track reached Evening archive/)).toBeVisible();
  await expect(panel(page).getByRole("link", { name: /source operation/ })).toHaveCount(0);
  await expect(panel(page).getByRole("button", { name: /Finish|Run reviewed|Check the same|Review failed/ }))
    .toHaveCount(0);
  await close(page);
  await open(page, "Archive");
  await expect(panel(page).getByText(/original request may already have been accepted/)).toBeVisible();
  await expect(panel(page).getByRole("button", { name: /Check the same|Review failed|Run reviewed cleanup/ })).toHaveCount(0);
  expect(attempts).toBe(1);
  expect(calls.filter(call => call.method === "POST")).toHaveLength(1);
});

for (const mode of ["unrelated feedback", "inspection cooldown"] as const) {
  test(`focused Archive inspection isolates ${mode}`, async ({ page }) => {
    const calls = await start(page, "workshop-sources-append-unknown");
    const now = Date.parse("2026-01-03T12:00:00Z");
    const archivePath = "**/api/playlist/target/pair/archive";
    const error = (message: string) => ({
      success: false, category: "error", error_code: "source_unavailable", message, retryable: false,
    });
    let releaseInspection = () => {};
    const inspectionGate = new Promise<void>(resolve => { releaseInspection = resolve; });
    let inspections = 0;
    let archiveWrites = 0;
    await page.route(archivePath, async route => {
      if (!route.request().postDataJSON()?.inspect_only) {
        archiveWrites++;
        return route.fallback();
      }
      expect(route.request().headers()["idempotency-key"]).toBeUndefined();
      inspections++;
      if (inspections !== 1) return route.fallback();
      await inspectionGate;
      return mode === "inspection cooldown"
        ? route.fulfill({ status: 429, headers: { "Retry-After": "3" }, json: error("Archive inspection is rate limited.") })
        : route.fulfill({ status: 502, body: "Archive inspection response was unreadable." });
    });
    await page.locator("[data-occurrence]").first().locator("[data-row-actions]").click();
    await page.getByRole("button", { name: "Remove from draft", exact: true }).click();
    await confirmArchive(page);
    await page.getByRole("button", { name: "Review changes", exact: true }).click();
    await panel(page).getByRole("button", { name: "Save to Spotify", exact: true }).click();
    await expect(panel(page).getByRole("button", { name: "Review Archive update" })).toBeVisible();

    let releaseEarlier = () => {};
    if (mode === "unrelated feedback") {
      const earlierPath = "**/api/schedules/latest-results";
      const earlierGate = new Promise<void>(resolve => { releaseEarlier = resolve; });
      let reads = 0;
      await page.route(earlierPath, async route => {
        reads++;
        if (reads === 1)
          return route.fulfill({ status: 502, json: error("Earlier routine error.") });
        await earlierGate;
        return route.fulfill({ status: 502, json: error("Late routine error.") });
      });
      await close(page);
      await open(page, "Routines");
      await expect(panel(page).getByText("Earlier routine error.", { exact: true })).toBeVisible();
      const started = page.waitForRequest(earlierPath);
      await panel(page).getByRole("button", { name: "Refresh routines", exact: true }).click();
      await started;
      await close(page);
      await page.getByRole("button", { name: "Review save results", exact: true }).click();
    } else {
      await page.clock.setFixedTime(now);
    }

    await panel(page).getByRole("button", { name: "Review Archive update", exact: true }).click();
    const focused = panel(page), inspect = focused.getByRole("button", { name: "Check current Archive" });
    const inspecting = page.waitForRequest(request =>
      request.url().endsWith("/pair/archive") && request.postDataJSON()?.inspect_only === true,
    );
    await inspect.click();
    await inspecting;
    try {
      if (mode === "unrelated feedback") {
        await expect(focused.getByText("Earlier routine error.", { exact: true })).toHaveCount(0);
        releaseEarlier();
        await expect(page.getByText("Late routine error.", { exact: true })).toBeAttached();
        await expect(focused.getByText("Late routine error.", { exact: true })).toHaveCount(0);
      }
    } finally {
      releaseEarlier();
      releaseInspection();
    }
    if (mode === "inspection cooldown") {
      await expect(focused.getByText("Wait 3 seconds before another request.", { exact: true })).toBeVisible();
      await expect(inspect).toBeDisabled();
      await expect(focused.getByRole("heading", { name: "Current inspection" })).toHaveCount(0);
      expect(inspections).toBe(1);
      await page.clock.setSystemTime(now + 3200);
      await expect(inspect).toBeEnabled();
      expect(inspections).toBe(1);
      await inspect.click();
      await expect(focused.getByRole("heading", { name: "Current inspection" })).toBeVisible();
      expect(inspections).toBe(2);
    } else {
      await expect(focused.locator(".sh-sources-error")).toContainText(/response|JSON/i);
    }
    await expect(focused.getByRole("link", { name: /View save #6001 in Activity/ })).toBeVisible();
    await expect(focused.getByRole("link", { name: /Open source operation #6002/ }))
      .toHaveAttribute("href", "/activity#run-6002");
    await expect(focused.getByRole("button", { name: /Finish|Check the same|Review failed/ })).toHaveCount(0);
    expect(archiveWrites).toBe(1);
    expect(calls.filter(call => call.path.endsWith("/commit"))).toHaveLength(1);
  });
}

test("unknown archive append keeps its saved target and separate inspection never invents settlement", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-append-unknown");
  const row = page.locator("[data-occurrence]").first();
  await row.getByRole("button", { name: /^Actions/ }).click();
  await page.locator("#workshop-selection").getByRole("button", { name: "Remove from draft", exact: true })
    .click();
  await confirmArchive(page);
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "Save to Spotify", exact: true })
    .click();
  await expect
    .poll(() => calls.filter((x) => x.path.endsWith("/pair/archive")).length)
    .toBe(1);
  await panel(page).getByRole("button", { name: "Review Archive update" }).click();
  await expect(panel(page).getByText(/couldn’t confirm whether 1 track reached Evening archive/)).toBeVisible();
  await expect(panel(page).getByRole("button", { name: /Finish|Run reviewed|Check the same|Review failed/ }))
    .toHaveCount(0);
  expect(calls.filter(call => call.method === "POST")).toHaveLength(2);
  await close(page);
  await open(page, "Archive");
  await expect(
    panel(page)
      .getByText(
        "Archive append outcome is unknown. Inspect the original source before another action.",
        { exact: true },
      )
      .first(),
  ).toBeVisible();
  await expect(
    panel(page).getByRole("button", {
      name: "Review failed cleanup again",
      exact: true,
    }),
  ).toHaveCount(0);
  await panel(page)
    .getByRole("button", { name: "Inspect captured source", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", {
      name: "Current inspection",
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    panel(page)
      .getByText(
        "Archive append outcome is unknown. Inspect the original source before another action.",
        { exact: true },
      )
      .first(),
  ).toBeVisible();
  const source = calls.filter((x) => x.path.endsWith("/pair/archive"));
  expect(source).toHaveLength(2);
  expect(JSON.parse(source[1]!.body!).inspect_only).toBe(true);
  expect(source[1]!.key).toBeNull();
  expect(calls.filter((x) => x.path.endsWith("/commit"))).toHaveLength(1);
});
test("unknown terminal creator needs explicit orphan acknowledgement before an exact choice or a new create", async ({
  page,
}) => {
  const calls = await start(
    page,
    "workshop-sources-create-unknown",
    "/workshop/target?setup=archive",
  );
  await expect(
    panel(page)
      .getByRole("heading", { name: "Archive setup", exact: true })
      .first(),
  ).toBeVisible();
  await panel(page)
    .getByRole("button", { name: "Create archive playlist now", exact: true })
    .click();
  await expect(
    panel(page).getByRole("button", {
      name: "Acknowledge unidentified creation",
      exact: true,
    }),
  ).toBeVisible();
  await panel(page)
    .getByRole("button", { name: "Refresh owned playlists", exact: true })
    .click();
  expect(
    calls.filter(
      (x) => x.path === "/api/playlist/target/pair" && x.method === "POST",
    ),
  ).toHaveLength(1);
  await expect(
    panel(page).getByText("Known playlist:", { exact: false }),
  ).toHaveCount(0);
  await panel(page)
    .getByRole("button", {
      name: "Acknowledge unidentified creation",
      exact: true,
    })
    .click();
  const dialog = page.getByRole("dialog", {
    name: "Acknowledge unidentified creation?",
    exact: true,
  });
  await expect(dialog).toContainText("6001");
  await dialog
    .getByRole("button", {
      name: "Keep orphan record and continue",
      exact: true,
    })
    .click();
  await expect(
    panel(page).getByText(
      "Orphan record #6001 retained. No playlist was adopted.",
      { exact: true },
    ),
  ).toBeVisible();
  await panel(page)
    .getByRole("button", {
      name: "Create another archive playlist",
      exact: true,
    })
    .click();
  await expect
    .poll(
      () =>
        calls.filter(
          (x) => x.path === "/api/playlist/target/pair" && x.method === "POST",
        ).length,
    )
    .toBe(2);
  const posts = calls.filter(
    (x) => x.path === "/api/playlist/target/pair" && x.method === "POST",
  );
  expect(posts[0]!.key).not.toBe(posts[1]!.key);
});
test("source setup shows restricted unknown count and saves one count edit, exact watch and exact unwatch", async ({
  page,
}) => {
  const calls = await start(
    page,
    "workshop-sources",
    "/workshop/target?setup=raids",
  );
  await expect(
    panel(page)
      .getByRole("heading", { name: "Source setup", exact: true })
      .first(),
  ).toBeVisible();
  const row = panel(page).locator('[data-source-id="5"]');
  await expect(row).toContainText("Track count unavailable");
  const input = row.getByRole("spinbutton");
  await input.fill("9");
  await input.press("Enter");
  await expect
    .poll(
      () => calls.filter((x) => x.path.endsWith("/raid-source-count")).length,
    )
    .toBe(1);
  expect(
    JSON.parse(calls.find((x) => x.path.endsWith("/raid-source-count"))!.body!),
  ).toEqual({ source_id: 5, raid_count: 9 });
  await panel(page)
    .getByLabel("Spotify playlist link, URI or ID", { exact: true })
    .fill("https://open.spotify.com/playlist/1234567890123456789012");
  await panel(page)
    .getByRole("button", { name: "Watch source now", exact: true })
    .click();
  await expect(panel(page).locator('[data-source-id="99"]')).toBeVisible();
  expect(
    JSON.parse(calls.find((x) => x.path.endsWith("/raid-add-url"))!.body!)
      .auto_schedule,
  ).toBe(false);
  await row
    .getByRole("button", { name: "Unwatch source", exact: true })
    .click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Unwatch source", exact: true })
    .click();
  await expect(row).toHaveCount(0);
  expect(
    JSON.parse(calls.find((x) => x.path.endsWith("/raid-unwatch"))!.body!)
      .source_id,
  ).toBe(5);
});
test("each change says before it is saved what it does to linked routines", async ({ page }) => {
  await start(page, "workshop-sources-linked", "/workshop/target?setup=raids");
  const goOn = "3 linked routines use this too. They go on with the change.";
  await expect(panel(page).getByText(goOn, { exact: true })).toBeVisible();
  await panel(page).locator('[data-source-id="5"]').getByRole("button", { name: "Unwatch source", exact: true }).click();
  const unwatch = page.getByRole("dialog", { name: "Unwatch this source?" });
  await expect(unwatch).toContainText(`${goOn} Existing inbox tracks remain.`);
  await unwatch.getByRole("button", { name: "Cancel", exact: true }).click();
  await panel(page).getByRole("button", { name: "Unlink raid playlist", exact: true }).click();
  const unlink = page.getByRole("dialog", { name: "Unlink the raid playlist?" });
  await expect(unlink).toContainText("3 linked routines use this too. They stop. To start them again,");
  await unlink.getByRole("button", { name: "Cancel", exact: true }).click();
  await close(page);
  await open(page, "Inbox");
  await expect(panel(page).getByText(
    "If you switch it off: 3 linked routines use this too. They stop, and go on by themselves when adding is on again.",
    { exact: true })).toBeVisible();
  const own = panel(page).getByText("They keep their own number of tracks per run.", { exact: false });
  await expect(own).toHaveCount(0);
  await panel(page).getByLabel("Tracks per run").fill("7");
  await expect(own).toBeVisible();
  await panel(page).getByRole("checkbox", { name: "Add collected tracks automatically" }).click();
  await expect(panel(page).getByText(
    "If you switch it on: 3 linked routines use this too. They go on by themselves if nothing else was changed. " +
      "Otherwise they may also need “Let them go on” in Routines.", { exact: true })).toBeVisible();
  await close(page);
  await open(page, "Archive");
  await panel(page).getByRole("button", { name: "Archive setup", exact: true }).click();
  await expect(panel(page).getByText("They are stopped while adding is off.", { exact: false })).toBeVisible();
});
test("unwatching names the routine that the last source takes along", async ({ page }) => {
  await start(page, "workshop-sources", "/workshop/target?setup=raids");
  const unwatch = async (id: number, message: string) => {
    const row = panel(page).locator(`[data-source-id="${id}"]`);
    await row.getByRole("button", { name: "Unwatch source", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Unwatch this source?" });
    await expect(dialog).toContainText(message);
    await dialog.getByRole("button", { name: "Unwatch source", exact: true }).click();
    await expect(row).toHaveCount(0);
  };
  await unwatch(5, "Shared routines may change; existing inbox tracks remain.");
  await unwatch(6, "This is the last source. The routine “Collect and shuffle” (#4) will be deleted with it.");
});
test("manual Collect and add keeps a completed Collect result when its Add fails, without enabling automation", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-run-partial");
  await open(page, "Inbox");
  await expect(
    panel(page).getByRole("checkbox", {
      name: "Add collected tracks automatically",
      exact: true,
    }),
  ).not.toBeChecked();
  await panel(page)
    .getByRole("button", { name: "Collect & add now", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", {
      name: "Collect and add tracks",
      exact: true,
    }),
  ).toBeVisible();
  expect(calls.filter((x) => x.path.endsWith("/raid-and-drip"))).toHaveLength(
    0,
  );
  await panel(page)
    .getByRole("button", { name: "Run reviewed action", exact: true })
    .click();
  await expect(
    panel(page)
      .getByText("Collect completed. Add failed; collected tracks remain.", {
        exact: true,
      })
      .first(),
  ).toBeVisible();
  expect(calls.filter((x) => x.path.endsWith("/raid-and-drip"))).toHaveLength(
    1,
  );
  expect(
    calls.filter((x) => x.method === "PUT" && x.path.endsWith("/raid-link")),
  ).toHaveLength(0);
  await close(page);
  await open(page, "Inbox");
  expect(calls.filter((x) => x.path.endsWith("/raid-and-drip"))).toHaveLength(
    1,
  );
});
test("an expired Workshop run review blocks a new submission", async ({ page }) => {
  await page.clock.install();
  const calls = await start(page);
  await open(page, "Routines");
  await panel(page).locator('[data-routine-id="1"]').getByRole("button", { name: "Run now", exact: true }).click();
  const confirm = panel(page).getByRole("button", { name: "Run reviewed action" });
  await expect(confirm).toBeEnabled();
  await page.clock.fastForward(601_000);
  await expect(confirm).toBeDisabled();
  await expect(panel(page).getByRole("status").filter({ hasText: "This review expired." })).toBeVisible();
  expect(calls.filter((call) => call.path.endsWith("/run"))).toHaveLength(0);
});

test("routine panel uses exact IDs and revisions for state, retained history and deletion focus", async ({
  page,
}) => {
  const calls = await start(page);
  await open(page, "Routines");
  const first = panel(page).locator('[data-routine-id="1"]');
  await expect(first).toContainText("Routine #1");
  await first.getByRole("button", { name: "Pause", exact: true }).click();
  await expect(
    first.getByRole("button", { name: "Resume", exact: true }),
  ).toBeVisible();
  const change = calls.find((x) => x.path === "/api/routines/1/state");
  expect(JSON.parse(change!.body!)).toEqual({
    desired_enabled: false,
    expected_revision: "1".repeat(64),
  });
  await first.getByRole("button", { name: "History", exact: true }).click();
  await expect(
    first.getByText("No recorded executions.", { exact: true }),
  ).toBeVisible();
  await first
    .getByRole("button", { name: "Delete routine", exact: true })
    .click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Delete routine", exact: true })
    .click();
  await expect(first).toHaveCount(0);
  const deletion = calls.find((x) => x.path === "/api/schedules/1" && x.method === "DELETE");
  expect(JSON.parse(deletion!.body!)).toEqual({
    expected_revision: "b".repeat(64),
    confirmed: true,
    intent: { version: 1, issued_at: 1, signature: "d".repeat(64) },
  });
  await expect(
    panel(page)
      .locator('[data-routine-id="2"]')
      .getByRole("link", { name: "Edit this routine", exact: true }),
  ).toBeFocused();
});
test("routine panel names the zone once and explains legacy timing plainly", async ({
  page,
}) => {
  await start(page, "workshop-sources", "/workshop/target", (body) => {
    const rows = body.routines ?? body.data?.routines ?? body;
    rows[0].timing.text = "Every day at 09:30 UTC";
    rows[0].timing.legacy = true;
    rows[1].timing.text = "Every day at 09:30 timezone unavailable";
    rows[1].timing.effective_timezone = null;
  });
  await open(page, "Routines");
  const first = panel(page).locator('[data-routine-id="1"]');
  await expect(first).toContainText("Planned: Every day at 09:30 UTC");
  await expect(first).not.toContainText("UTC · UTC");
  await expect(first).toContainText(
    "This routine runs on the scheduler's clock (UTC). Change its timing to pick a timezone.",
  );
  await expect(first).not.toContainText("Legacy timing");
  await expect(first).not.toContainText("Registered next run");
  await expect(
    panel(page).locator('[data-routine-id="2"]'),
  ).toContainText(/Planned: Every day at 09:30 timezone unavailable(?! ·)/);
});
test.describe("weekly Basic shuffle in Workshop", () => {
  test.use({ locale: "en-US", timezoneId: "America/Los_Angeles" });

  test("refresh shows the registered Friday in both zones without changing adjacent songs", async ({ page }, testInfo) => {
    await page.clock.setFixedTime(new Date("2026-12-15T12:00:00Z"));
    let slot = "2026-12-11T14:00:00Z";
    let anchorDeleted = false;
    const calls = await start(page, "workshop-sources", "/workshop/target", (body) => {
      const [row, child, anchor] = body.routines;
      const friday = { schedule_type: "cron", schedule_value: "0 9 * * fri", timezone: "America/New_York" };
      Object.assign(row.schedule, friday);
      Object.assign(row.definition, friday);
      row.timing = {
        ...friday, kind: "weekly", weekday: "fri", time: "09:00", effective_timezone: friday.timezone,
        text: "Every Friday at 09:00 America/New_York", legacy: false, explanation: null,
      };
      row.registration = { status: "registered", next_run_at: slot, effective_timezone: friday.timezone };
      child.schedule.is_enabled = true;
      child.registration.status = anchorDeleted ? "needs_attention" : "registered";
      child.state = anchorDeleted ? "needs_attention" : "active";
      child.graph = {
        role: "linked", anchor_id: 3, upstream_ids: anchorDeleted ? [] : [3],
        reason: anchorDeleted ? "member_removed" : null,
        reason_label: anchorDeleted ? "A routine in this graph was deleted." : null,
      };
      if (anchorDeleted) {
        body.routines = [row, child];
      } else {
        anchor.state = "active";
        anchor.registration.status = "registered";
        anchor.registration.next_run_at = "2026-12-21T09:30:00Z";
        anchor.graph = { role: "anchor", anchor_id: 3, upstream_ids: [], reason: null, reason_label: null };
      }
    });
    const songs = page.locator("[data-occurrence] h3");
    const order = await songs.allTextContents();
    expect(order.length).toBeGreaterThan(1);
    await open(page, "Routines");
    if (testInfo.project.name === "sources-desktop") {
      await expect(songs.nth(1)).toBeInViewport();
      await expect(songs).toHaveText(order);
    }
    const row = panel(page).locator('[data-routine-id="1"]');
    await expect(row).toContainText("Time passed.");
    await expect(row).toContainText("Locked songs stay in place.");
    const child = panel(page).locator('[data-routine-id="2"]');
    await expect(child).toContainText("Waits for Routine #3");
    await expect(child).not.toContainText(/Planned:|Next run:/);
    const refresh = panel(page).getByRole("button", { name: "Refresh routines" });
    slot = "2026-12-18T14:00:00Z";
    anchorDeleted = true;
    await refresh.click();
    await expect(row.getByText(/^Next run:/)).toHaveText(/Dec 18, 2026, 9:00 AM EST\nYour time: Dec 18, 2026, 6:00 AM PST/);
    await expect(child).toContainText("A routine in this graph was deleted.");
    await expect(child).not.toContainText(/Planned:|Next run:|Runs on the schedule/);
    await expect(refresh).toBeFocused();
    expect(calls.filter((call) => call.path === "/api/playlist/target/routines/context?from=playlist")).toHaveLength(2);
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
    await close(page);
    await expect(songs).toHaveText(order);
  });
});
test("routine panel distinguishes a global starter pause from pending registration", async ({ page }) => {
  await start(page, "workshop-sources", "/workshop/target", ({ routines: [row] }) => {
    row.state = "needs_attention";
    row.registration = {
      status: "unavailable", next_run_at: null, effective_timezone: "UTC",
      starter_timing: { state: "pending", scheduled_for: null },
    };
  });
  await page.route("**/api/session", (route) => route.fulfill({
    json: { ...signed, setup: { ...signed.setup, routine_starter_enabled: false } },
  }));
  await page.reload();
  await open(page, "Routines");
  const row = panel(page).locator('[data-routine-id="1"]');
  await expect(row).toContainText("Scheduled shuffle runs are paused for everyone.");
  await expect(row).not.toContainText(/Next run:|Waiting for scheduler registration/);
});
test("a proved unstarted source refusal retains its facts and needs fresh exact review before a new key", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-finalize-refused");
  await open(page, "Inbox");
  await panel(page)
    .locator('[data-pending-id="11"]')
    .getByRole("button", { name: "Add to draft", exact: true })
    .click();
  await close(page);
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "Save to Spotify", exact: true })
    .click();
  await expect
    .poll(() => calls.filter((x) => x.path.endsWith("/finalize")).length)
    .toBe(1);
  await expect(
    panel(page).getByRole("region", { name: "Linked updates" }),
  ).toContainText("The request was refused");
  await close(page);
  await open(page, "Inbox");
  await expect(panel(page).getByText("1 selected · refused", { exact: true })).toBeVisible();
  await expect(
    panel(page)
      .getByText("Source access was refused before admission.", { exact: true })
      .first(),
  ).toBeVisible();
  await panel(page)
    .getByRole("button", { name: "Review failed cleanup again", exact: true })
    .click();
  await expect(
    panel(page).getByRole("button", {
      name: "Review failed cleanup again",
      exact: true,
    }),
  ).toHaveCount(0);
  expect(calls.filter((x) => x.path.endsWith("/finalize"))).toHaveLength(1);
  await panel(page)
    .getByRole("button", { name: "Run reviewed cleanup", exact: true })
    .click();
  await expect
    .poll(() => calls.filter((x) => x.path.endsWith("/finalize")).length)
    .toBe(2);
  const posts = calls.filter((x) => x.path.endsWith("/finalize"));
  expect(posts[0]!.body).toBe(posts[1]!.body);
  expect(posts[0]!.key).not.toBe(posts[1]!.key);
});
test("operation rate limit waits its full server hint then observes the same ID without another accepted POST", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-rate");
  await open(page, "Inbox");
  await panel(page)
    .locator('[data-pending-id="11"]')
    .getByRole("button", { name: "Dismiss now", exact: true })
    .click();
  await expect(
    panel(page).getByText("Pending tracks dismissed.", { exact: true }).first(),
  ).toBeVisible();
  const polls = calls.filter((x) => /^\/api\/operations\/\d+$/.test(x.path));
  const limited = polls.findIndex((x) => x.status === 429);
  expect(limited).toBeGreaterThanOrEqual(0);
  expect(
    polls[limited + 1]!.time - polls[limited]!.time,
  ).toBeGreaterThanOrEqual(950);
  expect(new Set(polls.map((x) => x.path)).size).toBe(1);
  expect(calls.filter((x) => x.path.endsWith("/dismiss"))).toHaveLength(1);
});
test("Pause remains available during a running Collect while inbox staging and watched-source changes are held", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-running-collect");
  await open(page, "Inbox");
  await panel(page)
    .getByRole("button", { name: "Collect for review", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "Run reviewed action", exact: true })
    .click();
  await expect
    .poll(() => calls.filter((x) => x.path.endsWith("/raid-now")).length)
    .toBe(1);
  await close(page);
  await expect(
    page
      .locator("[data-occurrence]")
      .first()
      .getByRole("button", { name: /^Actions/ }),
  ).toBeEnabled();
  await open(page, "Routines");
  await panel(page)
    .locator('[data-routine-id="1"]')
    .getByRole("button", { name: "Pause", exact: true })
    .click();
  await expect(
    panel(page)
      .locator('[data-routine-id="1"]')
      .getByRole("button", { name: "Resume", exact: true }),
  ).toBeVisible();
  expect(calls.filter((x) => x.path === "/api/routines/1/state")).toHaveLength(
    1,
  );
  await close(page);
  await open(page, "Inbox");
  await expect(
    panel(page)
      .getByRole("button", { name: "Dismiss now", exact: true })
      .first(),
  ).toBeDisabled();
});
test("combined source tools retain mobile track actions and present attributed panels with accessible task focus", async ({
  page,
}, info) => {
  await start(page);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.screenshot({ path: info.outputPath("workshop.png") });
  if (info.project.name === "sources-360") {
    const actions = await page
      .locator("[data-occurrence]")
      .first()
      .getByRole("button", { name: /^Actions/ })
      .boundingBox();
    const footer = await page
      .locator(".sh-workshop-draft-footer")
      .boundingBox();
    expect(actions!.y + actions!.height).toBeLessThanOrEqual(footer!.y);
  }
  for (const title of ["Inbox", "Archive", "Routines"]) {
    await open(page, title);
    await expect(
      panel(page).getByRole("heading", { level: 2, name: title, exact: true }),
    ).toBeFocused();
    await page.screenshot({
      path: info.outputPath(`${title.toLowerCase()}.png`),
    });
    await info.attach(`${title} accessibility`, {
      body: await panel(page).ariaSnapshot(),
      contentType: "text/plain",
    });
    if (title === "Inbox") {
      await panel(page)
        .getByRole("button", { name: "Source setup", exact: true })
        .click();
      await page.screenshot({ path: info.outputPath("source-setup.png") });
      await info.attach("Source setup accessibility", {
        body: await panel(page).ariaSnapshot(),
        contentType: "text/plain",
      });
    }
    await close(page);
  }
});
test("duplicate owned names use exact selected identity and creation records a known returned collection separately", async ({
  page,
}) => {
  const calls = await start(
    page,
    "workshop-sources-unlinked",
    "/workshop/target?setup=archive",
  );
  await panel(page)
    .getByRole("button", { name: "Refresh owned playlists", exact: true })
    .click();
  const choices = panel(page).getByRole("combobox", {
    name: "Link one of your playlists",
    exact: true,
  });
  await expect(choices.locator("option")).toHaveCount(3);
  await choices.selectOption("chooseB");
  await panel(page)
    .getByRole("button", { name: "Link as archive now", exact: true })
    .click();
  await expect(
    panel(page)
      .getByText("Playlist association confirmed.", { exact: true })
      .first(),
  ).toBeVisible();
  const post = calls.find(
    (x) => x.path === "/api/playlist/target/pair" && x.method === "POST",
  );
  expect(JSON.parse(post!.body!)).toEqual({
    create_new: false,
    production_playlist_name: "Evening Collection",
    archive_playlist_id: "chooseB",
    archive_playlist_name: "Evening collection",
  });
  await expect(
    panel(page).getByRole("link", {
      name: /Known playlist|Evening collection · chooseB/,
    }),
  ).toHaveCount(1);
  await close(page);
  await open(page, "Inbox");
  await panel(page)
    .getByRole("button", { name: "Source setup", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "Create raid playlist now", exact: true })
    .click();
  await expect(
    panel(page)
      .getByText("Playlist association confirmed.", { exact: true })
      .first(),
  ).toBeVisible();
  const create = calls.find(
    (x) => x.path.endsWith("/raid-link") && x.method === "POST",
  );
  expect(JSON.parse(create!.body!)).toEqual({
    create_new: true,
    target_playlist_name: "Evening Collection",
    drip_count: 3,
    drip_enabled: false,
  });
  await expect(
    panel(page).getByRole("link", {
      name: /Created private playlist · newasset/,
    }),
  ).toBeVisible();
});
test("confirmed dismissal survives source rollback and refresh without presenting cleanup as complete", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-dismiss-cleanup-failed");
  await open(page, "Inbox");
  await panel(page)
    .locator('[data-pending-id="11"]')
    .getByRole("button", { name: "Dismiss now", exact: true })
    .click();
  await expect(
    panel(page)
      .getByText(
        "Inbox dismissal confirmed; collection cleanup was restored.",
        { exact: true },
      )
      .first(),
  ).toBeVisible();
  await expect(panel(page).locator('[data-pending-id="11"]')).toHaveCount(0);
  await panel(page)
    .getByRole("button", { name: "Refresh pending tracks", exact: true })
    .click();
  await expect(panel(page).locator('[data-pending-id="11"]')).toHaveCount(0);
  await expect(
    panel(page).getByText("Confirmed pending IDs", { exact: true }),
  ).toBeVisible();
  await expect(
    panel(page).getByText("restored", { exact: true }),
  ).toBeVisible();
  expect(calls.filter((x) => x.path.endsWith("/dismiss"))).toHaveLength(1);
});
test("read retry re-enables after the complete hint but waits for an explicit click", async ({
  page,
}) => {
  const startAt = Date.parse("2026-01-03T12:00:00Z");
  await page.clock.setFixedTime(startAt);
  const calls = await start(page, "workshop-sources-read-rate");
  await open(page, "Inbox");
  const retry = panel(page).getByRole("button", {
    name: "Retry pending tracks",
    exact: true,
  });
  await expect(retry).toBeDisabled();
  await page.clock.setFixedTime(startAt + 1200);
  await expect(retry).toBeEnabled();
  expect(calls.filter((x) => x.path.endsWith("/pending-raids"))).toHaveLength(
    1,
  );
  await retry.click();
  await expect(panel(page).locator("[data-pending-id]")).toHaveCount(3);
  expect(calls.filter((x) => x.path.endsWith("/pending-raids"))).toHaveLength(
    2,
  );
});

test("verified manual Add refreshes the displayed target only from matching fresh Spotify tracks", async ({ page }) => {
  const { workshopTrack } = await import("../../src/fixtures/workshop");
  await start(page);
  const tracks = [workshopTrack(3), workshopTrack(2), workshopTrack(1), workshopTrack(1)];
  const order = tracks.map((track) => track.uri);
  const operation = {
    id: 6999, kind: "drip_now", state: "succeeded", targets: ["target", "collection"],
    started_at: null, completed_at: null, progress: {},
    recovery: {available: false, action: null, reason: null},
    result: {success: true, message: "The manual Add was verified.", operation: {aggregate_status: "complete", resources: [{
      resource: "target", status: "complete", verification: "ordered", current_track_uris: order, desired_track_uris: order,
    }], bookkeeping: []}},
  };
  let writes = 0, reads = 0;
  await page.route("**/api/playlist/target/drip-now", async (route) => {
    writes++;
    await route.fulfill({status: 202, headers: {Location: "/api/operations/6999"},
      json: {success: true, operation_id: 6999, operation}});
  });
  await page.route("**/api/workshop/target/current-state", async (route) => {
    reads++;
    await route.fulfill({json: {success: true, representable: true, loaded_at: "2026-10-15T12:00:00Z",
      current_track_uris: order, current_tracks: tracks}});
  });
  await open(page, "Inbox");
  await panel(page).getByRole("button", {name: "Add collected tracks now", exact: true}).click();
  await panel(page).getByRole("button", {name: "Run reviewed action", exact: true}).click();
  await expect(panel(page).getByRole("heading", {name: "Operation #6999 · succeeded", exact: true})).toBeVisible();
  await close(page);
  await expect(page.locator("[data-occurrence]")).toHaveCount(4);
  await expect(page.locator("[data-occurrence] h3")).toHaveText(tracks.map((track) => track.name));
  expect(writes).toBe(1);
  expect(reads).toBe(1);
  await expect(page.getByRole("button", {name: "Review changes", exact: true})).toBeDisabled();
});


for (const state of ["queued", "succeeded", "failed"] as const) {
  test(`reviewed target name and exact identity remain visible with a ${state} live-action receipt`, async ({ page }) => {
    const calls = await start(page);
    const operation = {
      id: 7201,
      kind: "raid_now",
      state,
      targets: ["target", "collection"],
      started_at: null,
      completed_at: null,
      progress: {},
      result: state === "queued" ? null : {
        success: state === "succeeded",
        message: state === "succeeded" ? "Collection completed." : "Collection failed after review.",
      },
      recovery: { available: false, action: null, reason: null },
    };
    let writes = 0;
    await page.route("**/api/playlist/target/raid-now", async (route) => {
      writes++;
      await route.fulfill({
        status: 202,
        headers: { Location: "/api/operations/7201" },
        json: { success: true, operation_id: operation.id, operation },
      });
    });
    await page.route("**/api/operations/7201", async (route) => {
      await route.fulfill({ json: { success: true, operation } });
    });
    await open(page, "Inbox");
    await panel(page).getByRole("button", { name: "Collect for review", exact: true }).click();
    await expect(panel(page)).toContainText("Evening Collection");
    expect(writes).toBe(0);
    await panel(page).getByRole("button", { name: "Run reviewed action", exact: true }).click();
    await expect(panel(page).getByRole("heading", { name: `Operation #7201 · ${state}`, exact: true })).toBeVisible();
    const reviewed = panel(page).getByRole("region", { name: "Reviewed target", exact: true });
    await expect(reviewed).toBeVisible();
    await expect(reviewed.getByRole("heading", { name: "Reviewed target", exact: true })).toBeVisible();
    await expect(reviewed.getByText("Evening Collection · target", { exact: true })).toBeVisible();
    expect(writes).toBe(1);
    expect(calls.filter((call) => call.path.endsWith("/live-context"))).toHaveLength(1);
    expect(calls.filter((call) => call.path.endsWith("/current-state"))).toHaveLength(0);
    await expect(panel(page).getByRole("button", { name: "Run reviewed action", exact: true })).toHaveCount(0);
  });
}

test("checking a lost save rejects a different operation and leaves the exact Archive step for confirmation", async ({ page }) => {
  const calls = await start(page);
  await page.locator("[data-occurrence]").first().locator("[data-row-actions]").click();
  await page.getByRole("button", { name: "Remove from draft", exact: true }).click();
  await confirmArchive(page);
  let attempts = 0;
  await page.route("**/api/workshop/target/commit", route => {
    attempts++;
    return route.fulfill({ status: 502, body: "Lost save reply" });
  });
  await page.getByRole("button", { name: "Review changes", exact: true }).click();
  const sent = page.waitForRequest("**/api/workshop/target/commit");
  await panel(page).getByRole("button", { name: "Save to Spotify" }).click();
  const original = await sent, body = original.postDataJSON();
  const [step] = body.source_plan.steps;
  await page.route("**/api/workshop/target/request-status?kind=workshop_commit", route => {
    expect(route.request().headers()["idempotency-key"]).toBe(original.headers()["idempotency-key"]);
    return route.fulfill({ json: { success: true, status: "accepted", operation_id: 8001 } });
  });
  let wrong = true;
  await page.route("**/api/operations/8001", route => route.fulfill({ json: {
    success: true, operation: {
      id: wrong ? 8002 : 8001, kind: "workshop_commit", state: "succeeded", targets: ["target"],
      started_at: null, completed_at: null, progress: {}, recovery: { available: false, action: null, reason: null },
      result: { success: true, target_status: "saved", saved_track_uris: body.track_uris,
        confirmed_batches: 1, total_batches: 1 },
    },
  } }));
  const result = panel(page), check = result.getByRole("button", { name: "Check save status" });
  await check.click();
  await expect(result.getByText(/still can’t confirm this save/)).toBeVisible();
  await expect(result.getByRole("link", { name: /Activity/ })).toHaveCount(0);
  wrong = false;
  await check.click();
  await expect(result.getByText("Ready to finish adding 1 track to Evening archive.")).toBeVisible();
  await result.getByRole("button", { name: "Review Archive update" }).click();
  await expect(result.getByRole("link", { name: /View save #8001/ })).toHaveAttribute("href", "/activity#run-8001");
  await expect(result.getByText("Add 1 track to the end of Evening archive on Spotify.")).toBeVisible();
  const writes = () => calls.filter(call => call.method === "POST");
  expect(writes()).toHaveLength(0);
  await result.getByRole("button", { name: "Finish updating Archive" }).click();
  await expect.poll(() => writes().length).toBe(1);
  expect(writes()[0]!.key).toEqual(step.key);
  expect(JSON.parse(writes()[0]!.body!)).toEqual({ ...step.body, target_track_uris: body.track_uris });
  expect(attempts).toBe(1);
});

for (const scenario of ["Archive", "Inbox", "changed order"] as const) {
  const changed = scenario === "changed order";
  const source = scenario === "Inbox" ? "Inbox" : "Archive";
  test(`reload after a target save resumes ${source} only on explicit request${changed ? " after order change" : ""}`, async ({ page }) => {
    const calls = await start(page);
    const archive = source === "Archive";
    if (archive) {
      await page.locator("[data-occurrence]").first().locator("[data-row-actions]").click();
      await page.getByRole("button", { name: "Remove from draft", exact: true }).click();
      await confirmArchive(page);
    } else {
      await open(page, "Inbox");
      await panel(page).locator('[data-pending-id="11"]')
        .getByRole("button", { name: "Add to draft", exact: true }).click();
      await close(page);
    }
    const op = {
      id: 6001, kind: "workshop_commit", state: "running", targets: ["target"],
      started_at: null, completed_at: null, progress: {}, result: null,
      recovery: { available: false, action: null, reason: null },
    };
    const status = "**/api/operations/6001";
    await page.route(status, route => route.fulfill({ json: { success: true, operation: op } }));
    const firstRead = page.waitForResponse(status);
    await page.getByRole("button", { name: "Review changes", exact: true }).click();
    await panel(page).getByRole("button", { name: "Save to Spotify", exact: true }).click();
    await firstRead;
    const parent = calls.find(call => call.path.endsWith("/commit"))!;
    const order = JSON.parse(parent.body!);
    expect(order.source_plan.steps).toHaveLength(1);
    const step = order.source_plan.steps[0];
    const context = workshopContext();
    context.tracks = order.track_uris.map((u: string) => workshopTrack(Number(u.split(":").at(-1))));
    if (changed) context.tracks.reverse();
    const pending = {
      ...order, key: parent.key,
      operation: { ...op, state: "succeeded", result: {
        success: true, target_status: "saved", saved_track_uris: order.track_uris,
        confirmed_batches: 1, total_batches: 1,
      } },
      children: [],
      tasks: [{
        id: step.key, key: step.key, kind: step.kind,
        label: archive ? "Finish archiving removed tracks" : "Finish pending tracks",
        source: { id: step.body.source_playlist_id, name: step.source_name },
        selectedCount: 1, dependsOn: [], body: { ...step.body, target_track_uris: order.track_uris },
      }],
    };
    await page.route("**/api/workshop/target", route => route.fulfill({
      json: { ...context, pending_source_save: pending },
    }));
    await page.reload();
    await expect(page.getByRole("button", { name: "Review save results", exact: true })).toBeVisible();
    await expect(page.locator("[data-occurrence]")).toHaveCount(order.track_uris.length);
    const cooldownStart = Date.parse("2026-01-03T12:00:00Z");
    if (archive && !changed) {
      await page.clock.setFixedTime(cooldownStart);
      await page.route("**/api/playlist/target/pending-raids", route => route.fulfill({
        status: 429,
        json: {
          success: false, error_code: "source_unavailable", message: "Inbox read was rate limited.",
          category: "error", retryable: false, retry_after: 3,
        },
      }));
      await open(page, "Inbox");
      await panel(page).getByRole("button", { name: "Refresh pending tracks", exact: true }).click();
      await expect(panel(page).getByText("Wait 3 seconds before another request.")).toBeVisible();
      await close(page);
    }
    await page.getByRole("button", { name: "Review save results", exact: true }).click();
    await panel(page).getByRole("button", { name: `Review ${source} update`, exact: true }).click();
    await expect(panel(page).getByRole("link", { name: /View save #6001/ }))
      .toHaveAttribute("href", "/activity#run-6001");
    await expect(panel(page).getByRole("link", { name: /source operation/ })).toHaveCount(0);
    const posts = () => calls.filter(call => call.method === "POST");
    const resume = panel(page).getByRole("button", {
      name: archive ? "Finish updating Archive" : "Finish Inbox update", exact: true,
    });
    if (changed) {
      await expect(resume).toHaveCount(0);
      const review = panel(page).getByRole("button", { name: "Review before continuing" });
      await review.click();
      const dialog = page.getByRole("dialog", { name: "Finish only if the saved order matches?" });
      await expect(dialog).toContainText("Add 1 track to the end of Evening archive on Spotify.");
      await dialog.getByRole("button", { name: "Cancel" }).click();
      expect(posts()).toHaveLength(1);
      await review.click();
      await dialog.getByRole("button", { name: "Finish if it matches" }).click();
      await expect.poll(() => posts().length).toBe(2);
      expect(posts()[1]!.key).toBe(step.key);
      expect(JSON.parse(posts()[1]!.body!)).toEqual(pending.tasks[0]!.body);
      return;
    }
    await expect(resume).toBeVisible();
    if (archive) {
      await expect(panel(page).getByRole("status"))
        .toContainText("Wait 3 seconds before another request.");
      await expect(resume).toBeDisabled();
      await page.clock.setSystemTime(cooldownStart + 3200);
    }
    await expect(resume).toBeEnabled();
    await resume.dispatchEvent("click", { detail: 2 });
    await expect(resume).toBeVisible();
    expect(posts()).toHaveLength(1);
    await resume.click();
    await expect(panel(page).getByRole("article").getByText("Source task completed.", { exact: true }).first())
      .toBeVisible();
    expect(posts()).toHaveLength(2);
    expect(posts()[1]!.key).toBe(step.key);
    expect(JSON.parse(posts()[1]!.body!)).toEqual(pending.tasks[0]!.body);
  });
}

test("delayed review cannot replace a newer playlist search", async ({ page }) => {
  const calls = await start(page);
  await page.locator("[data-occurrence]").first().locator("[data-row-actions]").click();
  await page.getByRole("button", { name: "Remove from draft", exact: true }).click();
  await confirmArchive(page);
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/workshop/target/source-context?*", async route => {
    await gate;
    await route.fallback();
  });
  const read = page.waitForRequest("**/api/workshop/target/source-context?*");
  await page.getByRole("button", { name: "Review changes", exact: true }).click();
  await read;
  await page.getByRole("button", { name: "Switch playlist" }).click();
  const search = page.getByLabel("Find a playlist");
  await search.fill("morning");
  const response = page.waitForResponse("**/api/workshop/target/source-context?*");
  release();
  await response;
  await expect(search).toBeFocused();
  await expect(search).toHaveValue("morning");
  expect(calls.filter(c => c.method === "POST")).toHaveLength(0);

});

test("direct archive return reviews every matching copy and confirms only its original selection", async ({
  page,
}) => {
  const calls = await start(page, "workshop-sources-duplicate-archive");
  await open(page, "Archive");
  const view = panel(page);
  await view.getByText("Return tracks now", { exact: true }).click();
  await view.getByRole("checkbox", { name: /Example Track 6 .* row 3/ }).check();
  await view.getByRole("button", { name: "Review return" }).click();
  await expect(view.getByText(/also removes 1 unselected duplicate/)).toBeVisible();
  expect(calls.filter((c) => c.method === "POST").map((c) => c.path)).toEqual([
    "/api/playlist/target/pair/unarchive/preview",
  ]);
  const preview = calls.find((c) => c.path.endsWith("/unarchive/preview"))!;
  expect(JSON.parse(preview.body!).positions).toEqual([3]);
  const spoken = page.locator('.sr-only[aria-live="polite"]');
  await spoken.evaluate((region) => {
    new MutationObserver(() => {
      region.setAttribute("data-spoken", `${region.getAttribute("data-spoken") ?? ""}${region.textContent}\n`);
    }).observe(region, { childList: true, subtree: true, characterData: true });
  });
  await view.getByRole("button", { name: "Confirm return now" }).click();
  await expect(view.locator("[data-archive-row]")).toHaveCount(1);
  const receipt = view.getByRole("region", { name: "Return archived tracks now" });
  await expect(receipt.getByText("complete", { exact: true })).toBeVisible();
  await expect(receipt.getByText("Unarchived 1 song", { exact: true })).toBeVisible();
  await expect(receipt.getByText(/Result code/)).toHaveCount(0);
  await expect(page.locator("[data-occurrence]")).toHaveCount(4);
  await expect(view.getByText(/Uncommitted source staging returned/)).toHaveCount(0);
  await expect(spoken).toHaveAttribute("data-spoken", /^Unarchived 1 song$/m);
  await expect(spoken).toHaveAttribute("data-spoken", /Spotify is unchanged\.$/m);
  const confirmations = calls.filter((c) => c.path.endsWith("/unarchive/confirm"));
  expect(confirmations).toHaveLength(1);
  expect(confirmations[0]!.key).toBe("b".repeat(64));
  expect(JSON.parse(confirmations[0]!.body!)).toEqual({ preview_ref: "a".repeat(64), confirmed: true });
  expect(calls.some((c) => c.path.endsWith("/commit") || c.path.endsWith("/pair/unarchive"))).toBe(false);
  await close(page);
  await expect(page.locator("[data-occurrence]")).toHaveCount(4);
});

test("a refused archive return says why in the Archive", async ({ page }) => {
  await start(page, "workshop-sources-duplicate-archive");
  const message = "An operation is using this playlist. Try again.";
  await page.route("**/api/playlist/target/pair/unarchive/confirm", (route) => route.fulfill({
    status: 409, json: { success: false, category: "error", error_code: "playlist_busy", message, retryable: true },
  }));
  await open(page, "Archive");
  const view = panel(page);
  await view.getByText("Return tracks now", { exact: true }).click();
  await view.getByRole("checkbox", { name: /Example Track 6 .* row 3/ }).check();
  await view.getByRole("button", { name: "Review return" }).click();
  await view.getByRole("button", { name: "Confirm return now" }).click();
  const receipt = view.getByRole("region", { name: "Return archived tracks now" });
  await expect(receipt.getByText("refused", { exact: true })).toBeVisible();
  await expect(receipt.getByText(message, { exact: true })).toBeVisible();
  await expect(receipt.getByText("playlist_busy", { exact: true })).toBeVisible();
  await expect(receipt).toBeInViewport();
  await expect(receipt.locator("..")).toBeFocused();
  await expect(view.locator("[data-archive-row]")).toHaveCount(3);
});

test.describe("selected Inbox group", () => {
  test.use({ hasTouch: true });

  for (const [mode, inboxFirst] of [
    ["shared", true], ["shared", false],
    ["distinct", true], ["distinct", false],
    ["unlinked Inbox", true], ["unlinked Inbox", false],
  ] as const) {
    test(`overlapping sources refuse the second staged removal, ${mode}, Inbox first=${inboxFirst}`, async ({ page }) => {
      const shared = mode === "shared";
      const calls = await start(page, "workshop-sources-selection", "/workshop/target?tool=inbox");
      const button = (name: string) => page.getByRole("button", { name, exact: true });
      const song = workshopTrack(103);
      const source = {
        id: "collection", name: "Collected discoveries", snapshot_id: "shared-1",
        baseline_track_uris: [song.uri],
      };
      const archiveTracks = shared ? [song] : [song, ...Array.from({ length: 24 }, (_, i) => workshopTrack(200 + i))];
      const archive = shared ? source : {
        id: "archive", name: "Evening archive", snapshot_id: "archive-1",
        baseline_track_uris: [...archiveTracks.map((track) => track.uri), song.uri],
      };
      const read = (path: string, json: object) => page.route(path, (route) => {
        expect(route.request().method()).toBe("GET");
        return route.fulfill({ json });
      });
      await read("**/api/playlist/target/pair", {
        success: true, paired: true, pair: {
          id: 9, production_playlist_id: "target", archive_playlist_id: archive.id,
          archive_playlist_name: archive.name, auto_archive_on_remove: true,
        },
      });
      await read("**/api/playlist/target/pair/archive-tracks", {
        success: true, tracks: archiveTracks, total: archive.baseline_track_uris.length,
      });
      if (mode === "unlinked Inbox")
        await read("**/api/playlist/target/raid-status", {
          success: true, raid_status: {
            sources: [], raid_link: null, source_count: 0, max_sources: 10,
            raid_count_range: [1, 100], drip_count_range: [1, 50],
          },
        });
      await read("**/api/workshop/target/source-context?*", {
        success: true, target: workshopContext().playlist, raid: mode === "unlinked Inbox" ? null : source, archive,
      });
      await page.reload();
      await expect(button("Select finds")).toBeVisible();
      const pick = async () => {
        await button("Select finds").click();
        await panel(page).locator('[data-pending-id="3"] input').check();
        await button("Review 1 find").click();
      };
      const blocked = shared
        ? /Inbox and Archive are linked to the same playlist.*Save each source change separately/
        : /Evening archive has multiple copies of a selected track/;
      const rows = page.locator("[data-occurrence]");
      const keys = () => rows.evaluateAll((items) => items.map((item) => item.getAttribute("data-occurrence")));
      if (inboxFirst) {
        await pick();
        await button("Stage 1 find").click();
        await expect(panel(page)).toContainText("1 find reviewed");
        await close(page);
        await expect(rows).toHaveCount(4);
        const staged = await keys();
        await open(page, "Archive");
        await button("Add all to draft").click();
        await expect(panel(page)).toContainText(blocked);
        await close(page);
        expect(await keys()).toEqual(staged);
        await button("Undo Inbox group").click();
        await expect(rows).toHaveCount(3);
      } else {
        await close(page);
        await open(page, "Archive");
        await button("Add all to draft").click();
        await expect(panel(page)).toContainText(`${archiveTracks.length} archive rows staged for restoration.`);
        await close(page);
        await expect(rows).toHaveCount(3 + archiveTracks.length);
        const staged = await keys();
        await open(page, "Inbox");
        await pick();
        await button("Stage 1 with no new tracks").click();
        await expect(panel(page)).toContainText(blocked);
        await expect(panel(page).locator('[data-pending-id="3"] input')).toBeChecked();
        await close(page);
        expect(await keys()).toEqual(staged);
      }
      expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
    });
  }

  for (const removeBeforeRefresh of [true, false]) {
    test(`a confirmed missing find ${removeBeforeRefresh ? "blocks removal Undo" : "changes the removal prompt"}`, async ({ page }) => {
      const scenario = "workshop-sources-selection";
      const calls = await start(page, scenario, "/workshop/target?tool=inbox");
      const button = (name: string) => page.getByRole("button", { name, exact: true });
      const checkbox = (id: number) => panel(page).locator(`[data-pending-id="${id}"] input`);
      const rows = page.locator("[data-occurrence]");
      const keys = () => rows.evaluateAll((items) => items.map((item) => item.getAttribute("data-occurrence")));
      const initial = await keys();
      await button("Select finds").click();
      await checkbox(3).check();
      await button("Review 1 find").click();
      await button("Stage 1 find").click();
      await expect(panel(page)).toContainText("1 find reviewed");
      const requestRemoval = async () => {
        await rows.last().locator("[data-row-actions]").click();
        await button("Remove from draft").click();
        return page.getByRole("dialog", { name: "Remove #4 · Parallel Signals?" });
      };
      if (removeBeforeRefresh) {
        await close(page);
        const dialog = await requestRemoval();
        await expect(dialog).toContainText("One find was pending at the last Inbox check.");
        await dialog.getByRole("button", { name: "Remove only" }).click();
        await expect(rows).toHaveCount(3);
        await open(page, "Inbox");
        await button("Select finds").click();
        await checkbox(3).check();
        await checkbox(9).check();
      }

      const pending = await createWorkshopSourcesFixtures(scenario)("/api/playlist/target/pending-raids", "GET");
      const { tracks } = await pending!.json();
      await page.route("**/api/playlist/target/pending-raids", async (route) => {
        expect(route.request().method()).toBe("GET");
        await route.fulfill({ json: { success: true, tracks: tracks.filter((row: { id: number }) => row.id !== 3) } });
      });
      await button("Refresh pending tracks").click();
      if (removeBeforeRefresh) {
        await expect(checkbox(3)).toHaveCount(0);
        await expect(checkbox(9)).toBeChecked();
        await expect(button("Review 1 find")).toBeVisible();
        await close(page);
        await button("Undo removal").click();
        await expect(page.locator(".sh-workshop-notice")).toContainText(/Cannot undo the removal.*#3.*missing or changed/);
        expect(await keys()).toEqual(initial);
        await open(page, "Inbox");
        await expect(checkbox(3)).toHaveCount(0);
        await expect(checkbox(9)).toBeChecked();
        await expect(button("Review 1 find")).toBeVisible();
        await expect(panel(page)).not.toContainText("1 find reviewed");
      } else {
        await expect(panel(page).getByRole("heading", { name: "Staged finds no longer in the Inbox" })).toBeVisible();
        await close(page);
        const dialog = await requestRemoval();
        await expect(dialog).toContainText("missing or changed");
        await expect(dialog).not.toContainText("was pending at the last Inbox check");
        await dialog.getByRole("button", { name: "Remove only" }).click();
        await expect(rows).toHaveCount(3);
        expect(await keys()).toEqual(initial);
        await open(page, "Inbox");
        await expect(panel(page).locator('[data-pending-id="3"]')).toHaveCount(0);
        await expect(panel(page)).not.toContainText("1 find reviewed");
      }
      expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
    });
  }

  test("Undo removal restores the exact staged find and leaves other checks available", async ({ page }, info) => {
    const calls = await start(page, "workshop-sources-selection", "/workshop/target?tool=inbox");
    const button = (name: string) => page.getByRole("button", { name, exact: true });
    const checkbox = (id: number) => panel(page).locator(`[data-pending-id="${id}"] input`);
    const rows = page.locator("[data-occurrence]");
    const keys = () => rows.evaluateAll((items) => items.map((item) => item.getAttribute("data-occurrence")));
    await button("Select finds").click();
    // Same title, different finds and song URIs.
    await checkbox(3).check();
    await checkbox(4).check();
    await button("Review 2 finds").click();
    await button("Stage 2 finds").click();
    await expect(panel(page)).toContainText("2 finds reviewed · 2 songs added to draft");
    await close(page);
    await expect(rows).toHaveCount(5);
    const staged = await keys();
    await rows.nth(3).locator("[data-row-actions]").click();
    await button("Remove from draft").click();
    const dialog = page.getByRole("dialog", { name: "Remove #4 · Parallel Signals?" });
    await expect(dialog).toContainText("0 songs are eligible for Evening archive.");
    await expect(dialog).toContainText("One find was pending at the last Inbox check.");
    await page.screenshot({ path: info.outputPath("selected-removal.png") });
    await dialog.getByRole("button", { name: "Cancel" }).click();
    expect(await keys()).toEqual(staged);
    await button("Remove from draft").click();
    await dialog.getByRole("button", { name: "Remove only" }).click();
    await expect(rows).toHaveCount(4);
    expect(await keys()).toEqual(staged.filter((key) => key !== staged[3]));
    await open(page, "Inbox");
    await expect(panel(page)).toContainText("1 find reviewed · 1 song added to draft");
    await button("Select finds").click();
    await expect(checkbox(4)).toHaveCount(0);
    await checkbox(3).check();
    await checkbox(9).check();
    await close(page);
    await button("Undo removal").click();
    expect(await keys()).toEqual(staged);
    await open(page, "Inbox");
    await expect(panel(page)).toContainText("2 finds reviewed · 2 songs added to draft");
    await expect(checkbox(3)).toHaveCount(0);
    await expect(checkbox(4)).toHaveCount(0);
    await expect(checkbox(9)).toBeChecked();
    await expect(button("Review 1 find")).toBeVisible();
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  });

  test("cancelling during the pending recheck leaves the group available for a fresh review", async ({ page }) => {
    const calls = await start(page, "workshop-sources-selection", "/workshop/target?tool=inbox");
    const button = (name: string) => page.getByRole("button", { name, exact: true });
    await button("Select finds").click();
    await panel(page).locator('[data-pending-id="3"] input').check();
    await button("Review 1 find").click();
    let release!: () => void;
    const delayed = new Promise<void>((resolve) => { release = resolve; });
    await page.route("**/api/playlist/target/pending-raids", async (route) => {
      await delayed;
      await route.fallback();
    }, { times: 1 });
    const read = page.waitForRequest("**/api/playlist/target/pending-raids");
    const response = page.waitForResponse("**/api/playlist/target/pending-raids");
    try {
      await button("Stage 1 find").click();
      await read;
      await button("Cancel").click();
      await expect(button("Review 1 find")).toBeFocused();
    } finally {
      release();
    }
    await response;
    await expect(panel(page).getByRole("checkbox", { checked: true })).toHaveCount(1);
    await button("Done").click();
    await expect(button("Add all to draft")).toBeVisible();
    await expect(panel(page).locator("[data-pending-id]")).toHaveCount(50);
    await button("Select finds").click();
    await expect(panel(page).getByRole("checkbox", { checked: true })).toHaveCount(0);
    await expect(button("Review 0 finds")).toBeDisabled();
    await button("Done").click();
    await close(page);
    await expect(page.locator("[data-occurrence]")).toHaveCount(3);
    await expect(button("Review changes")).toBeDisabled();
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  });

  test("dismiss checked finds after confirmation and keep the rest", async ({ page }, info) => {
    const calls = await start(page, "workshop-sources-selection", "/workshop/target?tool=inbox");
    const button = (name: string) => page.getByRole("button", { name, exact: true });
    const checkbox = (id: number) => panel(page).locator(`[data-pending-id="${id}"] input`);
    const posts = () => calls.filter((call) => call.method !== "GET");
    const initial = await page.locator("[data-occurrence]").evaluateAll((nodes) =>
      nodes.map((node) => node.getAttribute("data-occurrence")));
    await button("Select finds").click();
    await expect(button("Dismiss 0 finds now")).toBeDisabled();
    for (const id of [3, 7, 9]) await checkbox(id).check();
    await expect(button("Review 3 finds")).toBeVisible();
    const dismiss = button("Dismiss 3 finds now");
    expect((await dismiss.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    await page.screenshot({ path: info.outputPath("checked.png") });
    await dismiss.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Dismiss 3 finds?" });
    await expect(dialog).toContainText("Destination: Evening Collection. These finds leave the Inbox now. This does not wait for Save. This cannot be undone, and these songs will not be collected for this playlist again.");
    await expect(dialog).toContainText("Workshop then removes them from the linked collection, Collected discoveries. If that fails, the finds stay dismissed.");
    await expect(dialog).toContainText("Finds you did not select and finds already in the draft stay as they are. Your draft does not change.");
    const listed = dialog.getByRole("list", { name: "Finds to dismiss" }).getByRole("listitem");
    await expect(listed).toHaveText([
      /Parallel Signals.*Night Artist.*From .*Pending #3$/,
      /The Last Train Across the City.*Orchestra for Late Arrivals.*From Night discoveries from late stations.*Pending #7$/,
      /Discovery 9.*From Unknown source · Pending #9$/,
    ]);
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(dialog.getByRole("list", { name: "Finds to dismiss" })).toBeFocused();
    for (const name of ["Cancel", "Dismiss 3 finds"])
      expect((await dialog.getByRole("button", { name, exact: true }).boundingBox())!.height).toBeGreaterThanOrEqual(44);
    expect(await dialog.evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
    await page.screenshot({ path: info.outputPath("confirm.png") });
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect(dismiss).toBeFocused();
    await expect(panel(page).getByRole("checkbox", { checked: true })).toHaveCount(3);
    expect(posts()).toEqual([]);

    await dismiss.click();
    await dialog.getByRole("button", { name: "Dismiss 3 finds", exact: true }).click();
    await expect(panel(page)).toContainText("Dismissed 3 finds for Evening Collection.");
    await expect(panel(page).getByRole("heading", { name: "Pending tracks (47)" })).toBeFocused();
    await expect(panel(page).locator("[data-pending-id]")).toHaveCount(47);
    for (const id of [3, 7, 9]) await expect(checkbox(id)).toHaveCount(0);
    await expect(button("Done")).toBeVisible();
    await expect(button("Dismiss 0 finds now")).toBeDisabled();
    await page.screenshot({ path: info.outputPath("dismissed.png") });
    expect(posts()).toHaveLength(1);
    expect(posts()[0]!.path).toBe("/api/playlist/target/pending-raids/dismiss");
    expect(JSON.parse(posts()[0]!.body!)).toEqual({
      track_ids: [3, 7, 9],
      reviewed_selection: {
        track_uris: [103, 107, 109].map((n) => workshopTrack(n).uri),
        collection: { id: 8, playlist_id: "collection" },
      },
    });
    await close(page);
    expect(await page.locator("[data-occurrence]").evaluateAll((nodes) =>
      nodes.map((node) => node.getAttribute("data-occurrence")))).toEqual(initial);
    await expect(button("Review changes")).toBeDisabled();
  });

  test("review seven of fifty, cancel and reopen, then undo and redo the same six new copies", async ({ page }) => {
    const calls = await start(page, "workshop-sources-selection", "/workshop/target?tool=inbox");
    const button = (name: string) => page.getByRole("button", { name, exact: true });
    const checkbox = (id: number) =>
      panel(page).locator(`[data-pending-id="${id}"]`).getByRole("checkbox");
    const rows = page.locator("[data-occurrence]");
    const keys = () => rows.evaluateAll((nodes) => nodes.map((node) => node.getAttribute("data-occurrence")));
    const initial = await keys();
    const narrow = page.viewportSize()!.width === 360;
    await button("Select finds").click();
    await expect(button("Done")).toBeFocused();
    await expect(button("Dismiss all now")).toHaveCount(0);
    await expect(button("Add all to draft")).toHaveCount(0);
    await expect(checkbox(3)).toHaveAccessibleName("Parallel Signals Night Artist");
    await expect(checkbox(3)).toHaveAccessibleDescription(/Pending #3/);
    await expect(checkbox(9)).toHaveAccessibleDescription(/Unknown source/);
    await checkbox(4).tap();
    await button("Clear").click();
    await expect(checkbox(4)).not.toBeChecked();
    for (const id of [13, 11, 9, 7, 5, 3]) await checkbox(id).tap();
    await checkbox(1).press("Space");
    await expect(checkbox(4)).not.toBeChecked();
    await expect(checkbox(3)).toBeChecked();
    expect(await panel(page).locator("label.sh-selected-find").evaluateAll((labels) =>
      labels.every((node) => node.clientHeight >= 44 && node.clientWidth >= 44))).toBe(true);
    await button("Review 7 finds").press("Enter");
    await expect(panel(page).getByRole("heading", { name: "Review selected finds" })).toBeFocused();
    await expect(panel(page)).toContainText("Evening Collection");
    await expect(panel(page)).toContainText("Collected discoveries");
    const checked = panel(page).getByRole("list", { name: "Checked tracks" }).getByRole("listitem");
    await expect(checked).toHaveText([1, 3, 5, 7, 9, 11, 13].map((id) => new RegExp(`Pending #${id} `)));
    if (narrow) {
      const join = panel(page).getByRole("region", { name: "End of draft" });
      await expect(join.getByRole("listitem")).toHaveText([/Night Drive/, /First Light/, /Parallel Signals.*First new track/]);
    } else {
      await expect(rows.nth(2)).toBeInViewport();
      await expect(rows.nth(1)).toBeInViewport();
    }
    expect(await panel(page).evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
    await page.keyboard.press("Escape");
    await expect(button("Review 7 finds")).toBeFocused();
    await close(page);
    expect(await keys()).toEqual(initial);
    await expect(button("Review changes")).toBeDisabled();
    await open(page, "Inbox");
    await expect(panel(page).getByRole("checkbox", { checked: true })).toHaveCount(7);
    await button("Review 7 finds").click();
    await button("Stage 7 finds").tap();
    await expect(panel(page)).toContainText("7 finds reviewed · 6 songs added to draft · 1 already present");
    await expect(panel(page).locator("[data-pending-id]")).toHaveCount(43);
    await expect(button("Select finds")).toBeVisible();
    await close(page);
    const staged = await keys();
    expect(staged).toHaveLength(9);
    expect(staged.slice(0, 3)).toEqual(initial);
    for (const [index, id] of [3, 5, 7, 9, 11, 13].entries()) {
      const url = workshopTrack(100 + id).track_url;
      await expect(rows.nth(3 + index).locator('a[href^="https://open.spotify.com/track/"]').first()).toHaveAttribute("href", url!);
    }
    await button("Undo Inbox group").click();
    expect(await keys()).toEqual(initial);
    await open(page, "Inbox");
    await expect(panel(page).locator("[data-pending-id]")).toHaveCount(50);
    await close(page);
    await button("Redo Inbox group").click();
    expect(await keys()).toEqual(staged);
    await button("Review changes").click();
    const sources = page.getByRole("region", { name: "Source changes after target save" });
    await expect(sources).toContainText("All 7 stay pending");
    await expect(sources).toContainText("7 tracks will be removed from Collected discoveries.");
    await close(page);
    await open(page, "Inbox");
    const pending = await createWorkshopSourcesFixtures("workshop-sources-selection")("/api/playlist/target/pending-raids", "GET");
    const { tracks } = await pending!.json();
    await page.route("**/api/playlist/target/pending-raids", (route) => {
      expect(route.request().method()).toBe("GET");
      return route.fulfill({ json: { success: true, tracks: tracks.filter((row: { id: number }) => ![5, 7].includes(row.id)) } });
    });
    const refresh = async () => {
      const response = page.waitForResponse("**/api/playlist/target/pending-raids");
      await button("Refresh pending tracks").click();
      await response;
      await expect(button("Keep song and release pending #7")).toBeEnabled();
    };
    await refresh();
    await button("Keep song and release pending #5").click();
    await expect(button("Keep song and release pending #5")).toHaveCount(0);
    await refresh();
    await close(page);
    await button("Undo Inbox release").click();
    expect(await keys()).toEqual(staged);
    await open(page, "Inbox");
    await expect(button("Keep song and release pending #5")).toBeVisible();
    await expect(button("Keep song and release pending #7")).toBeVisible();
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  });
});
