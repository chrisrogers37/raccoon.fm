import { expect, test, type Locator, type Page } from "@playwright/test";
import {
  createWorkshopFixtures,
  workshopContext,
  workshopTrack,
} from "../../../src/fixtures/workshop";
import signedIn from "../../../fixtures/valid/session-signed-in.json" with { type: "json" };

async function openDraft(page: Page) {
  const fixture = createWorkshopFixtures("workshop-happy");
  const context = workshopContext();
  context.tracks = Array.from({ length: 30 }, (_, i) => workshopTrack(i + 1));
  context.tracks[14] = context.tracks[9]!;
  context.playlist.total_tracks = context.tracks.length;
  const writes: string[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (req.method() === "POST") writes.push(url.pathname);
    if (url.pathname === "/api/session")
      return route.fulfill({ json: signedIn });
    if (url.pathname === "/api/workshop/target")
      return route.fulfill({ json: context });
    const response = await fixture(url.pathname + url.search, req.method());
    if (!response) return route.fulfill({ status: 404 });
    return route.fulfill({
      status: response.status,
      headers: Object.fromEntries(response.headers),
      body: await response.text(),
    });
  });
  await page.goto("/workshop/target");
  const rows = page.locator(".sh-workshop-track-list > [data-occurrence]:not(.sortable-fallback)");
  const order = () => rows.evaluateAll((els) => els.map((el) => el.getAttribute("data-occurrence")));
  const originalRow = (key: string) => rows.and(page.locator(`[data-occurrence="${key}"]`));
  const preview = page.locator(".sortable-ghost, .sortable-drag, .sortable-fallback");
  const review = page.getByRole("button", { name: "Review changes", exact: true });
  const undo = page.getByRole("button", { name: "Undo move", exact: true });
  await expect(rows).toHaveCount(context.tracks.length);
  await rows.nth(14).evaluate((el) =>
    el.scrollIntoView({ block: "center", behavior: "instant" }),
  );
  return { order, originalRow, rows, preview, review, undo, writes };
}

async function box(locator: Locator) {
  const bounds = await locator.boundingBox();
  if (!bounds) throw new Error("Drag source or target is not laid out");
  return bounds;
}

async function touchInput(page: Page) {
  const cdp = await page.context().newCDPSession(page);
  return {
    start: (x: number, y: number) =>
      cdp.send("Input.dispatchTouchEvent", {
        type: "touchStart",
        touchPoints: [{ x, y, id: 1 }],
      }),
    async slide(x: number, from: number, to: number) {
      for (let step = 1; step <= 12; step++) {
        await cdp.send("Input.dispatchTouchEvent", {
          type: "touchMove",
          touchPoints: [{ x, y: Math.round(from + (to - from) * step / 12), id: 1 }],
        });
      }
    },
    end: (type: "touchEnd" | "touchCancel" = "touchEnd") =>
      cdp.send("Input.dispatchTouchEvent", { type, touchPoints: [] }),
  };
}

for (const end of ["Escape", "outside"] as const) {
  test(`native mouse drag canceled by ${end} restores the exact draft`, async ({ page }) => {
    const { order, originalRow, rows, preview, review, undo, writes } = await openDraft(page);
    const original = await order();
    const handle = originalRow(original[14]!).getByRole("button", { name: /^Drag/ });
    const source = await box(handle);
    const destination = await box(rows.nth(16));
    const x = source.x + source.width / 2;
    const y = source.y + source.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 10, y + 10, { steps: 5 });
    await page.mouse.move(x, destination.y + destination.height - 8, { steps: 15 });
    await expect(preview).toHaveCount(1);
    await expect.poll(order).not.toEqual(original);

    if (end === "Escape") {
      await page.keyboard.press("Escape");
      await expect.poll(order).toEqual(original);
    } else {
      await page.mouse.move(2, destination.y + destination.height - 8, { steps: 6 });
    }
    await page.mouse.up();
    await expect.poll(order).toEqual(original);
    await expect(handle).toBeFocused();
    await expect(preview).toHaveCount(0);
    await expect(review).toBeDisabled();
    await expect(undo).toHaveCount(0);
    expect(writes).toEqual([]);
  });
}

test.describe("touch input", () => {
  test.use({ hasTouch: true });

  test("canceling a touch restores the draft and the next touch moves its own occurrence", async ({ page }) => {
    const { order, originalRow, rows, preview, review, undo, writes } = await openDraft(page);
    const original = await order();
    const touch = await touchInput(page);
    async function drag(from: number, to: number, after: boolean) {
      const source = await box(
        originalRow(original[from]!).getByRole("button", { name: /^Drag/ }),
      );
      const destination = await box(rows.nth(to));
      const x = Math.round(source.x + source.width / 2);
      const y = Math.round(source.y + source.height / 2);
      const end = Math.round(destination.y + (after ? destination.height - 8 : 8));
      await touch.start(x, y);
      await touch.slide(x, y, end);
      await expect.poll(order).not.toEqual(original);
    }

    await drag(14, 16, true);
    await touch.end("touchCancel");
    await expect.poll(order).toEqual(original);
    await expect(preview).toHaveCount(0);
    await expect(review).toBeDisabled();
    await expect(undo).toHaveCount(0);

    await drag(13, 11, false);
    await touch.end();
    const moved = original.slice();
    const [occurrence] = moved.splice(13, 1);
    moved.splice(11, 0, occurrence!);
    await expect.poll(order).toEqual(moved);
    await expect(originalRow(original[13]!).getByRole("button", { name: /^Actions/ })).toBeFocused();
    await expect(preview).toHaveCount(0);
    await undo.click();
    await expect.poll(order).toEqual(original);
    expect(writes).toEqual([]);
  });

  test("holding a touch drag at either viewport edge scrolls while song text still supports a normal swipe", async ({ page }) => {
    const { order, originalRow, preview, undo, writes } = await openDraft(page);
    const original = await order();
    const key = original[14]!;
    const touch = await touchInput(page);
    const scrollY = () => page.evaluate(() => window.scrollY);
    const row = originalRow(key);
    const center = () => row.evaluate((el) =>
      el.scrollIntoView({ block: "center", behavior: "instant" }),
    );

    for (const direction of [-1, 1]) {
      await center();
      const source = await box(row.getByRole("button", { name: /^Drag/ }));
      const x = Math.round(source.x + source.width / 2);
      const y = Math.round(source.y + source.height / 2);
      const edge = direction < 0 ? 5 : page.viewportSize()!.height - 5;
      const initial = await scrollY();
      await touch.start(x, y);
      await touch.slide(x, y, edge);
      await expect.poll(async () => direction * ((await scrollY()) - initial)).toBeGreaterThan(140);

      // The list can reach its end before the next poll. Land on an actual
      // song, clear of the playlist header, app navigation and draft footer.
      const dropY = Math.round(page.viewportSize()!.height * (direction < 0 ? 0.33 : 0.67));
      await touch.slide(x, edge, dropY);
      expect(await page.evaluate(({ x, y }) =>
        Boolean(document.elementFromPoint(x, y)?.closest("[data-occurrence]")),
        { x, y: dropY },
      )).toBe(true);
      await expect.poll(async () => direction * ((await order()).indexOf(key) - 14)).toBeGreaterThan(0);
      await touch.end();
      await expect(undo).toBeEnabled();
      await expect(preview).toHaveCount(0);
      const committed = await order();
      expect(committed).not.toEqual(original);
      expect(committed.filter((occurrence) => occurrence !== key)).toEqual(
        original.filter((occurrence) => occurrence !== key),
      );
      expect(direction * (committed.indexOf(key) - 14)).toBeGreaterThan(0);
      await undo.click();
      await expect.poll(order).toEqual(original);
    }

    await center();
    const text = await box(row.getByRole("heading", { level: 3 }));
    const x = Math.round(text.x + text.width / 2);
    const y = Math.round(text.y + text.height / 2);
    const initial = await scrollY();
    await touch.start(x, y);
    await touch.slide(x, y, y - 150);
    await touch.end();
    await expect.poll(scrollY).toBeGreaterThan(initial);
    await expect(preview).toHaveCount(0);
    expect(await order()).toEqual(original);
    expect(writes).toEqual([]);
  });
});
