import { test, expect } from "@playwright/test";
import signedIn from "../../fixtures/valid/session-signed-in.json" with { type: "json" };
import { workshopContext } from "../../src/fixtures/workshop";
for (const [scenario, title] of [
  ["workshop-happy", "Evening Collection"],
  ["workshop-empty", "Evening Collection"],
  ["workshop-long", "Evening Collection"],
  ["workshop-section", "Evening Collection"],
  ["workshop-not-found", "Playlist unavailable"],
] as const)
  test(`deterministic ${scenario} scenario`, async ({ page }) => {
    await page.goto(`/workshop/target?scenario=${scenario}`);
    await expect(
      page.getByRole("heading", { name: title, exact: true }),
    ).toBeVisible();
    expect(
      await page
        .locator('script:not([src]),style,[style]:not([style=""])')
        .count(),
    ).toBe(0);
  });
test("one Tools chooser stacks named panels and restores exact keyboard focus", async ({
  page,
}) => {
  await page.goto(
    "/__foundation/workshop-tools/target?scenario=workshop-happy",
  );
  await expect(
    page.getByRole("heading", { name: "Evening Collection", exact: true }),
  ).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  const initialActions = await page
    .locator("[data-occurrence]")
    .first()
    .getByRole("button", { name: /^Actions/ })
    .boundingBox();
  const initialFooter = await page
    .locator(".sh-workshop-draft-footer")
    .boundingBox();
  expect(initialActions!.y + initialActions!.height).toBeLessThanOrEqual(
    initialFooter!.y,
  );
  const tools = page.getByRole("button", { name: "Playlist tools", exact: true });
  await tools.focus();
  await tools.press("Enter");
  await expect(
    page.getByRole("heading", { name: "Playlist tools", exact: true }),
  ).toBeVisible();
  const chooser = page.getByRole("button", {
    name: "Algorithm preview",
    exact: true,
  });
  await chooser.focus();
  await chooser.press("Enter");
  await expect(
    page.getByRole("heading", { name: "Algorithm preview", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Algorithm preview", exact: true }),
  ).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(chooser).toBeFocused();
  await expect(
    page.getByRole("heading", { name: "Playlist tools", exact: true }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(tools).toBeFocused();
  expect(
    await page
      .locator('script:not([src]),style,[style]:not([style=""])')
      .count(),
  ).toBe(0);
});

test("playlist hold fixture separates prior verification from a changed order", async ({ page }) => {
  await page.goto("/workshop/target?scenario=workshop-hold");
  await page.getByRole("button", { name: "Playlist tools", exact: true }).click();
  await page.getByRole("button", { name: "Review playlist hold" }).click();
  const panel = page.getByRole("region", { name: "Playlist hold" });
  await expect(panel).toContainText("We verified the track order");
  await expect(panel).toContainText("The Spotify version has changed.");
  await expect(panel).toContainText("differ from the record");
});

test("the optional overview separates guest credits and same-title tracks without changing the draft", async ({
  page,
}) => {
  if (page.viewportSize()!.width > 600)
    await page.setViewportSize({ width: 1320, height: 720 });

  // Use the fixture HTTP transport so even an extra read would be observable.
  const calls: string[] = [];
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    calls.push(`${route.request().method()} ${path}`);
    if (path === "/api/session") return route.fulfill({ json: signedIn });
    if (path === "/api/workshop/target")
      return route.fulfill({
        json: workshopContext("target", "workshop-overview"),
      });
    return route.abort();
  });
  await page.goto(
    "/__foundation/workshop-tools/target?scenario=workshop-source-http",
  );
  const rows = page.locator("[data-occurrence]");
  await expect(rows).toHaveCount(555);
  const keys = () =>
    rows.evaluateAll((list) => list.map((row) => row.getAttribute("data-occurrence")));
  const before = await keys();
  const initialCalls = [...calls];
  const search = page.getByRole("searchbox");
  await search.fill("#312");
  const tools = page.getByRole("button", { name: "Playlist tools" });
  const overview = page.getByRole("button", { name: "Draft overview" });
  const panel = page.getByRole("region", { name: "Draft overview" });
  await expect(panel).toHaveCount(0);
  const width = () => rows.first().evaluate((row) => row.clientWidth);
  const full = await width();
  for (const [position, label] of [
    [248, "Lumen · Show tracks 248–250"],
    [41, "Show track #41"],
    [418, "Show track #418"],
  ] as const) {
    await tools.click();
    const chooser = await width();
    await overview.click();
    await expect(panel).toBeVisible();
    expect(await width()).toBe(chooser);
    await expect(panel).toContainText("First artist on 553 of 555 tracks · 2 missing");
    await expect(panel).toContainText("Availability wasn’t checked");
    await expect(panel).toContainText("Artist runs · 1");
    await expect(panel).toContainText("Repeated songs · 1");
    await expect(panel).toContainText("First Light · Still Harbor · 2 copies");
    await expect(panel).toContainText("After Dawn");
    await expect(panel).toContainText("After Reprise");
    await expect(panel.getByRole("button")).toHaveCount(4); // Close and three jumps.
    await panel.getByRole("button", { name: label, exact: true }).press("Enter");
    await expect(rows.nth(position - 1).locator("[data-row-actions]")).toBeFocused();
    await expect(rows.nth(position - 2)).toBeInViewport({ ratio: 1 });
    await expect(rows.nth(position)).toBeInViewport({ ratio: 1 });
    await expect(page.locator("[data-selected]")).toHaveCount(0);
    await expect(search).toHaveValue("#312");
    expect(await width()).toBe(full);
  }
  expect(await keys()).toEqual(before);
  await expect(page.getByText("No unsaved changes")).toBeVisible();
  await expect(page.getByRole("button", { name: "Review changes" })).toBeDisabled();
  expect(calls).toEqual(initialCalls);
});

test("the overview trial stays in the fixture harness and returns to its chooser", async ({
  page,
}) => {
  const tools = page.getByRole("button", { name: "Playlist tools" });
  const overview = page.getByRole("button", { name: "Draft overview" });
  await page.goto("/workshop/target?scenario=workshop-overview");
  await expect(page.locator("[data-occurrence]")).toHaveCount(555);
  await tools.click();
  await expect(overview).toHaveCount(0);
  await page.getByRole("button", { name: "Compare draft with Spotify" }).click();
  const comparison = page.getByRole("region", {
    name: "Compare draft with Spotify",
  });
  await expect(comparison).toContainText(
    "No differences in song order or added dates since this draft started.",
  );
  await expect(comparison).not.toContainText(
    "Spotify cannot distinguish identical copies.",
  );

  await page.goto("/__foundation/workshop-tools/target?scenario=workshop-empty");
  await tools.click();
  await overview.click();
  const panel = page.getByRole("region", { name: "Draft overview" });
  await expect(panel).toContainText("This draft is empty.");
  await page.keyboard.press("Escape");
  await expect(overview).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(tools).toBeFocused();
  await expect(page.getByText(/Saving it removes every track/)).toBeVisible();
});
