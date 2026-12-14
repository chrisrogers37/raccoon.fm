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
      if (mutateList && url.pathname === "/api/routines") {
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
  return { calls, unexpected };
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
  await card(page, 2)
    .getByRole("button", { name: "History", exact: true })
    .click();
  await expect(card(page, 2).getByText("Run #1 · success")).toBeVisible();
  expect(state.unexpected).toEqual([]);
  expect(
    state.calls.filter((value) => value.path.startsWith("/api/routines?")),
  ).toEqual([{ path: "/api/routines?routine_id=2", method: "GET", body: null, key: null }]);
});
test("card timing names the zone once, explains legacy timing plainly and labels the next run's zone", async ({
  page,
}) => {
  await setup(page, "/routines", "routines-happy", false, (body) => {
    const rows = body.routines ?? body.data?.routines ?? body;
    rows[1].timing.text = "Every day at 09:30 UTC";
    rows[2].timing.legacy = true;
    rows[0].registration.next_run_at = "2026-01-01T12:00:00+00:00";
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
  const next = card(page, 1).getByText(/^Next run:/);
  await expect(next).toBeVisible();
  const zone = await page.evaluate(
    (iso) =>
      new Intl.DateTimeFormat(undefined, { timeZoneName: "short" })
        .formatToParts(new Date(iso))
        .find((part) => part.type === "timeZoneName")!.value,
    "2026-01-01T12:00:00+00:00",
  );
  expect((await next.textContent())!.endsWith(` ${zone}`)).toBe(true);
  await expect(card(page, 1)).not.toContainText("Registered next run");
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
  await page
    .getByRole("button", { name: "Review routine", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Review and activate", exact: true }),
  ).toBeVisible();
  expect(
    state.calls.filter((value) => value.path.endsWith("/routines/review")),
  ).toHaveLength(1);
  await page
    .getByRole("button", { name: "Save routine", exact: true })
    .dblclick();
  await expect(
    page.getByRole("heading", { name: "Routine #2 saved", exact: true }),
  ).toBeVisible();
  const body = state.calls.find((value) => value.path.endsWith("/activate"))
      ?.body as Record<string, unknown>,
    review = state.calls.find((value) => value.path.endsWith("/review"))
      ?.body as Record<string, unknown>;
  expect(body.schedule_id).toBe(2);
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
test("lost activation response has no automatic replay and explicit Check reuses exact body", async ({
  page,
}) => {
  const state = await setup(
    page,
    "/playlist/target1/routines/new?schedule_id=1&origin=routines",
    "routines-activation-unknown",
  );
  await page
    .getByRole("button", { name: "Review routine", exact: true })
    .click();
  await page.getByRole("button", { name: "Save routine", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Activation is not confirmed" }),
  ).toBeVisible();
  await page.waitForTimeout(300);
  expect(
    state.calls.filter((value) => value.path.endsWith("/activate")),
  ).toHaveLength(1);
  await page
    .getByRole("button", { name: "Check activation", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Routine #1 saved", exact: true }),
  ).toBeVisible();
  const calls = state.calls.filter((value) => value.path.endsWith("/activate"));
  expect(calls).toHaveLength(2);
  expect(calls[0]?.body).toEqual(calls[1]?.body);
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
test("unconfirmed run has no automatic POST replay and explicit Check retains key, body and ID", async ({
  page,
}) => {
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
  await page.waitForTimeout(250);
  expect(
    state.calls.filter(
      (call) => call.method === "POST" && call.path.endsWith("/run"),
    ),
  ).toHaveLength(1);
  await panel.getByRole("button", { name: "Close", exact: true }).click();
  await expect(
    card(page, 1).getByRole("button", { name: "Delete routine", exact: true }),
  ).toBeDisabled();
  await card(page, 1)
    .getByRole("button", { name: "Check run request", exact: true })
    .click();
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
const archiving = "Automatically archive tracks removed in Workshop";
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

test("history shows the reason and original time of a skipped fire", async ({ page }) => {
  await setup(page);
  const scheduled = "2026-11-24T13:00:00+00:00";
  const reason = "Another operation was using this playlist until the retry window ended.";
  await page.route("**/api/schedules/2/history", (route) =>
    route.fulfill({ json: { success: true, history: [{
      id: 17, status: "skipped",
      result_detail: { detail_status: "unavailable", version: null, steps: null },
      scheduled_skip: { scheduled_for: scheduled, reason },
    }] } }),
  );
  await card(page, 2).getByRole("button", { name: "History", exact: true }).click();
  const row = card(page, 2).locator(".sh-routine-history-row");
  await expect(row).toContainText(reason);
  await expect(row.locator("time")).toHaveAttribute("datetime", scheduled);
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
  await expect(offer).toBeVisible();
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
