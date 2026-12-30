import { createHash } from "node:crypto";
import { test, expect } from "@playwright/test";
import { workshopContext, workshopTrack } from "../../src/fixtures/workshop";
import { createWorkshopFixtures } from "../../src/fixtures/workshop";
import signedIn from "../../fixtures/valid/session-signed-in.json" with { type: "json" };
import type { Page } from "@playwright/test";
import { nextFrame } from "../next-frame";
const browserErrors = new WeakMap<Page, string[]>();
test.beforeEach(async ({ page }) => {
  const errors: string[] = [];
  browserErrors.set(page, errors);
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (m) => {
    if (m.type() === "error" && !m.text().includes("Failed to load resource"))
      errors.push(m.text());
  });
  await page.addInitScript(() => {
    (window as unknown as { csp: string[] }).csp = [];
    document.addEventListener("securitypolicyviolation", (e) =>
      (window as unknown as { csp: string[] }).csp.push(
        e.violatedDirective + ":" + e.blockedURI,
      ),
    );
  });
});
test.afterEach(async ({ page }) => {
  expect(browserErrors.get(page)).toEqual([]);
  expect(
    await page.evaluate(() => (window as unknown as { csp: string[] }).csp),
  ).toEqual([]);
  expect(
    await page
      .locator('script:not([src]),style,[style]:not([style=""])')
      .count(),
  ).toBe(0);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  const small = await page
    .locator("button,input,select,summary,a[href]")
    .evaluateAll((nodes) =>
      nodes.flatMap((node) => {
        if (
          !(node instanceof HTMLElement) ||
          node.closest("[hidden],[inert]") ||
          node.getAttribute("href") === "#main-content" ||
          (node instanceof HTMLAnchorElement && node.closest(".sh-consent"))
        )
          return [];
        const target =
          node instanceof HTMLInputElement && node.type === "checkbox"
            ? (node.labels?.[0] ?? node)
            : node;
        const r = target.getBoundingClientRect();
        return !r.width ||
          !r.height ||
          getComputedStyle(node).visibility === "hidden" ||
          (r.width >= 43.9 && r.height >= 43.9)
          ? []
          : [node.textContent?.trim() ?? node.tagName];
      }),
    );
  expect(small).toEqual([]);
});
async function start(
  page: Page,
  scenario = "workshop-happy",
  path = "/workshop/target",
  size = 0,
  customPicker = false,
) {
  const handler = createWorkshopFixtures(scenario);
  const calls: {
    path: string;
    method: string;
    body: string | null;
    key: string | null;
  }[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request(),
      url = new URL(req.url());
    const path = url.pathname + url.search;
    const init = {
      method: req.method(),
      headers: new Headers(req.headers()),
      body: req.postData(),
    };
    calls.push({
      path,
      method: req.method(),
      body: req.postData(),
      key: req.headers()["idempotency-key"] ?? null,
    });
    if (customPicker && path.startsWith("/api/user-playlists"))
      return route.fallback();
    if (size && path === "/api/workshop/target") {
      const context = workshopContext();
      context.tracks = Array.from({ length: size }, (_, i) =>
        workshopTrack(i + 1),
      );
      context.playlist.total_tracks = size;
      return route.fulfill({ json: context });
    }
    const r =
      (await handler(path, req.method(), init)) ??
      new Response(
        JSON.stringify(
          path === "/api/session"
            ? signedIn
            : {
                success: false,
                error_code: "missing_fixture",
                message: "Missing fixture route",
                category: "error",
              },
        ),
        {
          status: path === "/api/session" ? 200 : 404,
          headers: { "Content-Type": "application/json" },
        },
      );
    await route.fulfill({
      status: r.status,
      body: await r.text(),
      headers: (() => {
        const h: Record<string, string> = {};
        r.headers.forEach((v, k) => (h[k] = v));
        return h;
      })(),
    });
  });
  await page.goto(path);
  if (path === "/workshop") {
    await expect(page.getByLabel("Find a playlist")).toBeFocused();
    return calls;
  }
  if (scenario === "workshop-read-error" || scenario === "workshop-not-found")
    return calls;
  await expect(
    page.getByRole("heading", { name: "Evening Collection", exact: true }),
  ).toBeVisible();
  return calls;
}
test("one duplicate occurrence moves/removes by keyboard, review sends one frozen queued order", async ({
  page,
}) => {
  const calls = await start(page);
  const rows = page.locator("[data-occurrence]");
  await expect(rows).toHaveCount(3);
  await rows
    .nth(2)
    .getByRole("button", { name: /^Actions/ })
    .click();
  await page
    .getByRole("button", { name: "Move up", exact: true })
    .press("Enter");
  await expect(rows.nth(1)).toContainText("First Light");
  await page
    .getByRole("button", { name: "Remove from draft", exact: true })
    .click();
  await expect(rows).toHaveCount(2);
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Review changes", exact: true }),
  ).toBeVisible();
  await expect(page.getByText(/Saving will replace every entry in this playlist/)).toBeVisible();
  await expect(page.getByText(/new added dates to all 2 entries/)).toBeVisible();
  await page
    .getByRole("button", { name: "Save to Spotify", exact: true })
    .dblclick();
  await expect(
    page
      .getByRole("region", { name: "Retained operation" })
      .getByText("Saved to Spotify", { exact: true }),
  ).toBeVisible();
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(1);
});
test("dirty navigation offers Review & save, Discard, Stay and restores trigger focus", async ({
  page,
}) => {
  await start(page);
  await page
    .locator("[data-occurrence]")
    .first()
    .getByRole("button", { name: /^Actions/ })
    .click();
  await page
    .getByRole("button", { name: "Remove from draft", exact: true })
    .click();
  if (await page.locator(".sh-app-menu").isVisible())
    await page.locator(".sh-app-menu summary").click();
  await page
    .getByRole("link", { name: "Library", exact: true })
    .filter({ visible: true })
    .click();
  const dialog = page.getByRole("dialog");
  await expect(
    dialog.getByRole("button", { name: "Stay", exact: true }),
  ).toBeFocused();
  await expect(
    dialog.getByRole("button", { name: "Review & save", exact: true }),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Stay", exact: true }).click();
  await expect(page).toHaveURL(/\/workshop\/target/);
});
test("named drafts save/load/delete without a Spotify write and retain panel scroll on reopening", async ({
  page,
}) => {
  const calls = await start(page);
  await page
    .getByRole("button", { name: "Playlist tools", exact: true })
    .click();
  await page.getByRole("button", { name: "Saved drafts", exact: true }).click();
  await page.getByLabel("Draft name", { exact: true }).fill("Evening draft");
  await page
    .getByRole("button", { name: "Save named draft", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Evening draft", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Delete Evening draft", exact: true })
    .click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Delete draft", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Evening draft", exact: true }),
  ).toHaveCount(0);
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(0);
});
test("lost admission retains exact request; inspection match cannot authorize a new save", async ({
  page,
}) => {
  const calls = await start(page, "workshop-lost");
  await page
    .locator("[data-occurrence]")
    .first()
    .getByRole("button", { name: /^Actions/ })
    .click();
  await page
    .getByRole("button", { name: "Remove from draft", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Save to Spotify", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "Check save status", exact: true }),
  ).toBeVisible();
  await expect(page.getByRole("link", { name: /View this save in Activity/ })).toHaveCount(0);
  await page
    .getByRole("button", { name: "Check current Spotify", exact: true })
    .click();
  await expect(
    page.getByRole("button", {
      name: "Reload from Spotify",
      exact: true,
    }),
  ).toBeDisabled();
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(1);
});

test("comparison matches a newly added track despite its Spotify added date", async ({
  page,
}) => {
  const calls = await start(page, "workshop-lost");
  const added = workshopTrack(3, "2026-01-01T12:01:00Z");
  const baseline = workshopContext().tracks;
  let spotify = [...baseline, added];
  await page.route("**/api/workshop/search", (route) =>
    route.fulfill({
      json: {
        success: true,
        query: added.name,
        offset: 0,
        limit: 10,
        tracks: [{ ...added, added_at: null }],
        more: false,
      },
    }),
  );
  await page.route("**/api/workshop/target/current-state", (route) =>
    route.fulfill({
      json: {
        success: true,
        representable: true,
        current_track_uris: spotify.map((track) => track.uri),
        current_tracks: spotify,
        loaded_at: "2026-01-01T12:02:00Z",
      },
    }),
  );
  const click = (name: string) =>
    page.getByRole("button", { name, exact: true }).click();
  await click("Add tracks");
  await page
    .getByRole("searchbox", { name: "Track, artist or album" })
    .fill(added.name);
  await click("Search tracks");
  await click("Add to draft");
  await click("Close");
  await reviewSave(page);
  await expect(
    page.getByText("We couldn’t confirm whether saving started."),
  ).toBeVisible();

  await click("Check current Spotify");
  const task = page.locator("section.sh-task-panel:not([hidden])");
  await expect(task).toContainText("Current order matches this draft.");
  await expect(task).toContainText(
    "Added dates differ between Spotify and this draft.",
  );
  await expect(task).toContainText(
    "A match cannot confirm a pending save or its history.",
  );
  await expect(task).not.toContainText("First difference at");
  await expect(
    task.getByRole("button", { name: "Reload from Spotify" }),
  ).toBeDisabled();
  const writes = calls.filter((c) => c.path.endsWith("/commit"));
  expect(writes).toHaveLength(1);
  expect(JSON.parse(writes[0]!.body!).track_uris).toEqual(
    spotify.map((track) => track.uri),
  );

  spotify = [
    workshopTrack(1, "2026-01-01T12:01:00Z"),
    baseline[1]!,
    baseline[2]!,
    workshopTrack(4),
  ];
  await click("Check current Spotify");
  await expect(task).toContainText("First difference at #4");
  await expect(task).toContainText("Current Spotify · Example Track 4");
  await expect(task).toContainText("Local draft · Example Track 3");

  spotify = baseline;
  await click("Check current Spotify");
  await expect(task).toContainText("First difference at #4");
  await expect(task).toContainText("Current Spotify · No track");
  await click("Close");
  await expect(task.getByRole("heading", { name: "Save result" })).toBeVisible();
  await expect(
    task.getByRole("button", { name: "Check current Spotify", exact: true }),
  ).toBeFocused();
  await expect(
    task.getByRole("button", { name: "Check save status", exact: true }),
  ).toBeVisible();
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(1);
});

async function edit(page: Page) {
  await page
    .locator("[data-occurrence]")
    .first()
    .getByRole("button", { name: /^Actions/ })
    .click();
  await page
    .getByRole("button", { name: "Remove from draft", exact: true })
    .click();
}
async function reviewSave(page: Page) {
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Save to Spotify", exact: true })
    .click();
}
test("read failure retries and inaccessible playlists remain a signed-in error", async ({
  page,
}) => {
  await start(page, "workshop-read-error").catch(() => {});
  await expect(
    page.getByRole("heading", { name: "Workshop could not be loaded" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Try again", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Evening Collection", exact: true }),
  ).toBeVisible();
});
test("all duplicate occurrences can be removed and empty desired order is saved exactly", async ({
  page,
}) => {
  const calls = await start(page);
  for (let i = 0; i < 3; i++) await edit(page);
  await expect(
    page.getByText("This draft is empty.", { exact: false }),
  ).toBeVisible();
  await reviewSave(page);
  await expect(
    page.getByRole("heading", { name: "Save result" }),
  ).toBeVisible();
  expect(
    JSON.parse(calls.find((c) => c.path.endsWith("/commit"))!.body!).track_uris,
  ).toEqual([]);
});
test("Check save status reads only the frozen request and never repeats a lost save", async ({ page }) => {
  const calls = await start(page, "workshop-lost");
  await edit(page);
  await reviewSave(page);
  const check = page.getByRole("button", { name: "Check save status", exact: true });
  await expect(check).toBeVisible();
  const original = calls.find(call => call.path.endsWith("/commit"))!;
  await expect(page.getByRole("button", { name: /Retry this exact request/ })).toHaveCount(0);
  let reads = 0;
  await page.route("**/api/workshop/target/request-status?kind=workshop_commit", route => {
    const request = route.request();
    expect(request.method()).toBe("GET");
    expect(request.headers()["idempotency-key"]).toBe(original.key);
    expect(request.headers()["x-workshop-request-digest"]).toBe(createHash("sha256").update(original.body!).digest("hex"));
    expect(request.headers()["x-spotify-grant-scope"]).toBe(signedIn.setup.spotify_grant_scope);
    return route.fulfill({ json: ++reads === 1
      ? { success: true, status: "unresolved" }
      : { success: true, status: "accepted", operation_id: 2001 } });
  });
  await check.click();
  await expect(page.getByText(/still can’t confirm this save/)).toBeVisible();
  await expect(page.getByRole("link", { name: /View this save in Activity/ })).toHaveCount(0);
  await check.click();
  await expect(page.getByRole("link", { name: /View this save in Activity/ })).toHaveAttribute("href", "/activity#run-2001");
  await expect(page.getByText("Saved to Spotify", { exact: true })).toBeVisible();
  expect(reads).toBe(2);
  expect(calls.filter(call => call.method === "POST")).toEqual([original]);
});
test("history failure retains rich result without a fresh target write", async ({
  page,
}) => {
  const calls = await start(page, "workshop-history-failure");
  await edit(page);
  await reviewSave(page);
  await expect(
    page.getByRole("region", { name: "Retained operation" }),
  ).toContainText("needs attention");
  await page.getByText("Operation result details", { exact: true }).click();
  await expect(page.locator(".sh-workshop-details pre")).toContainText(
    '"history": "failed"',
  );
  await expect(
    page.getByRole("button", { name: "Save to Spotify", exact: true }),
  ).toHaveCount(0);
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(1);
});
test("full rate hint prevents another submit and preserves draft/review", async ({
  page,
}) => {
  const calls = await start(page, "workshop-rate");
  await edit(page);
  await reviewSave(page);
  await expect(
    page.getByRole("region", { name: "Retained operation" }),
  ).toContainText("Wait before saving");
  await expect(
    page.getByRole("button", {
      name: "Review current draft again",
      exact: true,
    }),
  ).toBeDisabled();
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(1);
});
test("Actions initial focus chooses an enabled control; invalid position remains editable", async ({
  page,
}) => {
  await start(page);
  await page
    .locator("[data-occurrence]")
    .first()
    .getByRole("button", { name: /^Actions/ })
    .click();
  await expect(
    page.getByRole("button", { name: "Move down", exact: true }),
  ).toBeFocused();
  const input = page.getByLabel("Move to position", { exact: true });
  const rows = page.locator("[data-occurrence]");
  const key = await rows.first().getAttribute("data-occurrence");
  for (const invalid of ["", "99", "-25", "2.9"]) {
    await input.fill(invalid);
    await page.getByRole("button", { name: "Move", exact: true }).click();
    await expect(input).toHaveAttribute("aria-invalid", "true");
    await expect(page.locator("#position-error")).toHaveText(
      "Enter a position from 1 to 3.",
    );
    await expect(rows.first()).toHaveAttribute("data-occurrence", key!);
    await expect(page.getByRole("button", { name: "Review changes" })).toBeDisabled();
  }
  await input.fill("3");
  await input.press("Enter");
  await expect(rows.last()).toHaveAttribute("data-occurrence", key!);
  await expect(page.locator("[data-occurrence]").last()).toContainText(
    "First Light",
  );
  await page.keyboard.press("Escape");
  await expect(
    page
      .locator("[data-occurrence]")
      .last()
      .getByRole("button", { name: /^Actions/ }),
  ).toBeFocused();
});
test("a move keeps focus on the control used and falls back when it is disabled", async ({
  page,
}) => {
  await start(page);
  const rows = page.locator("[data-occurrence]");
  const settle = () =>
    page.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve)),
        ),
    );
  const control = (name: string) =>
    page
      .locator("#workshop-selection")
      .getByRole("button", { name, exact: true });
  await rows
    .first()
    .getByRole("button", { name: /^Actions/ })
    .click();
  const moving = (await rows.first().getAttribute("data-occurrence"))!;
  await page
    .getByRole("button", { name: "Move down", exact: true })
    .press("Enter");
  await expect(rows.nth(1)).toHaveAttribute("data-occurrence", moving);
  await settle();
  await expect(control("Move down")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(rows.nth(2)).toHaveAttribute("data-occurrence", moving);
  await expect(
    page
      .locator("#workshop-selection")
      .getByRole("button", { name: "Move down", exact: true }),
  ).toBeDisabled();
  await settle();
  await expect(
    page
      .locator("#workshop-selection")
      .getByRole("button", { name: "Move up", exact: true }),
  ).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(rows.nth(1)).toHaveAttribute("data-occurrence", moving);
  await settle();
  await expect(control("Move up")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(rows.first()).toHaveAttribute("data-occurrence", moving);
  await expect(
    page
      .locator("#workshop-selection")
      .getByRole("button", { name: "Move up", exact: true }),
  ).toBeDisabled();
  await settle();
  await expect(
    page
      .locator("#workshop-selection")
      .getByRole("button", { name: "Move down", exact: true }),
  ).toBeFocused();
  const form = page
    .locator("#workshop-selection")
    .getByLabel("Move to position", { exact: true });
  await expect(form).toHaveValue("1");
  await form.fill("2");
  await page
    .locator("#workshop-selection")
    .getByRole("button", { name: "Move", exact: true })
    .click();
  await expect(rows.nth(1)).toHaveAttribute("data-occurrence", moving);
  await settle();
  await expect(
    page
      .locator("#workshop-selection")
      .getByRole("button", { name: "Move", exact: true }),
  ).toBeFocused();
});
test("named draft loading asks before replacing dirty work and preserves baseline", async ({
  page,
}) => {
  const calls = await start(page);
  await page
    .getByRole("button", { name: "Playlist tools", exact: true })
    .click();
  await page.getByRole("button", { name: "Saved drafts", exact: true }).click();
  await page
    .getByLabel("Draft name", { exact: true })
    .fill("Original arrangement");
  await page
    .getByRole("button", { name: "Save named draft", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Original arrangement", exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await edit(page);
  await page
    .getByRole("button", { name: "Playlist tools", exact: true })
    .click();
  await page.getByRole("button", { name: "Saved drafts", exact: true }).click();
  await page
    .getByRole("button", { name: "Load Original arrangement", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toContainText(
    "confirmed Spotify baseline stays unchanged",
  );
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Load saved draft", exact: true })
    .click();
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await expect(page.locator("[data-occurrence]")).toHaveCount(3);
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(0);
});
test("long playlist clears sticky footer, has no overflow, and survives panel close and resize", async ({
  page,
}) => {
  await start(page, "workshop-long");
  await page.locator("[data-occurrence]").last().scrollIntoViewIfNeeded();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  const row = await page.locator("[data-occurrence]").last().boundingBox(),
    footer = await page.locator(".sh-workshop-draft-footer").boundingBox();
  expect(row!.y + row!.height).toBeLessThanOrEqual(footer!.y + 1);
  await page
    .getByRole("button", { name: "Playlist tools", exact: true })
    .click();
  await page.getByRole("button", { name: "Saved drafts", exact: true }).click();
  await page.getByLabel("Draft name", { exact: true }).fill("Retained note");
  await page.setViewportSize({ width: 960, height: 900 });
  await expect(page.getByLabel("Draft name", { exact: true })).toHaveValue(
    "Retained note",
  );
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await expect(page.locator("[data-occurrence]")).toHaveCount(60);
});
test("accepted save keeps polling after panel close and reopens its terminal receipt", async ({
  page,
}) => {
  const calls = await start(page);
  await edit(page);
  await reviewSave(page);
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await expect(
    page
      .getByText("Playlist saved to Spotify.", { exact: true })
      .filter({ visible: true })
      .first(),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Review save results", exact: true })
    .click();
  await expect(
    page.getByRole("region", { name: "Retained operation" }),
  ).toContainText("2001 · succeeded");
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(1);
});
test("save chosen from navigation review never automatically leaves after completion", async ({
  page,
}) => {
  await start(page);
  await edit(page);
  if (await page.locator(".sh-app-menu").isVisible())
    await page.locator(".sh-app-menu summary").click();
  await page
    .getByRole("link", { name: "Library", exact: true })
    .filter({ visible: true })
    .click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Review & save", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Save to Spotify", exact: true })
    .click();
  await expect(
    page.getByRole("region", { name: "Retained operation" }),
  ).toContainText("succeeded");
  await expect(page).toHaveURL(/\/workshop\/target$/);
});

for (const scenario of ["workshop-happy", "workshop-lost"] as const) {
  test(`playlist switch after saving is explicit (${scenario})`, async ({ page }) => {
    const calls = await start(page, scenario);
    await edit(page);
    await page.getByRole("button", { name: "Switch playlist" }).click();
    await page
      .locator(".sh-picker-choice")
      .getByRole("link", { name: /^Morning Collection/ })
      .click();
    await page.getByRole("button", { name: "Review & save", exact: true }).click();
    await page.getByRole("button", { name: "Save to Spotify", exact: true }).click();

    const result = page.getByRole("region", { name: "Retained operation" });
    const next = result.getByRole("link", { name: "Continue to Morning Collection" });
    await expect(result).toContainText(
      scenario === "workshop-happy"
        ? "Saved to Spotify"
        : "We couldn’t confirm whether saving started.",
    );
    await expect(page).toHaveURL(/\/workshop\/target$/);
    expect(calls.some((call) => call.path === "/api/workshop/morning")).toBe(false);
    if (scenario === "workshop-happy") {
      await expect(next).toHaveAttribute("href", "/workshop/morning");
      await next.click();
      await expect(page.getByRole("heading", { name: "Morning Collection" })).toBeVisible();
      await expect(page).toHaveURL(/\/workshop\/morning$/);
    } else {
      await expect(next).toHaveCount(0);
      await expect(result.getByRole("button", { name: "Check save status" })).toBeVisible();
    }
    expect(calls.filter((call) => call.path.endsWith("/commit"))).toHaveLength(1);
  });
}

test("partial result exposes exact reviewed orders and keeps adoption blocked", async ({
  page,
}) => {
  const calls = await start(page, "workshop-partial");
  await edit(page);
  await reviewSave(page);
  await expect(
    page.getByRole("region", { name: "Retained operation" }),
  ).toContainText("partial");
  await page.getByText("Reviewed request orders", { exact: true }).click();
  await expect(
    page.getByRole("heading", {
      name: "Reviewed desired order · 2",
      exact: true,
    }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Check current Spotify", exact: true })
    .click();
  await expect(
    page.getByRole("button", {
      name: "Reload from Spotify",
      exact: true,
    }),
  ).toBeDisabled();
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(1);
});
test("empty playlist and signed-in missing playlist have explicit states", async ({
  page,
}) => {
  await start(page, "workshop-empty");
  await expect(page.locator("[data-occurrence]")).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Review changes", exact: true }),
  ).toBeDisabled();
  await start(page, "workshop-not-found");
  await expect(
    page.getByRole("heading", { name: "Playlist unavailable", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Sign in to continue", exact: true }),
  ).toHaveCount(0);
});
test("authentication loss hides retained task contents and disables original request reuse", async ({
  page,
}) => {
  const calls = await start(page, "workshop-auth-loss");
  await edit(page);
  await reviewSave(page);
  await expect(
    page.getByRole("heading", { name: "Sign in to continue", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("Confirm the original account", { exact: true }),
  ).toBeHidden();
  await expect(
    page.getByRole("button", { name: "Check save status", exact: true }),
  ).toHaveCount(0);
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(1);
});
test("picker successful reads cache across reopen while query clears", async ({
  page,
}) => {
  const calls = await start(page);
  await page
    .getByRole("button", { name: "Switch playlist", exact: true })
    .click();
  await expect(
    page.getByLabel("Find a playlist", { exact: true }),
  ).toBeFocused();
  await page.getByLabel("Find a playlist", { exact: true }).fill("no match");
  await expect(
    page.getByText("No playlists match.", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Switch playlist", exact: true }),
  ).toBeFocused();
  await page
    .getByRole("button", { name: "Switch playlist", exact: true })
    .click();
  await expect(page.getByLabel("Find a playlist", { exact: true })).toHaveValue(
    "",
  );
  expect(calls.filter((c) => c.path === "/api/user-playlists")).toHaveLength(1);
});
test("native drag preserves exact occurrence identity and leaves no resting inline styles", async ({
  page,
}) => {
  const calls = await start(page);
  const rows = page.locator("[data-occurrence]"),
    original = await rows.evaluateAll((nodes) =>
      nodes.map((n) => (n as HTMLElement).dataset.occurrence),
    );
  const source = rows.nth(2).getByRole("button", { name: /^Drag/ });
  await source.evaluate((el) =>
    el.scrollIntoView({ block: "center", behavior: "instant" }),
  );
  const a = (await source.boundingBox())!;
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2);
  await page.mouse.down();
  await page.mouse.move(a.x + a.width / 2 + 10, a.y + a.height / 2 + 10, {
    steps: 5,
  });
  await rows
    .first()
    .evaluate((el) =>
      el.scrollIntoView({ block: "center", behavior: "instant" }),
    );
  const b = (await rows.first().boundingBox())!;
  await page.mouse.move(b.x + 30, b.y + 20, { steps: 20 });
  await page.waitForTimeout(60);
  await page.mouse.move(b.x + 31, b.y + 21);
  await page.mouse.up();
  await expect(rows.first()).toHaveAttribute("data-occurrence", original[2]!);
  await expect(page.locator("[style]")).toHaveCount(0);
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
});
test("artwork stays contained with official attribution, safe backlinks, and reduced motion", async ({
  page,
}) => {
  await start(page);
  const ctx = workshopContext();
  ctx.tracks[0]!.album_image_url = "https://i.scdn.co/image/workshop-example";
  await page.route("https://i.scdn.co/image/workshop-example", (route) =>
    route.fulfill({
      contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="64" viewBox="0 0 128 64"><rect width="128" height="64" fill="#374045"/><circle cx="64" cy="32" r="24" fill="#c9ed75"/></svg>',
    }),
  );
  await page.route("**/api/workshop/target", (route) =>
    route.fulfill({ json: ctx }),
  );
  await page.reload();
  const row = page.locator("[data-occurrence]").first(),
    image = row.getByRole("img", { name: "First Light", exact: true });
  await expect(image).toBeVisible();
  expect(
    await image.evaluate((el) => ({
      fit: getComputedStyle(el).objectFit,
      radius: getComputedStyle(el).borderRadius,
    })),
  ).toEqual({
    fit: "contain",
    radius: (page.viewportSize()?.width ?? 0) < 1024 ? "4px" : "8px",
  });
  expect(
    await row
      .getByRole("img", { name: "Spotify", exact: true })
      .evaluate((el) => ({
        height: el.getBoundingClientRect().height,
        margin: getComputedStyle(el).marginTop,
      })),
  ).toEqual({ height: 24, margin: "12px" });
  await expect(
    row.getByRole("link", { name: "Open First Light on Spotify", exact: true }),
  ).toHaveAttribute("href", /^https:\/\/open\.spotify\.com\/track\//);
  await page.emulateMedia({ reducedMotion: "reduce" });
  expect(await row.evaluate((el) => getComputedStyle(el).animationName)).toBe(
    "none",
  );
});
test("an HTTP500 admission error preserves unknown intent and offers only exact-key reconciliation", async ({
  page,
}) => {
  const calls = await start(page, "workshop-admission-error");
  await edit(page);
  await reviewSave(page);
  await expect(
    page.getByRole("region", { name: "Retained operation" }),
  ).toContainText("unknown");
  await expect(
    page.getByRole("button", { name: "Check save status", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", {
      name: "Review current draft again",
      exact: true,
    }),
  ).toHaveCount(0);
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(1);
});

test("initial viewport keeps the first track details and Actions above the footer", async ({
  page,
}) => {
  await start(page);
  await page.evaluate(() => document.fonts.ready);
  const row = page.locator("[data-occurrence]").first();
  const footer = await page.locator(".sh-workshop-draft-footer").boundingBox();
  const copy = await row.locator(".sh-workshop-track-copy").boundingBox();
  const actions = await row
    .getByRole("button", { name: /^Actions/ })
    .boundingBox();
  expect(await page.evaluate(() => scrollY)).toBe(0);
  expect(copy!.y + copy!.height).toBeLessThanOrEqual(footer!.y);
  expect(actions!.y + actions!.height).toBeLessThanOrEqual(footer!.y);
});

test("a playlist hold is reviewed on demand and released only after confirmation", async ({
  page,
}) => {
  const calls = await start(page);
  const url = "/api/playlist/target/operation-review";
  expect(calls.some((call) => call.path === url)).toBe(false);
  const review = { version: 1, issued_at: 1, signature: "a".repeat(64) };
  const methods: string[] = [];
  await page.route(`**${url}`, async (route) => {
    const request = route.request();
    methods.push(request.method());
    if (request.method() === "POST")
      expect(request.postDataJSON()).toEqual({ review });
    await route.fulfill({
      json: {
        success: true,
        review,
        evidence: { history: "verified", version_matches: true, order_matches: true },
        message: "Released the reviewed hold on this playlist.",
      },
    });
  });
  await page
    .getByRole("button", { name: "Playlist tools", exact: true })
    .click();
  await page.getByRole("button", { name: "Review playlist hold" }).click();
  await expect(
    page.getByRole("link", { name: "Open current playlist on Spotify" }),
  ).toHaveAttribute("href", "https://open.spotify.com/playlist/target");
  const panel = page.getByRole("region", { name: "Playlist hold" });
  await expect(panel).toContainText("We verified the track order");
  await expect(panel).toContainText("The Spotify version matches our record.");
  await expect(panel).toContainText("The tracks are in the recorded order.");
  await expect(panel).toContainText("rerun a skipped time slot");
  expect(methods).toEqual(["GET"]);
  await page
    .getByRole("button", { name: "Keep current playlist and release hold" })
    .click();
  await expect(
    page.getByText("Released the reviewed hold on this playlist."),
  ).toBeVisible();
  expect(methods).toEqual(["GET", "POST"]);
});

test("a lagging playlist hold read cannot be confirmed", async ({ page }) => {
  await start(page);
  await page.route("**/api/playlist/target/operation-review", (route) => route.fulfill({
    status: 409,
    json: { success: false, error_code: "conflict", message: "Review again shortly.", category: "error" },
  }));
  await page.getByRole("button", { name: "Playlist tools", exact: true }).click();
  const panel = page.getByRole("region", { name: "Playlist hold" });
  await panel.getByRole("button", { name: "Review playlist hold" }).click();
  await expect(panel).toContainText("Review again shortly.");
  await expect(panel.getByRole("button", { name: "Keep current playlist and release hold" })).toHaveCount(0);
});

test("a changed playlist requires a new decision when confirmation expires", async ({ page }) => {
  await start(page);
  const methods: string[] = [];
  let reads = 0;
  const first = { version: 1, issued_at: 1, signature: "b".repeat(64) };
  const second = { version: 1, issued_at: 2, signature: "c".repeat(64) };
  await page.route("**/api/playlist/target/operation-review", async (route) => {
    const method = route.request().method();
    methods.push(method);
    if (method === "GET") reads++;
    const fresh = reads > 1;
    if (method === "POST") {
      expect(route.request().postDataJSON()).toEqual({ review: fresh ? second : first });
      if (fresh) return route.fulfill({ json: { success: true, message: "Released." } });
      return route.fulfill({
        status: 409,
        json: { success: false, error_code: "conflict", message: "Review the playlist again.", category: "error" },
      });
    }
    return route.fulfill({
      json: {
        success: true,
        message: "Playlist review loaded.",
        review: fresh ? second : first,
        evidence: {
          history: "acknowledged",
          version_matches: false,
          order_matches: fresh ? null : false,
        },
      },
    });
  });
  await page.getByRole("button", { name: "Playlist tools", exact: true }).click();
  const panel = page.getByRole("region", { name: "Playlist hold" });
  const load = panel.getByRole("button", { name: "Review playlist hold" });
  await load.click();
  await expect(panel.getByRole("heading", { name: "Keep this version?" })).toBeFocused();
  await expect(panel).toContainText("couldn’t verify the resulting order");
  await expect(panel).toContainText("The Spotify version has changed.");
  await expect(panel).toContainText("differ from the record");
  const keep = panel.getByRole("button", { name: "Keep current playlist and release hold" });
  await keep.click();
  await expect(keep).toHaveCount(0);
  await expect(load).toBeEnabled();
  await expect(panel).toContainText("Review the playlist again.");
  await expect(panel).not.toContainText("differ from the record");
  await load.click();
  await expect(panel).toContainText("couldn’t verify the resulting order");
  await expect(panel).toContainText("The Spotify version has changed.");
  await expect(panel).toContainText("We couldn’t check the full track order.");
  await keep.click();
  await expect(panel).toContainText("Released.");
  expect(methods).toEqual(["GET", "POST", "GET", "POST"]);
});

test("acknowledging a playlist hold unblocks a fresh save in the same Workshop", async ({
  page,
}) => {
  const calls = await start(page, "workshop-partial");
  await edit(page);
  const terminal = page.waitForResponse(
    async (response) =>
      response.url().endsWith("/api/operations/2001") &&
      (await response.json()).operation?.state === "needs_attention",
  );
  await reviewSave(page);
  const receipt = await (await terminal).json();
  await expect(
    page.getByRole("region", { name: "Retained operation" }),
  ).toContainText("partial");
  let released = false;
  const holdRequests: string[] = [];
  await page.route("**/api/playlist/target/operation-review", async (route) => {
    const method = route.request().method();
    holdRequests.push(method);
    if (method === "POST") released = true;
    await route.fulfill({
      json: {
        success: true,
        review: { signature: "a".repeat(64), version: 1, issued_at: 1 },
        message: "Released the reviewed hold on this playlist.",
      },
    });
  });
  await page.route("**/api/operations/2001", async (route) => {
    if (released) receipt.operation.recovery.acknowledged_targets = ["target"];
    await route.fulfill({ json: receipt });
  });
  const result = page.getByRole("region", { name: "Retained operation" });
  await expect(result).toContainText("This playlist is on hold after the partial save.");
  await result.getByRole("button", { name: "Check current Spotify" }).click();
  const compare = page.getByRole("region", { name: "Compare draft with Spotify" });
  await expect(compare).toContainText("Review the hold in Save result before reloading.");
  await expect(
    compare.getByRole("button", { name: "Reload from Spotify" }),
  ).toBeDisabled();
  expect(holdRequests).toEqual([]);
  await compare.getByRole("button", { name: "Close" }).click();
  await result.getByRole("button", { name: "Review playlist hold" }).click();
  const release = result.getByRole("button", { name: "Keep current playlist and release hold" });
  await expect(release).toBeVisible();
  await expect(result).toContainText("don’t have a reliable order");
  expect(holdRequests).toEqual(["GET"]);
  await release.click();
  await expect(result).toContainText("The playlist hold was released.");
  expect(holdRequests).toEqual(["GET", "POST"]);
  await page.keyboard.press("Escape");
  const save = page.getByRole("button", { name: "Review changes", exact: true });
  await expect(save).toBeEnabled();
  const nextKey: string[] = [];
  await page.route("**/api/workshop/target/commit", async (route) => {
    const key = route.request().headers()["idempotency-key"];
    if (!key) throw new Error("Expected a fresh submission key");
    nextKey.push(key);
    const operation = {
      ...receipt.operation,
      id: 2002,
      state: "queued",
      result: null,
    };
    await route.fulfill({
      status: 202,
      json: { success: true, operation_id: 2002, operation },
    });
  });
  await page.route("**/api/operations/2002", async (route) => {
    const operation = {
      ...receipt.operation,
      id: 2002,
      state: "succeeded",
      result: {
        ...receipt.operation.result,
        success: true,
        target_status: "saved",
        error_code: null,
        message: "Second save completed.",
      },
    };
    await route.fulfill({ json: { success: true, operation } });
  });
  await reviewSave(page);
  await expect(
    page.getByRole("region", { name: "Retained operation" }),
  ).toContainText("Second save completed.");
  expect(nextKey).toHaveLength(1);
  expect(nextKey[0]).not.toBe(
    calls.find((call) => call.path.endsWith("/commit"))?.key,
  );
});

test("long drafts keep time, editing controls and neighboring songs visible", async ({
  page,
}) => {
  const mobile = page.viewportSize()!.width < 600;
  if (!mobile) await page.setViewportSize({ width: 1320, height: 720 });
  const calls = await start(page, "workshop-happy", "/workshop/target", 555);
  const rows = page.locator("[data-occurrence]");
  await expect(rows).toHaveCount(555);
  await page.evaluate(() => document.fonts.ready);
  const last = await rows.nth(mobile ? 3 : 5).boundingBox();
  expect(last!.y + last!.height).toBeLessThanOrEqual(
    (await page.locator(".sh-workshop-draft-footer").boundingBox())!.y,
  );
  const visible = () =>
    rows.evaluateAll((elements) => {
      const top = document
        .querySelector(".sh-app-nav")!
        .getBoundingClientRect().bottom;
      const bottom = document
        .querySelector(".sh-workshop-draft-footer")!
        .getBoundingClientRect().top;
      return elements.flatMap((el) => {
        const { y, height } = el.getBoundingClientRect();
        return y >= top && y + height <= bottom
          ? [[el.getAttribute("data-occurrence"), y, height]]
          : [];
      });
    });
  const before = await visible();
  const required = mobile ? 5 : 8;
  expect(before.length).toBeGreaterThanOrEqual(required);
  for (const index of [1, required - 1]) {
    await rows.nth(index).locator("[data-row-actions]").click();
    await expect(
      page.getByRole("button", { name: "Move up", exact: true }),
    ).toBeFocused();
    await expect(rows.nth(index)).toHaveAttribute("data-selected", "true");
    await expect(page.locator("#workshop-selection")).toHaveCount(1);
    expect((await visible()).slice(0, required)).toEqual(
      before.slice(0, required),
    );
    await page.keyboard.press("Escape");
    await expect(rows.nth(index).locator("[data-row-actions]")).toBeFocused();
  }
  await expect(rows.first().locator("[data-duration]:visible")).toHaveText(
    mobile ? "· 3:03" : "3:03",
  );
  await page
    .getByRole("button", { name: "Playlist tools", exact: true })
    .click();
  const chooser = page.locator("section.sh-task-panel:not([hidden])");
  await expect(
    chooser.getByRole("button", { name: /^(Add tracks|Preview shuffle)$/ }),
  ).toHaveCount(0);
  await expect(
    chooser.getByRole("button", { name: "Compare draft with Spotify" }),
  ).toBeVisible();
  expect(calls.filter((x) => x.method !== "GET")).toEqual([]);
});

test("the picker fits three desktop columns and distinguishes duplicate names across refresh", async ({
  page,
}) => {
  const phone = page.viewportSize()!.width < 600;
  if (!phone) await page.setViewportSize({ width: 1320, height: 720 });
  const playlists = Array.from({ length: 100 }, (_, i) => ({
    id: "p" + i,
    name: "Mix " + i,
    track_count: i,
  }));
  playlists[16] = { id: "x1234", name: "Sunset", track_count: 0 };
  playlists[17] = { id: "y1234", name: "Sunset", track_count: 1 };
  playlists[18] = { id: "foo", name: "🎧".repeat(40), track_count: 99 };
  await page.route("**/api/user-playlists*", (route) =>
    route.request().url().includes("refresh=1")
      ? route.fulfill({
          status: 503,
          json: {
            success: false,
            error_code: "busy",
            message: "Please wait",
            category: "error",
          },
        })
      : route.fulfill({ json: { success: true, playlists } }),
  );
  await start(page, "workshop-happy", "/workshop", 0, true);
  const choices = page.locator(".sh-picker-choice");
  await expect(choices).toHaveCount(100);
  await page.evaluate(() => document.fonts.ready);
  const boxes = await choices.evaluateAll((els) =>
    els.map((el) => el.getBoundingClientRect().toJSON()),
  );
  expect(boxes.filter((r) => r.top === boxes[0].top)).toHaveLength(
    phone ? 1 : 3,
  );
  if (!phone) expect(boxes[14].bottom).toBeLessThanOrEqual(720);
  const search = page.getByLabel("Find a playlist");
  await search.fill(" sunset ");
  await expect(choices).toHaveCount(2);
  await expect(choices.nth(1)).toContainText("ID ending y1234");
  await expect(
    choices.nth(1).getByRole("link", { name: /Open Sunset/ }),
  ).toHaveAttribute("href", "https://open.spotify.com/playlist/y1234");
  await page.getByRole("button", { name: "Refresh playlists" }).click();
  await expect(page.getByText(/Showing previous results/)).toBeVisible();
  await expect(search).toHaveValue(" sunset ");
  await page.getByRole("button", { name: "Clear search" }).click();
  await expect(search).toBeFocused();
  await expect(choices).toHaveCount(100);
});
test("Stay preserves the filter and the exact choice in Switch playlist", async ({
  page,
}) => {
  await start(page);
  await edit(page);
  await page.getByRole("button", { name: "Switch playlist" }).click();
  const search = page.getByLabel("Find a playlist");
  await expect(search).toBeFocused();
  await search.fill("morning");
  const choice = page.locator(".sh-picker-choice > a").first();
  await choice.press("Enter");
  await page.getByRole("button", { name: "Stay", exact: true }).click();
  await expect(search).toHaveValue("morning");
  await expect(choice).toBeFocused();
});

test("a scrolled playlist switcher keeps search and Close in view and resets on reopen", async ({
  page,
}) => {
  const name = "Williamsburg Sunday Morning Jazz, Soul, and Coffee Shop Sessions (Live Versions)";
  const playlists = [
    { id: "target", name: "Evening Collection" },
    { id: "morning", name },
    ...Array.from({ length: 98 }, (_, i) => ({ id: "p" + i, name: "Road Trip " + i })),
  ];
  await page.route("**/api/user-playlists*", (route) =>
    route.fulfill({ json: { success: true, playlists } }),
  );
  await start(page, "workshop-happy", "/workshop/target", 0, true);
  const open = page.getByRole("button", { name: "Switch playlist" });
  await open.click();
  const search = page.getByLabel("Find a playlist");
  const list = page.locator(".sh-workshop-picker");
  const close = page.getByRole("button", { name: "Close", exact: true });
  await expect(search).toBeFocused();
  await expect(page.getByRole("link", { name: /^Williamsburg/ })).toHaveCount(1);
  await expect(page.getByRole("navigation", { name: "Playlist navigation" })).toHaveCount(0);
  await expect(list.locator("li").nth(2)).toBeInViewport({ ratio: 1 });
  await list.evaluate((el) => el.scrollTo(0, 2050));
  await expect(list.locator("li").first()).not.toBeInViewport();
  await expect(search).toBeInViewport({ ratio: 1 });
  await expect(close).toBeInViewport({ ratio: 1 });
  await close.click();
  await open.click();
  await expect(search).toBeFocused();
  await expect(search).toBeInViewport({ ratio: 1 });
  await expect(list.locator("li").first()).toBeInViewport({ ratio: 1 });
});
test("reverse tab from the editing bar returns to the same song", async ({ page }) => {
  await start(page, "workshop-happy", "/workshop/target", 555);
  const finder = page.getByRole("searchbox", { name: /Find song/ });
  await finder.fill("#200");
  await finder.press("Enter");
  const trigger = page.locator("[data-row-actions]").nth(199);
  await expect(trigger).toBeFocused();
  await trigger.press("Enter");
  const up = page.getByRole("button", { name: "Move up" });
  await expect(up).toBeFocused();
  await up.press("Shift+Tab");
  await expect(trigger).toBeFocused();
  await expect(trigger).toBeInViewport({ ratio: 1 });
  await expect(page.locator("#workshop-selection")).toHaveCount(0);
});
test("find, jump, move and undo keep the exact song and its control visible", async ({
  page,
}) => {
  const calls = await start(page, "workshop-happy", "/workshop/target", 555);
  const search = page.getByRole("searchbox", { name: /Find song/ });
  await search.fill("#555");
  await search.press("Enter");
  const rows = page.locator("[data-occurrence]");
  await expect(rows).toHaveCount(555);
  await expect(rows.last().locator("[data-row-actions]")).toBeFocused();
  const id = await rows.last().getAttribute("data-occurrence");
  await page.keyboard.press("Enter");
  await page.getByRole("button", { name: "Return to matches" }).click();
  await expect(search).toBeFocused();
  await search.fill("#1");
  await search.press("Enter");
  await expect(rows.first().locator("[data-row-actions]")).toBeFocused();
  await page.keyboard.press("Enter");
  const input = page.getByLabel("Move to position", { exact: true });
  for (const position of [555, 1]) {
    await input.fill(String(position));
    await input.press("Enter");
    await expect(
      page
        .locator("#workshop-selection")
        .getByRole("button", { name: "Move", exact: true }),
    ).toBeFocused();
    await expect
      .poll(() =>
        page.evaluate(() => {
          const target = document.activeElement!;
          const box = target.getBoundingClientRect();
          const selected = document
            .querySelector("[data-selected]")!
            .getBoundingClientRect();
          const footer = document
            .querySelector(".sh-workshop-draft-footer")!
            .getBoundingClientRect();
          return (
            selected.top >=
              document.querySelector(".sh-app-nav")!.getBoundingClientRect()
                .bottom &&
            selected.bottom <= footer.top &&
            box.top >= footer.top &&
            box.bottom <= innerHeight &&
            target.contains(
              document.elementFromPoint(
                box.x + box.width / 2,
                box.y + box.height / 2,
              ),
            )
          );
        }),
      )
      .toBe(true);
  }
  await page.getByRole("button", { name: "Undo move" }).click();
  await expect(rows.last()).not.toHaveAttribute("data-occurrence", id!);
  await expect(rows.last()).toContainText("First Light");
  await expect(
    page.getByRole("button", { name: "Move up", exact: true }),
  ).toBeFocused();
  await expect(rows.last()).toBeInViewport({ ratio: 1 });
  const moved = await rows.last().getAttribute("data-occurrence");
  const redo = page.getByRole("button", { name: "Redo move", exact: true });
  await expect(redo).toBeInViewport({ ratio: 1 });
  expect((await redo.boundingBox())!.width).toBeGreaterThanOrEqual(44);
  await redo.press("Enter");
  await expect(rows.first()).toHaveAttribute("data-occurrence", moved!);
  await expect(rows.first()).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole("button", { name: "Move down", exact: true })).toBeFocused();
  await expect(search).toHaveValue("#1");
  await expect(page.getByRole("button", { name: "Review changes" })).toBeDisabled();
  expect(calls.some((x) => x.method !== "GET")).toBe(false);
});

test("a single long move has a concise review, on-demand orders and an independent read-only comparison", async ({
  page,
}) => {
  if (page.viewportSize()!.width > 600)
    await page.setViewportSize({ width: 1320, height: 720 });
  const calls = await start(page, "workshop-happy", "/workshop/target", 555);
  await page.locator("[data-row-actions]").first().click();
  const move = page.getByLabel("Move to position", { exact: true });
  await move.fill("555");
  await move.press("Enter");
  await expect(page.locator("[data-occurrence]").last()).toContainText(
    "First Light",
  );
  await page
    .getByRole("button", { name: "Review changes", exact: true })
    .click();
  const task = page.locator("section.sh-task-panel:not([hidden])");
  await expect(task).toContainText("#1 → #555");
  await expect(task.locator(".sh-workshop-order li")).toHaveCount(0);
  const save = task.getByRole("button", { name: "Save to Spotify" });
  await expect(save).toBeInViewport({ ratio: 1 });
  await task.getByText("View full orders").click();
  await expect(task.locator(".sh-workshop-order li")).toHaveCount(555);
  await expect(task.locator(".sh-workshop-order li").last()).toContainText(
    "First Light",
  );
  await task.getByLabel("Order to show").selectOption("before");
  await expect(task.locator(".sh-workshop-order li").first()).toContainText(
    "First Light",
  );
  await task.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByRole("button", { name: "Playlist tools" }).click();
  await task
    .getByRole("button", { name: "Compare draft with Spotify" })
    .click();
  await expect(task).toContainText("First difference at #1");
  await expect(save).toHaveCount(0);
  await expect(
    task.getByRole("button", { name: /Retry this exact/ }),
  ).toHaveCount(0);
  expect(calls.filter((x) => x.path.endsWith("/current-state"))).toHaveLength(
    1,
  );
  expect(calls.filter((x) => x.method !== "GET")).toHaveLength(0);
});

test("a saved draft survives reload with the second repeated song intact", async ({
  page,
}) => {
  const calls = await start(page);
  const click = (name: string) =>
    page.getByRole("button", { name, exact: true }).click();
  await edit(page);
  await click("Playlist tools");
  await click("Saved drafts");
  await page.getByLabel("Draft name", { exact: true }).fill("Keep February");
  await click("Save named draft");
  await expect(
    page.getByRole("heading", { name: "Keep February" }),
  ).toBeVisible();
  await page.reload();
  await click("Playlist tools");
  await click("Saved drafts");
  await click("Load Keep February");
  await expect(page.locator("[data-occurrence]")).toHaveCount(2);
  await click("Close");
  await click("Review changes");
  expect(calls.filter((c) => c.path.endsWith("/commit"))).toHaveLength(0);
  await click("Save to Spotify");
  await expect
    .poll(() => calls.filter((c) => c.path.endsWith("/commit")).length)
    .toBe(1);
  expect(
    JSON.parse(calls.find((c) => c.path.endsWith("/commit"))!.body!).sources,
  ).toEqual([1, 2]);
});

test("comparison qualifies tied copies and never shows a stale match after a failed refresh", async ({
  page,
}) => {
  const calls = await start(page);
  await page.route("**/api/workshop/target", (route) => {
    const ctx = workshopContext();
    ctx.tracks[2] = workshopTrack(1);
    return route.fulfill({ json: ctx });
  });
  await page.reload();
  const click = (name: string) =>
    page.getByRole("button", { name, exact: true }).click();
  await click("Playlist tools");
  await click("Compare draft with Spotify");
  const task = page.locator("section.sh-task-panel:not([hidden])");
  await expect(task).toContainText(
    "Spotify cannot distinguish identical copies",
  );
  await page.route("**/api/workshop/target/current-state", (route) =>
    route.fulfill({
      status: 503,
      json: {
        success: false,
        error_code: "upstream_unavailable",
        message: "The current order could not be read.",
        category: "error",
      },
    }),
  );
  await click("Check current Spotify");
  await expect(task).toContainText("The current order could not be read.");
  await expect(task).not.toContainText("order matches");
  await expect(
    task.getByRole("button", { name: /Save to Spotify|Reload from Spotify/ }),
  ).toHaveCount(0);
  expect(calls.filter((c) => c.method !== "GET")).toEqual([]);
});

test("a draft request interrupted before delivery can be retried after a reload", async ({ page }) => {
  const calls = await start(page);
  const click = (name: string) => page.getByRole("button", { name, exact: true }).click();
  await click("Playlist tools");
  await click("Saved drafts");
  await expect(page.getByText("No named drafts yet.")).toBeVisible();
  let interrupted: string | null = null;
  await page.route("**/api/workshop/target/sessions", async (route) => {
    if (route.request().method() !== "POST" || interrupted !== null) return route.fallback();
    interrupted = route.request().postData();
    return route.abort();
  });
  await page.getByLabel("Draft name", { exact: true }).fill("Interrupted draft");
  await click("Save named draft");
  await expect(page.getByRole("button", { name: "Retry saved draft change" })).toBeVisible();

  await page.reload();
  await click("Playlist tools");
  await click("Saved drafts");
  await expect(page.getByText("No saved result yet.", { exact: false })).toBeVisible();
  await click("Retry saved draft change");
  await expect(page.getByRole("heading", { name: "Interrupted draft" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Retry saved draft change" })).toHaveCount(0);
  const posts = calls.filter((request) =>
    request.path === "/api/workshop/target/sessions" && request.method === "POST",
  );
  expect(posts).toHaveLength(1);
  expect(posts[0]?.body).toBe(interrupted);
});

test("after a position move, review returns to that exact song and the finder stays reachable", async ({ page }) => {
  await start(page, "workshop-happy", "/workshop/target", 555);
  const search = page.getByRole("searchbox", { name: /Find song/ });
  await search.fill("#250");
  await search.press("Enter");
  const rows = page.locator("[data-occurrence]");
  const moved = await rows.nth(249).getAttribute("data-occurrence");
  await expect(rows.nth(249).locator("[data-row-actions]")).toBeFocused();
  await page.keyboard.press("Enter");
  await page.getByRole("button", { name: "Move down", exact: true }).click();
  await expect(rows.nth(250)).toHaveAttribute("data-occurrence", moved!);
  await expect(page.getByRole("button", { name: "Return to matches" })).toBeVisible();
  await page.getByRole("button", { name: "Review changes", exact: true }).click();
  await expect(page.getByRole("button", { name: "Save to Spotify", exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(rows.nth(250).locator("[data-row-actions]")).toBeFocused();
  await expect(rows.nth(250)).toBeInViewport();
});

test("Compare distinguishes a later remote edit from an earlier local move", async ({ page }) => {
  const calls = await start(page, "workshop-happy", "/workshop/target", 4);
  const rows = page.locator("[data-occurrence]");
  await rows.first().locator("[data-row-actions]").click();
  await page.getByRole("button", { name: "Move down", exact: true }).click();
  const current = [1, 2, 4, 3].map(n => workshopTrack(n));
  await page.route("**/api/workshop/target/current-state", route => route.fulfill({
    json: {
      success: true, representable: true, current_track_uris: current.map(track => track.uri),
      current_tracks: current, loaded_at: "2026-01-01T13:00:00Z",
    },
  }));
  await page.getByRole("button", { name: "Playlist tools" }).click();
  await page.getByRole("button", { name: "Compare draft with Spotify" }).click();
  const task = page.locator("section.sh-task-panel:not([hidden])");
  await expect(task).toContainText("First difference at #1");
  await expect(task).toContainText("2 positions differ from the original playlist. #3, #4");
  expect(calls.filter(call => call.method !== "GET")).toHaveLength(0);
});

for (const link of ["ticket", "playlist"]) test(`hold link with a ${link} selects one playlist and keeps its metadata inside Workshop`, async ({ page }) => {
  await start(page);
  const ticket = "t".repeat(60);
  const methods: string[] = [];
  const review = { version: 1, issued_at: 1, signature: "a".repeat(64) };
  await page.route("**/api/operations/hold-review", route => {
    expect(route.request().postDataJSON()).toEqual({ ticket });
    return route.fulfill({ json: { success: true, playlist_id: "target" } });
  });
  await page.route("**/api/playlist/target/operation-review", route => {
    const request = route.request();
    methods.push(request.method());
    if (request.method() === "POST") {
      expect(request.postDataJSON()).toEqual({ review });
      return route.fulfill({ json: { success: true, message: "One hold released." } });
    }
    return route.fulfill({ json: { success: true, review, current_metadata: {
      name: "Sunday draft", description: "Only in this Workshop", public: false,
    } } });
  });
  await page.goto(link === "ticket" ? "/workshop#hold=" + ticket : "/workshop#hold-playlist=target");
  await expect(page.getByRole("link", { name: "Open Workshop" })).toHaveAttribute("href", "/workshop/target");
  expect(methods).toEqual([]);
  await page.getByRole("button", { name: "Review playlist hold" }).click();
  await expect(page.getByText("Only in this Workshop")).toBeVisible();
  await expect(page.getByText("Private", { exact: true })).toBeVisible();
  expect(methods).toEqual(["GET"]);
  await page.getByRole("button", { name: "Keep current playlist and release hold" }).click();
  await expect(page.getByText("One hold released.")).toBeVisible();
  expect(methods).toEqual(["GET", "POST"]);
});


for (const count of [100, 101]) {
  test(`date impact before saving a ${count}-track order`, async ({ page }) => {
    const calls = await start(page, "workshop-happy", "/workshop/target", count);
    const rows = page.locator("[data-occurrence]");
    await rows.nth(1).locator("[data-row-actions]").click();
    await page.getByRole("button", { name: "Move up", exact: true }).click();
    await page.getByRole("button", { name: "Review changes", exact: true }).click();
    const move = page.getByText(/Move tracks in place to keep/);
    const replace = page.getByText(/Saving will replace every entry/);
    await expect(count === 100 ? move : replace).toBeVisible();
    await expect(count === 100 ? replace : move).toHaveCount(0);
    expect(calls.filter((call) => call.path.endsWith("/commit"))).toHaveLength(0);
  });
}

test("numeric group move previews both neighbors and restores the same twelve copies", async ({ page }) => {
  const mobile = page.viewportSize()!.width < 600;
  if (!mobile) await page.setViewportSize({ width: 1320, height: 720 });
  const calls = await start(page, "workshop-section");
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const rows = page.locator("[data-occurrence]");
  const check = (n: number) => rows.nth(n - 1).getByRole("checkbox");
  const order = () => rows.evaluateAll((list) => list.map((r) => r.getAttribute("data-occurrence")));
  const visible = () => rows.evaluateAll((list) => {
    const top = document.querySelector(".sh-app-nav")!.getBoundingClientRect().bottom;
    const bottom = document.querySelector(".sh-workshop-draft-footer")!.getBoundingClientRect().top;
    return list.flatMap((el, i) => {
      const box = el.getBoundingClientRect();
      return box.top >= top && box.bottom <= bottom ? [i + 1] : [];
    });
  });
  await expect(rows).toHaveCount(555);
  const before = await order();
  await page.evaluate(() => document.fonts.ready);
  await button("Select tracks").click();
  await expect(check(1)).toBeFocused();
  expect((await visible()).length).toBeGreaterThanOrEqual(mobile ? 5 : 8);
  await expect(check(24)).toHaveAccessibleName(/Example Artist, copy 2 of 2, position 24/);
  await check(24).click();
  await nextFrame(page);
  await check(20).press("Space");
  await nextFrame(page);
  await check(30).press("Shift+Space");
  await check(90).click();
  await button("Show 12 selected tracks").click();
  await expect(page.locator(".sh-group-list li")).toHaveCount(12);
  await expect(page.locator(".sh-group-list")).toContainText(/#24 .*copy 2 of 2/);
  await button("Back to selection").click();
  await expect(button("Move")).toBeFocused();
  const find = page.getByRole("searchbox", { name: /Find song/ });
  await find.fill("#5");
  await find.press("Enter");
  await expect(check(5)).toBeFocused();
  await expect(check(5)).not.toBeChecked();
  await button("Return to matches").click();
  await find.fill("a song that does not exist");
  await expect(page.getByText("No matching songs")).toBeVisible();
  await find.press("Escape");
  await expect(find).toHaveValue("");
  await expect(page.locator("[data-marked]")).toHaveCount(12);
  await button("Move").click();
  const input = page.getByLabel("First final position");
  await expect(input).toBeFocused();
  for (const value of ["0", "545", "3.1"]) {
    await input.fill(value);
    await expect(page.locator("#group-preview")).toContainText("1 to 544");
    await expect(button("Apply move")).toBeDisabled();
  }
  await input.fill("251");
  await expect(page.locator("#group-preview")).toHaveText(
    "#250 Example Track 262 → #251–262 → #263 Example Track 263",
  );
  expect(await order()).toEqual(before);
  await input.press("Enter");
  await expect(button("Move")).toBeFocused();
  await expect(page.getByText("Moved 12 to 251–262 of 555.", { exact: true })).toBeVisible();
  const expected = before.filter((_, i) => (i < 19 || i >= 30) && i !== 89);
  expected.splice(250, 0, ...before.slice(19, 30), before[89]!);
  expect(await order()).toEqual(expected);
  await expect(check(255)).toBeChecked();
  await expect(check(5)).not.toBeChecked();
  await expect.poll(visible).toEqual(expect.arrayContaining([250, 251]));
  await button("Show end").click();
  await expect.poll(visible).toEqual(expect.arrayContaining([262, 263]));
  await button("Review changes").click();
  await expect(button("Save to Spotify")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(rows.nth(261).locator("[data-row-actions]")).toBeFocused();
  await button("Clear selection").click();
  await expect(rows.nth(261).locator("[data-row-actions]")).toBeFocused();
  await button("Undo move").click();
  await expect(button("Move")).toBeFocused();
  expect(await order()).toEqual(before);
  await expect(page.locator("[data-marked]")).toHaveCount(12);
  await expect(check(24)).toBeChecked();
  await expect(check(5)).not.toBeChecked();
  await button("Redo move").click();
  expect(await order()).toEqual(expected);
  await expect(check(255)).toBeChecked();
  expect(calls.filter((c) => c.method !== "GET")).toEqual([]);
});

test.describe("numeric group touch controls", () => {
  test.use({ hasTouch: true });
  test("Select through requires confirmation and Escape leaves the checks intact before Clear", async ({ page }) => {
    const calls = await start(page, "workshop-happy", "/workshop/target", 12);
    const rows = page.locator("[data-occurrence]");
    const button = (name: string) => page.getByRole("button", { name, exact: true });
    const checked = page.locator("[data-marked]");
    await rows.nth(1).locator("[data-row-actions]").tap();
    await button("Select more").tap();
    await expect(checked).toHaveCount(1);
    await expect(page.locator(".sh-workshop-drag")).toHaveCount(0);
    await button("Select through").tap();
    await rows.nth(3).locator("h3").tap();
    await expect(button("Select 3")).toBeFocused();
    await expect(checked).toHaveCount(1);
    await button("Cancel").tap();
    await expect(checked).toHaveCount(1);
    await button("Select through").tap();
    await rows.nth(3).getByRole("checkbox").tap();
    await button("Select 3").tap();
    await expect(checked).toHaveCount(3);
    await rows.nth(3).locator("[data-row-actions]").tap();
    await expect(button("Show 3 selected tracks")).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(rows.nth(3).getByRole("checkbox")).toBeFocused();
    await button("Move").tap();
    await page.getByLabel("First final position").fill("2");
    await expect(button("Apply move")).toBeDisabled();
    await page.keyboard.press("Escape");
    await expect(checked).toHaveCount(3);
    await expect(rows.nth(3).getByRole("checkbox")).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(rows.nth(3).locator("[data-row-actions]")).toBeFocused();
    await expect(page.locator(".sh-workshop-drag")).toHaveCount(12);

    await button("Select tracks").tap();
    const anchor = rows.nth(3).getByRole("checkbox");
    await anchor.tap();
    await anchor.tap();
    await expect(checked).toHaveCount(0);
    await nextFrame(page);
    await button("Select through").press("Enter");
    await expect(button("Cancel")).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(button("Select through")).toBeFocused();
    await button("Clear selection").tap();
    await expect(button("Undo move")).toHaveCount(0);
    expect(calls.filter((c) => c.method !== "GET")).toEqual([]);
  });
});

test("numeric group placement blocks held slots and explains a manual crossing", async ({ page }) => {
  const calls = await start(page, "workshop-happy", "/workshop/target", 12);
  const track = workshopTrack(5);
  await page.route("**/api/workshop/target/locks", (route) =>
    route.fulfill({ json: {
      success: true,
      locks: [{
        id: 7, spotify_playlist_id: "target", track_uri: track.uri,
        position: 4, lock_tier: "super", added_at: track.added_at,
        created_at: "2026-02-01T00:00:00Z", expires_at: null,
      }],
    } }),
  );
  await page.reload();
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const rows = page.locator("[data-occurrence]");
  const check = (n: number) => rows.nth(n - 1).getByRole("checkbox");
  await button("Select tracks").click();
  await expect(check(5)).toBeDisabled();
  await expect(check(5)).toHaveAccessibleName(/position 5, held/);
  await check(1).click();
  await check(6).click({ modifiers: ["Shift"] });
  await expect(page.getByText(/Track #5 is held/)).toBeVisible();
  await expect(page.locator("[data-marked]")).toHaveCount(1);
  await button("Cancel").click();
  await check(2).click({ modifiers: ["Shift"] });
  await button("Move").click();
  const input = page.getByLabel("First final position");
  await input.fill("4");
  await expect(page.locator("#group-preview")).toContainText("destination includes a held track");
  await expect(button("Apply move")).toBeDisabled();
  await input.fill("8");
  await expect(page.locator("#group-preview")).toContainText("1 held song changes position.");
  await rows.nth(2).locator("[data-row-actions]").click();
  await expect(page.locator("#group-preview")).toContainText("Enter the position again");
  await expect(button("Apply move")).toBeDisabled();
  await input.fill("9");
  await button("Apply move").click();
  await expect(check(3)).toHaveAccessibleName(/Example Track 5, .*position 3, held/);
  await expect(check(3)).toBeDisabled();
  await button("Undo move").click();
  await expect(check(5)).toBeDisabled();
  expect(calls.filter((c) => c.method !== "GET")).toEqual([]);
});

for (const view of ["range", "selection count"]) {
  test(`numeric group recovers focus from ${view} after its anchor becomes held`, async ({ page }) => {
    const calls = await start(page, "workshop-happy", "/workshop/target", 3);
    const button = (name: string) => page.getByRole("button", { name, exact: true });
    const rows = page.locator("[data-occurrence]");
    const check = (n: number) => rows.nth(n - 1).getByRole("checkbox");
    const clear = button("Clear selection");
    async function closeTrackLocks() {
      await page.keyboard.press("Escape");
      await expect(button("Track locks")).toBeFocused();
      await page.keyboard.press("Escape");
      await expect(button("Playlist tools")).toBeFocused();
    }
    await button("Select tracks").click();
    await check(2).click();
    await button("Select through").click();
    await expect(page.getByText(/From #2/)).toBeVisible();
    await button("Playlist tools").click();
    await button("Track locks").click();
    await expect(page.getByText("No tracks are held.")).toBeVisible();
    const track = workshopTrack(2);
    await page.route("**/api/workshop/target/locks", (route) =>
      route.fulfill({ json: { success: true, locks: [{
        id: 7, spotify_playlist_id: "target", track_uri: track.uri,
        position: 1, lock_tier: "super", added_at: track.added_at,
        created_at: "2026-02-01T00:00:00Z", expires_at: null,
      }] } }),
    );
    await button("Refresh locks").click();
    await expect(page.getByRole("button", {name: "Unlock", exact: true})).toBeEnabled();
    await closeTrackLocks();
    await expect(check(2)).toBeDisabled();
    await expect(page.getByText(/From #/)).toHaveCount(0);
    await expect(page.locator("[data-marked]")).toHaveCount(0);
    await clear.focus();
    await expect(clear).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(check(1)).toBeFocused();

    // Let the refresh finish after closing the tool and returning to the range.
    await check(1).click();
    if (view === "range") await button("Select through").click();
    let releaseLocks!: () => void;
    const delayedLocks = new Promise<void>((resolve) => { releaseLocks = resolve; });
    await page.route("**/api/workshop/target/locks", async (route) => {
      await delayedLocks;
      await route.fulfill({ json: { success: true, locks: [1, 2, 3].map((n) => ({
        id: n, spotify_playlist_id: "target", track_uri: workshopTrack(n).uri,
        position: n - 1, lock_tier: "super", added_at: workshopTrack(n).added_at,
        created_at: "2026-02-01T00:00:00Z", expires_at: null,
      })) } });
    });
    await button("Playlist tools").click();
    await button("Track locks").click();
    const fresh = page.waitForRequest("**/api/workshop/target/locks");
    await button("Refresh locks").click();
    await fresh;
    await closeTrackLocks();
    const current = button(view === "range" ? "Cancel" : "Show 1 selected tracks");
    await current.focus();
    await expect(current).toBeFocused();
    releaseLocks();
    await expect(clear).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(rows.last().locator("[data-row-actions]")).toBeFocused();
    expect(calls.filter((c) => c.method !== "GET")).toEqual([]);
  });
}

test("Playlist overview finds exact copies, preserves Find and selection, and makes no API calls", async ({ page }) => {
  if (page.viewportSize()!.width > 600)
    await page.setViewportSize({ width: 1320, height: 720 });
  const calls = await start(page, "workshop-overview");
  const rows = page.locator("[data-occurrence]");
  const keys = () =>
    rows.evaluateAll((list) => list.map((row) => row.getAttribute("data-occurrence")));
  await expect(rows).toHaveCount(555);
  const before = await keys();
  const search = page.getByRole("searchbox");
  await search.fill("#312");
  await page.getByRole("button", { name: "Select tracks" }).click();
  const check = rows.first().getByRole("checkbox");
  await check.check();
  const initialCalls = [...calls];
  const tools = page.getByRole("button", { name: "Playlist tools" });
  const panel = page.getByRole("region", { name: "Playlist overview" });
  await expect(panel).toHaveCount(0);
  const width = () => rows.first().evaluate((row) => row.clientWidth);
  const editorWidth = await width();
  await tools.click();
  const chooserWidth = await width();
  await page.getByRole("button", { name: "Playlist overview", exact: true }).click();
  await expect(panel).toContainText("First artist on 553 of 555 tracks · 2 unknown");
  await expect(panel).toContainText("Availability wasn’t checked");
  expect(await width()).toBe(chooserWidth);
  const artists = panel.getByRole("button", { name: "First-listed artists · 16" });
  const repeated = panel.getByRole("button", { name: "Repeated songs · 1" });
  const runs = panel.getByRole("button", { name: "Consecutive tracks · 1" });
  await expect(artists).toHaveAttribute("aria-expanded", "false");
  await expect(artists).toHaveAccessibleDescription("Mica Lane 43 tracks");
  await expect(repeated).toHaveAccessibleDescription("First Light 2 copies · #41, #418");
  await expect(runs).toHaveAccessibleDescription("Lumen 3 in a row · #248–250");
  await artists.click();
  await expect(panel.getByRole("region", { name: "First-listed artists" }).getByRole("button", { name: /· \d+ tracks?$/ })).toHaveCount(3);
  await panel.getByRole("button", { name: "Next groups" }).click();
  await expect(panel).toContainText("4–6 of");
  await runs.click();
  await panel.getByRole("combobox", { name: "Minimum tracks in a row" }).selectOption("4");
  await expect(panel.getByText("No runs at this minimum length.")).toBeVisible();
  await panel.getByRole("combobox", { name: "Minimum tracks in a row" }).selectOption("3");
  await panel.getByRole("button", { name: "Lumen · Tracks 248–250" }).click();
  await expect(panel).toContainText("#248 ·");
  await panel.getByRole("button", { name: "Repeated songs · 1" }).click();
  await panel.getByRole("button", { name: /First Light · 2 copies/ }).click();
  for (const [position, neighbor] of [[41, "Dawn"], [418, "Reprise"]] as const) {
    await expect(panel).toContainText(`After ${neighbor}`);
    const jump = panel.getByRole("button", { name: `Show track #${position} in draft`, exact: true });
    await jump.press("Enter");
    await expect(rows.nth(position - 1).locator("[data-row-actions]")).toBeFocused();
    await expect(rows.nth(position - 2)).toBeInViewport({ ratio: 1 });
    await expect(rows.nth(position)).toBeInViewport({ ratio: 1 });
    await expect(search).toHaveValue("#312");
    await expect(rows.nth(311)).toHaveAttribute("aria-current", "true");
    await expect(check).toBeChecked();
    expect(await width()).toBe(editorWidth);
    const rowReturn = rows.nth(position - 1).getByRole("button", { name: "Return to overview" });
    await expect(rowReturn).toBeVisible();
    await page.keyboard.press("Tab");
    await expect(rowReturn).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(jump).toBeFocused();
    if (position === 41) await panel.getByRole("button", { name: "Next track" }).click();
  }
  await panel.getByRole("button", { name: "Close", exact: true }).click();
  expect(await keys()).toEqual(before);
  // The footer hides its draft status while tracks are being selected.
  await page.getByRole("button", { name: "Clear selection" }).click();
  await expect(page.getByText("No unsaved changes")).toBeVisible();
  expect(calls).toEqual(initialCalls);
});

test("Playlist overview separates ambiguous observations from a blocked swap", async ({ page }) => {
  const calls = await start(page, "workshop-section");
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const panel = page.getByRole("region", { name: "Playlist overview" });
  await button("Playlist tools").click();
  await button("Playlist overview").click();
  await expect(panel).not.toContainText("Save blocked");
  await button("Locks and copy identity · 1").click();
  await button("Example Track 5 · Copies to check").click();
  await expect(panel).toContainText("Saved #5, #24");
  await button("Repeated songs · 1").click();
  await button("Example Track 5 · 2 copies · First at #5").click();
  await expect(panel).toContainText("No fix suggested");
  await expect(button("Preview removal")).toHaveCount(0);
  await button("Show track #5 in draft").click();
  const row = page.locator("[data-occurrence]").nth(4);
  await row.locator("[data-row-actions]").click();
  await page.getByRole("spinbutton", { name: "Move to position" }).fill("24");
  await button("Move").click();
  await button("Back to overview").click();
  await expect(panel).toContainText("Save blocked");
  await expect(panel).toContainText("Spotify cannot verify a swap");
  await expect(button("Show track #24 in draft")).toBeFocused();
  expect(calls.filter(call => call.method !== "GET")).toEqual([]);
});

test("Playlist overview refuses a run move when an older lock refers to different copies", async ({ page }) => {
  const calls = await start(page);
  const newer = { ...workshopTrack(1, "2026-03-01T00:00:00Z"), artists: ["Other"] };
  const older = { ...workshopTrack(1), artists: ["Other"] };
  const tracks = [newer, workshopTrack(2), workshopTrack(3), workshopTrack(4),
    { ...workshopTrack(5), artists: ["Unknown"] }, older];
  const context = workshopContext();
  await page.route("**/api/workshop/target", route => route.fulfill({ json: {
    ...context, playlist: { ...context.playlist, total_tracks: tracks.length }, tracks,
  } }));
  await page.route("**/api/workshop/target/locks", route => route.fulfill({ json: {
    success: true, locks: [{
      id: 7, spotify_playlist_id: "target", track_uri: newer.uri,
      position: 0, lock_tier: "super", created_at: "2026-02-01T00:00:00Z", expires_at: null,
    }],
  } }));
  await page.reload();
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const panel = page.getByRole("region", { name: "Playlist overview" });
  await button("Playlist tools").click();
  await button("Playlist overview").click();
  await button("Consecutive tracks · 1").click();
  await button("Example Artist · Tracks 2–4").click();
  await button("Preview move").click();
  await expect(button("Apply to draft")).toHaveCount(0);
  await expect(panel).toContainText("Check unresolved holds");
  await button("Locks and copy identity · 1").click();
  await button("First Light · Lock at #1").click();
  await expect(panel).toContainText("Workshop holds #6");
  await expect(panel).not.toContainText("Save blocked");
  await expect(button("Show track #1 in draft")).toBeVisible();
  await button("Next track").click();
  await expect(button("Show track #6 in draft")).toBeVisible();
  expect(calls.filter(call => call.method !== "GET")).toEqual([]);
});

test("Playlist overview keeps the same copies ignored through a manual reorder", async ({ page }) => {
  await start(page);
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  await button("Playlist tools").click();
  await button("Playlist overview").click();
  await button("Repeated songs · 1").click();
  await button("First Light · 2 copies · First at #1").click();
  await button("Ignore suggestion").click();
  await button("Show track #1 in draft").click();
  await page.locator("[data-occurrence]").first().locator("[data-row-actions]").click();
  await page.getByRole("spinbutton", { name: "Move to position" }).fill("3");
  await button("Move").click();
  await button("Back to overview").click();
  await expect(button("Show track #3 in draft")).toBeFocused();
  await expect(button("Show suggestion")).toBeVisible();
  await expect(button("Preview removal")).toHaveCount(0);
  await button("Show suggestion").click();
  await expect(button("Preview removal")).toBeVisible();
});

test("Playlist overview forgets ignored suggestions and return keys on baseline replacement", async ({ page }) => {
  await start(page);
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const rows = page.locator("[data-occurrence]");
  const first = await rows.first().getAttribute("data-occurrence");
  await button("Playlist tools").click();
  await button("Playlist overview").click();
  await button("Repeated songs · 1").click();
  await button("First Light · 2 copies · First at #1").click();
  await button("Ignore suggestion").click();
  await button("Show track #1 in draft").click();
  await expect(button("Back to overview")).toBeVisible();
  const tracks = workshopContext().tracks.reverse();
  await page.route("**/api/workshop/target/current-state", route => route.fulfill({ json: {
    success: true, representable: true, current_track_uris: tracks.map(row => row.uri),
    current_tracks: tracks.map(({ artist_urls: _, ...row }) => row), loaded_at: "2026-04-01T10:00:00Z",
  } }));
  await button("Playlist tools").click();
  await button("Compare draft with Spotify").click();
  await button("Check current Spotify").click();
  await button("Reload from Spotify").click();
  await button("Discard edits and reload").click();
  while (await page.locator("section.sh-task-panel").count()) await button("Close").click();
  await expect(rows.first()).toHaveAttribute("data-occurrence", first!);
  await expect(button("Back to overview")).toHaveCount(0);
  await button("Playlist tools").click();
  await button("Playlist overview").click();
  await button("Repeated songs · 1").click();
  await button("First Light · 2 copies · First at #1").click();
  await expect(page.getByText(/Added 2026-02-01/)).toBeVisible();
  await expect(button("Ignore suggestion")).toBeVisible();
});

async function overviewDraft(page: Page) {
  const calls = await start(page, "workshop-overview");
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const panel = page.getByRole("region", { name: "Playlist overview", exact: true });
  const rows = page.locator("[data-occurrence]");
  const keys = () => rows.evaluateAll((list) => list.map((row) => row.getAttribute("data-occurrence")!));
  await expect(rows).toHaveCount(555);
  await expect(button("Select tracks")).toBeEnabled();
  const before = await keys();

  async function compareCopies() {
    await button("Playlist overview").click();
    await button("Repeated songs · 1").click();
    await button("First Light · 2 copies · First at #41").click();
    await expect(panel).toContainText("After Dawn");
    await expect(panel).toContainText("Added 2026-01-01");
    await button("Next track").click();
    await expect(panel).toContainText("After Reprise");
    await expect(panel).toContainText("Added 2026-02-01");
    await expect(button("Show track #418 in draft")).toBeVisible();
  }

  async function review(expected: string[]) {
    await button("Review changes").click();
    const review = page.getByRole("region", { name: "Review changes", exact: true });
    await expect(button("Save to Spotify")).toBeEnabled();
    await review.getByText("View full orders").click();
    const tracks = workshopContext("target", "workshop-overview").tracks;
    const byKey = new Map(before.map((key, i) => [key, tracks[i]!]));
    const desired = expected.map((key) => byKey.get(key)!);
    const entries = review.locator(".sh-workshop-order li");
    await expect(entries.locator("span")).toHaveText(desired.map((track, i) => `${i + 1}. ${track.name}`));
    await expect(entries.locator("small")).toHaveText(desired.map((track) =>
      `${track.artists.filter(Boolean).join(", ") || "Artist unavailable"} · Added ${track.added_at}`,
    ));
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
    return review;
  }
  return { calls, rows, keys, before, button, panel, compareCopies, review };
}

test("Playlist overview keeps an intentional repeat and previews one move out of a run", async ({ page }) => {
  const { calls, rows, keys, before, button, panel, compareCopies, review } = await overviewDraft(page);
  const initialCalls = [...calls];
  await button("Playlist tools").click();
  await compareCopies();
  await button("Ignore suggestion").click();
  await expect(button("Show suggestion")).toBeVisible();
  await button("Consecutive tracks · 1").click();
  await button("Lumen · Tracks 248–250").click();
  await expect(button("Show track #248 in draft")).toBeVisible();
  await button("Preview move").click();
  await expect(panel).toContainText("#251");
  expect(await keys()).toEqual(before);
  await button("Apply to draft").click();

  const moved = [...before];
  moved.splice(250, 0, ...moved.splice(247, 1));
  const actions = rows.nth(250).locator("[data-row-actions]");
  await expect(panel).toBeHidden();
  await expect(actions).toBeFocused();
  await expect(actions).toBeInViewport({ ratio: 1 });
  expect(await keys()).toEqual(moved);
  await button("Undo move").click();
  expect(await keys()).toEqual(before);
  await button("Redo move").click();
  expect(await keys()).toEqual(moved);
  await button("Back to overview").click();
  await expect(button("Consecutive tracks · 0")).toBeVisible();
  const jump = button("Show track #251 in draft");
  await expect(jump).toBeFocused();
  await expect(jump).toBeInViewport({ ratio: 1 });
  await jump.press("Enter");
  await expect(actions).toBeFocused();
  expect(calls).toEqual(initialCalls);

  const result = await review(moved);
  await expect(result.getByText("1 song moved", { exact: true })).toBeVisible();
  await expect(result.locator(".sh-workshop-edits li")).toHaveText(["Lost Gardens by Lumen · #248 → #251"]);
  await expect(result).toContainText("Move tracks in place to keep their Spotify add dates");
});

test("Playlist overview removes only the inspected copy, preserves checks and resumes the kept draft", async ({ page }) => {
  const { calls, rows, keys, before, button, panel, compareCopies, review } = await overviewDraft(page);
  await button("Select tracks").click();
  await rows.nth(40).getByRole("checkbox").check();
  await rows.nth(418).getByRole("checkbox").check();
  const checks = () => page.locator("[data-marked]").evaluateAll((list) =>
    list.map((row) => row.getAttribute("data-occurrence")),
  );
  const checked = [before[40], before[418]];
  await button("Playlist tools").click();
  await button("Keep drafts here").click();
  await expect(page.getByText("Browser recovery is on for this sign-in.")).toBeVisible();
  const initialCalls = [...calls];
  await compareCopies();
  const preview = button("Preview removal");
  await preview.click();
  const dialog = page.getByRole("dialog", { name: "Remove 1 track?", exact: true });
  await expect(dialog.getByRole("listitem")).toHaveText(["#418 · First Light copy 2 of 2 · Still Harbor"]);
  await expect(dialog).toContainText("reset added dates for all 554 remaining tracks");
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(preview).toBeVisible();
  expect(await keys()).toEqual(before);
  expect(await checks()).toEqual(checked);
  await preview.click();
  await expect(dialog).toBeVisible();
  expect(calls).toEqual(initialCalls);
  await dialog.getByRole("button", { name: "Remove from draft", exact: true }).click();

  const remaining = before.filter((_, i) => i !== 417);
  await expect(panel).toBeHidden();
  await expect(rows.nth(40).locator("[data-row-actions]")).toBeFocused();
  expect(await keys()).toEqual(remaining);
  expect(await checks()).toEqual(checked);
  await button("Clear selection").click();
  await button("Undo removal").click();
  expect(await keys()).toEqual(before);
  expect(await checks()).toEqual(checked);
  await button("Clear selection").click();
  await button("Redo removal").click();
  expect(await keys()).toEqual(remaining);
  expect(await checks()).toEqual(checked);
  await button("Clear selection").click();

  await expect(page.getByText("Draft kept on this browser for 7 days.", { exact: true })).toBeVisible();
  await page.reload();
  await expect(button("Resume draft")).toBeEnabled();
  await expect(rows).toHaveCount(555);
  const reloaded = await keys();
  await button("Resume draft").click();
  await expect(rows).toHaveCount(554);
  expect(await keys()).toEqual(reloaded.filter((_, i) => i !== 417));
  expect(calls.filter((call) => call.path.endsWith("/current-state"))).toHaveLength(1);
  const result = await review(remaining);
  await expect(result.getByText("1 removed", { exact: true })).toBeVisible();
  await expect(result.locator(".sh-workshop-edits li")).toHaveText(["First Light by Still Harbor · Removed from #418"]);
  await expect(result).toContainText("new added dates to all 554 entries");
});

test("Playlist overview follows a run through a local move and Undo", async ({ page }) => {
  const calls: string[] = [];
  page.on("request", (request) => {
    const { pathname } = new URL(request.url());
    if (pathname.startsWith("/api/")) calls.push(pathname);
  });
  await start(page, "workshop-overview");
  const context = workshopContext("target", "workshop-overview");
  const longTitle = "A long song title alongside the start of the run. ".repeat(5).trim();
  context.tracks[246]!.name = longTitle;
  context.tracks[247]!.added_at = "2026-03-04T23:30:00-05:00";
  context.tracks[248]!.added_at = "2026-02-31T00:00:00Z";
  context.tracks[249]!.added_at = null;
  context.tracks[250]!.added_at = "04 Mar 2026 10:12:30 GMT";
  context.tracks[250]!.artists = ["Lumen"];
  for (const track of context.tracks.slice(256, 259)) track.artists = ["Lumen"];
  await page.route("**/api/workshop/target", (route) => route.fulfill({ json: context }));
  await page.reload();
  const rows = page.locator("[data-occurrence]");
  await expect(rows).toHaveCount(555);
  const tools = page.getByRole("button", { name: "Playlist tools" });
  const panel = page.getByRole("region", { name: "Playlist overview" });
  const initialCalls = [...calls];
  await tools.click();
  await page.getByRole("button", { name: "Playlist overview", exact: true }).click();
  const runs = panel.getByRole("button", { name: "Consecutive tracks · 2" });
  await runs.click();
  await panel.getByRole("button", { name: "Lumen · Tracks 248–251" }).click();
  await expect(panel).toContainText("Added 2026-03-04");
  const nextTrack = panel.getByRole("button", { name: "Next track" });
  const previousTrack = panel.getByRole("button", { name: "Previous track" });
  for (const position of [249, 250, 251]) {
    await nextTrack.click();
    await expect(panel.getByRole("button", { name: `Show track #${position} in draft` })).toBeVisible();
    await expect(panel).toContainText("Date added unknown");
  }
  await previousTrack.click();
  await previousTrack.click();
  await panel.getByRole("button", { name: "Show track #249 in draft" }).click();
  const inspectedKey = (await rows.nth(248).getAttribute("data-occurrence"))!;
  const move = async (from: number, to: number) => {
    await rows.nth(from - 1).locator("[data-row-actions]").click();
    await page.getByRole("spinbutton", { name: "Move to position" }).fill(String(to));
    await page.getByRole("button", { name: "Move", exact: true }).click();
  };
  await move(249, 248);
  await page.setViewportSize({ ...page.viewportSize()!, height: 540 });
  await page.getByRole("button", { name: "Back to overview" }).click();
  const resumed = panel.getByRole("button", { name: "Show track #248 in draft" });
  await expect(panel).toContainText(longTitle);
  await expect(resumed).toBeFocused();
  await expect(resumed).toBeInViewport({ ratio: 1 });
  await resumed.click();
  await expect(rows.nth(247)).toHaveAttribute("data-occurrence", inspectedKey);
  await expect(rows.nth(247).locator("[data-row-actions]")).toBeFocused();
  await expect(rows.nth(247).getByRole("button", { name: "Return to overview" })).toBeVisible();
  await page.keyboard.press("Tab");
  await expect(rows.nth(247).getByRole("button", { name: "Return to overview" })).toBeFocused();
  await page.keyboard.press("Enter");
  await panel.getByRole("button", { name: "Next track" }).click();
  const interior = panel.getByRole("button", { name: "Show track #249 in draft" });
  await interior.click();
  await move(249, 258);
  await page.getByRole("button", { name: "Back to overview" }).click();
  for (const span of ["248–250", "256–259"]) {
    await expect(panel.getByRole("button", { name: `Lumen · Tracks ${span}` }))
      .toHaveAttribute("aria-expanded", "false");
  }
  await expect(panel).toContainText("The inspected track is no longer in this group.");
  await expect(runs).toBeFocused();
  await expect(runs).toBeInViewport({ ratio: 1 });
  await panel.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByRole("button", { name: "Undo move", exact: true }).click();
  await page.getByRole("button", { name: "Back to overview" }).click();
  await expect(panel.getByRole("button", { name: "Lumen · Tracks 248–251" })).toBeVisible();
  await expect(interior).toBeFocused();
  await expect(interior).toBeInViewport({ ratio: 1 });
  expect(calls).toEqual(initialCalls);
});

test("Playlist overview starts at its summary after an earlier visit scrolled down", async ({ page }) => {
  const viewport = page.viewportSize()!;
  await page.setViewportSize({ ...viewport, height: viewport.width > 600 ? 420 : 356 });
  await start(page, "workshop-overview");
  const tools = page.getByRole("button", { name: "Playlist tools", exact: true });
  const overview = page.getByRole("button", { name: "Playlist overview", exact: true });
  const panel = page.getByRole("region", { name: "Playlist overview" });
  const title = panel.getByRole("heading", { name: "Playlist overview", exact: true });
  const artists = panel.getByRole("button", { name: "First-listed artists · 16" });
  const open = async () => {
    await tools.click();
    await overview.click();
  };
  await open();
  await artists.click();
  const pager = panel.getByRole("button", { name: "Next groups" });
  await pager.click();
  await expect(pager).toBeInViewport({ ratio: 1 });
  await page.keyboard.press("Escape");
  await expect(overview).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(tools).toBeFocused();
  await open();
  await expect(title).toBeFocused();
  await expect(title).toBeInViewport({ ratio: 1 });
  await expect(artists).toHaveAttribute("aria-expanded", "false");
  await expect(artists).toBeInViewport({ ratio: 1 });
});
