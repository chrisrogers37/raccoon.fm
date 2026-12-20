import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import type { RoutinesContext } from "../../src/api/contracts";
import { createRoutinesFixtures } from "../../src/fixtures/routines";
import { deferred } from "../proof-visibility";
import session from "../../fixtures/valid/session-signed-in.json" with { type: "json" };

const runPath = "/api/schedules/1/run";
const contextPath = "/api/schedules/1/run-context";
const originalScope = "a".repeat(64);

async function activateStarter(
  page: Page,
  {
    loseRun,
    sibling = false,
    timezone = false,
  }: { loseRun?: "request" | "reply"; sibling?: boolean; timezone?: boolean } = {},
) {
  const backend = createRoutinesFixtures("starter-journey");
  const writes: {
    method: string;
    path: string;
    key: string | null;
    body: string | null;
  }[] = [];
  const reviews: string[] = [];
  const operations: number[] = [];
  const unexpected: string[] = [];
  const saved = { jobType: "shuffle" as "shuffle" | "rotate" };
  const reviewed = { id: 1, target: "target1" };
  const authority = { scope: "b".repeat(64) };
  let dropRun = loseRun === "request";

  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname + url.search;
    const method = request.method();
    const body = request.postData();
    const headers = request.headers();
    if (path === "/api/session") return route.fulfill({
      json: {
        ...session, setup: {
          ...session.setup, routine_starter_enabled: true, spotify_grant_scope: authority.scope,
        },
      },
    });
    if (method !== "GET")
      writes.push({ method, path, body, key: headers["idempotency-key"] ?? null });
    if (method === "POST" && path === runPath && dropRun) {
      dropRun = false;
      return route.abort();
    }

    const response = await backend(path, method, {
      ...(body ? { body } : {}),
      headers,
    });
    if (!response) {
      unexpected.push(path);
      return route.abort();
    }
    if (path === "/api/routines/starter/session" && authority.scope !== "b".repeat(64)) {
      const current = await response.json();
      return route.fulfill({ json: { ...current, scope: authority.scope } });
    }
    if (url.pathname.endsWith("/run-context")) reviews.push(path);
    if (path === contextPath &&
        (saved.jobType === "rotate" || reviewed.id !== 1 || reviewed.target !== "target1")) {
      const { context } = await response.json();
      return route.fulfill({
        json: {
          success: true,
          context: {
            ...context,
            schedule: { id: reviewed.id, job_type: saved.jobType },
            target: { id: reviewed.target, name: "Evening collection" },
          },
        },
      });
    }
    if (url.pathname === "/api/routines") {
      const list: RoutinesContext = await response.json();
      const row = list.routines[0];
      if (row) {
        row.schedule.job_type = row.definition.job_type = saved.jobType;
        if (sibling) {
          list.routines.push({
            ...row,
            schedule_id: 2,
            schedule: { ...row.schedule, id: 2 },
          });
        }
      }
      return route.fulfill({ json: list });
    }
    if (method === "POST" && path === runPath) {
      const { operation_id } = await response.clone().json();
      operations.push(operation_id);
      if (loseRun === "reply" && operations.length === 1) return route.abort();
    }
    return route.fulfill({
      status: response.status,
      headers: Object.fromEntries(response.headers),
      body: await response.text(),
    });
  });

  await page.goto("/routines");
  await page.getByRole("link", { name: "Schedule your first shuffle" }).click();
  await page.getByRole("region", { name: "Choose a playlist" })
    .getByLabel("Playlist", { exact: true }).selectOption("target1");
  if (timezone) {
    await page.getByRole("button", { name: "Edit schedule" }).click();
    await page.getByLabel("Time zone").fill("Asia/Tokyo");
  }
  await page.getByRole("button", { name: "Review", exact: true }).click();
  await page.getByRole("button", { name: "Activate", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Routine #1 saved" })).toBeVisible();
  const shuffle = page.getByRole("button", { name: "Shuffle now", exact: true });
  await expect(shuffle).toBeEnabled();
  return { shuffle, writes, reviews, operations, unexpected, saved, reviewed, authority };
}

test("an expired starter run review requires a fresh Shuffle now decision", async ({ page }) => {
  await page.clock.install();
  const state = await activateStarter(page);
  await state.shuffle.click();
  const confirm = page.getByRole("button", { name: "Run reviewed shuffle" });
  await expect(confirm).toBeEnabled();
  await page.clock.fastForward(601_000);
  await expect(confirm).toBeDisabled();
  await expect(page.getByRole("status").filter({ hasText: "This review expired." })).toBeVisible();
  await page.getByRole("link", { name: "View exact routine", exact: true }).click();
  await page.locator("#routine-1").getByRole("button", { name: "Shuffle now", exact: true }).click();
  await expect(page.getByRole("button", { name: "Run reviewed routine" })).toBeEnabled();
  expect(state.reviews).toEqual([contextPath, contextPath]);
  expect(state.writes.filter((write) => write.path === runPath)).toHaveLength(0);
});

test("an expired starter run review cannot pass a delayed account check", async ({ page }) => {
  await page.clock.install();
  const state = await activateStarter(page);
  await state.shuffle.click();
  const confirm = page.getByRole("button", { name: "Run reviewed shuffle" });
  await expect(confirm).toBeEnabled();
  const checking = deferred(), resume = deferred();
  await page.route("**/api/routines/starter/session", async (route) => {
    checking.resolve();
    await resume.promise;
    await route.fallback();
  }, { times: 1 });
  try {
    await confirm.click();
    await checking.promise;
    await page.clock.fastForward(601_000);
  } finally {
    resume.resolve();
  }
  await expect(confirm).not.toHaveAttribute("aria-busy", "true");
  await expect(confirm).toBeDisabled();
  expect(state.writes.filter((write) => write.path === runPath)).toHaveLength(0);
});

test("the exact routine checks a lost starter reply using the original admission", async ({ page }) => {
  const state = await activateStarter(page, { loseRun: "reply", sibling: true, timezone: true });
  const writesBeforeRun = state.writes.length;
  await state.shuffle.click();
  const scheduleNote = page.getByText(/the next scheduled shuffle stays at/i);
  await expect(scheduleNote).toContainText(/GMT\+9/);
  await page.getByRole("button", { name: "Run reviewed shuffle" }).click();
  await expect(page.getByRole("button", { name: "Check the same run request" })).toBeVisible();
  const original = state.writes[writesBeforeRun];
  expect(original).toEqual({
    method: "POST",
    path: runPath,
    key: expect.stringMatching(/^[0-9a-f-]{36}$/u),
    body: JSON.stringify({ reviewed_scope: originalScope, starter_session_scope: "b".repeat(64) }),
  });
  expect(state.writes.slice(writesBeforeRun)).toEqual([original]);

  await page.getByRole("link", { name: "View exact routine", exact: true }).click();
  await expect(page).toHaveURL("/routines?routine_id=1");
  await expect(page.locator("#routine-1-title")).toBeFocused();
  const exact = page.locator("#routine-1");
  const sibling = page.locator("#routine-2");
  await expect(sibling.getByRole("button", { name: "Shuffle now", exact: true })).toBeDisabled();
  await expect(sibling.getByRole("button", { name: "Check run request" })).toHaveCount(0);
  await exact.getByRole("button", { name: "Check run request", exact: true }).click();
  const panel = page.locator(".sh-task-panel:visible");
  const retry = panel.getByRole("button", { name: "Check the same run request", exact: true });
  await expect(retry).toBeEnabled();
  expect(state.writes.slice(writesBeforeRun)).toEqual([original]);

  await retry.click();
  await expect(panel.getByRole("heading", { name: /Operation #1001/ })).toBeVisible();
  expect(state.reviews).toEqual([contextPath]);
  expect(state.writes.slice(writesBeforeRun)).toEqual([original, original]);
  expect(state.operations).toEqual([1001, 1001]);
  expect(state.unexpected).toEqual([]);
});

test("a replacement starter scope cannot retry a run the server never received", async ({ page }) => {
  const state = await activateStarter(page, { loseRun: "request" });
  const writesBeforeRun = state.writes.length;
  await state.shuffle.click();
  await page.getByRole("button", { name: "Run reviewed shuffle" }).click();
  await expect(page.getByRole("button", { name: "Check the same run request" })).toBeVisible();
  const original = state.writes[writesBeforeRun];
  expect(original?.path).toBe(runPath);
  expect(state.operations).toEqual([]);

  state.authority.scope = "c".repeat(64);
  await page.getByRole("link", { name: "View exact routine", exact: true }).click();
  const card = page.locator("#routine-1");
  await expect(card.getByRole("button", { name: "Shuffle now", exact: true })).toBeEnabled();
  await expect(card.getByRole("button", { name: "Check run request", exact: true })).toHaveCount(0);
  expect(state.reviews).toEqual([contextPath]);
  expect(state.writes.slice(writesBeforeRun)).toEqual([original]);
  expect(state.operations).toEqual([]);
  expect(state.unexpected).toEqual([]);
});

test("a starter shuffle begun on the exact Routines card cannot replay after a replacement login", async ({ page }) => {
  const state = await activateStarter(page, { loseRun: "request" });
  const writesBeforeRun = state.writes.length;
  await page.getByRole("link", { name: "View exact routine", exact: true }).click();
  await page.locator("#routine-1").getByRole("button", { name: "Shuffle now", exact: true }).click();
  const panel = page.locator(".sh-task-panel:visible");
  await panel.getByRole("button", { name: "Run reviewed routine" }).click();
  const retry = panel.getByRole("button", { name: "Check the same run request", exact: true });
  await expect(retry).toBeEnabled();
  const original = state.writes[writesBeforeRun];
  expect(original?.path).toBe(runPath);
  state.authority.scope = "c".repeat(64);
  await retry.click();
  await expect(panel).toHaveCount(0);
  await expect(page.locator("#routine-1").getByRole("button", { name: "Shuffle now", exact: true })).toBeEnabled();
  expect(state.writes.slice(writesBeforeRun)).toEqual([original]);
  expect(state.operations).toEqual([]);
  expect(state.unexpected).toEqual([]);
});

test("opening a starter run with a replaced scope rechecks before reading the run context", async ({ page }) => {
  const state = await activateStarter(page);
  await page.getByRole("link", { name: "View exact routine", exact: true }).click();
  const card = page.locator("#routine-1");
  const shuffle = card.getByRole("button", { name: "Shuffle now", exact: true });
  await expect(shuffle).toBeEnabled();
  state.authority.scope = "c".repeat(64);
  const sessionCheck = page.waitForResponse("**/api/session");
  await shuffle.click();
  await sessionCheck;
  await expect(page.locator(".sh-task-panel:visible")).toHaveCount(0);
  await expect(shuffle).toBeEnabled();
  expect(state.reviews).toEqual([]);
  expect(state.unexpected).toEqual([]);
});

test("an edit to Rotate sends the starter owner to the normal review without a write", async ({ page }) => {
  const state = await activateStarter(page);
  const writesBeforeReview = state.writes.length;
  state.saved.jobType = "rotate";
  await state.shuffle.click();
  await expect(page.getByText("This routine has changed", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Run reviewed shuffle" })).toHaveCount(0);
  await page.getByRole("link", { name: "Review this routine in Routines" }).click();
  await expect(page).toHaveURL("/routines?routine_id=1");
  const exact = page.locator("#routine-1");
  await expect(exact).toContainText("Rotate · Routine #1");
  await exact.getByRole("button", { name: "Run now", exact: true }).click();
  const panel = page.locator(".sh-task-panel:visible");
  await expect(panel).toContainText("Rotate · Routine #1");
  await expect(panel.getByRole("button", { name: "Run reviewed routine" })).toBeEnabled();
  expect(state.reviews).toEqual([contextPath, contextPath]);
  expect(state.writes.slice(writesBeforeReview)).toEqual([]);
  expect(state.unexpected).toEqual([]);
});

test("a stale Routines card cannot offer a Rotate run under Shuffle now", async ({ page }) => {
  const state = await activateStarter(page);
  const writesBeforeReview = state.writes.length;
  await page.getByRole("link", { name: "View exact routine", exact: true }).click();
  const shuffle = page.locator("#routine-1").getByRole("button", { name: "Shuffle now", exact: true });
  await expect(shuffle).toBeEnabled();
  state.saved.jobType = "rotate";
  await shuffle.click();
  const panel = page.locator(".sh-task-panel:visible");
  await expect(panel.getByText("This routine changed. Reload Routines before running it.")).toBeVisible();
  await expect(panel.getByRole("button", { name: "Run reviewed routine" })).toHaveCount(0);
  expect(state.reviews).toEqual([contextPath]);
  expect(state.writes.slice(writesBeforeReview)).toEqual([]);
  expect(state.unexpected).toEqual([]);
});

for (const [field, mismatch] of [
  ["schedule ID", { id: 2 }],
  ["target", { target: "target2" }],
] as const) {
  test(`starter manual review refuses a different ${field}`, async ({ page }) => {
    const state = await activateStarter(page);
    const writesBeforeReview = state.writes.length;
    Object.assign(state.reviewed, mismatch);
    await state.shuffle.click();
    await expect(page.getByRole("link", { name: "Review this routine in Routines" }))
      .toHaveAttribute("href", "/routines?routine_id=1");
    await expect(page.getByRole("button", { name: "Run reviewed shuffle" })).toHaveCount(0);
    expect(state.reviews).toEqual([contextPath]);
    expect(state.writes.slice(writesBeforeReview)).toEqual([]);
  });
}
