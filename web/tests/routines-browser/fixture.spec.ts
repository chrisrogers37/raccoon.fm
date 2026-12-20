import { test, expect } from "@playwright/test";
test("recorded routines fixture stays local and preserves exact-ID filters", async ({
  page,
}) => {
  const network: string[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/api/")) network.push(request.url());
  });
  await page.goto("/routines");
  await expect(page.locator(".sh-routine-card")).toHaveCount(3);
  await page.getByLabel("State", { exact: true }).selectOption("paused");
  await expect(page.locator(".sh-routine-card")).toHaveCount(1);
  expect(network).toEqual([]);
});
test("scheduled progress stays separate from manual history and links to the same owned result", async ({ page }) => {
  await page.goto("/routines?scenario=starter-proof&routine_id=1");
  const verified = page.locator("#routine-1");
  const skipped = page.locator("#routine-2");
  const unchanged = page.locator("#routine-3");
  await expect(verified).toContainText("Scheduled shuffle verified · 4 positions changed");
  await expect(skipped).toContainText("Scheduled shuffle skipped");
  const check = unchanged.getByRole("link", { name: "Check scheduled result" });
  await expect(check).toHaveAttribute("href", "/routines?routine_id=3");
  await check.click();
  await expect(unchanged).toContainText("Scheduled shuffle left the order unchanged");
  await expect(unchanged.getByRole("heading")).toBeFocused();
  await expect(page.getByText("Last run: success", { exact: true })).toHaveCount(0);
  await verified.getByRole("button", { name: "Pause", exact: true }).click();
  await expect(verified.locator(".sh-badge")).toHaveText("Paused");
  await expect(unchanged).toContainText("Scheduled shuffle left the order unchanged");
  const link = verified.getByRole("link", { name: "View scheduled run #34" });
  await expect(link).toHaveAttribute("href", "/activity?execution_id=34");
  await link.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("region", { name: "Selected run #34" }))
    .toContainText("Scheduled shuffle verified · 4 positions changed");
});
test("fixture empty and failure branches remain deliberate and retry through reads", async ({
  page,
}) => {
  await page.goto("/routines?scenario=routines-empty");
  await expect(
    page.getByRole("heading", { name: "No routines yet" }),
  ).toBeVisible();
  await page.goto("/routines?scenario=routines-failure");
  await expect(
    page.getByText("Routines are temporarily unavailable."),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Reload routines", exact: true })
    .click();
  await expect(page.locator(".sh-routine-card")).toHaveCount(3);
});

test("empty Routines opens the shared starter and shows a pinned example", async ({ page }) => {
  await page.goto("/routines?scenario=starter-journey");
  const offer = page.getByRole("link", { name: "Schedule your first shuffle" });
  await expect(offer).toBeVisible();
  await offer.click();
  await expect(page).toHaveURL(/\/routines\/starter\?from=routines$/u);
  await page.getByRole("region", { name: "Choose a playlist" })
    .getByLabel("Playlist", { exact: true }).selectOption("target1");
  await expect(page.getByText("Hold the Line", { exact: true })).toHaveCount(2);
  await expect(page.getByRole("button", { name: "Edit schedule" })).toBeVisible();
  const size = await page.evaluate(() => [document.documentElement.scrollWidth, window.innerWidth]);
  expect(size[0]).toBeLessThanOrEqual(size[1]!);
});

test("a filter cannot turn saved routines into an eligible first offer", async ({ page }) => {
  await page.goto("/routines?scenario=starter-existing");
  await page.getByLabel("State", { exact: true }).selectOption("needs_attention");
  await expect(page.getByRole("heading", { name: "No routines match these filters" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Schedule your first shuffle" })).toHaveCount(0);
  await page.goto("/routines?scenario=starter-blocked");
  await expect(page.getByRole("heading", { name: "No routines yet" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Schedule your first shuffle" })).toHaveCount(0);
});

test("a starter draft returns in the same tab with fresh review and clears on discard", async ({ page }) => {
  await page.goto("/routines?scenario=starter-journey");
  const offer = page.getByRole("link", { name: "Schedule your first shuffle" });
  await offer.click();
  const picker = page.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist", { exact: true });
  await picker.selectOption("target2");
  await page.getByRole("button", { name: "Edit schedule" }).click();
  await page.getByLabel("Time", { exact: true }).fill("14:20");
  await page.getByRole("button", { name: "Review", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Review your routine" })).toBeVisible();
  await page.goBack();
  await offer.click();
  await expect(picker).toHaveValue("target2");
  await page.getByRole("button", { name: "Edit schedule" }).click();
  await expect(page.getByLabel("Time", { exact: true })).toHaveValue("14:20");
  await expect(page.getByRole("button", { name: "Activate", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Discard draft" }).click();
  await expect(picker).toHaveValue("");
});

test("starter preview keeps the exact existing routine choice and allows another deliberately", async ({ page }) => {
  await page.goto("/routines/starter?scenario=starter-existing");
  await page.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist", { exact: true }).selectOption("target1");
  await expect(page.getByRole("link", { name: /routine #1/i })).toHaveAttribute("href", "/routines?routine_id=1");
  await expect(page.getByRole("button", { name: "Review", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Create another", exact: true }).click();
  await expect(page.getByRole("button", { name: "Review", exact: true })).toBeVisible();
});

test("a starter draft survives rollback edits and native signout clears the shared tab keys", async ({ page }) => {
  await page.goto("/routines/starter?scenario=starter-journey");
  const picker = page.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist", { exact: true });
  await picker.selectOption("target2");
  await page.getByRole("button", { name: "Edit schedule" }).click();
  await page.getByLabel("Time", { exact: true }).fill("14:20");

  const beforeRollback = await page.evaluate(() => {
    const key = "shuffify:starter-draft:v1";
    const draft = JSON.parse(sessionStorage.getItem(key) ?? "null");
    if (draft) sessionStorage.setItem(key, JSON.stringify({ ...draft, timing: { ...draft.timing, time: "16:40" } }));
    return draft;
  });
  expect(beforeRollback).toMatchObject({ target: "target2", timing: { time: "14:20" } });

  await page.reload();
  await expect(picker).toHaveValue("target2");
  await page.getByRole("button", { name: "Edit schedule" }).click();
  await expect(page.getByLabel("Time", { exact: true })).toHaveValue("16:40");

  await page.goto("/settings");
  await page.route("**/logout", (route) => route.fulfill({
    contentType: "text/html",
    body: '<!doctype html><html lang="en"><title>Signed out</title><h1>Signed out</h1></html>',
  }));
  await page.evaluate(() => {
    sessionStorage.setItem("shuffify:starter-pending:v1", "pending request");
    sessionStorage.setItem("shuffify:react-routine-continuation:v1", "routine choices");
  });
  await page.getByRole("button", { name: "Log out", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Signed out" })).toBeVisible();
  expect(await page.evaluate(() => Object.keys(sessionStorage).filter(key => key.startsWith("shuffify:")))).toEqual([]);
});

test("an unviable owned playlist still opens its exact existing shuffle", async ({ page }) => {
  await page.goto("/routines/starter?scenario=starter-existing-unviable");
  await page.getByRole("region", { name: "Choose a playlist" })
    .getByLabel("Playlist", { exact: true }).selectOption("target1");
  await expect(page.getByText(/at least two different movable tracks/i)).toBeVisible();
  const exact = page.getByRole("link", { name: "Shuffle routine #1", exact: true });
  await expect(exact).toHaveAttribute("href", "/routines?routine_id=1");
  await expect(page.getByRole("heading", { name: /shuffle example/i })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /^(Create another|Edit schedule|Review)$/u })).toHaveCount(0);
  await exact.click();
  await expect(page).toHaveURL(/\/routines\?routine_id=1$/u);
  await expect(page.locator("#routine-1")).toBeVisible();
});

test("a target that has become unusable gives the owner another playlist choice", async ({ page }) => {
  await page.goto("/routines/starter?scenario=starter-stale");
  const picker = page.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist", { exact: true });
  await picker.selectOption("stale");
  await expect(page.getByText("Choose an owned playlist raccoon.fm can reorder.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Review", exact: true })).toHaveCount(0);
  await picker.selectOption("target1");
  await expect(page.getByRole("heading", { name: "Shuffle example for Evening collection" })).toBeVisible();
});

test("starter drafts from another authority are cleared before a playlist is opened", async ({ page }) => {
  await page.addInitScript(() => {
    sessionStorage.setItem("shuffify:starter-draft:v1", JSON.stringify({
      version: 1, target: "target2", scope: "old-grant",
      timing: { kind: "weekly", weekday: "fri", time: "14:20", timezone: "UTC" },
    }));
  });
  await page.goto("/routines/starter?scenario=starter-journey");
  const picker = page.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist");
  await expect(picker).toHaveValue("");
  await expect(page.getByRole("heading", { name: /shuffle example/i })).toHaveCount(0);
  expect(await page.evaluate(() => sessionStorage.getItem("shuffify:starter-draft:v1"))).toBeNull();
});

test("when storage is unavailable the starter works in memory with no draft in a new tab", async ({ page, context }) => {
  await page.addInitScript(() => {
    const setItem = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      if (key.startsWith("shuffify:starter-")) throw new DOMException("Storage disabled", "SecurityError");
      return setItem.call(this, key, value);
    };
  });
  await page.goto("/routines/starter?scenario=starter-journey");
  const picker = page.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist");
  await picker.selectOption("target2");
  await expect(page.getByRole("heading", { name: "Shuffle example for Weekend collection" })).toBeVisible();
  await expect(page.getByText(/until you reload or close this tab/i)).toBeVisible();
  await page.close();
  const reopened = await context.newPage();
  await reopened.goto("/routines/starter?scenario=starter-journey");
  await expect(reopened.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist")).toHaveValue("");
});
