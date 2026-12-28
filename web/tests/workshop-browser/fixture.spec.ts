import { test, expect } from "@playwright/test";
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

test("Playlist overview opens from the real chooser and returns focus on Escape", async ({ page }) => {
  const tools = page.getByRole("button", { name: "Playlist tools" });
  const overview = page.getByRole("button", { name: "Playlist overview", exact: true });
  const panel = page.getByRole("region", { name: "Playlist overview" });
  await page.goto("/workshop/target?scenario=workshop-empty");
  await expect(tools).toBeVisible();
  await expect(overview).toHaveCount(0);
  await tools.click();
  await expect(overview).toHaveCount(1);
  await overview.click();
  await expect(panel).toContainText("This draft is empty.");
  await page.keyboard.press("Escape");
  await expect(overview).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(tools).toBeFocused();
  await expect(page.getByText(/Saving it removes every track/)).toBeVisible();
});

test("dated copies in the composition fixture remain distinguishable in Compare", async ({ page }) => {
  await page.goto("/workshop/target?scenario=workshop-overview");
  await expect(page.locator("[data-occurrence]")).toHaveCount(555);
  await page.getByRole("button", { name: "Playlist tools", exact: true }).click();
  await page.getByRole("button", { name: "Compare draft with Spotify", exact: true }).click();
  const comparison = page.getByRole("region", { name: "Compare draft with Spotify" });
  await expect(comparison).toContainText("No differences in song order or added dates since this draft started.");
  await expect(comparison).not.toContainText("Spotify cannot distinguish identical copies.");
});

test("group removal can be undone before locking only the reviewed copies", async ({ page }) => {
  await page.goto("/workshop/target?scenario=workshop-section");
  const rows = page.locator("[data-occurrence]");
  const check = (position: number) => rows.nth(position - 1).getByRole("checkbox");
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const order = () => rows.evaluateAll(list => list.map(el => el.getAttribute("data-occurrence")));
  await expect(rows).toHaveCount(555);
  const original = await order();
  await button("Select tracks").click();
  await check(24).check();
  await check(25).check();
  await button("Remove…").click();
  await expect(button("Cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(check(24)).toBeChecked();
  await button("Remove…").click();
  await button("Remove from draft").click();
  await expect(rows).toHaveCount(553);
  expect(await order()).toEqual(original.filter((_, i) => i !== 23 && i !== 24));
  await button("Undo removal").click();
  await expect(check(25)).toBeChecked();
  await button("Lock…").click();
  await expect(button("Cancel")).toBeFocused();
  await button("Lock for 30 days now").click();
  await expect(check(24)).toBeDisabled();
  await expect(check(25)).toBeDisabled();
  await expect(check(5)).toBeEnabled();
  expect(await order()).toEqual(original);
});
