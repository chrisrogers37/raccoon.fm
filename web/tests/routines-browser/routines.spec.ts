import { test, expect } from "@playwright/test";
import type { Page } from "@playwright/test";
import { createRoutinesFixtures } from "../../src/fixtures/routines";
import seed from "../../fixtures/routines/initial.json" with { type: "json" };
import session from "../../fixtures/valid/session-signed-in.json" with { type: "json" };
import { deferred, proofVisibility, withdrawalTab } from "../proof-visibility";
async function setup(
  page: Page,
  path = "/routines",
  scenario = "routines-happy",
  lostRun = false,
  mutateList?: (body: any) => void,
) {
  const backend = createRoutinesFixtures(scenario),
    calls: {
      path: string;
      method: string;
      body: unknown;
      key: string | null;
    }[] = [],
    unexpected: string[] = [];
  let lost = lostRun;
  await page.route("**/api/**", async (route) => {
    const request = route.request(),
      url = new URL(request.url()),
      method = request.method(),
      raw = request.postData(),
      path = url.pathname + url.search;
    if (url.pathname === "/api/session")
      return route.fulfill({ json: scenario.startsWith("starter-")
        ? { ...session, setup: { ...session.setup, routine_starter_enabled: true } }
        : session });
    calls.push({
      path,
      method,
      body: raw ? JSON.parse(raw) : null,
      key: request.headers()["idempotency-key"] ?? null,
    });
    try {
      const response = await backend(path, method, {
        ...(raw ? { body: raw } : {}),
        headers: request.headers(),
      });
      if (!response) {
        unexpected.push(path);
        return route.abort();
      }
      if (lost && path.endsWith("/run")) {
        lost = false;
        return route.abort();
      }
      let text = await response.text();
      if (mutateList && (url.pathname === "/api/routines" || url.pathname.endsWith("/routines/context"))) {
        const parsed = JSON.parse(text);
        mutateList(parsed);
        text = JSON.stringify(parsed);
      }
      return route.fulfill({
        status: response.status,
        headers: {
          "Content-Type": "application/json",
          "Cache-Control": "no-store",
        },
        body: text,
      });
    } catch {
      return route.abort();
    }
  });
  await page.goto(path);
  return { calls, unexpected, backend };
}
const card = (page: Page, id: number) => page.locator(`#routine-${id}`);

test("routine graph restrictions explain disabled edit and manual run actions", async ({ page }) => {
  await setup(page, "/routines", "routines-happy", false, ({ routines: [anchor, linked] }) => {
    anchor.graph = { role: "anchor", anchor_id: 1, upstream_ids: [], reason: null, reason_label: null };
    linked.graph = { role: "linked", anchor_id: 1, upstream_ids: [1], reason: null, reason_label: null };
  });
  for (const id of [1, 2]) {
    const row = card(page, id);
    await expect(row.getByRole("button", { name: "Edit this routine" })).toBeDisabled();
    await expect(row).toContainText("Its definition can only change with the graph.");
    await expect(row.getByRole("button", { name: /^(Pause|Resume)$/ })).toBeEnabled();
    await expect(row.getByRole("button", { name: "Delete routine" })).toBeEnabled();
  }
  await expect(card(page, 1).getByRole("button", { name: "Run now", exact: true })).toBeEnabled();
  await expect(card(page, 2).getByRole("button", { name: "Run now", exact: true })).toBeDisabled();
  await expect(card(page, 2)).toContainText("Run now is unavailable because this routine starts as part of a scheduled graph run.");
  const ref = "r".repeat(32);
  const graph = "g".repeat(32);
  await page.route("**/api/owner/web/v1/**", (route) => {
    const request = route.request();
    const args = request.postDataJSON();
    const path = new URL(request.url()).pathname;
    const ok = (data: unknown) => route.fulfill({ json: { v: 1, ok: true, data } });
    if (path.endsWith("/routines/get") && args.schedule_id === 2)
      return ok({ schedule_id: 2, routine_ref: ref });
    if (path.endsWith("/graphs/get") && args.routine_ref === ref)
      return ok({ graph_ref: graph, revision: "a".repeat(64), manual_scope: "anchor_only", members: [
        { node_id: 1, routine_ref: "s".repeat(32), anchor: true, actions: ["collect"], depends_on: [] },
        { node_id: 2, routine_ref: ref, anchor: false, actions: ["shuffle"], depends_on: [1] },
      ] });
    if (path.endsWith("/graphs/history") && args.graph_ref === graph)
      return ok({
        next_cursor: args.cursor ? null : "older",
        items: [{ scheduled_for: args.cursor ? "2026-11-27T17:00:00Z" : "2026-12-04T17:00:00Z",
          state: args.cursor ? "succeeded" : "blocked",
          nodes: [{ node_id: 2, state: args.cursor ? "succeeded" : "blocked",
            reason: args.cursor ? null : "upstream_failed", run_ref: null }] }],
      });
    return route.abort();
  });
  const dependencies = card(page, 2);
  await dependencies.getByRole("button", { name: "Show dependencies" }).click();
  await expect(dependencies).toContainText("Step 2 · shuffle · waits for 1");
  await expect(dependencies).toContainText("Step 2 · blocked · upstream failed");
  await dependencies.getByRole("button", { name: "Load older runs" }).click();
  await expect(dependencies).toContainText("Step 2 · succeeded");
  await dependencies.getByRole("button", { name: "Hide dependencies" }).click();
  await expect(dependencies).not.toContainText("Step 2 · succeeded");
});
test("a grant replaced after the list cannot mix Run now or History with the old cards", async ({
  page, context,
}) => {
  const original = session.setup.spotify_grant_scope;
  const backend = createRoutinesFixtures("routines-happy");
  const rejected: { path: string; supplied: string | undefined }[] = [];
  const latestGrants: string[] = [];
  let pendingSession: ReturnType<typeof deferred> | null = null;
  const protectedRead = /^\/api\/schedules\/(?:latest-results|1\/(?:run-context|history))$/u;
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const cookie = (await request.allHeaders()).cookie ?? "";
    const grant = /(?:^|; )proof_grant=([ef])(?:;|$)/u.exec(cookie)?.[1]?.repeat(64) ?? original;
    if (url.pathname === "/api/session") {
      if (grant !== original && pendingSession) await pendingSession.promise;
      return route.fulfill({ json: { ...session, setup: { ...session.setup, spotify_grant_scope: grant } } });
    }
    if (url.pathname === "/api/routines" || protectedRead.test(url.pathname)) {
      const supplied = request.headers()["x-spotify-grant-scope"];
      if (supplied !== grant) {
        rejected.push({ path: url.pathname, supplied });
        return route.fulfill({ status: 409, json: {
          success: false, category: "error", error_code: "session_changed", message: "The Spotify session changed.",
        } });
      }
      if (url.pathname.endsWith("/latest-results")) latestGrants.push(grant);
    }
    const response = await backend(url.pathname + url.search, request.method());
    if (!response) return route.abort();
    const json = await response.json();
    if (url.pathname === "/api/routines")
      json.routines[0].schedule.target_playlist_name = `Routine for grant ${grant[0]}`;
    return route.fulfill({ status: response.status, json });
  });
  try {
    await page.goto("/routines");
    let current = original;
    for (const [action, suffix, next] of [
      ["Run now", "run-context", "e"],
      ["History", "history", "f"],
    ] as const) {
      await expect(card(page, 1)).toContainText(`Routine for grant ${current[0]}`);
      await expect.poll(() => latestGrants).toContain(current);
      pendingSession = deferred();
      await context.addCookies([{ name: "proof_grant", value: next, url: page.url() }]);
      await card(page, 1).getByRole("button", { name: action, exact: true }).click();
      await expect.poll(() => rejected.at(-1)).toEqual({
        path: `/api/schedules/1/${suffix}`, supplied: current,
      });
      await expect(page.locator(".sh-routine-card")).toHaveCount(0);
      await expect(page.locator(".sh-task-panel:not(.sh-panel-modal):visible")).toHaveCount(0);
      pendingSession.resolve();
      pendingSession = null;
      current = next.repeat(64);
    }
    await expect(card(page, 1)).toContainText("Routine for grant f");
    expect(rejected).toHaveLength(2);
  } finally {
    pendingSession?.resolve();
  }
});

test("a replacement grant for the same account discards an open routine review", async ({ page, context }) => {
  const backend = createRoutinesFixtures("routines-happy");
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const replacement = (await request.allHeaders()).cookie?.includes("proof_grant=replacement");
    if (url.pathname === "/api/session") return route.fulfill({
      json: replacement ? { ...session, setup: { ...session.setup, spotify_grant_scope: "e".repeat(64) } } : session,
    });
    const response = await backend(url.pathname + url.search, request.method());
    if (!response) return route.abort();
    const json = await response.json();
    if (url.pathname.endsWith("/run-context"))
      json.context.resources[0].resource_name = replacement ? "New grant review playlist" : "Previous grant review playlist";
    if (url.pathname === "/api/routines") {
      expect(request.headers()["x-spotify-grant-scope"])
        .toBe(replacement ? "e".repeat(64) : session.setup.spotify_grant_scope);
      json.routines[0].schedule.target_playlist_name = replacement ? "Refreshed grant routine" : "Original grant routine";
    }
    return route.fulfill({ status: response.status, json });
  });
  await page.goto("/routines");
  await card(page, 1).getByRole("button", { name: "Run now", exact: true }).click();
  await expect(page.getByText(/Previous grant review playlist/u)).toBeVisible();
  await proofVisibility(page, "hidden");
  await expect(page.getByText(/Previous grant review playlist/u)).not.toBeVisible();
  await context.addCookies([{ name: "proof_grant", value: "replacement", url: page.url() }]);
  await proofVisibility(page, "visible");
  await expect(card(page, 1)).toContainText("Refreshed grant routine");
  await expect(page.locator(".sh-task-panel:not(.sh-panel-modal)")).toHaveCount(0);
  await expect(page.getByText(/Previous grant review playlist/u)).toHaveCount(0);
  await card(page, 1).getByRole("button", { name: "Run now", exact: true }).click();
  await expect(page.getByText(/New grant review playlist/u)).toBeVisible();
});

test("scheduled proof revalidates on return, keeps filters and drops withdrawn names on a cached restore", async ({
  page, context,
}) => {
  let withdrawn = false, lists = 0, checkedWithdrawal = false;
  const withdraw = await withdrawalTab(context, () => { withdrawn = true; });
  const returning = deferred();
  const checking = deferred();
  const backend = createRoutinesFixtures("starter-proof");
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/session") {
      if (withdrawn) {
        checkedWithdrawal = true;
        await checking.promise;
        return route.fulfill({ json: { ...session, setup: { ...session.setup, spotify_connected: false } } });
      }
      return route.fulfill({ json: session });
    }
    const response = await backend(url.pathname + url.search, route.request().method());
    if (!response) return route.abort();
    const data = await response.json();
    if (url.pathname === "/api/routines") {
      lists++;
      if (lists === 2) await returning.promise;
      data.routines[1].schedule.target_playlist_name = lists === 1 ? "Private routine" : "Refreshed routine";
      data.routines[1].starter_progress = { state: "delayed", execution_id: 35, changed_positions: null };
    }
    await route.fulfill({ status: response.status, json: data });
  });
  try {
    await page.goto("/routines");
    const filter = page.getByLabel("State", { exact: true });
    await filter.selectOption("paused");
    await expect(card(page, 2)).toContainText("Private routine");
    await expect(card(page, 2).getByRole("link", { name: "View last recorded run #35" }))
      .toHaveAttribute("href", "/activity?execution_id=35");
    await proofVisibility(page, "hidden");
    await expect(page.getByText("Private routine", { exact: true })).toHaveCount(0);
    await proofVisibility(page, "visible");
    await expect.poll(() => lists).toBe(2);
    await expect(page.getByText("Private routine", { exact: true })).toHaveCount(0);
    returning.resolve();
    await expect(card(page, 2)).toContainText("Refreshed routine");
    await expect(filter).toHaveValue("paused");

    await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true })));
    await withdraw();
    await proofVisibility(page, "visible", true);
    await expect.poll(() => checkedWithdrawal).toBe(true);
    await expect(page.getByText("Refreshed routine", { exact: true })).toHaveCount(0);
    checking.resolve();
    await expect(page.getByRole("heading", { name: "Connect Spotify" })).toBeVisible();
    await expect(page.getByText(/Private routine|Refreshed routine/u)).toHaveCount(0);
    expect(lists).toBe(2);
  } finally {
    returning.resolve();
    checking.resolve();
  }
});
test("a weekday shows every routine that runs on that day", async ({ page }) => {
  await setup(page, "/routines", "routines-happy", false, ({ routines: [friday, workdays, daily] }) => {
    friday.weekdays = ["fri"];
    workdays.weekdays = ["mon", "tue", "wed", "thu", "fri"];
    daily.weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  });
  const weekday = page.getByLabel("Weekday", { exact: true });
  const operation = page.getByLabel("Operation", { exact: true });
  const cards = page.locator(".sh-routine-card");
  await weekday.selectOption({ label: "Friday" });
  await expect(weekday).toHaveValue("fri");
  await operation.selectOption("shuffle");
  await expect(page.getByText("3 of 3 routines shown", { exact: true })).toBeVisible();
  await operation.selectOption("raid");
  await expect(page.getByText("0 of 3 routines shown", { exact: true })).toBeVisible();
  await operation.selectOption("");
  // The answer to a pause has no days in it.
  await card(page, 1).getByRole("button", { name: "Pause", exact: true }).click();
  await expect(card(page, 1).getByRole("button", { name: "Resume", exact: true })).toBeVisible();
  await weekday.selectOption("mon");
  await expect(cards).toHaveCount(2);
  await expect(card(page, 1)).toHaveCount(0);
  await weekday.selectOption("sun");
  await expect(cards).toHaveCount(1);
  await expect(card(page, 3)).toBeVisible();
  await weekday.selectOption("");
  await expect(cards).toHaveCount(3);
});
test("exact cards, local filters, deep links and desired state retain identity", async ({
  page,
}) => {
  const state = await setup(page, "/routines#routine-2");
  await expect(page.locator("#routine-2-title")).toBeFocused();
  await expect(page.locator(".sh-routine-card")).toHaveCount(3);
  await page.getByLabel("State", { exact: true }).selectOption("paused");
  await expect(page.locator(".sh-routine-card")).toHaveCount(1);
  await expect(card(page, 2)).toBeVisible();
  await page.getByLabel("State", { exact: true }).selectOption("");
  await card(page, 1)
    .getByRole("button", { name: "Pause", exact: true })
    .click();
  await expect(card(page, 1).locator(".sh-badge")).toHaveText("Paused");
  await expect(card(page, 2).locator(".sh-badge")).toHaveText("Paused");
  const change = state.calls.find((value) => value.method === "PUT");
  expect(change?.path).toBe("/api/routines/1/state");
  expect(change?.body).toEqual({
    desired_enabled: false,
    expected_revision: "1".repeat(64),
  });
  await expect(card(page, 1)).toContainText("Next run: Paused");
  await card(page, 1).getByRole("button", { name: "Run now", exact: true }).click();
  const once = page.getByRole("region", { name: "One-time run" });
  await expect(once).toContainText("Schedule stays paused");
  await expect(once).not.toContainText("Next scheduled run");
  await page.keyboard.press("Escape");
  await expect(once).toHaveCount(0);
  await card(page, 1).getByRole("button", { name: "Resume", exact: true }).click();
  await expect(card(page, 1).locator(".sh-badge")).toHaveText("Active");
  expect(state.calls.filter((call) => call.method !== "GET")).toEqual([
    change,
    { method: "PUT", path: "/api/routines/1/state", key: null,
      body: { desired_enabled: true, expected_revision: "e".repeat(64) } },
  ]);
  await card(page, 2)
    .getByRole("button", { name: "History", exact: true })
    .click();
  await expect(card(page, 2).getByText("Run #1 · success")).toBeVisible();
  expect(state.unexpected).toEqual([]);
  expect(
    state.calls.filter((value) => value.path.startsWith("/api/routines?")),
  ).toEqual([{ path: "/api/routines?routine_id=2", method: "GET", body: null, key: null }]);
});
test("card timing names the zone once and explains legacy timing plainly", async ({
  page,
}) => {
  await setup(page, "/routines", "routines-happy", false, (body) => {
    const rows = body.routines ?? body.data?.routines ?? body;
    rows[1].timing.text = "Every day at 09:30 UTC";
    rows[2].timing.legacy = true;
  });
  const timing = card(page, 2).locator("p.sh-text-muted");
  await expect(timing).toHaveText("Every day at 09:30 UTC");
  await expect(card(page, 2)).not.toContainText("UTC · UTC");
  await expect(card(page, 1).locator("p.sh-text-muted")).toHaveText(
    "Every day · UTC",
  );
  await expect(card(page, 3)).toContainText(
    "This routine runs on the scheduler's clock (UTC). Change its timing to pick a timezone.",
  );
  await expect(card(page, 3)).not.toContainText("Legacy timing");
  await expect(card(page, 1)).not.toContainText("Registered next run");
});

test.describe("weekly Basic shuffle", () => {
  test.use({ timezoneId: "America/Los_Angeles" });
  const friday = { schedule_type: "cron", schedule_value: "0 9 * * fri", timezone: "America/New_York" };
  function weekly(page: Page, slot = () => "2026-12-18T14:00:00Z") {
    return setup(page, "/routines", "routines-happy", false, ({ routines: [row] }) => {
      Object.assign(row.schedule, friday);
      Object.assign(row.definition, friday);
      row.timing = {
        ...friday, kind: "weekly", weekday: "fri", time: "09:00", effective_timezone: friday.timezone,
        text: "Every Friday at 09:00 America/New_York", legacy: false, explanation: null,
      };
      row.registration = { status: "registered", next_run_at: slot(), effective_timezone: friday.timezone };
    });
  }

  test("reviewing a future edit and leaving keeps the saved time without activation", async ({ page }) => {
    await page.clock.setFixedTime(new Date("2026-12-15T12:00:00Z"));
    const { calls, unexpected } = await weekly(page);
    const row = card(page, 1);
    const next = row.getByText(/^Next run:/);
    await expect(next).toHaveText(/Dec 18, 2026, 9:00 AM EST\nYour time: Dec 18, 2026, 6:00 AM PST/);
    await row.getByRole("link", { name: "Edit this routine" }).click();
    await expect(page.getByLabel("Local time")).toHaveValue("09:00");
    await expect(page.getByLabel("Time zone")).toHaveValue(friday.timezone);
    await page.getByLabel("Local time").fill("10:00");
    await page.getByLabel("keep first").fill("3");
    await page.getByRole("button", { name: "Review routine" }).click();
    const review = page.getByRole("region", { name: "Review future runs" });
    await expect(review.getByRole("heading", { name: "Review future runs" })).toBeFocused();
    await expect(review).toContainText("Every Friday at 09:00 · America/New_York");
    await expect(review).toContainText("Every Friday at 10:00 · America/New_York");
    await expect(review).toContainText("Keep the first unlocked song in place");
    await expect(review).toContainText("Keep the first 3 unlocked songs in place");
    await expect(review).toContainText("This routine stays enabled.");
    await expect(review).toContainText("Saving won’t start a run.");
    await expect(review).not.toContainText("9:00 AM EST");
    await expect(page.getByRole("button", { name: "Save routine" })).toBeEnabled();
    await review.getByRole("link", { name: "Cancel edit" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Leave page" }).click();
    await expect(next).toContainText("9:00 AM EST");
    const requests = calls.filter((call) => call.method !== "GET");
    expect(requests).toHaveLength(1);
    expect(requests[0]).toMatchObject({
      method: "POST", path: "/api/playlist/target1/routines/review",
      body: { schedule_id: 1, definition: {
        algorithm_name: "BasicShuffle", algorithm_params: { keep_first: 3 },
        timing: { kind: "weekly", weekday: "fri", time: "10:00", timezone: friday.timezone },
      } },
    });
    expect(unexpected).toEqual([]);
  });

  test("a new routine starts in the browser's time zone, and a chosen one stays", async ({ page }) => {
    const { calls } = await setup(page, "/playlist/target1/routines/new?origin=routines");
    const zone = page.getByLabel("Time zone"), kind = page.getByLabel("Timing type");
    await expect(zone).toHaveValue("America/Los_Angeles");
    await expect(zone).toHaveAccessibleDescription(/^An interval has no time of day\./);
    await kind.selectOption("daily");
    await expect(zone).toHaveValue("America/Los_Angeles");
    await expect(zone).toHaveAccessibleDescription("9:00 means 9:00 in this time zone.");
    await zone.fill("Europe/London");
    await kind.selectOption("weekly");
    await expect(zone).toHaveValue("Europe/London");
    await page.getByRole("button", { name: "Review routine" }).click();
    await expect.poll(() => calls.filter((call) => call.method === "POST")).toMatchObject([{
      path: "/api/playlist/target1/routines/review",
      body: { definition: { timing: { kind: "weekly", weekday: "mon", time: "09:00", timezone: "Europe/London" } } },
    }]);
  });

  test("a passed slot expires in place and only a scoped reload supplies the next date", async ({ page }) => {
    await page.clock.install({ time: new Date("2026-12-18T13:59:00Z") });
    let slot = "2026-12-18T14:00:00Z";
    const { calls } = await weekly(page, () => slot);
    const row = card(page, 1);
    await expect(row).toContainText("9:00 AM EST");
    const reload = page.getByRole("button", { name: "Reload routines" });
    await page.route("**/api/routines", (route) => route.abort(), { times: 1 });
    await reload.click();
    await expect(row).toContainText("Last known next run:");
    await page.clock.fastForward(61_000);
    await expect(row).toContainText("Time passed.");
    await expect(row).not.toContainText("9:00 AM EST");
    expect(calls.filter((call) => call.path === "/api/routines")).toHaveLength(1);
    slot = "2026-12-25T14:00:00Z";
    await reload.click();
    await expect(row).toContainText("Next run: Dec 25, 2026, 9:00 AM EST");
    expect(calls.filter((call) => call.path === "/api/routines")).toHaveLength(2);
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  });
});
test("the days behind a saved weekday number stay readable while its expression changes", async ({ page }) => {
  const saved = { schedule_type: "cron", schedule_value: "0 9 * * 1-5", timezone: "America/New_York" };
  const explanation =
    "Weekday numbers count from Monday as 0, so 1-5 means Tuesday, Wednesday, Thursday, Friday and Saturday.";
  await setup(page, "/routines", "routines-happy", false, ({ routines: [row] }) => {
    Object.assign(row.schedule, saved);
    Object.assign(row.definition, saved);
    row.timing = {
      ...saved, kind: "advanced", expression: saved.schedule_value, effective_timezone: saved.timezone,
      text: "Custom timing (cron 0 9 * * 1-5, America/New_York)", legacy: false, explanation,
    };
  });
  await card(page, 1).getByRole("link", { name: "Edit this routine" }).click();
  const expression = page.getByLabel("Five-field cron expression");
  await expect(expression).toHaveValue(saved.schedule_value);
  const help = `Write weekdays as names, such as mon-fri. ${explanation}`;
  await expect(expression).toHaveAccessibleDescription(help);
  await expression.fill("0 10 * * tue-sat");
  await expect(expression).toHaveAccessibleDescription(help);
});
test("graph timing shows one timer and updates dependent rows when the anchor pauses", async ({ page }) => {
  const reason = "A routine in this graph is paused or no longer eligible.";
  await setup(page, "/routines", "routines-happy", false, ({ routines: [anchor, linked, root] }) => {
    const paused = !anchor.schedule.is_enabled;
    for (const [row, role, upstream_ids] of [
      [anchor, "anchor", []], [linked, "linked", [1, 3]], [root, "linked", []],
    ] as const) {
      row.graph = {
        role, anchor_id: 1, upstream_ids,
        reason: paused ? "member_ineligible" : null, reason_label: paused ? reason : null,
      };
      if (role === "linked") {
        const id = `target${row.schedule_id}`;
        row.schedule.target_playlist_id = row.definition.target_playlist_id = id;
        row.schedule.is_enabled = true;
        row.state = paused ? "needs_attention" : "active";
        row.registration.status = paused ? "needs_attention" : "registered";
        row.registration.next_run_at = null;
      }
    }
  });
  await expect(card(page, 1)).toContainText("Starts this routine graph.");
  await expect(card(page, 1).getByText(/^Next run:/u)).toBeVisible();
  await expect(card(page, 2)).toContainText("Waits for Routine #1 and Routine #3 to succeed in the same run.");
  await expect(card(page, 3)).toContainText("Runs on the schedule of Routine #1.");
  for (const id of [2, 3]) {
    await expect(card(page, id).getByText(/^Next run:/u)).toHaveCount(0);
    await expect(card(page, id).getByText(/Every day|Every week/u)).toHaveCount(0);
  }

  await card(page, 1).getByRole("button", { name: "Pause", exact: true }).click();
  await expect(card(page, 1).locator(".sh-badge")).toHaveText("Paused");
  await expect(card(page, 2).getByText(reason, { exact: true })).toBeVisible();
  await expect(card(page, 3).getByText(reason, { exact: true })).toBeVisible();
  await expect(card(page, 2)).toContainText("Waits for Routine #1 and Routine #3 to succeed in the same run.");
});

for (const delayedTimer of [false, true]) {
  test(`an expired run review cannot start a request (${delayedTimer ? "delayed timer" : "open panel"})`, async ({ page }) => {
    const browserNow = Date.now() + (delayedTimer ? -1 : 1) * 900_000;
    await page.clock.install({ time: new Date(browserNow) });
    const state = await setup(page);
    const open = card(page, 1).getByRole("button", { name: "Run now", exact: true });
    const confirm = page.getByRole("button", { name: "Run reviewed routine" });
    await open.click();
    await expect(confirm).toBeEnabled();
    if (delayedTimer) {
      // Sleeping tabs can resume before the timeout callback runs.
      const beforeClick = await page.evaluate(() => Date.now());
      await page.clock.setSystemTime(new Date(beforeClick + 601_000));
      await confirm.click();
    } else {
      await page.clock.fastForward(601_000);
    }
    await expect(page.getByRole("status").filter({ hasText: "This review expired." })).toBeVisible();
    await expect(confirm).toBeDisabled();
    expect(state.calls.filter((call) => call.path.endsWith("/run"))).toHaveLength(0);
    await page.getByRole("button", { name: "Close", exact: true }).click();
    await open.click();
    await expect(confirm).toBeEnabled();
    expect(state.calls.filter((call) => call.path.endsWith("/run-context"))).toHaveLength(2);
  });
}

test("a batch rebuild discloses the date impact before a single reviewed run", async ({ page }) => {
  const state = await setup(page);
  const fixture = createRoutinesFixtures("routines-happy");
  await page.route("**/api/schedules/1/run-context", async (route) => {
    const headers = route.request().headers();
    expect(headers["x-run-review-version"]).toBe("2");
    const response = await fixture("/api/schedules/1/run-context", "GET", { headers });
    const body = await response!.json();
    Object.assign(body.context.run_once, {
      track_count: 101, order_method: "replace", move_count: null,
      date_warning: "Spotify will reset Date Added when raccoon.fm replaces these tracks in batches. Undo and snapshots cannot restore those dates.",
    });
    await route.fulfill({ json: body });
  });
  await card(page, 1).getByRole("button", { name: "Run now", exact: true }).click();
  const region = page.getByRole("region", { name: "One-time run" });
  await expect(region).toContainText("Rebuild 101 tracks");
  await expect(region).toContainText("Spotify will reset Date Added");
  await expect(region).toContainText("Schedule stays enabled");
  await expect(region).not.toContainText("Already in order");
  expect(state.calls.filter((call) => call.path.endsWith("/run"))).toHaveLength(0);
  await page.getByRole("button", { name: "Rebuild and reorder" }).click();
  await expect.poll(() => state.calls.filter((call) => call.path.endsWith("/run")).length).toBe(1);
});

test("a dated duplicate move explains its recovery limit before any decision", async ({ page }) => {
  const state = await setup(page);
  const fixture = createRoutinesFixtures("routines-happy");
  await page.route("**/api/schedules/1/run-context", async (route) => {
    const response = await fixture("/api/schedules/1/run-context", "GET", {
      headers: route.request().headers(),
    });
    const body = await response!.json();
    Object.assign(body.context.run_once, {
      occurrence_only: true, track_count: 3, move_count: 2, pinned_positions: [2], position_mapping: [3, 2, 1],
    });
    await route.fulfill({ json: body });
  });
  await card(page, 1).getByRole("button", { name: "Run now", exact: true }).click();
  const region = page.getByRole("region", { name: "One-time run" });
  await expect(region).toContainText("2 moves across 3 tracks");
  await expect(region).toContainText("Keep pinned position 2");
  await region.getByText("Proposed order by original position").click();
  await expect(region.getByText("3, 2, 1", { exact: true })).toBeVisible();
  await expect(region).toContainText("Undo and snapshots can’t restore the original add dates");
  await page.keyboard.press("Escape");
  await expect(region).toHaveCount(0);
  expect(state.calls.filter((call) => call.path.endsWith("/run"))).toHaveLength(0);
});

test("run reviews first, submits once, keeps observing after close and leaves Pause available", async ({
  page,
}) => {
  const state = await setup(page);
  await card(page, 1)
    .getByRole("button", { name: "Run now", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Run routine #1", exact: true }),
  ).toBeFocused();
  const panel = page.locator(".sh-task-panel:visible");
  const review = panel.getByRole("region", { name: "One-time run" });
  await expect(review).toContainText("Schedule stays enabled");
  await expect(review).toContainText("Every day · UTC");
  await expect(review).toContainText("Review expires");
  expect(state.calls.filter((call) => call.path.endsWith("/run"))).toHaveLength(0);
  await panel
    .getByRole("button", { name: "Run reviewed routine", exact: true })
    .dblclick();
  await expect(
    panel.getByRole("heading", { name: /Operation #1001/ }),
  ).toBeVisible();
  await panel.getByRole("button", { name: "Close", exact: true }).click();
  await expect(
    card(page, 1).getByRole("button", { name: "Run now", exact: true }),
  ).toBeDisabled();
  await expect(
    card(page, 1).getByRole("button", { name: "Pause", exact: true }),
  ).toBeEnabled();
  await expect(card(page, 1)).toContainText("succeeded", { timeout: 7000 });
  expect(
    state.calls.filter(
      (value) => value.method === "POST" && value.path.endsWith("/run"),
    ),
  ).toHaveLength(1);
  await card(page, 1)
    .getByRole("button", { name: "Run now", exact: true })
    .click();
  await expect(
    page
      .locator(".sh-task-panel:visible")
      .getByRole("button", { name: "Run reviewed routine", exact: true }),
  ).toBeVisible();
});
test("exact edit preserves timing and submits reviewed normalized body rather than rebuilding it", async ({
  page,
}) => {
  const state = await setup(
    page,
    "/playlist/target1/routines/new?schedule_id=2&origin=routines",
  );
  await expect(
    page.getByRole("heading", { name: "Edit routine #2", exact: true }),
  ).toBeVisible();
  await page.getByLabel("keep first", { exact: true }).fill("4");
  await page
    .getByRole("button", { name: "Review routine", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Review future runs", exact: true }),
  ).toBeVisible();
  const reviewPanel = page.getByRole("region", { name: "Review future runs" });
  await expect(reviewPanel).toContainText("This routine stays paused.");
  await expect(reviewPanel).toContainText("Every day at 09:30 · UTC");
  await expect(reviewPanel).toContainText("Keep the first 4 unlocked songs");
  expect(
    state.calls.filter((value) => value.path.endsWith("/routines/review")),
  ).toHaveLength(1);
  await page
    .getByRole("button", { name: "Save routine", exact: true })
    .dblclick();
  await expect(
    page.getByRole("heading", { name: "Routine #2 saved", exact: true }),
  ).toBeVisible();
  await expect(page.getByText("To check a run, open Activity. We only email you if you ask.")).toBeVisible();
  await expect(page.getByRole("link", { name: "Email settings" })).toHaveAttribute("href", "/settings#activity-email");
  const body = state.calls.find((value) => value.path.endsWith("/activate"))
      ?.body as Record<string, unknown>,
    review = state.calls.find((value) => value.path.endsWith("/review"))
      ?.body as Record<string, unknown>;
  await expect(page.getByText("Paused", { exact: true })).toBeVisible();
  expect(body.schedule_id).toBe(2);
  expect(body).not.toHaveProperty("desired_enabled");
  expect(body.definition).toMatchObject({ algorithm_params: { keep_first: 4 } });
  expect(body.expected_revision).toBe("2".repeat(64));
  expect(body.request_key).toBe(review.request_key);
  expect(body.intent).toEqual({ signature: "fixture-reviewed-intent" });
  expect((body.definition as Record<string, unknown>).schedule_value).toBe(
    "30 9 * * *",
  );
  expect((review.definition as Record<string, unknown>).timing).toBeUndefined();
  expect(
    state.calls.filter((value) => value.path.endsWith("/activate")),
  ).toHaveLength(1);
});
test("a lost edit uses its receipt after reload and never submits a second edit", async ({ page }) => {
  const state = await setup(page, "/playlist/target1/routines/new?schedule_id=1&origin=routines", "routines-activation-unknown");
  await page.getByLabel("keep first", { exact: true }).fill("5");
  await page.getByRole("button", { name: "Review routine", exact: true }).click();
  await page.getByRole("button", { name: "Save routine", exact: true }).click();
  const check = page.getByRole("button", { name: "Check save status" });
  await expect(check).toBeVisible();
  page.on("dialog", dialog => dialog.accept());
  await page.reload();
  await expect(check).toBeVisible();
  await expect(page.getByRole("button", { name: "Review routine" })).toHaveCount(0);
  const activations = () => state.calls.filter(c => c.path.endsWith("/activate"));
  const key = (activations()[0]!.body as {request_key: string}).request_key;
  const receipt = "/api/playlist/target1/routines/activation-receipt?request_key=" + key;
  for (const reply of [{ status: "unresolved" },
    { status: "accepted_current", schedule_id: 2, accepted_at: "2026-12-01T12:00:00Z" }]) {
    await page.route("**" + receipt, route => route.fulfill({json: {success: true, ...reply}}), { times: 1 });
    await check.click();
    await expect(page.getByText(/This save is still unconfirmed/).first()).toBeVisible();
    await expect(check).toBeVisible();
  }
  await check.click();
  await expect(page.getByRole("heading", { name: "Routine #1 edit confirmed" })).toBeVisible();
  expect(state.calls.find(c => c.path === receipt)?.method).toBe("GET");
  expect(activations()).toHaveLength(1);
  expect(state.unexpected).toEqual([]);
});

test("saving a weekly edit changes the chosen future rule once and never starts a run", async ({ page }) => {
  const { calls, unexpected } = await setup(page, "/routines", "routines-weekly");
  const filter = page.getByLabel("Weekday", { exact: true });
  await filter.selectOption("mon");
  await expect(card(page, 1)).toHaveCount(0);
  await filter.selectOption("fri");
  await card(page, 1).getByRole("link", {name: "Edit this routine"}).click();
  await page.getByLabel("Local time").fill("10:00");
  await page.getByLabel("keep first", { exact: true }).fill("3");
  await page.getByRole("button", {name: "Review routine"}).click();
  const panel = page.getByRole("region", {name: "Review future runs"});
  await expect(panel.getByText("Every Friday at 10:00 · America/New_York")).toBeVisible();
  await panel.getByRole("button", {name: "Save routine"}).dblclick();
  await page.getByRole("link", {name: "View exact routine"}).click();
  await expect(card(page, 1)).toContainText("Every Friday at 10:00");
  await expect(card(page, 1)).toContainText("Keep the first 3 unlocked songs");
  await expect(card(page, 2)).toContainText("Paused");
  const sent = calls.filter(c => c.method !== "GET");
  expect(sent.map(c => c.path)).toEqual(["/api/playlist/target1/routines/review", "/api/playlist/target1/routines/activate"]);
  expect(sent[1]?.body).toMatchObject({ schedule_id: 1, definition: {
    schedule_value: "0 10 * * fri", timezone: "America/New_York", algorithm_params: {keep_first: 3},
  } });
  expect(unexpected).toEqual([]);
});

test("an edit changed on another device invalidates review before confirmation", async ({ page }) => {
  let reads = 0;
  const { calls } = await setup(page, "/playlist/target1/routines/new?schedule_id=2&origin=routines",
    "routines-happy", false, ({routines}) => {
      if (++reads > 1) routines[1].schedule_revision = "e".repeat(64);
    });
  await page.getByLabel("keep first", {exact: true}).fill("3");
  await page.getByRole("button", {name: "Review routine"}).click();
  await expect(page.getByRole("button", { name: "Use current routine definition" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Save routine" })).toHaveCount(0);
  expect(calls.filter(c => c.method !== "GET").map(c => c.path)).toEqual(["/api/playlist/target1/routines/review"]);
});

for (const phase of ["review", "save"]) {
  test(`a pause before ${phase} requires explicit adoption of the current settings`, async ({ page }) => {
    const { backend, calls } = await setup(page, "/playlist/target1/routines/new?schedule_id=1&origin=routines");
    const count = page.getByLabel("keep first", { exact: true });
    const review = page.getByRole("button", { name: "Review routine" });
    const save = page.getByRole("button", { name: "Save routine" });
    await count.fill("5");
    if (phase === "save") {
      await review.click();
      await expect(save).toBeVisible();
    }
    const paused = await backend("/api/routines/1/state", "PUT", {
      body: JSON.stringify({ expected_revision: "1".repeat(64), desired_enabled: false }),
    });
    expect(paused?.status).toBe(200);
    await (phase === "save" ? save : review).click();
    const reset = page.getByRole("button", { name: "Use current routine definition" });
    await expect(reset).toBeVisible();
    await expect(review).toBeDisabled();
    await expect(save).toHaveCount(0);
    await reset.click();
    await expect(count).toHaveValue("1");
    await count.fill("3");
    await review.click();
    await expect(page.getByRole("region", { name: "Review future runs" })).toContainText("This routine stays paused.");
    expect(calls.filter(c => c.path.endsWith("/review")).at(-1)?.body).toMatchObject({
      schedule_id: 1, expected_revision: "e".repeat(64),
    });
    expect(calls.filter(c => c.path.endsWith("/activate"))).toHaveLength(phase === "save" ? 1 : 0);
  });
}

for (const outcome of ["never arrived", "wrong playlist"]) {
  test(`unconfirmed edit (${outcome}) can start fresh without replaying the request`, async ({ page }) => {
    const { calls } = await setup(page, "/playlist/target1/routines/new?schedule_id=1&origin=routines");
    const count = page.getByLabel("keep first", { exact: true });
    const review = page.getByRole("button", { name: "Review routine" });
    await count.fill("5");
    await review.click();
    let attempted = "";
    await page.route("**/routines/activate", route => {
      attempted = route.request().postDataJSON().request_key;
      if (outcome === "never arrived") return route.abort();
      return route.fulfill({ json: {
        success: true, accepted: true, replayed: false, schedule_id: 1,
        accepted_at: "2026-12-01T12:00:00Z", state: "active", schedule: { id: 1, target_playlist_id: "other" },
      } });
    }, { times: 1 });
    await page.getByRole("button", { name: "Save routine" }).click();
    const restart = page.getByRole("button", { name: "Start over from saved settings" });
    await expect(restart).toHaveCount(0);
    await page.getByRole("button", { name: "Check save status" }).click();
    await expect(restart).toBeVisible();
    expect(calls.at(-1)).toMatchObject({
      path: "/api/playlist/target1/routines/activation-receipt?request_key=" + attempted, method: "GET",
    });
    await expect(page.getByText(/The earlier save could still finish/)).toBeVisible();
    await restart.click();
    await expect(count).toHaveValue("1");
    await expect(page.getByRole("button", { name: "Save routine" })).toHaveCount(0);
    await count.fill("3");
    await review.click();
    await expect(page.getByRole("region", { name: "Review future runs" })).toContainText("Keep the first 3");
    const posts = calls.filter(c => c.method !== "GET");
    expect(posts.map(c => c.path)).toEqual(Array(2).fill("/api/playlist/target1/routines/review"));
    expect(posts[1]?.body).not.toMatchObject({ request_key: attempted });
  });
}

test("an unchanged edit cannot save and any further edit invalidates the review", async ({ page }) => {
  const { calls } = await setup(page, "/playlist/target1/routines/new?schedule_id=2&origin=routines");
  const save = page.getByRole("button", { name: "Save routine" });
  await page.getByRole("button", {name: "Review routine"}).click();
  await expect(page.getByText("No changes to save.")).toBeVisible();
  await expect(save).toHaveCount(0);
  await page.getByLabel("keep first", { exact: true }).fill("2");
  await page.getByRole("button", {name: "Review routine"}).click();
  await expect(save).toBeEnabled();
  await page.getByLabel("keep first", { exact: true }).fill("3");
  await expect(save).toHaveCount(0);
  expect(calls.filter(c => c.method !== "GET").map(c => c.path)).toEqual(Array(2).fill("/api/playlist/target1/routines/review"));
});

test("setup toggles keep the checkbox and its text side by side", async ({
  page,
}) => {
  await setup(page, "/playlist/target1/setup?return_target=routines");
  const input = await page
    .getByLabel("Enable adding collected tracks", { exact: true })
    .boundingBox();
  const text = await page
    .locator("label.sh-check", { hasText: "Enable adding collected tracks" })
    .locator("span")
    .boundingBox();
  const centers = Math.abs(
    input!.y + input!.height / 2 - (text!.y + text!.height / 2),
  );
  expect(centers).toBeLessThan(12);
  const gap = text!.x - (input!.x + input!.width);
  expect(gap).toBeGreaterThanOrEqual(0);
  expect(gap).toBeLessThan(24);
});

test("setup stages changes, reviews shared impact, requires acknowledgment and saves exact reviewed changes", async ({
  page,
}) => {
  const state = await setup(
    page,
    "/playlist/target1/setup?return_target=routines",
  );
  await page
    .getByLabel("Add by search words", { exact: true })
    .fill("Instrumental evenings");
  await page
    .getByRole("button", { name: "Add search source", exact: true })
    .click();
  expect(state.calls.filter((value) => value.method !== "GET")).toHaveLength(0);
  await page
    .getByLabel("Enable adding collected tracks", { exact: true })
    .check();
  await page.getByLabel("Tracks added per run", { exact: true }).fill("4");
  await page
    .getByRole("button", { name: "Review playlist settings", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "Save playlist settings", exact: true }),
  ).toBeDisabled();
  await page
    .getByLabel("I understand these settings affect existing routines", {
      exact: true,
    })
    .check();
  await page
    .getByRole("button", { name: "Save playlist settings", exact: true })
    .dblclick();
  await expect(
    page.getByText("Playlist settings saved.", { exact: false }),
  ).toBeVisible();
  const body = state.calls.find((value) => value.method === "PUT")
    ?.body as Record<string, unknown>;
  expect(body.changes).toEqual([
    { op: "add_search_source", search_query: "Instrumental evenings" },
    { op: "set_drip", drip_enabled: true, drip_count: 4 },
  ]);
  expect(body.acknowledgment).toEqual({ signature: "fixture-settings-review" });
  expect(state.calls.filter((value) => value.method === "PUT")).toHaveLength(1);
});
test("routine draft survives setup handoff without activation or an invented return URL", async ({
  page,
}) => {
  const state = await setup(
    page,
    "/playlist/target1/routines/new?schedule_id=1&origin=routines",
  );
  await page.getByLabel("keep first", { exact: true }).fill("2");
  await page.getByLabel("Timing type").selectOption("weekly");
  await page.getByLabel("Weekday").selectOption("fri");
  await page.getByLabel("Local time").fill("10:30");
  await page
    .getByRole("button", { name: "Open playlist setup", exact: true })
    .click();
  await expect(page).toHaveURL(/\/setup\?return_target=routine$/);
  await page
    .getByRole("link", { name: "Return to routine draft", exact: true })
    .click();
  await expect(page.getByLabel("keep first", { exact: true })).toHaveValue("2");
  expect(
    state.calls.filter((value) => value.path.endsWith("/activate")),
  ).toHaveLength(0);
  const raw = await page.evaluate(() =>
    sessionStorage.getItem("shuffify:react-routine-continuation:v1"),
  );
  expect(raw).toBeNull();
  await page.getByRole("button", {name: "Review routine"}).click();
  await expect(page.getByRole("region", {name: "Review future runs"})).toContainText("Every Friday at 10:30 · UTC");
});
test("a setup draft for one routine cannot replace an explicit sibling edit", async ({ page }) => {
  const { calls } = await setup(page, "/playlist/target1/routines/new?schedule_id=1&origin=routines");
  const count = page.getByLabel("keep first", { exact: true });
  await count.fill("5");
  await page.getByRole("button", { name: "Open playlist setup" }).click();
  await expect(page.getByRole("link", { name: "Return to routine draft" })).toBeVisible();
  await page.goto("/playlist/target1/routines/new?schedule_id=2&origin=routines");
  await expect(count).toHaveValue("1");
  await count.fill("3");
  await page.getByRole("button", { name: "Review routine" }).click();
  await expect(page.getByRole("region", { name: "Review future runs" })).toContainText("This routine stays paused.");
  const posts = calls.filter(c => c.method !== "GET");
  expect(posts).toHaveLength(1);
  expect(posts[0]?.body).toMatchObject({ schedule_id: 2, expected_revision: "2".repeat(64) });
});

test("known creation remains separate from staged association and saving", async ({
  page,
}) => {
  const state = await setup(
    page,
    "/playlist/target1/setup?return_target=routines",
    "routines-setup-empty",
  );
  await page
    .getByLabel("Name a new collection playlist", { exact: true })
    .fill("A new holding room");
  await page
    .getByRole("button", {
      name: "Create collection playlist in Spotify",
      exact: true,
    })
    .dblclick();
  await expect(
    page.getByText("Created: A new holding room", { exact: true }),
  ).toBeVisible({ timeout: 7000 });
  expect(
    state.calls.filter((value) => value.path.endsWith("/spotify-playlists")),
  ).toHaveLength(1);
  expect(state.calls.filter((value) => value.method === "PUT")).toHaveLength(0);
  await expect(page.locator("#setup-collection")).toContainText(
    "Saved: Not linked",
  );
  await page
    .getByRole("button", { name: "Use created collection", exact: true })
    .click();
  await expect(
    page.getByText("1 of 20 changes staged", { exact: true }),
  ).toBeVisible();
  expect(state.calls.filter((value) => value.method === "PUT")).toHaveLength(0);
});
test("unknown creation retains uncertainty, never adopts a name match, and requires explicit next creation", async ({
  page,
}) => {
  const state = await setup(
    page,
    "/playlist/target1/setup?return_target=routines",
    "routines-creation-unknown",
  );
  await page
    .getByLabel("Name a new collection playlist", { exact: true })
    .fill("Evening collection");
  await page
    .getByRole("button", {
      name: "Create collection playlist in Spotify",
      exact: true,
    })
    .click();
  await expect(
    page.getByText(
      "Creation could not be confirmed. The earlier request may have created a playlist.",
      { exact: false },
    ),
  ).toBeVisible({ timeout: 7000 });
  await page
    .getByRole("button", { name: "Refresh my playlists", exact: true })
    .click();
  await expect(
    page.getByText("No unsaved settings.", { exact: true }),
  ).toBeVisible();
  expect(
    state.calls.filter((value) => value.path.endsWith("/spotify-playlists")),
  ).toHaveLength(1);
  await page
    .getByLabel("Your playlists for collection", { exact: true })
    .selectOption("choose2");
  await page
    .getByRole("button", { name: "Use existing collection", exact: true })
    .click();
  await expect(
    page.getByText("Link collection · choose2", { exact: false }),
  ).toBeVisible();
  expect(
    state.calls.filter((value) => value.path.endsWith("/spotify-playlists")),
  ).toHaveLength(1);
});
test("dirty navigation is guarded and invalid deep links make no context calls", async ({
  page,
}) => {
  let state = await setup(
    page,
    "/playlist/target1/routines/new?schedule_id=1&origin=routines",
  );
  await page.getByLabel("keep first", { exact: true }).fill("3");
  await page
    .getByRole("link", { name: "Back to routines", exact: true })
    .click();
  await expect(
    page.getByRole("dialog", { name: "Leave this page?" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Stay", exact: true }).click();
  await expect(page.getByLabel("keep first", { exact: true })).toHaveValue("3");
  await page.goto(
    "/playlist/target1/routines/new?schedule_id=%EF%BC%91&origin=routines",
  );
  await expect(
    page.getByRole("heading", { name: "This routine link is unavailable" }),
  ).toBeVisible();
  expect(
    state.calls.filter((value) => value.path.includes("schedule_id=%EF")),
  ).toHaveLength(0);
});
test("360/1440 layout, controls, focus, CSP and bundled assets meet shared shell contract", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(message.text());
  });
  const state = await setup(page);
  await expect(
    page.getByRole("heading", { name: "Routines", exact: true }),
  ).toBeFocused();
  for (const control of await page
    .locator("main button,main select,main a")
    .all()) {
    const box = await control.boundingBox();
    if (box) {
      expect(box.height).toBeGreaterThanOrEqual(44);
      expect(box.width).toBeGreaterThanOrEqual(44);
    }
  }
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth > innerWidth,
    ),
  ).toBe(false);
  expect(await page.locator("[style],style,script:not([src])").count()).toBe(0);
  expect(errors).toEqual([]);
  expect(state.unexpected).toEqual([]);
});

test("Activity History deep link opens the exact routine and preserves observed origin", async ({
  page,
}) => {
  const state = await setup(page, "/routines?routine_id=2&view=history");
  await expect(page.locator("#routine-2-title")).toBeFocused();
  await expect(card(page, 2).getByText("Run #1 · success")).toBeVisible();
  expect(
    state.calls
      .filter((call) => call.path.endsWith("/history"))
      .every((call) => call.path === "/api/schedules/2/history"),
  ).toBe(true);
});
for (const reopen of [false, true]) {
  test(`unconfirmed run has no automatic replay and Check retains key, body and ID after expiry (${reopen ? "reopen" : "in place"})`, async ({ page }) => {
    await page.clock.install();
    const state = await setup(page, "/routines", "routines-happy", true);
    await card(page, 1)
      .getByRole("button", { name: "Run now", exact: true })
      .click();
    const panel = page.locator(".sh-task-panel:visible");
    await panel
      .getByRole("button", { name: "Run reviewed routine", exact: true })
      .click();
    await expect(
      panel.getByRole("button", {
        name: "Check the same run request",
        exact: true,
      }),
    ).toBeVisible();
    await page.clock.fastForward(601_000);
    await expect(panel.getByRole("button", { name: "Check the same run request" })).toBeEnabled();
    expect(
      state.calls.filter(
        (call) => call.method === "POST" && call.path.endsWith("/run"),
      ),
    ).toHaveLength(1);
    if (reopen) {
      await panel.getByRole("button", { name: "Close", exact: true }).click();
      await expect(card(page, 1).getByRole("button", { name: "Delete routine", exact: true })).toBeDisabled();
      await card(page, 1).getByRole("button", { name: "Check run request", exact: true }).click();
    }
    await panel
      .getByRole("button", { name: "Check the same run request", exact: true })
      .click();
    await expect(
      panel.getByRole("heading", { name: /Operation #1001/ }),
    ).toBeVisible();
    const posts = state.calls.filter(
      (call) => call.method === "POST" && call.path.endsWith("/run"),
    );
    expect(posts).toHaveLength(2);
    expect(posts[0]?.key).toBe(posts[1]?.key);
    expect(posts[0]?.body).toEqual(posts[1]?.body);
  });
}
test("unknown creation retries only its immutable original body and key", async ({
  page,
}) => {
  const state = await setup(
    page,
    "/playlist/target1/setup?return_target=routines",
    "routines-creation-admission-unknown",
  );
  await page
    .getByLabel("Name a new collection playlist", { exact: true })
    .fill("The holding room");
  await page
    .getByRole("button", {
      name: "Create collection playlist in Spotify",
      exact: true,
    })
    .click();
  await page
    .getByLabel("Name a new collection playlist", { exact: true })
    .fill("An unrelated edited name");
  await page
    .getByRole("button", {
      name: "Retry this exact creation request",
      exact: true,
    })
    .click();
  await expect(
    page
      .getByText("Creation could not be confirmed.", { exact: false })
      .first(),
  ).toBeVisible({ timeout: 7000 });
  const posts = state.calls.filter((call) =>
    call.path.endsWith("/spotify-playlists"),
  );
  expect(posts).toHaveLength(2);
  expect(posts[0]?.key).toBe(posts[1]?.key);
  expect(posts[1]?.body).toEqual(posts[0]?.body);
  expect(posts[1]?.body).toEqual({
    purpose: "collection",
    name: "The holding room",
  });
  expect(
    state.calls.filter((call) => call.path.endsWith("/spotify-playlists")),
  ).toHaveLength(2);
});

for (const [scenario, state, label] of [
  ["routines-partial", "failed", "Collect — Completed"],
  ["routines-attention", "needs attention", "Rotate — Restoration verified"],
] as const)
  test(`the ${scenario} run displays its authoritative terminal facts without replay`, async ({
    page,
  }) => {
    const calls = await setup(page, "/routines", scenario);
    await card(page, 1)
      .getByRole("button", { name: "Run now", exact: true })
      .click();
    const panel = page.locator(".sh-task-panel:visible");
    await panel
      .getByRole("button", { name: "Run reviewed routine", exact: true })
      .click();
    await expect(
      panel.getByRole("heading", { name: `Operation #1001 · ${state}` }),
    ).toBeVisible({ timeout: 7000 });
    await expect(panel.getByText(label, { exact: true })).toBeVisible();
    expect(
      calls.calls.filter(
        (call) => call.method === "POST" && call.path.endsWith("/run"),
      ),
    ).toHaveLength(1);
  });

test("known unlinked creation is named before leaving even after its staged link is undone", async ({ page }) => {
  const state = await setup(page, "/playlist/target1/setup?return_target=routines", "routines-setup-empty");
  await page.getByLabel("Name a new collection playlist", { exact: true }).fill("A new holding room");
  await page.getByRole("button", { name: "Create collection playlist in Spotify", exact: true }).click();
  await expect(page.getByText("Created: A new holding room", { exact: true })).toBeVisible({ timeout: 7000 });
  await page.getByRole("link", { name: "Back to routines", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Leave this page?", exact: true });
  await expect(dialog).toContainText("A new holding room stays in your Spotify library.");
  await dialog.getByRole("button", { name: "Stay", exact: true }).click();
  await page.getByRole("button", { name: "Use created collection", exact: true }).click();
  await page.getByRole("button", { name: "Undo Link collection", exact: true }).click();
  await expect(page.getByText("0 of 20 changes staged", { exact: true })).toBeVisible();
  await page.getByRole("link", { name: "Back to routines", exact: true }).click();
  await expect(dialog).toContainText("A new holding room stays in your Spotify library.");
  await dialog.getByRole("button", { name: "Stay", exact: true }).click();
  expect(state.calls.filter((value) => value.path.endsWith("/spotify-playlists"))).toHaveLength(1);
  expect(state.calls.filter((value) => value.method === "PUT")).toHaveLength(0);
  await page.getByRole("button", { name: "Use created collection", exact: true }).click();
  await page.getByRole("button", { name: "Review playlist settings", exact: true }).click();
  await page.getByLabel("I understand these settings affect existing routines", { exact: true }).check();
  await page.getByRole("button", { name: "Save playlist settings", exact: true }).click();
  await expect(page.getByText(/Playlist settings saved\./).first()).toBeVisible();
  await page.getByRole("link", { name: "Back to routines", exact: true }).click();
  await expect(page).toHaveURL("/routines");
  await expect(dialog).not.toBeVisible();
});

test("unknown manual run asks before leaving and retains the exact original check after returning", async ({ page }) => {
  const state = await setup(page, "/routines", "routines-happy", true);
  await card(page, 1).getByRole("button", {name: "Run now", exact: true}).click();
  const panel = page.locator(".sh-task-panel:visible");
  await panel.getByRole("button", {name: "Run reviewed routine", exact: true}).click();
  await expect(panel.getByRole("button", {name: "Check the same run request", exact: true})).toBeVisible();
  await panel.getByRole("button", {name: "Close", exact: true}).click();
  await page.getByRole("link", {name: "Create routine", exact: true}).click();
  const leave = page.getByRole("dialog", {name: "Leave this page?", exact: true});
  await expect(leave).toContainText("unconfirmed");
  await leave.getByRole("button", {name: "Stay", exact: true}).click();
  await expect(page).toHaveURL("/routines");
  await page.getByRole("link", {name: "Create routine", exact: true}).click();
  await leave.getByRole("button", {name: "Leave page", exact: true}).click();
  await expect(page).toHaveURL(/\/routines\/new\?origin=routines$/);
  await page.goBack();
  await card(page, 1).getByRole("button", {name: "Check run request", exact: true}).click();
  expect(state.calls.filter((call) => call.method === "POST" && call.path.endsWith("/run"))).toHaveLength(1);
  await panel.getByRole("button", {name: "Check the same run request", exact: true}).click();
  await expect(panel.getByRole("heading", {name: /Operation #1001/})).toBeVisible();
  const posts = state.calls.filter((call) => call.method === "POST" && call.path.endsWith("/run"));
  expect(posts).toHaveLength(2);
  expect(posts[1]?.key).toBe(posts[0]?.key);
  expect(posts[1]?.body).toEqual(posts[0]?.body);
});

const path = "/api/playlist/target1/setup";
const adding = "Enable adding collected tracks";
const archiving = "Automatically archive removed tracks";
async function open(page: Page, linked = false) {
  const backend = createRoutinesFixtures("routines-happy");
  const context = structuredClone(seed.setup);
  if (linked) {
    context.collection = { ...context.collection, drip_enabled: true, drip_count: 7 };
    context.archive = { ...context.archive, auto_archive_on_remove: false };
  }
  const initial = {
    ...context,
    collection: linked ? context.collection : null,
    archive: linked ? context.archive : null,
  };
  const calls: { path: string; method: string; body: Record<string, unknown> | null }[] = [];
  let saved = false;
  await page.route("**/api/**", async (route) => {
    const req = route.request(), url = new URL(req.url()), method = req.method();
    const target = url.pathname + url.search;
    const body = req.postData() ? JSON.parse(req.postData()!) : null;
    calls.push({ path: target, method, body });
    if (url.pathname === "/api/session") return route.fulfill({ json: session });
    if (url.pathname === path + "/context" && !saved)
      return route.fulfill({ json: { success: true, context: initial, return_target: "routines" } });
    const response = await backend(target, method, {
      headers: req.headers(),
      ...(req.postData() ? { body: req.postData()! } : {}),
    });
    expect(response, "Every request has an explicit HTTP fixture").not.toBeNull();
    if (url.pathname === path + "/settings" && method === "PUT") saved = true;
    await route.fulfill({ status: response!.status, body: await response!.text(), headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } });
  });
  await page.goto("/playlist/target1/setup?return_target=routines");
  await expect(page.getByRole("heading", { name: "Playlist setup · Evening collection", exact: true })).toBeVisible();
  return { calls, initial };
}
async function choose(page: Page, purpose: "collection" | "archive", id: string) {
  await page.getByRole("button", { name: `Refresh my playlists for ${purpose}`, exact: true }).click();
  await page.getByLabel(`Your playlists for ${purpose}`, { exact: true }).selectOption(id);
  await page.getByRole("button", { name: `Use existing ${purpose}`, exact: true }).click();
}
test("fresh staged collection and archive configure defaults in one acknowledged save and retain them on reopen", async ({ page }, info) => {
  const { calls, initial } = await open(page);
  await expect(page.getByLabel(adding, { exact: true })).toHaveCount(0);
  await expect(page.getByLabel(archiving, { exact: true })).toHaveCount(0);
  await choose(page, "collection", "choose1");
  await expect(page.locator("#setup-collection")).toContainText("Saved: Not linked");
  await expect(page.getByLabel(adding, { exact: true })).not.toBeChecked();
  await expect(page.getByLabel("Tracks added per run", { exact: true })).toHaveValue("3");
  await page.getByLabel(adding, { exact: true }).check();
  await page.getByLabel("Tracks added per run", { exact: true }).fill("4");
  await choose(page, "archive", "choose2");
  await expect(page.locator("#setup-archive")).toContainText("Saved: Not linked");
  await expect(page.getByLabel(archiving, { exact: true })).toBeChecked();
  await page.getByLabel(archiving, { exact: true }).uncheck();
  expect(initial.collection).toBeNull();
  expect(initial.archive).toBeNull();
  expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  const changes = [
    { op: "link_collection", playlist_id: "choose1" },
    { op: "set_drip", drip_enabled: true, drip_count: 4 },
    { op: "pair_archive", playlist_id: "choose2" },
    { op: "set_auto_archive", value: false },
  ];
  await expect(page.getByText("4 of 20 changes staged", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Review playlist settings", exact: true }).click();
  expect(calls.find((call) => call.path === path + "/impact")?.body?.changes).toEqual(changes);
  const save = page.getByRole("button", { name: "Save playlist settings", exact: true });
  await expect(save).toBeDisabled();
  await page.getByLabel("I understand these settings affect existing routines", { exact: true }).check();
  await save.click();
  await expect(page.getByText("0 of 20 changes staged", { exact: true })).toBeVisible();
  const writes = calls.filter((call) => call.method === "PUT");
  expect(writes).toHaveLength(1);
  expect(writes[0]?.path).toBe(path + "/settings");
  expect(writes[0]?.body).toEqual({
    configuration_revision: initial.configuration_revision,
    changes,
    section_digests: initial.section_digests,
    acknowledgment: { signature: "fixture-settings-review" },
  });
  await info.attach("reviewed-settings-body", {
    body: JSON.stringify(writes[0]?.body),
    contentType: "application/json",
  });
  await page.reload();
  await expect(page.getByLabel(adding, { exact: true })).toBeChecked();
  await expect(page.getByLabel("Tracks added per run", { exact: true })).toHaveValue("4");
  await expect(page.getByLabel(archiving, { exact: true })).not.toBeChecked();
  expect(calls.filter((call) => call.method === "PUT")).toHaveLength(1);
});
test("replacement keeps saved settings while staged unlink hides controls and undo restores them without a write", async ({ page }) => {
  const { calls } = await open(page, true);
  await choose(page, "collection", "choose1");
  await choose(page, "archive", "choose2");
  await expect(page.getByLabel(adding, { exact: true })).toBeChecked();
  await expect(page.getByLabel("Tracks added per run", { exact: true })).toHaveValue("7");
  await expect(page.getByLabel(archiving, { exact: true })).not.toBeChecked();
  await page.getByRole("button", { name: "Unlink collection", exact: true }).click();
  await expect(page.getByLabel(adding, { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("Tracks added per run", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Undo Unlink collection", exact: true }).click();
  await expect(page.getByLabel(adding, { exact: true })).toBeChecked();
  await expect(page.getByLabel("Tracks added per run", { exact: true })).toHaveValue("7");
  await page.getByRole("button", { name: "Unlink archive", exact: true }).click();
  await expect(page.getByLabel(archiving, { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Undo Unpair archive", exact: true }).click();
  await expect(page.getByLabel(archiving, { exact: true })).not.toBeChecked();
  expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
});

test("deleting a linked routine lets the others go on, or deletes all of them", async ({ page }) => {
  let gone: number[] = [], broken = false, refuse = true;
  const sent: { path: string; body: any }[] = [];
  const { unexpected } = await setup(page, "/routines", "routines-happy", false, (body) => {
    const [seed] = body.routines;
    body.routines = (["raid", "raid_and_drip", "shuffle"] as const).map((job, index) => {
      const id = 12 + index, row = structuredClone(seed);
      row.schedule_id = row.schedule.id = id;
      row.schedule.job_type = row.definition.job_type = job;
      row.timing.text = "Every day at 4:00 AM";
      row.timing.effective_timezone = "America/New_York";
      delete row.starter_progress;
      row.graph = {
        role: index || broken ? "linked" : "anchor", anchor_id: 12, upstream_ids: index ? [id - 1] : [], position: index + 1,
        reason: broken ? "member_removed" : null, reason_label: broken ? "A routine in this graph was deleted." : null,
        others: "continue",
        ...(broken ? {
          close_intent: { version: 1, issued_at: 1, signature: "c".repeat(64) },
          does: job === "shuffle" ? ["Shuffle the playlist"] : ["Collect up to 5 tracks from src1", "Add up to 3 tracks from New finds"],
        } : {}),
      };
      return row;
    }).filter((row) => !gone.includes(row.schedule_id));
  });
  await page.route(/\/api\/schedules\/\d+(?:\/close-links)?$/u, (route) => {
    const path = new URL(route.request().url()).pathname, body = route.request().postDataJSON();
    sent.push({ path, body });
    if (refuse) {
      refuse = false;
      return route.fulfill({ status: 409, json: {
        success: false, category: "error", error_code: "linked_run_under_way", retryable: true,
        message: "These routines are running right now. Try again when they are done. You can follow the run in Activity.",
      } });
    }
    const id = Number(path.split("/")[3]);
    if (path.endsWith("/close-links")) broken = false;
    else gone = body.linked === "delete_all" ? [12, 13, 14] : [...gone, id];
    return route.fulfill({ json: { success: true, message: "Done.", schedule_id: id, deleted: true } });
  });
  const dialog = page.getByRole("dialog"), others = dialog.getByRole("radio", { name: "The others go on without it" });
  await card(page, 12).getByRole("button", { name: "Delete routine", exact: true }).click();
  await expect(others).toBeChecked();
  await expect(others).toHaveAccessibleDescription(
    "Every day at 4:00 AM · America/New_York: Collect and add (#13), then Shuffle (#14).");
  await expect(dialog.getByRole("button", { name: "Cancel", exact: true })).toBeFocused();
  expect(await dialog.evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
  await dialog.getByRole("button", { name: "Delete routine", exact: true }).click();
  await expect(page.getByRole("link", { name: "Open Activity", exact: true })).toHaveAttribute("href", "/activity");
  await expect(card(page, 12)).toBeVisible();

  await card(page, 12).getByRole("button", { name: "Delete routine", exact: true }).click();
  await dialog.getByRole("button", { name: "Delete routine", exact: true }).click();
  await expect(card(page, 12)).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Open Activity", exact: true })).toHaveCount(0);

  broken = true;
  await page.getByRole("button", { name: "Reload routines", exact: true }).click();
  await card(page, 13).getByRole("button", { name: "Let them go on", exact: true }).click();
  await expect(dialog.getByRole("listitem")).toHaveText([
    "Collect and add (#13) Collect up to 5 tracks from src1 Add up to 3 tracks from New finds", "Shuffle (#14) Shuffle the playlist",
  ]);
  await expect(dialog).toHaveAccessibleDescription(/go on as they are now, one after the other.*Shuffle the playlist$/);
  expect(await dialog.evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
  await dialog.getByRole("button", { name: "Let them go on", exact: true }).click();
  await expect(page.getByRole("button", { name: "Let them go on", exact: true })).toHaveCount(0);

  await card(page, 14).getByRole("button", { name: "Delete routine", exact: true }).click();
  // The arrow keys and the label change the choice, and the button says what it does.
  await others.press("ArrowDown");
  await expect(dialog.getByRole("radio", { name: "Delete all of them" })).toBeChecked();
  await dialog.getByRole("button", { name: "Delete all 2 routines", exact: true }).click();
  await expect(page.locator(".sh-routine-card")).toHaveCount(0);
  expect(sent.map(({ path, body }) => [path, body.linked])).toEqual([
    ["/api/schedules/12", "continue"], ["/api/schedules/12", "continue"],
    ["/api/schedules/13/close-links", undefined], ["/api/schedules/14", "delete_all"],
  ]);
  expect(unexpected).toEqual([]);
});

test("latest and history distinguish attention, failure, a recorded rollback and a skipped run", async ({ page }) => {
  await setup(page, "/routines", "routines-happy", false, ({ routines: [, row] }) => {
    row.timing.effective_timezone = "America/Los_Angeles";
  });
  const history = ["needs_attention", "failed", "rolled_back", "skipped"].map((outcome, index) => ({
    id: 74 - index, status: index === 3 ? "skipped" : "failed", outcome,
    started_at: index === 3 ? null : `2026-12-${25 - index}T09:00:00+00:00`,
    result_detail: { detail_status: "unavailable", version: null, steps: null },
  }));
  await page.route("**/api/schedules/latest-results", (route) =>
    route.fulfill({ json: { success: true, results: { 1: null, 2: history[0] } } }));
  await page.route("**/api/schedules/2/history", (route) =>
    route.fulfill({ json: { success: true, history } }));
  await page.reload();
  const routine = card(page, 2);
  await expect(routine).toContainText("Last run: needs attention · Dec 25, 2026, 1:00 AM PST");
  await routine.getByRole("button", { name: "History", exact: true }).click();
  await expect(routine.locator(".sh-routine-history-row h3")).toHaveText([
    "Run #74 · needs attention · Dec 25, 2026, 1:00 AM PST", "Run #73 · failed · Dec 24, 2026, 1:00 AM PST",
    "Run #72 · rollback recorded · Dec 23, 2026, 1:00 AM PST", "Run #71 · skipped",
  ]);
});

test("reload reads the last results again and does not keep an old one that it cannot renew", async ({ page }) => {
  await setup(page);
  const routine = card(page, 2);
  const reload = page.getByRole("button", { name: "Reload routines", exact: true });
  const answer = (results: unknown) => page.route("**/api/schedules/latest-results", (route) =>
    results ? route.fulfill({ json: { success: true, results } }) : route.abort());
  await answer({ 1: null, 2: { id: 80, status: "failed", outcome: "failed", started_at: null } });
  await reload.click();
  await expect(routine).toContainText("Last run: failed");
  await answer({ 1: null, 2: { id: 81, status: "success", outcome: "succeeded", started_at: null } });
  await reload.click();
  await expect(routine).toContainText("Last run: success");
  await answer(null);
  await reload.click();
  await expect(routine).toContainText("Latest result unavailable.");
});

test("the newest run that waits for a held playlist leads to the page where that is decided", async ({ page }) => {
  await setup(page);
  const reason = "An earlier operation on this playlist needs review.";
  const run = (id: number, more = {}) => ({
    id, status: "skipped", operation_available: false, triggered_by: "scheduler", ...more,
    result_detail: { detail_status: "unavailable", version: null, steps: null },
    scheduled_skip: { scheduled_for: "2026-11-24T13:00:00+00:00", reason },
  });
  await page.route("**/api/schedules/2/history", (route) => route.fulfill({
    json: { success: true, history: [run(17, { held_playlist_id: "arc1" }), run(16)] },
  }));
  await page.goto("/routines?routine_id=2&view=history");
  const rows = card(page, 2).locator(".sh-routine-history-row");
  await expect(rows.first()).toContainText(reason);
  await expect(rows.getByRole("link", { name: "Review playlist hold", exact: true })).toHaveCount(1);
  await expect(rows.first().getByRole("link", { name: "Review playlist hold", exact: true }))
    .toHaveAttribute("href", "/workshop#hold-playlist=arc1");
});

test("history shows the reason and original time of a skipped fire", async ({ page }) => {
  await setup(page);
  const scheduled = "2026-11-24T13:00:00+00:00";
  const reason = "Another operation was using this playlist until the retry window ended.";
  await page.route("**/api/schedules/2/history", (route) =>
    route.fulfill({ json: { success: true, history: [{
      id: 17, status: "skipped", operation_available: false, triggered_by: "scheduler",
      result_detail: { detail_status: "unavailable", version: null, steps: null },
      scheduled_skip: { scheduled_for: scheduled, reason },
    }, {
      id: 16, status: "skipped", operation_available: false,
      result_detail: { detail_status: "unavailable", version: null, steps: null },
    }, {
      id: 15, status: "success", operation_available: true, triggered_by: "manual",
      result_detail: { detail_status: "unavailable", version: null, steps: null },
    }, {
      id: 14, status: "success", operation_available: false,
      result_detail: { detail_status: "unavailable", version: null, steps: null },
    }, {
      id: 13, status: "success",
      result_detail: { detail_status: "unavailable", version: null, steps: null },
    }, {
      id: 12, status: "skipped",
      result_detail: { detail_status: "unavailable", version: null, steps: null },
    }] } }),
  );
  await card(page, 2).getByRole("button", { name: "History", exact: true }).click();
  const rows = card(page, 2).locator(".sh-routine-history-row");
  await expect(rows).toHaveCount(6);
  await expect(rows.first()).toContainText(reason);
  await expect(rows.first().locator("time")).toHaveAttribute("datetime", scheduled);
  await expect(rows.getByRole("button", { name: /^View operation #/ })).toHaveText([
    "View operation #15", "View operation #13",
  ]);
});

test("restored Edit reviews a new target for the same routine and leaves Resume explicit", async ({ page }) => {
  const { calls, unexpected } = await setup(page, "/routines", "routines-restored");
  const restored = card(page, 2);
  await expect(restored.getByRole("heading")).toHaveText("No playlist selected");
  await expect(restored.getByRole("button", { name: "Resume", exact: true })).toBeDisabled();
  await expect(card(page, 1).getByRole("link", { name: "Edit this routine" })).toHaveAttribute(
    "href", "/playlist/target1/routines/new?schedule_id=1&origin=routines",
  );

  await restored.getByRole("button", { name: "Edit this routine" }).click();
  const picker = page.getByRole("region", { name: "Choose a playlist for routine #2" });
  await expect(picker).toBeVisible();
  await picker.getByLabel("Playlist", { exact: true }).selectOption("target1");
  await page.getByRole("button", { name: "Review playlist" }).click();
  await expect(page.getByText("Save Evening collection for routine #2. The routine will stay paused.")).toBeVisible();
  expect(calls.filter((call) => call.method === "POST").map((call) => call.path)).toEqual([
    "/api/playlist/target1/routines/review",
  ]);

  await page.getByRole("button", { name: "Save playlist" }).click();
  await expect(page.getByText("Playlist saved. The routine is paused.")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(restored.locator(".sh-badge")).toHaveText("Paused");
  await expect(page.locator(".sh-routine-card")).toHaveCount(3);
  await expect(restored.getByRole("link", { name: "Edit this routine" })).toHaveAttribute(
    "href", "/playlist/target1/routines/new?schedule_id=2&origin=routines",
  );
  const save = calls.find((call) => call.path.endsWith("/routines/activate"));
  expect(save?.body).toMatchObject({ schedule_id: 2, rebind_target: true, create_another: false });
  expect(save?.body).not.toHaveProperty("desired_enabled");
  expect(calls.filter((call) => call.method === "PUT")).toHaveLength(0);
  await restored.getByRole("button", { name: "Resume", exact: true }).click();
  await expect(restored.locator(".sh-badge")).toHaveText("Active");
  expect(calls.find((call) => call.method === "PUT")).toMatchObject({
    path: "/api/routines/2/state", body: { desired_enabled: true },
  });
  expect(unexpected).toEqual([]);
});

test("workspace-paused routine shows its saved enable and hides the next run", async ({ page }) => {
  await setup(page, "/routines", "routines-happy", false, ({ routines }) => {
    routines[0].state = "workspace_paused";
    routines[0].registration.status = "workspace_paused";
    routines[0].registration.next_run_at = null;
  });
  await page.getByLabel("State", { exact: true }).selectOption("workspace_paused");
  await expect(page.locator(".sh-routine-card")).toHaveCount(1);
  await expect(card(page, 1).locator(".sh-badge")).toHaveText("Workspace paused");
  await expect(card(page, 1)).toContainText("Enabled for when the workspace resumes.");
  await expect(card(page, 1).getByText(/^Next run:/)).toHaveCount(0);
  await expect(card(page, 1).getByRole("button", { name: "Pause", exact: true })).toBeEnabled();
});

test("the first offer enrolls before click, and lost activation reconciles by the exact key after reload", async ({
  page,
}) => {
  const state = await setup(page, "/routines", "starter-activation-unknown");
  const offer = page.getByRole("link", { name: "Schedule your first shuffle" });
  await expect(page.getByText("0 of 0 routines shown", { exact: true })).toBeVisible();
  await expect(page.getByLabel("State", { exact: true })).toHaveCount(0);
  await expect(offer).toBeInViewport({ ratio: 1 });
  await expect.poll(() => state.calls.filter((call) => call.path === "/api/routines/starter/visit").length).toBe(1);
  await offer.click();
  await page.getByRole("region", { name: "Choose a playlist" })
    .getByLabel("Playlist", { exact: true }).selectOption("target1");
  await expect(page.getByText("Hold the Line", { exact: true })).toHaveCount(2);
  await page.getByRole("button", { name: /^(review|review schedule|review activation)$/i }).click();
  const beforeActivation = state.calls.filter((call) => call.path.endsWith("/activate") || call.path.endsWith("/run"));
  expect(beforeActivation).toEqual([]);
  await page.getByRole("button", { name: /^activate/i }).click();
  const check = page.getByRole("button", { name: /^check activation/i });
  await expect(check).toBeVisible();
  const submissions = () => state.calls.filter((call) => call.path.endsWith("/activate"));
  const original = submissions()[0]?.body as { request_key: string; starter_policy_version: number };
  expect(original.starter_policy_version).toBe(1);
  await page.reload();
  await expect.poll(() => state.calls.some((call) =>
    call.path.endsWith(`/activation-receipt?request_key=${encodeURIComponent(original.request_key)}`)
  )).toBe(true);
  await expect(page.getByRole("link", { name: /view.*routine/i })).toBeVisible();
  expect(submissions()).toHaveLength(1);
  expect(state.calls.filter((call) => call.path.endsWith("/run"))).toHaveLength(0);
  expect(state.unexpected).toEqual([]);
});

for (const status of [200, 401]) {
  test(`leaving starter setup discards a late scoped session response (${status})`, async ({ page }) => {
    await setup(page, "/routines", "starter-journey");
    let finishRead!: () => void;
    let observeRead!: () => void;
    const started = new Promise<void>((resolve) => { observeRead = resolve; });
    const release = new Promise<void>((resolve) => { finishRead = resolve; });
    const failures: string[] = [];
    page.on("requestfailed", (request) => failures.push(request.url()));
    await page.route("**/api/routines/starter/session", async (route) => {
      observeRead();
      await release;
      if (status === 200) return route.fallback();
      await route.fulfill({
        status,
        json: { success: false, category: "error", error_code: "unauthorized", message: "The session ended." },
      });
    });
    await page.getByRole("link", { name: "Schedule your first shuffle" }).click();
    await started;

    let finishDestination!: () => void;
    let observeDestination!: () => void;
    const startedDestination = new Promise<void>((resolve) => { observeDestination = resolve; });
    const releaseDestination = new Promise<void>((resolve) => { finishDestination = resolve; });
    let destinationReads = 0;
    await page.route("**/api/session", async (route) => {
      destinationReads += 1;
      observeDestination();
      await releaseDestination;
      await route.fallback();
    });

    const completed = page.waitForResponse("**/api/routines/starter/session");
    await page.getByRole("link", { name: "Back to Routines" }).click();
    await startedDestination;
    finishRead();
    const late = await completed;
    expect(late.status()).toBe(status);
    await late.json();
    await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
    finishDestination();
    await expect(page.getByRole("heading", { name: "Routines", exact: true })).toBeVisible();
    await expect(page.getByRole("link", { name: "Schedule your first shuffle" })).toBeVisible();
    await expect(page.getByRole("region", { name: "Choose a playlist" })).toHaveCount(0);
    expect(destinationReads).toBe(1);
    expect(failures).toEqual([]);
  });
}

test("returning after a new login hides the old preview even if it was still loading", async ({
  context,
  page,
}) => {
  await setup(page, "/routines", "starter-journey");
  let rechecked = false;
  await page.route("**/api/routines/starter/session", async (route) => {
    if (!(await route.request().headerValue("cookie"))?.includes("fixture-login=new")) {
      return route.fallback();
    }
    rechecked = true;
    return route.fulfill({ json: { success: true, scope: "c".repeat(64), available: true } });
  });
  await page.route("**/api/routines/starter/eligibility?surface=library", async (route) => {
    if (!(await route.request().headerValue("cookie"))?.includes("fixture-login=new"))
      return route.fallback();
    return route.fulfill({ json: {
      success: true, status: "eligible", scope: "c".repeat(64),
      assertion: { signature: "e".repeat(64) },
      playlists: [{ id: "target1", name: "New playlist" }],
    } });
  });
  let releasePreview!: () => void;
  const previewSent = new Promise<void>((resolve) => {
    releasePreview = resolve;
  });
  let pendingPreview = false;
  await page.route("**/api/playlist/target1/routines/starter-preview", async (route) => {
    pendingPreview = true;
    await previewSent;
    const track = { position: 1, title: "Previous login’s track", artist: "", locked: false };
    // The recheck may cancel the old request before the response reaches the browser.
    await route.fulfill({ json: {
      success: true, playlist: { id: "target1", name: "Old playlist" },
      example: { before: [track], after: [track] }, candidates: [],
    } }).catch(() => {});
  });
  await page.getByRole("link", { name: "Schedule your first shuffle" }).click();
  const chooser = page.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist");
  await chooser.selectOption("target1");
  await expect.poll(() => pendingPreview).toBe(true);
  await page.evaluate(() => {
    const monitor = document.createElement("meta");
    monitor.name = "stale-preview-rendered";
    document.head.append(monitor);
    new MutationObserver(() => {
      if (document.body.textContent?.includes("Previous login’s track")) monitor.content = "yes";
    }).observe(document.body, { childList: true, subtree: true, characterData: true });
  });
  const login = await context.newPage();
  await login.route("**/fixture-new-login", (route) => route.fulfill({
    headers: { "Set-Cookie": "fixture-login=new; Path=/; HttpOnly" },
    body: "Same owner, new login",
  }));
  await login.goto(new URL("/fixture-new-login", page.url()).href);
  await page.bringToFront();
  // Signal a return even on headless Chromium, which can keep both pages visible.
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  releasePreview();
  await expect.poll(() => rechecked).toBe(true);
  await expect(chooser).toHaveValue("");
  await expect(page.locator('meta[name="stale-preview-rendered"]')).not.toHaveAttribute("content", "yes");
  expect(await page.evaluate(() => sessionStorage.getItem("shuffify:starter-draft:v1"))).toBeNull();
  await login.close();
});

test("after a lost reply and unavailable receipt, explicit activation retry reuses the exact body", async ({
  page,
}) => {
  const state = await setup(page, "/routines", "starter-activation-unknown");
  await page.route("**/api/playlist/*/routines/activation-receipt?*", (route) =>
    route.fulfill({ status: 503, json: {
      success: false, message: "Receipt temporarily unavailable",
      error_code: "unavailable", category: "error", retryable: true,
    } }),
  );
  await page.getByRole("link", { name: "Schedule your first shuffle" }).click();
  await page.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist").selectOption("target1");
  await page.getByRole("button", { name: "Review", exact: true }).click();
  await page.getByRole("button", { name: "Activate", exact: true }).click();
  await page.getByRole("button", { name: "Check activation", exact: true }).click();
  const submissions = () => state.calls.filter((call) => call.path.endsWith("/activate"));
  const original = submissions()[0];
  expect(original).toBeDefined();
  await expect(page.getByText("The original activation could not be checked. Try again.")).toBeVisible();
  await page.getByRole("button", { name: "Retry original activation", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Routine #1 saved" })).toBeVisible();
  expect(submissions()).toEqual([original, original]);
  expect(state.calls.filter((call) => call.path.endsWith("/run"))).toHaveLength(0);
});

test("returning during activation checks its receipt after the original write settles", async ({ page }) => {
  const state = await setup(page, "/routines", "starter-journey");
  let releaseActivation!: () => void;
  const activation = new Promise<void>((resolve) => {
    releaseActivation = resolve;
  });
  let started = false;
  await page.route("**/api/playlist/target1/routines/activate", async (route) => {
    started = true;
    await activation;
    return route.fallback();
  });
  await page.getByRole("link", { name: "Schedule your first shuffle" }).click();
  await page.getByRole("region", { name: "Choose a playlist" }).getByLabel("Playlist").selectOption("target1");
  await page.getByRole("button", { name: "Review", exact: true }).click();
  await page.getByRole("button", { name: "Activate", exact: true }).click();
  await expect.poll(() => started).toBe(true);
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true })));
  await expect(page.getByText("Checking starter playlists…")).toBeVisible();
  expect(state.calls.filter((call) => call.path.includes("activation-receipt"))).toHaveLength(0);
  releaseActivation();
  await expect(page.getByRole("heading", { name: "Routine #1 saved" })).toBeVisible();
  const settlements = state.calls.filter((call) => call.path.endsWith("/activate") || call.path.includes("activation-receipt"));
  expect(settlements).toHaveLength(2);
  const original = settlements[0]!.body as { request_key: string };
  expect(settlements[1]?.path).toContain(`activation-receipt?request_key=${encodeURIComponent(original.request_key)}`);
});

test("Shuffle now is a separate reviewed action and keeps the next scheduled slot", async ({ page }) => {
  const state = await setup(page, "/routines", "starter-journey");
  await page.getByRole("link", { name: "Schedule your first shuffle" }).click();
  await page.getByRole("region", { name: "Choose a playlist" })
    .getByLabel("Playlist", { exact: true }).selectOption("target1");
  await page.getByRole("button", { name: "Edit schedule" }).click();
  await page.getByLabel("Time zone").fill("Asia/Tokyo");
  await page.getByRole("button", { name: "Review", exact: true }).click();
  const signedTime = page.getByRole("region", { name: "Review your routine" }).locator("time");
  await expect(signedTime).toContainText(/GMT\+9/);
  const scheduledTime = await signedTime.textContent();
  expect(scheduledTime).toBeTruthy();
  await page.getByRole("button", { name: "Activate", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Routine #1 saved" })).toBeVisible();
  await expect(page.getByText(/Next scheduled shuffle:/)).toContainText(scheduledTime!);
  const runs = () => state.calls.filter((call) => call.path.endsWith("/run"));
  expect(runs()).toEqual([]);
  await page.getByRole("button", { name: "Shuffle now", exact: true }).click();
  const scheduleNote = page.getByText(/the next scheduled shuffle stays at/i);
  await expect(scheduleNote).toContainText(scheduledTime!);
  const scheduled = await scheduleNote.textContent();
  await page.getByRole("button", { name: "Run reviewed shuffle" }).click();
  await expect.poll(() => runs().map((call) => call.path)).toEqual(["/api/schedules/1/run"]);
  await expect(scheduleNote).toHaveText(scheduled ?? "");
});

test("draft, approve and recover the same sequence without starting a run", async ({ page }) => {
  let removed = false;
  const { unexpected } = await setup(page, "/routines", "routines-happy", false, data => {
    if (removed) data.playlists = [];
  });
  const editor = page.locator(".sh-graph-editor");
  const sameSetup = { saved_source_count: 2, linked_collection: "owned", automatic_add: true, active_pin_count: 0 };
  const approval = { nonce: "n".repeat(32), digest: "a".repeat(64), revision: "b".repeat(64) };
  let proposal: unknown;
  const decisions: unknown[] = [];
  await page.route("**/api/routines/draft", route => {
    const input = route.request().postDataJSON();
    expect(input.steps).toEqual([{ action: "collect" }]);
    return route.fulfill({ json: { success: true, routine: { ...input,
      prerequisites: ["select_target_playlist"], execution: { support: "supported" } } } });
  });
  await page.route("**/api/playlist/target1/routines/graph/**", route => {
    const req = route.request();
    const body = req.postDataJSON();
    if (req.url().endsWith("/review")) {
      proposal = body;
      return route.fulfill({ json: { success: true, approval,
        comparison: { current: sameSetup, proposed: sameSetup, missing: [], saved_routines: [],
          routine: { ...body.routine, execution: { support: "supported" } } },
        preview: { consequences: ["Confirmation enables the sequence."] } } });
    }
    decisions.push(body);
    if (req.url().endsWith("/activate")) return route.abort();
    return route.fulfill({ json: { success: true, status: "activated", routines: 3,
      graph_ref: "g".repeat(32), accepted_at: "2026-12-12T10:00:00Z" } });
  });
  await editor.locator("summary").click();
  await editor.getByRole("button", { name: "Review draft" }).click();
  await expect(editor).toContainText("Draft only");
  await editor.getByLabel("Sequence playlist").selectOption("target1");
  await editor.getByText("Add linked routine").click();
  await editor.getByText("Add linked routine").click();
  await editor.getByLabel("Maximum to add").fill("4");
  await editor.getByLabel("Order").selectOption("newest");
  await editor.getByText("Review draft").click();
  await expect(editor).toContainText("Confirmation enables the sequence.");
  expect(proposal).toEqual({ routine: {
    trigger: { kind: "weekly", time: "08:00", weekday: "fri", timezone: "America/New_York" },
    nodes: [
      { id: 1, depends_on: [], steps: [{ action: "collect" }] },
      { id: 2, depends_on: [1], steps: [{ action: "add", count: 4 }] },
      { id: 3, depends_on: [2], steps: [{ action: "shuffle", method: "newest_first" }] },
    ],
  } });
  expect(decisions).toEqual([]);
  await editor.getByLabel("Time zone").fill("UTC");
  await expect(editor.getByText("Activate reviewed sequence")).toHaveCount(0);
  await editor.getByText("Review draft").click();
  await editor.getByText("Activate reviewed sequence").click();
  await expect(editor.getByText("Check activation receipt")).toBeVisible();
  removed = true;
  await page.getByRole("button", {name: "Reload routines"}).click();
  await expect(editor.getByText("Retry same approval")).toBeDisabled();
  await expect(editor).toContainText("This playlist is no longer listed");
  await editor.getByText("Check activation receipt").click();
  await expect(editor).toContainText("Activated 3 routines");
  await editor.getByLabel("Sequence playlist").selectOption("");
  await expect(editor.getByText("Review draft")).toBeEnabled();
  expect(decisions).toEqual([{ proposal, approval, confirmed: true }, { proposal, approval }]);
  expect(unexpected).toEqual([]);
  expect(await editor.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBeTruthy();
});

test("a reached limit is named at the activation and at the next review", async ({ page }) => {
  await setup(page);
  const editor = page.locator(".sh-graph-editor");
  const limit = "You can save up to 20 routines. Delete a routine to free a slot.";
  const current = { saved_source_count: 1, linked_collection: "owned", automatic_add: true, active_pin_count: 0 };
  let reached = false;
  await page.route("**/api/playlist/target1/routines/graph/**", route => {
    const body = route.request().postDataJSON();
    if (route.request().url().endsWith("/activate")) {
      reached = true;
      return route.fulfill({ status: 409, json: { success: false, category: "error",
        error_code: "routine_user_limit", message: limit } });
    }
    return route.fulfill({ json: { success: true,
      comparison: { current, proposed: current, missing: [], saved_routines: [],
        routine: { ...body.routine, execution: { support: "supported" } } },
      ...(reached ? { blocked_reason: "routine_user_limit", blocked_message: limit } : {
        approval: { nonce: "n".repeat(32), digest: "a".repeat(64), revision: "b".repeat(64) },
        preview: { consequences: ["Confirmation enables the sequence."] },
      }) } });
  });
  await editor.locator("summary").click();
  await editor.getByLabel("Sequence playlist").selectOption("target1");
  await editor.getByText("Add linked routine").click();
  await editor.getByText("Review draft").click();
  await editor.getByText("Activate reviewed sequence").click();
  await expect(editor).toContainText("Activation is unavailable. " + limit);
  await expect(editor.getByText("Activate reviewed sequence")).toHaveCount(0);
  await editor.getByText("Review draft").click();
  await expect(editor.locator(".sh-run-preview")).toContainText("Activation is unavailable. " + limit);
  await expect(editor.getByText("Activate reviewed sequence")).toHaveCount(0);
  expect(await editor.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBeTruthy();
});

test("setup comparison can propose sources and explicit false without a save", async ({ page }) => {
  await setup(page);
  const editor = page.locator(".sh-graph-editor");
  const current = { saved_source_count: 1, linked_collection: "owned", automatic_add: true, active_pin_count: 0 };
  const inputs: unknown[] = [];
  await page.route("**/api/playlist/target1/routines/graph/**", route => {
    expect(route.request().url()).toContain("/review");
    const request = route.request().postDataJSON();
    inputs.push(request);
    return route.fulfill({ json: { success: true, comparison: {
      current, proposed: { ...current, automatic_add: inputs.length === 1 }, missing: [],
      saved_routines: [], saved_sources: [{ source_ref: "8", ordinal: 1, count: 10, proposed_count: 10 }],
    } } });
  });
  await editor.locator("summary").click();
  await editor.getByLabel("Sequence playlist").selectOption("target1");
  await editor.getByText("Compare setup only").click();
  await editor.getByLabel("Source 1 limit").fill("7");
  await editor.getByText("Compare another source").click();
  await editor.getByLabel("Search source").fill("Wind in trees");
  await editor.getByRole("combobox", { name: "Automatic additions", exact: true }).selectOption("off");
  await editor.getByLabel("Automatic additions per run").fill("4");
  await editor.getByText("Compare setup only").click();
  await expect(editor).toContainText("automatic additions off");
  expect(inputs).toEqual([{}, { changes: [
    { op: "add_search_source", query: "Wind in trees" },
    { op: "set_source_count", source_ref: "8", count: 7 },
    { op: "set_automatic_add", enabled: false, count: 4 },
  ] }]);
  await expect(editor.getByText("Activate reviewed sequence")).toHaveCount(0);
  expect(await editor.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBeTruthy();
});

for (const mode of ["disconnected", "unavailable"] as const) {
  test("signed-in draft without Spotify when " + mode, async ({ page }) => {
    const drafts: unknown[] = [];
    const providerRequests: string[] = [];
    const backend = createRoutinesFixtures("routines-happy");
    await page.route("**/api/**", async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path === "/api/session") {
        return route.fulfill({ json: mode === "disconnected"
          ? { ...session, setup: { ...session.setup, spotify_connected: false, spotify_grant_scope: null } }
          : session });
      }
      if (path === "/api/routines/draft") {
        expect(request.headers()["x-spotify-grant-scope"]).toBeUndefined();
        const draft = request.postDataJSON();
        drafts.push(draft);
        return route.fulfill({ json: { success: true, routine: {
          ...draft, prerequisites: ["select_target_playlist"], execution: { support: "supported" },
        } } });
      }
      if (path === "/api/routines") {
        providerRequests.push(path);
        return route.fulfill({ status: 503, json: { success: false, category: "error",
          error_code: "unavailable", message: "Spotify is unavailable." } });
      }
      if (path.includes("/playlist/") || request.method() === "POST") providerRequests.push(path);
      const reply = await backend(path, request.method());
      if (reply) return route.fulfill({ status: reply.status, json: await reply.json() });
      return route.abort();
    });
    await page.goto("/routines");
    if (mode === "unavailable") await expect(page.getByText("Routines need attention")).toBeVisible();
    const editor = page.locator(".sh-graph-editor");
    await editor.locator("summary").click();
    await expect(editor.getByLabel("Sequence playlist")).toBeDisabled();
    await editor.getByText("Review draft").click();
    await expect(editor).toContainText("Draft only");
    await editor.getByText("Add linked routine").click();
    await editor.getByText("Review draft").click();
    await expect(editor).toContainText("Add up to 3");
    expect(drafts).toEqual([
      expect.objectContaining({ steps: [{ action: "collect" }] }),
      expect.objectContaining({ nodes: [
        { id: 1, depends_on: [], steps: [{action: "collect"}] },
        { id: 2, depends_on: [1], steps: [{action: "add", count: 3}] },
      ] }),
    ]);
    await expect(editor.getByText("Activate reviewed sequence")).toHaveCount(0);
    expect(providerRequests).toEqual(mode === "unavailable" ? ["/api/routines"] : []);
  });
}
