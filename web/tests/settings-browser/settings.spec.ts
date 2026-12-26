import { test, expect } from "@playwright/test";
import type { Page, Route } from "@playwright/test";
import initial from "../../fixtures/valid/settings-custom-params.json" with { type: "json" };
import signedIn from "../../fixtures/valid/session-signed-in.json" with { type: "json" };
import signedOut from "../../fixtures/valid/session-signed-out.json" with { type: "json" };
import { deferred } from "../proof-visibility";
const activeAccount = {
  state: "active",
  paused: false,
  connected: true,
  broken: false,
  reconnect_ready: true,
  requested_at: null,
  settled_at: null,
  purge_at: null,
};
const disconnectHelp =
  "This immediately withdraws Spotify access. A change already sent to Spotify may still happen. raccoon.fm then deletes what it keeps about your playlists, such as snapshots and activity. Reconnecting does not bring them back. Your playlists stay in Spotify.";
const disconnectWords =
  "This immediately withdraws Spotify access and stops new work. A change already sent to Spotify may still happen. Once raccoon.fm records the outcome of outstanding work, it deletes what it keeps about your playlists: snapshots, activity, favorites, hidden playlists, custom order, saved shuffle methods, workshop sessions, track locks, sources, collected tracks, raid and archive playlist links, the links between routines, and the playlists, options and run history of your routines. Reconnecting does not bring them back. You will have to set up your Spotify app again. Your playlists stay in Spotify.";
const closeWords =
  "This immediately disconnects Spotify and stops new work. A change already sent to Spotify may still happen. Once raccoon.fm records the outcome of outstanding work, it deletes what it keeps about your playlists: snapshots, activity, favorites, hidden playlists, custom order, saved shuffle methods, workshop sessions, track locks, sources, collected tracks, raid and archive playlist links, the links between routines, and the playlists, options and run history of your routines. Activity email is turned off and queued emails are canceled. An email already submitted may arrive. Undoing closure does not bring them back. Your playlists stay in Spotify. You can leave this page while closure finishes. After that, sign in with Google and undo closure in Settings within 14 days.";

test.beforeEach(async ({ page }) => {
  await page.route("**/api/account/status", (route) =>
    route.fulfill({ json: { success: true, ...activeAccount } }),
  );
});
const error = (message: string, extra: object = {}) => ({
  success: false,
  error_code: "settings_error",
  category: "error",
  message,
  ...extra,
});
async function setup(
  page: Page,
  post?: (route: Route, index: number) => Promise<void>,
) {
  const posts: { body: Record<string, unknown>; csrf: string | undefined }[] =
    [];
  let settings = structuredClone(initial),
    signed = true,
    token = signedIn.csrf_token,
    gets = 0;
  await page.route("**/api/session", (route) =>
    route.fulfill({
      json: signed ? { ...signedIn, csrf_token: token } : signedOut,
    }),
  );
  await page.route("**/api/settings", async (route) => {
    if (route.request().method() === "GET") {
      gets++;
      await route.fulfill({ json: settings });
      return;
    }
    posts.push({
      body: route.request().postDataJSON(),
      csrf: route.request().headers()["x-csrftoken"],
    });
    if (post) {
      await post(route, posts.length);
      return;
    }
    settings = {
      ...settings,
      message: "Settings saved successfully.",
      settings: { ...settings.settings, ...route.request().postDataJSON() },
    };
    await route.fulfill({ json: settings });
  });
  await page.goto("/settings");
  return {
    posts,
    get gets() {
      return gets;
    },
    setSigned(value: boolean) {
      signed = value;
    },
    setToken(value: string) {
      token = value;
    },
  };
}
const limit = (page: Page) =>
  page.getByRole("spinbutton", { name: "Maximum snapshots per playlist" });
const save = (page: Page) =>
  page.getByRole("button", { name: "Save settings", exact: true });
test("complete settings groups use typed saved values, current identity, local fonts and keyboard focus", async ({
  page,
}) => {
  const violations: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") violations.push(msg.text());
  });
  await setup(page);
  await expect(
    page.getByRole("heading", { name: "Settings", exact: true }),
  ).toBeFocused();
  await expect(page).toHaveTitle("Settings · raccoon.fm");
  for (const name of [
    "Shuffle defaults",
    "Snapshots & History",
    "Account",
  ])
    await expect(
      page.getByRole("heading", { name, exact: true }),
    ).toBeVisible();
  await expect(
    page.getByRole("combobox", { name: "Default shuffle algorithm" }),
  ).toHaveValue("BasicShuffle");
  await expect(limit(page)).toHaveValue("10");
  await expect(
    page.getByRole("checkbox", {
      name: "Snapshot before a shuffle, save or routine run",
      exact: true,
    }),
  ).toBeChecked();
  await expect(
    page.getByText("Connected as Alice.", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText(
      "Saving a theme leaves the current appearance unchanged.",
    ),
  ).toBeVisible();
  const controls = page.locator(
    "#settings-form select,#settings-form input:not([type=hidden]),#settings-form button,.sh-settings-account a,#settings-logout-form button",
  );
  for (const control of await controls.all()) {
    const box = await control.evaluate((el) =>
      (el instanceof HTMLInputElement && el.type === "checkbox"
        ? el.closest("label")!
        : el
      )
        .getBoundingClientRect()
        .toJSON(),
    );
    expect(box.height).toBeGreaterThanOrEqual(44);
    expect(box.width).toBeGreaterThanOrEqual(44);
  }
  await page.keyboard.press("Tab");
  await expect(
    page.getByRole("combobox", { name: "Default shuffle algorithm" }),
  ).toBeFocused();
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth > innerWidth,
  );
  expect(overflow).toBe(false);
  expect(await page.locator("[style],script:not([src]),style").count()).toBe(0);
  expect(violations).toEqual([]);
});
test("keyboard save submits real booleans and numeric limit once with CSRF then clears draft guard", async ({
  page,
}) => {
  const state = await setup(page);
  await page
    .getByRole("combobox", { name: "Default shuffle algorithm" })
    .selectOption("");
  await page
    .getByRole("checkbox", {
      name: "Snapshot before a shuffle, save or routine run",
      exact: true,
    })
    .uncheck();
  await limit(page).fill("25");
  await save(page).focus();
  await page.keyboard.press("Enter");
  await expect(
    page
      .locator(".sh-toast")
      .getByText("Settings saved successfully.", { exact: true }),
  ).toBeVisible();
  expect(state.posts).toEqual([
    {
      body: {
        default_algorithm: null,
        auto_snapshot_enabled: false,
        max_snapshots_per_playlist: 25,
      },
      csrf: signedIn.csrf_token,
    },
  ]);
  await expect(save(page)).toBeFocused();
  await page.getByRole("link", { name: "Privacy Policy", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Privacy Policy", exact: true }),
  ).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);
});
test("pending save stays focusable, disables edits, and blocks duplicate click and Enter submits", async ({
  page,
}) => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const state = await setup(page, async (route) => {
    await gate;
    await route.fulfill({
      json: {
        ...initial,
        message: "Settings saved successfully.",
        settings: { ...initial.settings, max_snapshots_per_playlist: 22 },
      },
    });
  });
  await limit(page).fill("22");
  await save(page).click();
  const pending = page.getByRole("button", { name: "Saving…", exact: true });
  await expect(pending).toBeFocused();
  await expect(limit(page)).toBeDisabled();
  await pending.click({ force: true });
  await page.keyboard.press("Enter");
  expect(state.posts).toHaveLength(1);
  release();
  await expect(save(page)).toBeFocused();
  await expect(limit(page)).toBeEnabled();
  expect(state.posts).toHaveLength(1);
});
test("whole number validation focuses the field without POST", async ({
  page,
}) => {
  const state = await setup(page);
  for (const value of ["", "0", "51", "1.5"]) {
    await limit(page).fill(value);
    await save(page).click();
    await expect(limit(page)).toBeFocused();
    await expect(limit(page)).toHaveAttribute("aria-invalid", "true");
    await expect(
      page.getByText("Choose a whole number from 1 to 50.", { exact: true }),
    ).toBeVisible();
  }
  expect(state.posts).toHaveLength(0);
});
test("server field errors retain entered values and focus an actionable summary", async ({
  page,
}) => {
  const state = await setup(page, async (route) => {
    await route.fulfill({
      status: 400,
      json: error("Check your settings.", {
        field_errors: [
          {
            path: "max_snapshots_per_playlist",
            message: "Choose at most 20 snapshots.",
          },
        ],
      }),
    });
  });
  await limit(page).fill("30");
  await save(page).click();
  await expect(page.locator("#settings-error")).toBeFocused();
  await expect(limit(page)).toHaveValue("30");
  await page
    .locator("#settings-error")
    .getByRole("link", { name: "Maximum snapshots per playlist" })
    .click();
  await expect(limit(page)).toBeFocused();
  await expect(
    page.getByText("Choose at most 20 snapshots.", { exact: true }),
  ).toBeVisible();
  expect(state.posts).toHaveLength(1);
});
test("failed save retains draft and retries only on explicit activation", async ({
  page,
}) => {
  const state = await setup(page, async (route, index) => {
    await route.fulfill(
      index === 1
        ? { status: 500, json: error("Settings could not be saved.") }
        : {
            json: {
              ...initial,
              message: "Settings saved successfully.",
              settings: { ...initial.settings, max_snapshots_per_playlist: 18 },
            },
          },
    );
  });
  await limit(page).fill("18");
  await save(page).click();
  await expect(page.locator("#settings-error")).toBeFocused();
  await expect(limit(page)).toHaveValue("18");
  await expect(
    page
      .locator(".sh-toast")
      .getByText("Settings saved successfully.", { exact: true }),
  ).toHaveCount(0);
  expect(state.posts).toHaveLength(1);
  await save(page).click();
  await expect(
    page
      .locator(".sh-toast")
      .getByText("Settings saved successfully.", { exact: true }),
  ).toBeVisible();
  expect(state.posts).toHaveLength(2);
});
test("rate limit honors full hint without automatic retry or duplicate POST", async ({
  page,
}) => {
  const state = await setup(page, async (route, index) => {
    await route.fulfill(
      index === 1
        ? {
            status: 429,
            headers: { "Retry-After": "1" },
            json: error("Wait before saving again.", { retry_after: 2 }),
          }
        : { json: { ...initial, message: "Settings saved successfully." } },
    );
  });
  await limit(page).fill("11");
  await save(page).click();
  await expect(page.getByText(/Try again in 2 seconds/)).toBeVisible();
  await save(page).click({ force: true });
  expect(state.posts).toHaveLength(1);
  await expect(page.getByText(/Try again in/)).toHaveCount(0, {
    timeout: 4000,
  });
  expect(state.posts).toHaveLength(1);
  await save(page).click();
  await expect(
    page
      .locator(".sh-toast")
      .getByText("Settings saved successfully.", { exact: true }),
  ).toBeVisible();
  expect(state.posts).toHaveLength(2);
});
test("conflict is authored failure with no queued-operation polling", async ({
  page,
}) => {
  const unexpected: string[] = [];
  await page.route("**/api/operations/**", (route) => {
    unexpected.push(route.request().url());
    return route.abort();
  });
  await setup(page, async (route) => {
    await route.fulfill({
      status: 409,
      json: error("Your preferences changed. Review them before saving again."),
    });
  });
  await limit(page).fill("13");
  await save(page).click();
  await expect(page.locator("#settings-error")).toContainText(
    "Your preferences changed.",
  );
  await expect(limit(page)).toHaveValue("13");
  expect(unexpected).toEqual([]);
});
test("interrupted response remains unconfirmed with draft retained", async ({
  page,
}) => {
  const state = await setup(page, async (route) => {
    await route.abort("connectionreset");
  });
  await limit(page).fill("14");
  await save(page).click();
  await expect(page.locator("#settings-error")).toContainText(
    "Could not confirm your settings were saved.",
  );
  await expect(limit(page)).toHaveValue("14");
  expect(state.posts).toHaveLength(1);
});
test("dirty navigation cancellation restores clicked link focus and leaving is explicit", async ({
  page,
}) => {
  await setup(page);
  await limit(page).fill("12");
  const privacy = page.getByRole("link", {
    name: "Privacy Policy",
    exact: true,
  });
  await privacy.click();
  await expect(
    page.getByRole("dialog", { name: "Leave this page?" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Stay", exact: true }),
  ).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(privacy).toBeFocused();
  await expect(limit(page)).toHaveValue("12");
  await privacy.click();
  await page.getByRole("button", { name: "Leave page", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Privacy Policy", exact: true }),
  ).toBeVisible();
});
test("native signout posts only root logout and CSRF; dirty draft can cancel first", async ({
  page,
}) => {
  const state = await setup(page);
  const logouts: { method: string; body: string | null }[] = [];
  await page.route("**/logout", (route) => {
    logouts.push({
      method: route.request().method(),
      body: route.request().postData(),
    });
    return route.fulfill({
      contentType: "text/html",
      body: '<!doctype html><html lang="en"><title>Signed out</title><h1>Signed out</h1></html>',
    });
  });
  await page.evaluate(() => {
    sessionStorage.setItem("shuffify:react-routine-continuation:v1", "retained routine choices");
    sessionStorage.setItem("unrelated-test", "keep");
  });
  await limit(page).fill("17");
  const logout = page.getByRole("button", { name: "Log out", exact: true });
  await logout.click();
  await page.getByRole("button", { name: "Stay", exact: true }).click();
  await expect(logout).toBeFocused();
  expect(logouts).toHaveLength(0);
  expect(await page.evaluate(() => sessionStorage.getItem("shuffify:react-routine-continuation:v1"))).toBe("retained routine choices");
  await logout.click();
  await page.keyboard.press("Escape");
  await expect(logout).toBeFocused();
  expect(logouts).toHaveLength(0);
  expect(await page.evaluate(() => sessionStorage.getItem("shuffify:react-routine-continuation:v1"))).toBe("retained routine choices");
  await logout.click();
  await page.getByRole("button", { name: "Leave page", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Signed out" })).toBeVisible();
  expect(logouts).toEqual([
    { method: "POST", body: `csrf_token=${signedIn.csrf_token}` },
  ]);
  expect(state.posts).toHaveLength(0);
  expect(await page.evaluate(() => sessionStorage.getItem("shuffify:react-routine-continuation:v1"))).toBeNull();
  expect(await page.evaluate(() => sessionStorage.getItem("unrelated-test"))).toBe("keep");
});
test("authentication loss retains draft, reconnect check refreshes CSRF, and never replays failed save", async ({
  page,
}) => {
  let state: Awaited<ReturnType<typeof setup>>;
  state = await setup(page, async (route, index) => {
    if (index === 1) {
      state.setSigned(false);
      await route.fulfill({
        status: 401,
        json: error("Your session ended.", {
          error_code: "authentication_required",
        }),
      });
    } else
      await route.fulfill({
        json: {
          ...initial,
          message: "Settings saved successfully.",
          settings: { ...initial.settings, max_snapshots_per_playlist: 19 },
        },
      });
  });
  await limit(page).fill("19");
  await save(page).click();
  await expect(
    page.getByRole("heading", { name: "Sign in to continue", exact: true }),
  ).toBeVisible();
  expect(state.posts).toHaveLength(1);
  state.setSigned(true);
  state.setToken("fresh-settings-csrf");
  await page
    .getByRole("button", { name: "Check connection", exact: true })
    .click();
  await expect(limit(page)).toHaveValue("19");
  expect(state.posts).toHaveLength(1);
  await save(page).click();
  await expect(
    page
      .locator(".sh-toast")
      .getByText("Settings saved successfully.", { exact: true }),
  ).toBeVisible();
  expect(state.posts[1]?.csrf).toBe("fresh-settings-csrf");
});
test("settings load error is recoverable and does not expose an empty editable form", async ({
  page,
}) => {
  await page.route("**/api/session", (route) =>
    route.fulfill({ json: signedIn }),
  );
  let gets = 0;
  await page.route("**/api/settings", (route) =>
    route.fulfill(
      ++gets === 1
        ? { status: 503, json: error("Settings are temporarily unavailable.") }
        : { json: initial },
    ),
  );
  await page.goto("/settings");
  await expect(
    page.getByRole("heading", { name: "Settings could not be loaded" }),
  ).toBeVisible();
  await expect(limit(page)).toHaveCount(0);
  await page.getByRole("button", { name: "Try again", exact: true }).click();
  await expect(limit(page)).toHaveValue("10");
  expect(gets).toBe(2);
});

test("clean signout uses native POST without a confirmation dialog", async ({
  page,
}) => {
  const state = await setup(page);
  await page.evaluate(() => {
    sessionStorage.setItem("shuffify:react-routine-continuation:v1", "retained routine choices");
    sessionStorage.setItem("unrelated-test", "keep");
  });
  const calls: string[] = [];
  await page.route("**/logout", (route) => {
    calls.push(route.request().method());
    return route.fulfill({
      contentType: "text/html",
      body: '<!doctype html><html lang="en"><title>Signed out</title><h1>Signed out</h1></html>',
    });
  });
  await page.getByRole("button", { name: "Log out", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Signed out" })).toBeVisible();
  expect(calls).toEqual(["POST"]);
  expect(state.posts).toHaveLength(0);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(await page.evaluate(() => sessionStorage.getItem("shuffify:react-routine-continuation:v1"))).toBeNull();
  expect(await page.evaluate(() => sessionStorage.getItem("unrelated-test"))).toBe("keep");
});
test("repeated successful saves produce distinct accessible announcement events", async ({
  page,
}) => {
  await setup(page);
  await save(page).click();
  await expect(page.locator(".sh-toast")).toContainText(
    "Settings saved successfully.",
  );
  const live = page.locator('[aria-live="polite"] > span');
  const first = await live.elementHandle();
  await page.getByRole("button", { name: "Dismiss", exact: true }).click();
  await save(page).click();
  await expect(page.locator(".sh-toast")).toContainText(
    "Settings saved successfully.",
  );
  await expect
    .poll(async () => first?.evaluate((node) => node.isConnected))
    .toBe(false);
});
test("read rate limit waits before an explicit GET retry and does not retry automatically", async ({
  page,
}) => {
  await page.route("**/api/session", (route) =>
    route.fulfill({ json: signedIn }),
  );
  let gets = 0;
  await page.route("**/api/settings", (route) =>
    route.fulfill(
      ++gets === 1
        ? {
            status: 429,
            headers: { "Retry-After": "1" },
            json: error("Wait before loading settings.", { retry_after: 1 }),
          }
        : { json: initial },
    ),
  );
  await page.goto("/settings");
  await expect(
    page.getByRole("heading", { name: "Settings could not be loaded" }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Try again", exact: true })
    .click({ force: true });
  expect(gets).toBe(1);
  await expect(page.getByText(/Try again in/)).toHaveCount(0);
  expect(gets).toBe(1);
  await page.getByRole("button", { name: "Try again", exact: true }).click();
  await expect(limit(page)).toHaveValue("10");
  expect(gets).toBe(2);
});

test("storage failure cannot block a clean native signout", async ({ page }) => {
  await setup(page);
  const calls: string[] = [];
  await page.route("**/logout", (route) => {
    calls.push(route.request().method());
    return route.fulfill({
      contentType: "text/html",
      body: '<!doctype html><html lang="en"><title>Signed out</title><h1>Signed out</h1></html>',
    });
  });
  await page.evaluate(() => {
    Storage.prototype.removeItem = () => { throw new DOMException("Storage is unavailable", "SecurityError"); };
  });
  await page.getByRole("button", { name: "Log out", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Signed out" })).toBeVisible();
  expect(calls).toEqual(["POST"]);
});

test("disconnect blocks setup until erasure, then opens workspace BYO and Spotify consent", async ({ page }, testInfo) => {
  const posts: { action: string; csrf: string | undefined; body: unknown }[] = [];
  let account = { ...activeAccount, reconnect_ready: true };
  const staged: unknown[] = [];
  await page.route("**/api/settings", (route) => route.fulfill({ json: initial }));
  await page.route("**/api/session", (route) => route.fulfill({
    json: {
      ...signedIn,
      setup: {
        ...signedIn.setup,
        spotify_connected: account.connected,
        spotify_app: account.reconnect_ready && !account.connected ? "none" : "ok",
      },
    },
  }));
  await page.route("**/api/account/*", async (route) => {
    const action = new URL(route.request().url()).pathname.split("/").at(-1)!;
    if (action === "status") {
      await route.fulfill({ json: { success: true, ...account } });
      return;
    }
    expect(route.request().method()).toBe("POST");
    const body = route.request().postDataJSON();
    posts.push({ action, csrf: route.request().headers()["x-csrftoken"], body });
    account = action === "pause"
      ? { ...account, paused: body.paused }
      : { ...account, paused: true, connected: false, reconnect_ready: false };
    await route.fulfill({ json: { success: true } });
  });
  await page.route("**/api/workspace/spotify-app", async (route) => {
    expect(route.request().method()).toBe("PUT");
    expect(route.request().headers()["x-csrftoken"]).toBe(signedIn.csrf_token);
    staged.push(route.request().postDataJSON());
    await route.fulfill({ json: { success: true, status: "unchecked" } });
  });
  await page.route("**/spotify/connect", (route) => route.fulfill({
    contentType: "text/html",
    body: "<h1>Synthetic Spotify consent</h1>",
  }));
  await page.goto("/settings");
  await page.getByRole("button", { name: "Pause new work" }).click();
  await expect(page.getByText("New work is paused.")).toBeVisible();
  await page.getByRole("button", { name: "Resume new work" }).click();
  await expect(page.getByText("New work is enabled.")).toBeVisible();
  await page.getByRole("button", { name: "Disconnect Spotify" }).click();
  await page.getByRole("dialog", { name: "Disconnect Spotify?" })
    .getByRole("button", { name: "Disconnect Spotify", exact: true }).click();
  await expect(page.getByText(/finishes removing data/)).toBeVisible();
  await expect(page.getByRole("link", { name: "Reconnect Spotify" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Set up Spotify" })).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("pending-spotify-erasure.png") });
  account.reconnect_ready = true;
  await page.getByRole("button", { name: "Check account status" }).click();
  await expect(page.getByRole("button", { name: "Close account" })).toBeVisible();
  await page.getByRole("link", { name: "Set up Spotify" }).click();
  await expect(page).toHaveURL(/\/setup\/3$/);
  await expect(page.getByRole("heading", { name: "Connect your Spotify app" })).toBeVisible();
  await expect(page.locator("code")).toHaveText(signedIn.setup.redirect_url);
  await page.screenshot({ path: testInfo.outputPath("spotify-app-setup.png") });
  const dashboard = page.getByRole("textbox", { name: "Dashboard app URL" });
  await dashboard.fill("ab".repeat(16));
  await page.getByRole("button", { name: "Continue to Spotify" }).click();
  await expect(dashboard).toHaveValue("");
  await expect(page).toHaveURL(/\/setup\/3$/);
  expect(staged).toEqual([]);
  const dashboardUrl = `https://developer.spotify.com/dashboard/${"01".repeat(16)}`;
  await dashboard.fill(dashboardUrl);
  await page.getByRole("button", { name: "Continue to Spotify" }).click();
  await expect(page.getByRole("heading", { name: "Synthetic Spotify consent" })).toBeVisible();
  await expect(page).toHaveURL(/\/spotify\/connect$/);
  expect(staged).toEqual([{ dashboard_url: dashboardUrl }]);
  expect(posts).toEqual([
    { action: "pause", csrf: signedIn.csrf_token, body: { paused: true } },
    { action: "pause", csrf: signedIn.csrf_token, body: { paused: false } },
    { action: "disconnect", csrf: signedIn.csrf_token, body: null },
  ]);
});

test("a new person goes from the start page to the Spotify step, with the way to Settings", async ({ page, context }, testInfo) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.route("**/api/session", (route) => route.fulfill({ json: {
    ...signedIn, setup: { ...signedIn.setup, spotify_connected: false, spotify_app: "none" },
  } }));
  await page.route("**/api/account/status", (route) => route.fulfill({
    json: { success: true, ...activeAccount, connected: false, reconnect_ready: true },
  }));
  await page.goto("/");
  await expect(page).toHaveURL(/\/setup\/3$/);
  const steps = page.locator(".sh-setup-steps > li");
  await expect(steps).toHaveCount(5);
  await expect(steps.nth(0).getByRole("link")).toHaveAttribute("href", "https://developer.spotify.com/dashboard");
  await expect(steps.nth(2)).toContainText("Add this as a Redirect URI (press Add if there is a button for it):");
  await expect(steps.nth(3)).toContainText("If Spotify asks which API you will use, choose Web API.");
  await steps.nth(2).getByRole("button", { name: "Copy Redirect URI" }).click();
  await expect(steps.nth(2).getByRole("status")).toHaveText("Copied.");
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(signedIn.setup.redirect_url);
  await expect(page.getByRole("link", { name: "Read the guide" })).toHaveAttribute("href", "/guide");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("spotify-first-steps.png"), fullPage: true });
  // The app's menu, not the visitors' one with the waitlist.
  await expect(page.getByRole("link", { name: "Join the waitlist" })).toHaveCount(0);
  const menu = page.locator(".sh-app-menu summary");
  if (await menu.isVisible()) await menu.click();
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await expect(page.getByText("Spotify isn’t connected.")).toBeVisible();
});

test("somebody who repairs a connection is not told to create another app", async ({ page }) => {
  await page.route("**/api/session", (route) => route.fulfill({ json: {
    ...signedIn, setup: { ...signedIn.setup, spotify_connected: false, spotify_app: "broken", broken_reason: "app_rejected" },
  } }));
  await page.goto("/setup/problem");
  await expect(page.getByText("You have an app already: open it in the Dashboard", { exact: false })).toBeVisible();
  await expect(page.getByText("This is how you create one", { exact: false })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Retry connection" })).toBeVisible();
});

for (const [name, account] of [
  ["a disconnect that is still running", { reconnect_ready: false }],
  ["a closed account", {
    state: "closed", paused: true, reconnect_ready: false, requested_at: "2026-12-01T13:00:00+00:00",
    settled_at: "2026-12-01T14:15:22+00:00", purge_at: "2099-12-15T14:15:22+00:00",
  }],
] as const)
  test(`${name} leads from the start page to Settings`, async ({ page }) => {
    // The session has no app any more in both cases, as for a new person.
    await page.route("**/api/session", (route) => route.fulfill({ json: {
      ...signedIn, setup: { ...signedIn.setup, spotify_connected: false, spotify_app: "none" },
    } }));
    await page.route("**/api/account/status", (route) => route.fulfill({
      json: { success: true, ...activeAccount, connected: false, ...account },
    }));
    await page.goto("/");
    await expect(page).toHaveURL(/\/settings$/);
  });

test("disconnect asks first, says what it deletes, and sends nothing when canceled", async ({ page }, testInfo) => {
  const requests: string[] = [];
  await page.route("**/api/settings", (route) => route.fulfill({ json: initial }));
  await page.route("**/api/session", (route) => route.fulfill({ json: signedIn }));
  await page.route("**/api/account/disconnect", async (route) => {
    requests.push(route.request().method());
    await route.fulfill({ json: { success: true } });
  });
  await page.goto("/settings");
  await expect(page.getByText(disconnectHelp, { exact: true })).toBeVisible();
  const disconnect = page.getByRole("button", { name: "Disconnect Spotify", exact: true });
  await disconnect.click();
  const dialog = page.getByRole("dialog", { name: "Disconnect Spotify?" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toHaveAccessibleDescription(disconnectWords);
  await page.screenshot({ path: testInfo.outputPath("disconnect-dialog.png") });
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect(disconnect).toBeFocused();
  expect(requests).toEqual([]);
  await disconnect.click();
  await dialog.getByRole("button", { name: "Disconnect Spotify", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect.poll(() => requests).toEqual(["POST"]);
});

test("a broken connection offers the repair first, then a disconnect with its question", async ({ page }) => {
  let account = { ...activeAccount, connected: false, broken: true, paused: true };
  const posts: string[] = [];
  const answer = deferred();
  await page.route("**/api/session", (route) => route.fulfill({
    // The session was read before the connection broke.
    json: { ...signedIn, setup: { ...signedIn.setup, spotify_connected: account.broken } },
  }));
  await page.route("**/api/account/*", async (route) => {
    const action = new URL(route.request().url()).pathname.split("/").at(-1)!;
    if (action !== "status") {
      posts.push(action);
      await answer.promise;
      account = { ...account, broken: false, reconnect_ready: false };
    }
    await route.fulfill({ json: { success: true, ...account } });
  });
  await page.goto("/settings");
  await expect(page.getByText("Your Spotify connection is broken.", { exact: true })).toBeVisible();
  await expect(page.getByText(
    "Routines do not run until you reconnect, and missed runs are not made up. Everything raccoon.fm keeps about your playlists and routines is still here. It stays when you reconnect with the same Spotify account. If you remove raccoon.fm in your Spotify account before that, it is deleted. New work is also paused. You can resume it after reconnecting.",
    { exact: true },
  )).toBeVisible();
  await expect(page.getByText("Spotify isn’t connected.")).toHaveCount(0);
  await expect(page.getByRole("link", { name: "View withdrawal activity" })).toHaveCount(0);
  const reconnect = page.getByRole("link", { name: "Reconnect Spotify" });
  await expect(reconnect).toHaveAttribute("href", "/setup/problem");
  const disconnect = page.getByRole("button", { name: "Disconnect Spotify", exact: true });
  await expect(page.getByText(disconnectHelp, { exact: true })).toBeVisible();
  expect((await reconnect.boundingBox())!.y).toBeLessThan((await disconnect.boundingBox())!.y);
  await disconnect.click();
  const dialog = page.getByRole("dialog", { name: "Disconnect Spotify?" });
  await expect(dialog).toHaveAccessibleDescription(disconnectWords);
  await dialog.getByRole("button", { name: "Disconnect Spotify", exact: true }).click();
  await expect(reconnect).toHaveCount(0);
  answer.resolve();
  await expect(page.getByText("Spotify isn’t connected.")).toBeVisible();
  await expect(page.getByText(/finishes removing data/)).toBeVisible();
  expect(posts).toEqual(["disconnect"]);
});

test("account closure confirms once, shows pending and allows undo before the server deadline", async ({ page }, testInfo) => {
  const requestedAt = "2026-12-01T14:15:22.625Z";
  const deadline = "2026-12-15T14:15:22.625Z";
  const requests: string[] = [];
  await page.clock.setFixedTime(new Date("2026-12-02T16:00:00Z"));
  let account: { state: string; paused: boolean; connected: boolean; reconnect_ready: boolean; requested_at: string | null; settled_at: string | null; purge_at: string | null } = { ...activeAccount };
  await page.route("**/api/settings", (route) => route.fulfill({ json: initial }));
  await page.route("**/api/session", (route) => route.fulfill({
    json: { ...signedIn, setup: { ...signedIn.setup, spotify_connected: account.connected } },
  }));
  await page.route("**/api/account/*", async (route) => {
    const action = new URL(route.request().url()).pathname.split("/").at(-1)!;
    if (action === "status") {
      await route.fulfill({ json: account });
      return;
    }
    expect(route.request().headers()["x-csrftoken"]).toBe(signedIn.csrf_token);
    expect(route.request().postData()).toBeNull();
    requests.push(action);
    account = action === "close"
      ? { ...account, state: "closing", paused: true, connected: false, reconnect_ready: false, requested_at: requestedAt }
      : { ...activeAccount, paused: true, connected: false };
    await route.fulfill({ json: account });
  });
  await page.goto("/settings");
  await page.getByRole("button", { name: "Close account", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Close your raccoon.fm account?" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toHaveAccessibleDescription(closeWords);
  await page.screenshot({ path: testInfo.outputPath("close-dialog.png") });
  expect(requests).toEqual([]);
  await dialog.getByRole("button", { name: "Close account", exact: true }).click();
  await expect(page.getByText(/Account closure is pending/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Undo account closure" })).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("account-closing.png") });
  account = { ...account, state: "closed", settled_at: requestedAt, purge_at: deadline };
  await page.getByRole("button", { name: "Check account status" }).click();
  await expect(page.getByText("Your account is closed.")).toBeVisible();
  await expect(page.locator("time")).toHaveAttribute("datetime", deadline);
  await expect(page.locator("time")).toHaveText("2026-12-15 14:15:22.625 UTC");
  await page.screenshot({ path: testInfo.outputPath("account-closed.png") });
  await page.getByRole("button", { name: "Undo account closure" }).click();
  await expect(page.getByRole("link", { name: "Reconnect Spotify" })).toBeVisible();
  expect(requests).toEqual(["close", "restore"]);
});

test("a returning Google-only closed account reaches Settings without a Spotify request", async ({ page }) => {
  const deadline = "2026-12-15T14:15:22.625+00:00";
  await page.clock.setFixedTime(new Date("2026-12-02T16:00:00Z"));
  let authenticated = false;
  const productRequests: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (["/api/settings", "/api/library", "/spotify/connect"].includes(path)) {
      productRequests.push(path);
    }
  });
  await page.route("**/api/waitlist", (route) =>
    route.fulfill({ json: { open: false, success: true } }),
  );
  await page.route("**/api/session", (route) => route.fulfill({
    json: authenticated ? {
      ...signedIn,
      setup: { ...signedIn.setup, spotify_connected: false },
    } : signedOut,
  }));
  await page.route("**/login?legal_consent=*", (route) =>
    route.fulfill({
      contentType: "text/html",
      body: '<a href="/auth/google/callback?code=synthetic">Allow synthetic Google account</a>',
    }),
  );
  await page.route("**/auth/google/callback?code=synthetic", (route) => {
    authenticated = true;
    return route.fulfill({ status: 302, headers: { Location: "/settings" } });
  });
  await page.route("**/api/account/status", (route) => route.fulfill({
    json: {
      state: "closed",
      paused: true,
      connected: false,
      reconnect_ready: false,
      requested_at: "2026-12-01T13:00:00+00:00",
      settled_at: "2026-12-01T14:15:22.625+00:00",
      purge_at: deadline,
    },
  }));
  await page.goto("/");
  await page.locator("#access").getByRole("link", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/signin$/);
  await page.getByRole("checkbox", { name: /I agree/ }).check();
  await page.getByRole("button", { name: /Continue with Google/ }).click();
  await page.getByRole("link", { name: "Allow synthetic Google account" }).click();
  await expect(page).toHaveURL(/\/settings$/);
  await expect(page.getByRole("heading", { name: "Settings" })).toBeVisible();
  await expect(page.locator("time")).toHaveAttribute("datetime", deadline);
  await expect(page.getByRole("button", { name: "Undo account closure" })).toBeVisible();
  await page.clock.setFixedTime(new Date(deadline));
  await page.reload();
  await expect(page.getByText("The deadline to undo closure has passed.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Undo account closure" })).toHaveCount(0);
  expect(productRequests).toEqual([]);
});

test("lost disconnect response hides connected settings until status is checked and preserves the draft", async ({ page }) => {
  let disconnects = 0;
  let failedStatusCheck = false;
  await page.route("**/api/account/status", async (route) => {
    if (disconnects > 0 && !failedStatusCheck) {
      failedStatusCheck = true;
      await route.abort("failed");
      return;
    }
    await route.fulfill({ json: activeAccount });
  });
  await page.route("**/api/account/disconnect", async (route) => {
    disconnects++;
    await route.abort("failed");
  });
  const state = await setup(page);
  await limit(page).fill("24");
  await page.getByRole("button", { name: "Disconnect Spotify", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Disconnect Spotify", exact: true }).click();

  await expect(page.getByRole("alert")).toHaveText(/change could not be confirmed/i);
  await expect(page.getByRole("link", { name: "Change Spotify app" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Pause new work" })).toHaveCount(0);
  await expect(save(page)).toHaveCount(0);
  await expect(page.locator("#max_snapshots_per_playlist")).toHaveValue("24");

  const checkStatus = page.getByRole("button", { name: "Check account status" });
  await checkStatus.click();
  await expect(page.getByRole("alert")).toHaveText("Account status could not be loaded.");
  await expect(save(page)).toHaveCount(0);
  await checkStatus.click();
  await expect(page.getByRole("link", { name: "Change Spotify app" })).toBeVisible();
  await expect(limit(page)).toHaveValue("24");
  expect(state.gets).toBe(1);
  expect(state.posts).toHaveLength(0);
  expect(disconnects).toBe(1);
});

test("checking an expired session loads the new workspace's own preferences", async ({ page }) => {
  const state = await setup(page, async (route) => {
    state.setSigned(false);
    await route.fulfill({ status: 401, json: error("Your session ended.") });
  });
  await limit(page).fill("24");
  await save(page).click();
  await expect(page.getByRole("heading", { name: "Sign in to continue" })).toBeVisible();
  await page.route("**/api/session", (route) => route.fulfill({
    json: {
      ...signedIn,
      user: { ...signedIn.user, id: "42", display_name: "Another listener" },
      workspace: { ...signedIn.workspace, id: 42 },
      csrf_token: "other-fixture-csrf",
    },
  }));
  await page.getByRole("button", { name: "Check connection" }).click();
  await expect(page.getByText("Another listener", { exact: true })).toBeVisible();
  await expect(limit(page)).toHaveValue(String(initial.settings.max_snapshots_per_playlist));
  expect(state.gets).toBe(2);
  expect(state.posts).toHaveLength(1);
});

test("a CSRF refresh across workspaces does not replay account closure", async ({ page }) => {
  const csrfTokens: (string | undefined)[] = [];
  let switched = false;
  await page.route("**/api/session", (route) => route.fulfill({
    json: switched ? {
      ...signedIn,
      user: { ...signedIn.user, id: "42", display_name: "Another listener" },
      workspace: { ...signedIn.workspace, id: 42 },
      csrf_token: "other-fixture-csrf",
    } : signedIn,
  }));
  await page.route("**/api/settings", (route) => route.fulfill({ json: initial }));
  await page.route("**/api/account/close", async (route) => {
    csrfTokens.push(route.request().headers()["x-csrftoken"]);
    switched = true;
    await route.fulfill({
      status: 400,
      json: error("The request needs a fresh session.", { error_code: "session_verification_expired" }),
    });
  });
  await page.goto("/settings");
  await page.getByRole("button", { name: "Close account", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Close account", exact: true }).click();
  await expect(page.getByText("Another listener", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Close account", exact: true })).toBeVisible();
  expect(csrfTokens).toEqual([signedIn.csrf_token]);
});

test("a Google-only owner can check a local unknown outcome without Spotify actions", async ({ page }) => {
  const productRequests: string[] = [];
  let status = "pending";
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.hostname.endsWith(".spotify.com") || url.pathname === "/api/activity" ||
        url.pathname.startsWith("/spotify/") || request.method() === "POST") {
      productRequests.push(url.pathname);
    }
  });
  await page.route("**/api/session", (route) => route.fulfill({
    json: { ...signedIn, setup: { ...signedIn.setup, spotify_connected: false } },
  }));
  await page.route("**/api/account/status", (route) => route.fulfill({
    json: { ...activeAccount, connected: false, reconnect_ready: false },
  }));
  await page.route("**/api/activity/feed", (route) => route.fulfill({
    json: { success: true, workspace_id: 1, show_spotify_history: false, grant_generation: 0, entries: [], next_cursor: null, types: [] },
  }));
  await page.route("**/api/activity/withdrawal", (route) => {
    expect(route.request().method()).toBe("GET");
    return route.fulfill({ json: { success: true, withdrawal_status: status } });
  });
  await page.goto("/settings");
  await page.getByRole("link", { name: "View withdrawal activity" }).click();
  await expect(page).toHaveURL(/\/activity$/);
  await expect(page.getByRole("heading", { name: "Checking the outcome" })).toBeVisible();
  status = "outcome_unknown";
  await page.getByRole("button", { name: "Check withdrawal status" }).click();
  await expect(page.getByRole("heading", { name: "Outcome unknown" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Back to Settings" })).toHaveAttribute("href", "/settings");
  expect(productRequests).toEqual([]);
});

test("operator reviews requests and queues waitlist and off-list invitations", async ({ page }) => {
  await page.route("**/api/session", route => route.fulfill({ json: signedIn }));
  let admitted = false;
  let invited = false;
  await page.route("**/api/ops/waitlist?version=2", route => route.fulfill({ json: {
    success: true, version: 2, enabled: true, next_before: null,
    entries: [
      ...(invited ? [{
        id: 18, email: "another@example.test", joined_at: null, state: "admitted", delivery: "pending", expired: false,
      }] : []),
      {
        id: 17, email: "listener@example.test", joined_at: "2026-12-05T00:00:00Z",
        state: admitted ? "admitted" : "waiting", delivery: admitted ? "pending" : null, expired: false,
      },
    ],
  } }));
  for (const path of ["17/admit", "admit"]) {
    await page.route(`**/api/ops/waitlist/${path}?version=2`, route => {
      expect(route.request().method()).toBe("POST");
      expect(route.request().headers()["x-csrftoken"]).toBe(signedIn.csrf_token);
      if (path === "admit") {
        expect(route.request().postDataJSON()).toEqual({ email: "another@example.test" });
        invited = true;
      } else {
        admitted = true;
      }
      return route.fulfill({ json: { success: true, outcome: "admitted" } });
    });
  }
  await page.goto("/ops");
  await expect(page).toHaveURL(/\/ops\/waitlist$/);
  const listener = page.getByRole("listitem").filter({ hasText: "listener@example.test" });
  await expect(listener).toBeVisible();
  expect(admitted).toBe(false);
  await listener.getByRole("button", { name: "Admit", exact: true }).click();
  await expect(page.getByText("Admitted. The invitation email is queued.")).toBeVisible();
  await expect(listener.getByRole("button", { name: "Send again" })).toBeVisible();
  const form = page.getByRole("form", { name: "Admit an address" });
  await form.getByLabel("Email address").fill("another@example.test");
  await form.getByRole("button", { name: "Admit", exact: true }).click();
  const offList = page.getByRole("listitem").filter({ hasText: "another@example.test" });
  await expect(offList).toContainText("Off-list admission");
  await expect(offList.getByRole("button", { name: "Send again" })).toBeVisible();
  expect(invited).toBe(true);
});

test("operator sees an unreadable waitlist as a read failure", async ({ page }) => {
  await page.route("**/api/session", route => route.fulfill({ json: signedIn }));
  await page.route("**/api/ops/waitlist?version=2", route => route.fulfill({ json: { success: true, entries: [] } }));
  await page.goto("/ops/waitlist");
  await expect(page.getByRole("alert")).toContainText("The waitlist could not be loaded.");
  await expect(page.getByText("No requests or invitations")).toHaveCount(0);
});


test("operator can use existing waitlist actions while the previous API is serving", async ({ page }) => {
  await page.route("**/api/session", route => route.fulfill({ json: signedIn }));
  let admitted = false;
  await page.route("**/api/ops/waitlist?version=2", route => route.fulfill({ json: {
    success: true, enabled: true, next_before: null,
    entries: [
      { id: 17, email: "previous@example.test", state: admitted ? "active" : "waiting", delivery: admitted ? "pending" : null },
      { id: 16, email: "joined@example.test", state: "redeemed", delivery: "sent" },
    ],
  } }));
  await page.route("**/api/ops/waitlist/17/admit", route => {
    expect(route.request().headers()["x-csrftoken"]).toBe(signedIn.csrf_token);
    admitted = true;
    return route.fulfill({ json: { success: true } });
  });
  await page.goto("/ops/waitlist");
  await expect(page.getByText("Admission by address is unavailable during the update.")).toBeVisible();
  await expect(page.getByRole("form", { name: "Admit an address" })).toHaveCount(0);
  const previous = page.getByRole("listitem").filter({ hasText: "previous@example.test" });
  const joined = page.getByRole("listitem").filter({ hasText: "joined@example.test" });
  await expect(joined).toContainText("Signed up");
  await expect(joined.getByRole("button")).toHaveCount(0);
  await previous.getByRole("button", { name: "Admit", exact: true }).click();
  await expect(page.getByText("The invitation email is queued.")).toBeVisible();
  await expect(previous.getByRole("button", { name: "Send again" })).toBeVisible();
});

test("operator confirms a previous API write after reading the current waitlist API", async ({ page }) => {
  await page.route("**/api/session", route => route.fulfill({ json: signedIn }));
  await page.route("**/api/ops/waitlist?version=2", route => route.fulfill({ json: {
    success: true, version: 2, enabled: true, next_before: null,
    entries: [{
      id: 18, email: "listener@example.test", joined_at: "2026-12-05T00:00:00Z",
      state: "waiting", delivery: null, expired: false,
    }],
  } }));
  await page.route("**/api/ops/waitlist/18/admit?version=2", route => route.fulfill({ json: { success: true } }));
  await page.goto("/ops/waitlist");
  const row = page.getByRole("listitem").filter({ hasText: "listener@example.test" });
  await row.getByRole("button", { name: "Admit", exact: true }).click();
  await expect(page.getByText("The invitation email is queued.")).toBeVisible();
});

test("Activity settings confirm a link only after the owner acts and save each type separately", async ({ page }) => {
  const token = "a".repeat(43);
  const writes: Record<string, unknown>[] = [];
  const context = { ...signedIn, activity_email_settings_enabled: true };
  let state = {
    workspace_id: context.workspace.id, available: true, recipient: "owner@example.invalid",
    alternate: false, pending: "next@example.invalid" as string | null,
    manual_routine_failures: "activity_only", scheduled_routine_alerts: "per_type",
    types: [{ value: "routine_partial", label: "Routine partly completed", enabled: false }],
  };
  await page.route("**/api/session", route => route.fulfill({ json: context }));
  await page.route("**/api/settings", route => route.fulfill({ json: initial }));
  await page.route("**/api/activity/email", async route => {
    if (route.request().method() === "POST") {
      const body = route.request().postDataJSON();
      expect(route.request().headers()["x-csrftoken"]).toBe(context.csrf_token);
      writes.push(body);
      if (body.action === "confirm") state = { ...state, recipient: state.pending!, alternate: true, pending: null };
      else if (body.action === "preference") state = { ...state, types: [{ ...state.types[0]!, enabled: body.enabled }] };
    }
    await route.fulfill({ json: state });
  });
  await page.goto("/settings#verify-activity-email=" + token);
  await expect(page.getByLabel("Verification code")).toHaveValue(token);
  expect(new URL(page.url()).hash).toBe("");
  expect(writes).toEqual([]);
  await page.getByRole("button", { name: "Confirm address" }).click();
  await expect(page.getByText(/Verified alternate address/)).toContainText("next@example.invalid");
  await expect(page.getByText(/Run now failures appear in Activity only/)).toBeVisible();
  await page.getByText("Activity types (0 selected)").click();
  await page.getByRole("checkbox", { name: "Routine partly completed" }).click();
  await expect(page.getByRole("checkbox", { name: "Routine partly completed" })).toBeChecked();
  expect(writes).toEqual([
    { workspace_id: context.workspace.id, action: "confirm", token },
    { workspace_id: context.workspace.id, action: "preference", type: "routine_partial", enabled: true },
  ]);
});

test("Activity settings offer the failure choice outside the list of types", async ({ page }) => {
  const writes: Record<string, unknown>[] = [];
  const context = { ...signedIn, activity_email_settings_enabled: true };
  const problem = { value: "routine_problem", label: "Only when something goes wrong", enabled: false };
  const state = {
    workspace_id: context.workspace.id, available: true, recipient: "owner@example.invalid",
    alternate: false, pending: null,
    types: [problem, { value: "routine_partial", label: "Routine partly completed", enabled: false }],
  };
  await page.route("**/api/session", route => route.fulfill({ json: context }));
  await page.route("**/api/settings", route => route.fulfill({ json: initial }));
  await page.route("**/api/activity/email", async route => {
    if (route.request().method() === "POST") {
      writes.push(route.request().postDataJSON());
      problem.enabled = true;
    }
    await route.fulfill({ json: state });
  });
  await page.goto("/settings#activity-email");
  await expect(page.getByRole("heading", { name: "Activity email", exact: true })).toBeFocused();
  const choice = page.getByRole("checkbox", { name: problem.label });
  await expect(choice).toBeVisible();
  await expect(page.getByText(/starts failing, stops partway, needs your review/)).toBeVisible();
  await choice.click();
  await expect(choice).toBeChecked();
  await expect(page.getByText("Activity types (0 selected)")).toBeVisible();
  expect(writes).toEqual([
    { workspace_id: context.workspace.id, action: "preference", type: "routine_problem", enabled: true },
  ]);
});

test("Activity email lets a signed-out owner sign in and paste the verification code in Settings", async ({ page }) => {
  const token = "b".repeat(43);
  const recipient = "next@example.invalid";
  const session = { ...signedIn, activity_email_settings_enabled: true };
  let authenticated = false;
  let confirmed = false;
  await page.route("**/api/session", route => route.fulfill({ json: authenticated ? session : signedOut }));
  await page.route("**/api/settings", route => route.fulfill({ json: initial }));
  await page.route("**/login?*", route => {
    expect(route.request().url()).not.toContain(token);
    authenticated = true;
    return route.fulfill({ contentType: "text/html", body: '<a href="/settings">Open Settings</a>' });
  });
  await page.route("**/api/activity/email", route => {
    if (route.request().method() === "POST") {
      expect(route.request().postDataJSON()).toEqual({ workspace_id: session.workspace.id, action: "confirm", token });
      confirmed = true;
    }
    return route.fulfill({ json: {
      workspace_id: session.workspace.id, available: true, recipient: confirmed ? recipient : null,
      alternate: confirmed, pending: confirmed ? null : recipient, types: [],
    } });
  });

  await page.goto("/settings#verify-activity-email=" + token);
  await page.locator("#reconnect-consent").check();
  await page.getByRole("button", { name: "Continue with Google" }).click();
  await page.getByRole("link", { name: "Open Settings" }).click();
  const code = page.getByLabel("Verification code");
  await expect(code).toHaveValue("");
  expect(confirmed).toBe(false);
  await code.fill(token);
  await page.getByRole("button", { name: "Confirm address" }).click();
  await expect(page.getByText(/Verified alternate address/)).toContainText(recipient);
});

test("agent setup offers four clients and shows Connected after the first read", async ({ page }) => {
  await page.addInitScript(() => {
    let copied = "";
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: async (text: string) => { copied = text; }, readText: async () => copied },
    });
  });
  let mcp = "https://raccoon.fm/mcp";
  const ref = "AbCdEf0123456789abcdEF";
  let verified: string | null = null;
  let signed = true;
  let revoked = false;
  const grant = () => ({
    ref, label: "Claude Code", scope: "workspace:read", token_class: "oauth", state: "active",
    created_at: "2026-12-04T10:00:00", expires_at: "2027-01-03T10:00:00", last_used_at: null,
    verified_read_at: verified, ended_at: null, end_reason: null,
  });
  await page.route("**/api/session", route => route.fulfill({
    json: signed ? { ...signedIn, features: { mcp_url: mcp } } : signedOut,
  }));
  await page.route("**/api/agent-connections", route => route.fulfill(revoked ? {
    status: 503, json: error("Overview unavailable."),
  } : { json: {
    enabled: true, oauth_enabled: true, scopes: ["workspace:read"],
    limits: { max_active_grants: 5, default_lifetime_days: 30, max_lifetime_days: 90, history_retention_days: 90 },
    grants: [
      grant(),
      { ...grant(), ref: "Shared0123456789abcdEF", label: "Claude", verified_read_at: null },
      { ...grant(), ref: "CodexA0123456789abcdEF", label: "Codex", verified_read_at: "2026-12-04T10:15:00" },
    ],
  } }));
  await page.route(`**/api/agent-connections/grants/${ref}/revoke`, route => {
    revoked = true;
    return route.fulfill({ json: {
      success: true, message: "Connection revoked.",
      grant: { ...grant(), state: "revoked", verified_read_at: null, ended_at: "2026-12-04T12:00:00" },
    } });
  });
  await page.route("**/api/agent-connections/history*", route => {
    const older = new URL(route.request().url()).searchParams.has("before");
    return route.fulfill({ json: { items: verified ? [{
      kind: "call", grant_ref: ref, occurred_at: verified, result_class: "ok",
      tool: older ? "list_recent_activity" : "get_setup_status", duration_ms: 12, run_ref: null,
    }] : [], next_cursor: verified && !older ? "42" : null } });
  });

  await page.goto("/settings/agent-connections");
  const setupHeading = page.getByRole("heading", { name: "Connect an agent", exact: true });
  await expect(setupHeading).toBeVisible();
  // Setup comes before the destructive switch, which sits lower while access is on.
  const setupBox = await setupHeading.boundingBox();
  const turnOff = page.getByRole("button", { name: "Turn off and revoke all" });
  expect((await turnOff.boundingBox())!.y).toBeGreaterThan(setupBox!.y);
  // The owner sees the full read-only scope and its limits before connecting anything.
  const scope = page.locator(".sh-settings-heading");
  await expect(scope).toContainText("draft routines with dependencies and look up a Spotify playlist you own by name or link");
  await expect(scope).toContainText("preview changes to sources, collections, pins and automatic additions");
  await expect(scope).toContainText("setup progress, recent activity and run status");
  await expect(scope).toContainText("raccoon.fm won’t send playlist titles or track lists");
  await expect(scope).toContainText("can’t activate routines or change playlists or settings");
  const setup = page.getByRole("region", { name: "Connect an agent" });
  const client = setup.getByRole("combobox", { name: "Your agent" });
  await expect(client.locator("option")).toHaveText(["Claude Desktop", "Claude Code", "Codex Desktop", "Codex CLI"]);
  const connectorLink = setup.getByRole("link", { name: "Open Claude connector setup" });
  await expect(connectorLink).toHaveAttribute("href",
    "https://claude.ai/customize/connectors?modal=add-custom-connector&connectorName=raccoon.fm&connectorUrl=https%3A%2F%2Fraccoon.fm%2Fmcp");
  await expect(connectorLink).toHaveAttribute("rel", "noopener noreferrer");
  await expect(setup.getByLabel("Public MCP endpoint", { exact: true })).toHaveText(mcp);
  await expect(setup.getByRole("button", { name: "Copy Public MCP endpoint" })).toBeVisible();
  await expect(setup.getByText(/same Claude account/)).toBeVisible();
  await setup.getByText("Can’t find raccoon.fm in Claude Desktop?").click();
  await expect(setup.getByText(/Plugins or Customize/)).toBeVisible();
  await expect(setup.getByText("Add → Add custom connector")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await expect(setup.getByText("Connect", { exact: true })).toBeVisible();
  await expect(setup.getByText(
    "In a new Claude Desktop session, ask “Use raccoon.fm to check whether my raccoon.fm workspace is set up.”",
  )).toBeVisible();

  await client.selectOption("codex-desktop");
  await expect(setup.getByText("Add → Add custom connector")).toHaveCount(0);
  await expect(setup.getByLabel("Codex Desktop MCP endpoint", { exact: true })).toHaveText(mcp);
  await expect(setup.getByText("Add server → Streamable HTTP")).toBeVisible();
  await expect(setup.getByText(/check that its URL matches/)).toBeVisible();
  await expect(setup.getByText("Authenticate", { exact: true })).toBeVisible();
  await expect(setup.getByText(/Codex CLI shares these settings on the same host/)).toBeVisible();
  // The same grant can have a first read from CLI before Desktop discovers any tools.
  await expect(page.getByRole("heading", { name: /Codex .*Connected, read-only/ })).toBeVisible();
  const discovery = setup.getByText(/type \/mcp/i);
  await expect(discovery).toContainText("raccoon-web is connected and its tools are available");
  await expect(discovery).toContainText("“Connected” after a Codex CLI read");
  const desktopLogin = setup.getByText(/Desktop and the CLI can store sign-ins separately/);
  await expect(desktopLogin).toContainText("Desktop shows no tools after startup");
  await expect(desktopLogin).toContainText("authenticate in Desktop");
  await expect(desktopLogin).toContainText("Add as a new connection");
  await expect(desktopLogin).toContainText("At the connection limit, select Decline");
  await expect(desktopLogin).toContainText("read-only");
  // A plain server name can miss a slow optional server on the first turn.
  const prompt = "Use [$raccoon-web](mcp://raccoon-web) to call get_setup_status. Report only whether my raccoon.fm workspace is ready.";
  await expect(setup.getByLabel("Codex Desktop setup prompt", { exact: true })).toHaveText(prompt);
  await setup.getByRole("button", { name: "Copy Codex Desktop setup prompt" }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(prompt);
  const sessionCheck = setup.getByText(/in that session, check that the agent called/i);
  await expect(sessionCheck).toContainText("get_setup_status on raccoon-web");
  await expect(sessionCheck).toContainText("new successful setup read in History");
  await expect(setup.getByText(/first successful read/i)).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await expect(setup.getByText(/Approving a preview tool call/)).toContainText("reply “yes” in the same Codex conversation");
  await expect(setup.getByText(/interactive Codex session/)).toHaveCount(0);
  const macGuide = setup.getByRole("link");
  await expect(macGuide).toHaveCount(1);
  await expect(macGuide).toHaveAccessibleName("Troubleshoot Codex Desktop sign-in on Mac");
  await expect(macGuide).toHaveAttribute("href",
    "https://github.com/chrisrogers37/raccoon.fm/blob/main/documentation/guides/owner-interfaces.md#codex-desktop-sign-in");
  await expect(macGuide).toHaveAttribute("rel", /noreferrer/);
  await expect(page.getByText("Use a token instead")).toBeVisible();

  await client.selectOption("claude");
  await expect(setup.getByText(/mcp:\/\/raccoon-web/)).toHaveCount(0);
  await expect(desktopLogin).toHaveCount(0);
  // Public endpoint: the account connector is the primary Claude Code path, with one check prompt.
  await expect(discovery).toHaveCount(0);
  await expect(sessionCheck).toContainText("get_setup_status on raccoon.fm");
  await expect(connectorLink).toHaveAttribute("href", /connectorUrl=https%3A%2F%2Fraccoon\.fm%2Fmcp$/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await expect(setup.getByText(/same Claude account and organization/)).toBeVisible();
  await expect(setup.getByText(/wait until it connects/)).toBeVisible();
  await expect(setup.getByText("Claude’s OAuth client (CIMD)")).toBeVisible();
  await expect(setup.getByText(/Only reuse a connection approved for this workspace/)).toBeVisible();
  await expect(setup.getByText(/use that name in the steps below/)).toBeVisible();
  await expect(setup.getByText(/connector is active under claude.ai/)).toBeVisible();
  await expect(setup.getByText(/successful setup read from Claude in History/)).toBeVisible();
  await setup.getByText("Can’t add a connector at work?").click();
  await expect(setup.getByText(/Organization settings → Connectors/)).toBeVisible();
  await expect(setup.getByText(/disable it before switching/)).toContainText("/status");
  await expect(setup.getByLabel("Claude Code add command", { exact: true })).toHaveCount(0);
  await expect(setup.getByText(
    "In a new Claude Code session, ask “Use raccoon.fm to check whether my raccoon.fm workspace is set up.”",
  )).toBeVisible();
  await expect(setup.getByText(/Use raccoon-web to check/)).toHaveCount(0);
  await setup.getByRole("button", { name: "Use direct setup instead" }).click();
  await expect(setup.getByRole("link")).toHaveCount(0);
  await expect(setup.getByText(
    "In a new Claude Code session, ask “Use raccoon-web to check whether my raccoon.fm workspace is set up.”",
  )).toBeVisible();
  await expect(setup.getByText(/Use raccoon\.fm to check/)).toHaveCount(0);
  await expect(page.getByLabel("Claude Code add command", { exact: true })).toHaveText(
    `claude mcp add --transport http --scope user --client-id https://claude.ai/oauth/claude-code-client-metadata raccoon-web ${mcp}`);
  await expect(setup.getByText(/If Claude Code keeps asking/)).toBeVisible();
  await expect(page.getByLabel("Claude Code sign-in command", { exact: true })).toHaveText("claude mcp login raccoon-web");

  await setup.getByRole("button", { name: "Use Claude account connector" }).click();
  await expect(connectorLink).toBeVisible();
  await setup.getByRole("button", { name: "Use direct setup instead" }).click();
  // The direct choice resets when the agent changes.
  await client.selectOption("codex");
  await client.selectOption("claude");
  await expect(setup.getByRole("link", { name: "Open Claude connector setup" })).toBeVisible();
  await expect(setup.getByLabel("Claude Code add command", { exact: true })).toHaveCount(0);
  await setup.getByRole("button", { name: "Use direct setup instead" }).click();

  // The copied note belongs to one client and is gone after switching.
  const note = page.locator(".sh-agent-command [role=status]").first();
  await page.getByRole("button", { name: "Copy Claude Code add command" }).click();
  await expect(note).not.toBeEmpty();
  await client.selectOption("codex");
  await expect(page.getByLabel("Codex CLI add command", { exact: true })).toHaveText(`codex mcp add raccoon-web --url ${mcp}`);
  await expect(desktopLogin).toHaveCount(0);
  await expect(page.getByLabel("Codex CLI sign-in command", { exact: true })).toHaveText("codex mcp login raccoon-web");
  await expect(setup.getByText(/interactive Codex session/)).toContainText("reply “yes” in the same Codex conversation");
  await expect(sessionCheck).toContainText("get_setup_status on raccoon-web");
  await expect(sessionCheck).toContainText("new successful setup read in History");
  await expect(setup.getByText(/first successful read/i)).toHaveCount(0);
  await expect(page.locator(".sh-agent-command [role=status]").first()).toBeEmpty();

  // No horizontal scrolling at 360px.
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

  const connections = page.getByRole("region", { name: "Connections", exact: true });
  const connection = connections.getByRole("listitem").filter({ hasText: "ref AbCdEf" });
  await expect(connection.getByRole("heading", { name: /Waiting for first read/ })).toBeVisible();
  verified = "2026-12-04T11:00:00";
  await connections.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(connection.getByRole("heading", { name: /Connected, read-only/ })).toBeVisible();
  // A successful direct read does not establish that the shared Claude connector works.
  const shared = connections.getByRole("listitem").filter({ hasText: "ref Shared" });
  await expect(shared.getByRole("heading", { name: /Claude .*Waiting for first read/ })).toBeVisible();
  await expect(connection.getByText("First successful read", { exact: true })).toBeVisible();
  await expect(connection.getByText("2026-12-04 11:00 UTC", { exact: true })).toBeVisible();
  await expect(page.getByText(/Read setup status: Succeeded/)).toBeVisible();
  await expect(setup.getByLabel("Codex CLI setup prompt", { exact: true })).toHaveText(prompt);
  await expect(setup.getByText(/new Codex CLI session/)).toBeVisible();
  await expect(setup.getByText(/go to sign-in only if its URL matches/)).toBeVisible();

  // Returning from the agent updates connection status without discarding older history.
  await page.getByRole("button", { name: "Load older history" }).click();
  const older = page.getByText(/Read recent activity: Succeeded/);
  await expect(older).toBeVisible();
  const refreshed = page.waitForResponse("**/api/agent-connections");
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await refreshed;
  await expect(older).toBeVisible();

  await connection.getByRole("button", { name: "Revoke Claude Code" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Revoke", exact: true }).click();
  await expect(page.getByText("Agent connections could not be loaded.")).toBeVisible();
  await expect(connection.getByRole("heading", { name: /Revoked, read-only/ })).toBeVisible();
  await expect(connection.getByRole("button", { name: "Revoke Claude Code" })).toHaveCount(0);

  // Private endpoints stay available for local setup and never appear in Claude’s account handoff.
  revoked = false;
  mcp = "http://127.0.0.1:5000/mcp";
  await page.reload();
  await expect(setup.getByLabel("Claude Code add command", { exact: true })).toContainText(mcp);
  await expect(setup.getByRole("link")).toHaveCount(0);
  await expect(setup.getByRole("button", { name: /direct setup|account connector/ })).toHaveCount(0);
  await client.selectOption("claude-desktop");
  await expect(setup.getByText("Claude Desktop setup requires the public raccoon.fm endpoint.")).toBeVisible();
  await expect(connectorLink).toHaveCount(0);
  await expect(setup.getByLabel("Public MCP endpoint", { exact: true })).toHaveCount(0);

  // A signed-out owner who lands on a consent link is sent to sign in, keeping the request.
  signed = false;
  await page.goto(`/settings/agent-connections/authorize?request=${ref}`);
  await expect(page).toHaveURL(new RegExp(`/signin\\?next=agent-${ref}`));
});

test("manual setup can verify a read and refresh past a pending older history page", async ({ page }) => {
  const ref = "AbCdEf0123456789abcdEF";
  const occurredAt = "2026-12-04T11:00:00";
  const oldPage = deferred();
  const newFirstPage = deferred();
  let verified = false;
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: async () => { throw new Error("Clipboard unavailable"); } },
    });
  });
  await page.route("**/api/session", route => route.fulfill({
    json: { ...signedIn, features: { mcp_url: "https://raccoon.fm/mcp" } },
  }));
  await page.route("**/api/agent-connections", route => route.fulfill({ json: {
    enabled: true, oauth_enabled: false, scopes: ["workspace:read"],
    limits: { max_active_grants: 5, default_lifetime_days: 30, max_lifetime_days: 90, history_retention_days: 90 },
    grants: [{
      ref, label: "Laptop", scope: "workspace:read", token_class: "manual", state: "active",
      created_at: "2026-12-04T10:00:00", expires_at: "2027-01-03T10:00:00", last_used_at: occurredAt,
      verified_read_at: verified ? occurredAt : null, ended_at: null, end_reason: null,
    }],
  } }));
  const row = {
    kind: "call", grant_ref: ref, occurred_at: occurredAt, result_class: "ok",
    tool: "get_setup_status", duration_ms: 12, run_ref: null,
  };
  await page.route("**/api/agent-connections/history*", async route => {
    const before = new URL(route.request().url()).searchParams.get("before");
    if (before === "42") {
      await oldPage.promise;
      return route.fulfill({ status: 503, json: error("History unavailable.") });
    }
    if (before === "84") return route.fulfill({ json: { items: [{ ...row, tool: "list_recent_activity" }], next_cursor: null } });
    if (verified) {
      await newFirstPage.promise;
      return route.fulfill({ json: { items: [row], next_cursor: "84" } });
    }
    return route.fulfill({ json: { items: [], next_cursor: "42" } });
  });

  await page.goto("/settings/agent-connections");
  await expect(page.getByRole("heading", { name: /Laptop.*Waiting for first read/ })).toBeVisible();
  await page.getByRole("button", { name: "Copy Claude Code command" }).click();
  await expect(page.getByText("Copying was blocked. Select the text and copy it.")).toBeVisible();
  await expect(page.getByText(/Use raccoon to check whether my raccoon\.fm workspace is set up/)).toBeVisible();
  await expect(page.getByText(/in that session, check that the agent called/i)).toContainText("get_setup_status on raccoon");

  const older = page.getByRole("button", { name: "Load older history" });
  const loadingOlder = page.waitForRequest("**/api/agent-connections/history*&before=42");
  await older.click();
  await loadingOlder;
  verified = true;
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(older).toHaveCount(0);
  await expect(page.getByRole("heading", { name: /Laptop.*Connected/ })).toBeVisible();
  newFirstPage.resolve();
  await expect(older).toBeVisible();
  await page.route("**/api/agent-connections/history*", route =>
    route.fulfill({ status: 503, json: error("Unavailable") }), { times: 1 });
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(page.getByText("History could not be loaded.")).toBeVisible();
  await older.click();
  await expect(page.getByText(/Read recent activity: Succeeded/)).toBeVisible();
  const staleResponse = page.waitForResponse(response => new URL(response.url()).searchParams.get("before") === "42");
  oldPage.resolve();
  await (await staleResponse).finished();
  await expect(page.getByText("More history could not be loaded.")).toHaveCount(0);
});

test("stale replacements reload consent choices and a late decision cannot redirect after navigation", async ({ page }) => {
  const request = "AbCdEf0123456789abcdEF";
  const oldRef = "A".repeat(22);
  const newRef = "B".repeat(22);
  const redirect = "http://127.0.0.1:41000/callback/AAAAAAAAAAAA?code=synthetic";
  const pending = deferred();
  let stale = true;
  let full = false;
  let decisions = 0;
  const callbacks: string[] = [];
  await page.route("**/api/session", route => route.fulfill({
    json: { ...signedIn, features: { mcp_url: "https://raccoon.fm/mcp" } },
  }));
  await page.route("**/api/agent-connections", route => route.fulfill({ status: 503, json: error("Overview unavailable.") }));
  await page.route("**/api/agent-connections/history*", route => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/api/agent-oauth/consent?request=*", route => route.fulfill({ json: {
    client_name: "Codex", scope: "workspace:read", expires_at: "2026-12-04T10:10:00+00:00",
    replaceable: !full ? [] : stale ? [{ ref: oldRef, label: "Old connection" }] : [{ ref: newRef, label: "Current connection" }],
  } }));
  await page.route("**/api/agent-oauth/decision", async route => {
    decisions++;
    if (!full) {
      full = true;
      return route.fulfill({ status: 409, json: error("Replace one of the existing connections to continue.") });
    }
    if (!stale) {
      await pending.promise;
      return route.fulfill({ json: { redirect_url: redirect } });
    }
    expect(route.request().postDataJSON()).toEqual({ request, allow: true, replace_ref: oldRef });
    stale = false;
    return route.fulfill({ status: 409, json: error("Replacement changed.") });
  });
  await page.route("http://127.0.0.1:41000/**", route => {
    callbacks.push(route.request().url());
    return route.abort();
  });

  await page.goto(`/settings/agent-connections/authorize?request=${request}`);
  const select = page.getByRole("combobox", { name: "Replace an existing connection (optional)" });
  const allow = page.getByRole("button", { name: "Allow read access" });
  await expect(allow).toBeVisible();
  await expect(select).toHaveCount(0);
  await page.route("**/api/agent-oauth/consent?request=*", route =>
    route.fulfill({ status: 503, json: error("Unavailable") }), { times: 1 });
  await allow.click();
  await page.getByRole("button", { name: "Retry loading request" }).click();
  await expect(page.getByRole("alert")).toHaveText("Replace one of the existing connections to continue.");
  expect(decisions).toBe(1);
  await select.selectOption(oldRef);
  await allow.click();
  await expect(page.getByRole("alert")).toHaveText("That connection is no longer available. Choose again.");
  await expect(select).toHaveValue("");
  await expect(select.getByRole("option", { name: "Old connection" })).toHaveCount(0);
  await select.selectOption(newRef);
  const lateDecision = page.waitForRequest("**/api/agent-oauth/decision");
  await allow.click();
  expect((await lateDecision).postDataJSON()).toEqual({ request, allow: true, replace_ref: newRef });
  await page.getByRole("link", { name: "Agent connections", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Agent connections", exact: true })).toBeVisible();
  const response = page.waitForResponse("**/api/agent-oauth/decision");
  pending.resolve();
  await (await response).finished();
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  expect(callbacks).toEqual([]);
  await expect(page).toHaveURL(/\/settings\/agent-connections$/);
});

for (const { name, destination, target } of [
  { name: "Claude", destination: "claude.ai", target: "https://claude.ai/api/mcp/auth_callback" },
  { name: "Codex", destination: "your local computer", target: "http://127.0.0.1:41000/callback/AAAAAAAAAAAA" },
]) {
  test(`declining ${name} consent returns to ${destination} without replacing a connection`, async ({ page }) => {
    const ref = "AbCdEf0123456789abcdEF";
    const redirect = `${target}?error=access_denied&state=synthetic-state`;
    await page.route("**/api/session", route => route.fulfill({
      json: { ...signedIn, features: { mcp_url: "https://raccoon.fm/mcp" } },
    }));
    await page.route("**/api/agent-oauth/consent?request=*", route => route.fulfill({ json: {
      client_name: name, scope: "workspace:read", expires_at: "2026-12-04T10:10:00+00:00",
      replaceable: [{ ref, label: "Existing connection" }],
    } }));
    await page.route("**/api/agent-oauth/decision", route => route.fulfill({ json: { redirect_url: redirect } }));
    // Observe the attempted callback and intercept it before it leaves the fixture.
    await page.route(`${new URL(target).origin}/**`, route => route.abort());

    await page.goto(`/settings/agent-connections/authorize?request=${ref}`);
    await expect(page.getByRole("heading", { name: `Let ${name} read your workspace?` })).toBeVisible();
    await expect(page.getByText(`After you answer, this browser returns to ${destination}.`)).toBeVisible();
    await expect(page.getByText(/draft routines with dependencies and look up a Spotify playlist you own by name or link/)).toBeVisible();
    await expect(page.getByText(/preview changes to sources, collections, pins and automatic additions/)).toBeVisible();
    await expect(page.getByText(/raccoon\.fm won’t send playlist titles or track lists\. Your agent can’t activate routines/)).toBeVisible();
    await page.getByRole("combobox", { name: "Replace an existing connection (optional)" }).selectOption(ref);

    const decision = page.waitForRequest("**/api/agent-oauth/decision");
    const callback = page.waitForRequest(request => request.url() === redirect);
    await page.getByRole("button", { name: "Decline", exact: true }).click();
    expect((await decision).postDataJSON()).toEqual({ request: ref, allow: false });
    expect((await callback).isNavigationRequest()).toBe(true);
  });
}

test("CLI consent and session controls work independently of agent access", async ({ page }) => {
  const ref = "CliRef0123456789abcdEF";
  const created = "2026-12-14T10:00:00Z";
  let revoked = false;
  let writable = false;
  const session = () => ({
    ref, label: "raccoon.fm CLI", scope: "workspace:read", token_class: "oauth",
    state: revoked ? "revoked" : "active", write_enabled: writable,
    created_at: created, expires_at: "2027-01-13T10:00:00Z", last_used_at: created,
    verified_read_at: created, ended_at: revoked ? created : null, end_reason: revoked ? "owner" : null,
  });
  const agentCalls: string[] = [];
  await page.route("**/api/agent-connections**", route => {
    agentCalls.push(route.request().url());
    return route.abort();
  });
  await page.route("**/api/session", route => route.fulfill({ json: signedIn }));
  await page.route("**/api/agent-oauth/consent?request=*", route => route.fulfill({ json: {
    client_name: "raccoon.fm CLI", scope: "workspace:read", expires_at: created, replaceable: [],
  } }));
  const other = { ...session(), ref: "Z".repeat(22), last_used_at: null };
  await page.route("**/api/settings", route => route.fulfill({ json: initial }));
  await page.route("**/api/cli-sessions", route => route.fulfill({ json: {
    success: true, grants: revoked ? [other] : [session(), other],
  } }));
  await page.route(`**/api/cli-sessions/grants/${ref}/write-access`, route => {
    expect(route.request().headers()["x-csrftoken"]).toBe(signedIn.csrf_token);
    expect(route.request().postDataJSON()).toEqual({ write_enabled: true });
    writable = true;
    return route.fulfill({ json: { success: true, message: "Permission updated.", grant: session() } });
  });
  await page.route(`**/api/cli-sessions/grants/${ref}/revoke`, route => {
    expect(route.request().headers()["x-csrftoken"]).toBe(signedIn.csrf_token);
    revoked = true;
    writable = false;
    return route.fulfill({ json: { success: true, message: "Revoked.", grant: session() } });
  });

  await page.goto(`/settings/agent-connections/authorize?request=${ref}`);
  await expect(page.getByRole("heading", { name: "Let raccoon.fm CLI read your workspace?" })).toBeVisible();
  await expect(page.getByText(/Only approve if you just ran/)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await expect(page.getByRole("combobox")).toHaveCount(0);
  await page.getByRole("link", { name: "CLI sessions" }).click();
  const list = page.getByRole("list", { name: "Active CLI sessions" });
  await expect(list.getByRole("listitem")).toHaveCount(2);
  await expect(list.getByText(/Last used/).first()).toBeVisible();
  await expect(list.getByText("Never")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await expect(page.getByRole("button", { name: "Create token" })).toHaveCount(0);
  const toggle = page.getByRole("switch", { name: `Allow confirmed changes for session ${ref}` });
  await expect(toggle).not.toBeChecked();
  await toggle.click();
  await expect(page.getByText(/Review and confirm each change there/)).toBeVisible();
  expect(writable).toBe(false);
  await page.getByRole("button", { name: "Allow confirmed changes", exact: true }).click();
  await expect(toggle).toBeChecked();
  const logout = list.getByRole("button", { name: `Sign out session ${ref}` });
  await logout.click();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  expect(revoked).toBe(false);
  await logout.click();
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await expect(list.getByRole("listitem")).toHaveCount(1);
  await expect(list.getByText(other.ref)).toBeVisible();
  await expect(list.getByRole("switch")).not.toBeChecked();
  expect(revoked).toBe(true);
  expect(agentCalls).toEqual([]);
});

test("CLI sessions are loaded only on demand and recover after an unknown reply", async ({ page }) => {
  let reads = 0;
  await page.route("**/api/cli-sessions", route => {
    reads++;
    return reads === 1 ? route.abort() : route.fulfill({ json: { success: true, grants: [] } });
  });
  await setup(page);
  const summary = page.locator("#cli-sessions summary");
  await expect(summary).toBeVisible();
  expect(reads).toBe(0);
  await summary.click();
  await expect(page.getByText("CLI sessions could not be loaded.")).toBeVisible();
  await page.locator("#cli-sessions").getByRole("button", { name: "Try again" }).click();
  await expect(page.getByText(/No active CLI sessions/)).toBeVisible();
});

async function ownerReviews(page: Page) {
  const ref = "A".repeat(22);
  const grant = {
    ref, label: "Selected desktop", scope: "workspace:read", token_class: "manual", state: "active",
    write_enabled: false, created_at: "2026-12-04T10:00:00", expires_at: "2027-01-03T10:00:00",
    last_used_at: null, verified_read_at: null, ended_at: null, end_reason: null,
  };
  const grants = [grant, { ...grant, ref: "B".repeat(22), label: "Other connection" }];
  const reviews = new Map<string, object>();
  const writes: string[] = [];
  const histories: string[] = [];
  await page.route("**/api/**", async route => {
    const request = route.request();
    const { pathname, search } = new URL(request.url());
    if (pathname === "/api/owner/web/v1/continuations/resolve" && request.method() === "POST") {
      const review = reviews.get(request.postDataJSON().instruction);
      return review ? route.fulfill({ json: { success: true, message: "Review ready.", review } })
        : route.fulfill({ status: 404, json: error("Expired.") });
    }
    if (request.method() !== "GET") {
      writes.push(pathname);
      return route.abort();
    }
    if (pathname === "/api/session") return route.fulfill({ json: {
      ...signedIn, activity_email_settings_enabled: true,
    } });
    if (pathname === "/api/account/status") return route.fulfill({ json: { success: true, ...activeAccount } });
    if (pathname === "/api/agent-connections") return route.fulfill({ json: {
      enabled: true, oauth_enabled: true, scopes: ["workspace:read"], grants,
      limits: { max_active_grants: 5, default_lifetime_days: 30, max_lifetime_days: 90, history_retention_days: 90 },
    } });
    if (pathname === "/api/cli-sessions") return route.fulfill({ json: {
      success: true, grants: grants.map(item => ({ ...item, label: "raccoon.fm CLI", token_class: "oauth" })),
    } });
    if (pathname === "/api/agent-connections/history") {
      histories.push(search);
      return route.fulfill({ json: { items: [], next_cursor: null } });
    }
    if (pathname === "/api/activity/email") return route.fulfill({ json: {
      workspace_id: signedIn.workspace.id, available: true, recipient: "owner@example.invalid",
      alternate: false, pending: "next@example.invalid",
      manual_routine_failures: "activity_only", scheduled_routine_alerts: "per_type",
      types: [{ value: "routine_partial", label: "Routine partly completed", enabled: false }],
    } });
    return route.abort();
  });
  async function open(command: string, options: object = {}, audience: string | null = null) {
    const instruction = "x".repeat(48 + reviews.size);
    if (command) reviews.set(instruction, {
      command, options, source: "cli", audience, expires_at: new Date(Date.now() + 600000).toISOString(),
    });
    await page.goto("/settings#owner-review=" + instruction);
  }
  return { ref, open, writes, histories };
}

test("private owner review targets one connection and never grants permissions on load", async ({ page }) => {
  const { ref, open, writes, histories } = await ownerReviews(page);
  await open("connection list");
  await expect(page.getByText(/2 of 5 active agent connections/)).toBeVisible();
  await expect(page.getByRole("list", { name: "Active CLI sessions" }).getByRole("listitem")).toHaveCount(2);
  await expect(page.getByRole("button", { name: /Sign out session|Revoke/ })).toHaveCount(0);
  await open("connection write", { grant_ref: ref, enabled: true }, "mcp");
  const permission = page.getByRole("switch", { name: /Allow confirmed changes for Selected desktop/ });
  await expect(permission).toHaveAttribute("aria-checked", "false");
  await expect(page.getByText(/Other connection/)).toHaveCount(0);
  await expect(page.getByRole("button", { name: /Replace token|Create token|Revoke/ })).toHaveCount(0);
  await permission.click();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await open("connection write", { grant_ref: ref, enabled: false }, "mcp");
  await expect(page.getByText("Off", { exact: true })).toBeVisible();
  await expect(page.getByRole("switch")).toHaveCount(0);
  await open("connection create", { label: "My client", expires_in_days: 9 });
  await expect(page.locator("#agent-label")).toHaveValue("My client");
  await expect(page.locator("#agent-days")).toHaveValue("9");
  await open("connection history", { limit: 5, cursor: "42" });
  await expect(page.getByText("No history yet.")).toBeVisible();
  expect(histories.length).toBeGreaterThan(0);
  expect(new Set(histories)).toEqual(new Set(["?limit=5&before=42"]));
  await open("connection revoke", { grant_ref: ref }, "cli");
  await expect(page.getByRole("list", { name: "Active CLI sessions" }).getByRole("listitem")).toHaveCount(1);
  await expect(page.getByText("B".repeat(22))).toHaveCount(0);
  expect(writes).toEqual([]);
});

test("private owner review keeps recipient, provider and closure actions separate and handles expiry", async ({ page }) => {
  const { open, writes } = await ownerReviews(page);
  await open("email recipient", { action: "confirm" });
  await expect(page.getByLabel("Verification code")).toHaveValue("");
  await expect(page.getByRole("button", { name: "Cancel replacement" })).toHaveCount(0);
  await open("spotify setup");
  await expect(page.getByRole("link", { name: "Open Spotify app setup" })).toHaveAttribute("href", "/setup/3");
  await open("spotify connect", { intent: "repair" });
  await expect(page.getByRole("link", { name: "Review Spotify app settings" })).toHaveAttribute("href", "/setup/problem");
  await open("spotify disconnect");
  await expect(page.getByRole("button", { name: "Disconnect Spotify" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Close account" })).toHaveCount(0);
  await open("account change", { action: "close" });
  await expect(page.getByRole("button", { name: "Close account" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Disconnect Spotify" })).toHaveCount(0);
  await open("");
  await expect(page.getByText(/expired or is unavailable for this workspace/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Close account" })).toHaveCount(0);
  expect(writes).toEqual([]);
});

test("saved options validate, preserve typed false and leave Activity email alone", async ({ page }) => {
  const state = await setup(page);
  const option = page.getByRole("spinbutton", { name: "Number of tracks to keep at start" });
  const legacy = page.getByRole("checkbox", { name: "Legacy notification preference" });
  await option.fill("-7");
  await save(page).click();
  await expect(page.getByText(/Choose 0 or more/)).toBeVisible();
  expect(state.posts).toEqual([]);
  await option.fill("3");
  await page.getByRole("combobox", { name: "Theme preference" }).selectOption("dark");
  await legacy.press("Space");
  await expect(legacy).toBeChecked();
  await save(page).click();
  await expect(page.locator(".sh-toast")).toBeVisible();
  expect(state.posts[0]?.body).toMatchObject({
    default_algorithm_params: { keep_first: 3 }, theme: "dark", notifications_enabled: true,
  });
  expect(state.posts[0]?.body.default_algorithm_params).toEqual({ keep_first: 3 });
  await page.getByRole("button", { name: "Reset shuffle options" }).click();
  await legacy.press("Space");
  await expect(legacy).not.toBeChecked();
  await save(page).click();
  await expect.poll(() => state.posts.length).toBe(2);
  expect(state.posts[1]?.body.default_algorithm_params).toEqual({});
  expect(state.posts[1]?.body.notifications_enabled).toBe(false);
  expect(state.posts[1]?.body).not.toHaveProperty("theme");
});

test("signed-out owner review explains reopening the link without sending it to login", async ({ page }) => {
  const instruction = "x".repeat(50);
  const posts: string[] = [];
  await page.route("**/api/**", route => {
    const request = route.request();
    if (request.url().endsWith("/api/session")) return route.fulfill({ json: signedOut });
    posts.push(request.url());
    return route.abort();
  });
  await page.goto("/settings#owner-review=" + instruction);
  await expect(page.getByText(/After signing in, reopen the original review link/)).toBeVisible();
  const login = page.locator("form[action='/login']");
  await expect(login.getByRole("button", { name: "Continue with Google" })).toBeVisible();
  await expect(login.locator("[name=next]")).toHaveCount(0);
  expect(await login.evaluate(form => form.outerHTML)).not.toContain(instruction);
  expect(posts).toEqual([]);
});

test("revision-aware Settings submit only edits and keep a stale draft for review", async ({ page }) => {
  const revision = "a".repeat(64);
  const requests: object[] = [];
  await page.route("**/api/session", route => route.fulfill({ json: signedIn }));
  await page.route("**/api/settings", route => {
    if (route.request().method() === "GET") return route.fulfill({ json: { ...initial, revision } });
    requests.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: error("Your settings changed. Reload Settings before saving again.") });
  });
  await page.goto("/settings");
  await expect(save(page)).toHaveAttribute("aria-disabled", "true");
  await limit(page).fill("13");
  await save(page).click();
  await expect(page.getByText("Your settings changed. Reload Settings before saving again.")).toBeVisible();
  await expect(limit(page)).toHaveValue("13");
  expect(requests).toEqual([{ expected_revision: revision, max_snapshots_per_playlist: 13 }]);
});

// What can outlast a sign-out on a shared browser: a restored page, stored
// Workshop orders and an unconfirmed saved draft.
const checkpoints = "raccoon.fm.workshop.checkpoints";
const day = 24 * 60 * 60 * 1000;
const disconnected = { ...signedIn, setup: { ...signedIn.setup, spotify_connected: false } };

/** Rows in the shape the Workshop checkpoint store keeps them. */
async function seedOrders(page: Page, orders: { owner: string; ageDays: number }[]) {
  await page.evaluate(async ({ name, day, orders }) => {
    const db = await new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(name, 1);
      request.onupgradeneeded = () => {
        request.result.createObjectStore("consent");
        request.result.createObjectStore("orders").createIndex("editedAt", "editedAt");
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
    const tx = db.transaction(["consent", "orders"], "readwrite");
    for (const { owner, ageDays } of orders) {
      tx.objectStore("consent").put({ epoch: 1, activation: `activation-${owner}` }, owner);
      tx.objectStore("orders").put(
        { revision: 1, order: null, incomplete: true, editedAt: Date.now() - ageDays * day },
        [owner, "playlist"],
      );
    }
    tx.objectStore("consent").put("unreadable", "damaged");
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onabort = () => reject(tx.error);
    });
    db.close();
  }, { name: checkpoints, day, orders });
}

/** Which owners still have order content, and which still have recovery switched on. */
function storedOrders(page: Page) {
  return page.evaluate(async (name) => {
    const db = await new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(name);
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
    const tx = db.transaction(["consent", "orders"]);
    const rows = <T>(request: IDBRequest<T>) => new Promise<T>((resolve) => {
      request.onsuccess = () => resolve(request.result);
    });
    const [keys, values, owners, consents] = await Promise.all([
      rows(tx.objectStore("orders").getAllKeys()),
      rows(tx.objectStore("orders").getAll()),
      rows(tx.objectStore("consent").getAllKeys()),
      rows(tx.objectStore("consent").getAll()),
    ]);
    db.close();
    return {
      orders: keys.flatMap((key, i) => values[i].editedAt === undefined ? [] : [(key as string[])[0]]),
      active: owners.filter((_, i) => !!consents[i]?.activation),
    };
  }, checkpoints);
}

const signedOutPage = (page: Page) => page.route("**/logout", (route) => route.fulfill({
  contentType: "text/html",
  body: '<!doctype html><html lang="en"><title>Signed out</title><h1>Signed out</h1></html>',
}));
const signedOutHeading = (page: Page) => page.getByRole("heading", { name: "Signed out" });
const logOut = (page: Page) => page.getByRole("button", { name: "Log out", exact: true });
const earlierOrders = [{ owner: "current", ageDays: 1 }, { owner: "earlier", ageDays: 2 }];

const pageHidden = (page: Page) => page.evaluate(() =>
  window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true })));
const pageRestored = (page: Page) => page.evaluate(() =>
  window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true })));

/** Session reads wait until released, then answer with the latest reply. */
async function heldSession(page: Page) {
  const held = { gate: deferred(), reads: 0, reply: { json: signedIn } as { status?: number; json: unknown } };
  await page.route("**/api/session", async (route) => {
    held.reads++;
    await held.gate.promise;
    await route.fulfill(held.reply);
  });
  return held;
}

test("a restored page shows no account details until the session is read again", async ({ page }) => {
  await setup(page);
  const name = page.locator(".sh-settings-account-name");
  await expect(name).toBeVisible();
  const session = await heldSession(page);
  await pageHidden(page);
  await expect(name).toBeHidden();
  await expect(limit(page)).toBeHidden();
  await expect(page).toHaveTitle("raccoon.fm");
  session.reply = { json: signedOut };
  await pageRestored(page);
  await expect.poll(() => session.reads).toBe(1);
  await expect(page.getByText("Connecting your session…")).toBeVisible();
  await expect(name).toBeHidden();
  await expect(page.getByRole("navigation", { name: "Main navigation" })).toHaveCount(0);
  session.gate.resolve();
  await expect(page.getByRole("heading", { name: "Sign in to continue" })).toBeVisible();
  await expect(page.getByText("Alice")).toHaveCount(0);
  await expect(page).toHaveTitle("Sign in to continue · raccoon.fm");
});

test("a restored page keeps no message for screen readers", async ({ page }) => {
  await setup(page);
  const live = page.locator("[aria-live] > span");
  await limit(page).fill("17");
  await page.getByRole("button", { name: "Save settings", exact: true }).click();
  await expect(live.filter({ hasText: /./ })).toHaveCount(1);
  await heldSession(page);
  await pageHidden(page);
  await expect(live).toHaveText(["", ""]);
});

test("a restored page stays hidden when the session cannot be read, then returns with its unsaved edit", async ({ page }) => {
  await setup(page);
  await limit(page).fill("17");
  const session = await heldSession(page);
  session.reply = { status: 503, json: error("Session unavailable.") };
  session.gate.resolve();
  await pageHidden(page);
  await pageRestored(page);
  await expect(page.getByRole("heading", { name: "Your session could not be loaded" })).toBeVisible();
  await expect(limit(page)).toBeHidden();
  await expect(page.locator(".sh-settings-account-name")).toBeHidden();
  session.reply = { json: signedIn };
  await page.getByRole("button", { name: "Try again", exact: true }).click();
  await expect(limit(page)).toBeVisible();
  await expect(limit(page)).toHaveValue("17");
  await expect(page.getByRole("heading", { name: "Your session could not be loaded" })).toHaveCount(0);
});

test("a restored page for the same person keeps its unsaved edit and scroll position", async ({ page }) => {
  await setup(page);
  await expect(limit(page)).toBeVisible();
  await page.evaluate(() => window.scrollTo({ top: 200, behavior: "instant" }));
  // Filling a field out of view starts a smooth scroll, which could still move the page once its position is read.
  await expect(limit(page)).toBeInViewport({ ratio: 1 });
  await limit(page).fill("17");
  const scrolled = await page.evaluate(() => window.scrollY);
  expect(scrolled).toBeGreaterThan(0);
  await pageHidden(page);
  await expect(limit(page)).toBeHidden();
  await pageRestored(page);
  await expect(limit(page)).toBeVisible();
  await expect(limit(page)).toHaveValue("17");
  expect(await page.evaluate(() => window.scrollY)).toBe(scrolled);
  await expect(page).toHaveTitle("Settings · raccoon.fm");
});

test("sign-out removes unconfirmed saved drafts from this tab", async ({ page }) => {
  await setup(page);
  await signedOutPage(page);
  await page.evaluate(() => {
    sessionStorage.setItem('workshop.saved-draft.v1:["alice",1,"first"]', "draft");
    sessionStorage.setItem('workshop.saved-draft.v1:["someone",2,"second"]', "draft");
    sessionStorage.setItem("unrelated-test", "keep");
  });
  await logOut(page).click();
  await expect(signedOutHeading(page)).toBeVisible();
  expect(await page.evaluate(() => Object.keys(sessionStorage))).toEqual(["unrelated-test"]);
});

for (const [state, reply] of [["connected", signedIn], ["disconnected", disconnected]] as const) {
  test(`sign-out from a ${state} session removes every stored Workshop order`, async ({ page }) => {
    await setup(page);
    await page.route("**/api/session", (route) => route.fulfill({ json: reply }));
    await page.reload();
    await expect(logOut(page)).toBeVisible();
    await seedOrders(page, earlierOrders);
    await signedOutPage(page);
    await logOut(page).click();
    await expect(signedOutHeading(page)).toBeVisible();
    expect(await storedOrders(page)).toEqual({ orders: [], active: [] });
  });
}

for (const [state, reply, shown] of [
  ["expired", { json: signedOut }, "Sign in to continue"],
  ["failed", { status: 503, json: error("Session unavailable.") }, "Your session could not be loaded"],
  ["pending", null, "Connecting your session…"],
] as const) {
  test(`sign-out while the session is ${state} removes every stored Workshop order`, async ({ page }) => {
    const gate = deferred();
    await page.route("**/api/session", async (route) => {
      if (!reply) await gate.promise;
      await route.fulfill(reply ?? { json: signedOut });
    });
    await page.goto("/settings");
    await expect(page.getByText(shown, { exact: true })).toBeVisible();
    await seedOrders(page, earlierOrders);
    await signedOutPage(page);
    // These states offer no Log out button; a form posting the same request stands in.
    await page.evaluate(() => {
      const form = document.createElement("form");
      form.method = "post";
      form.action = "/logout";
      form.setAttribute("data-navigation", "");
      document.body.append(form);
      form.requestSubmit();
    });
    await expect(signedOutHeading(page)).toBeVisible();
    gate.resolve();
    expect(await storedOrders(page)).toEqual({ orders: [], active: [] });
  });
}

test("choosing Stay at sign-out keeps stored orders and saved drafts", async ({ page }) => {
  await setup(page);
  await seedOrders(page, earlierOrders);
  await page.evaluate(() => sessionStorage.setItem('workshop.saved-draft.v1:["alice",1,"first"]', "draft"));
  await limit(page).fill("17");
  await logOut(page).click();
  await page.getByRole("button", { name: "Stay", exact: true }).click();
  expect(await storedOrders(page)).toEqual({
    orders: ["current", "earlier"], active: ["current", "earlier"],
  });
  expect(await page.evaluate(() => sessionStorage.length)).toBe(1);
});

test("a stuck order cleanup cannot hold sign-out back", async ({ page }) => {
  await setup(page);
  await signedOutPage(page);
  await page.evaluate((name) => {
    void navigator.locks.request(name, () => new Promise(() => {}));
  }, checkpoints);
  await logOut(page).click();
  await expect(signedOutHeading(page)).toBeVisible({ timeout: 3000 });
});

test("unavailable order storage cannot block sign-out", async ({ page }) => {
  await setup(page);
  await signedOutPage(page);
  await page.evaluate(() => {
    Object.defineProperty(window, "indexedDB", { get() { throw new Error("Storage disabled"); } });
  });
  await logOut(page).click();
  await expect(signedOutHeading(page)).toBeVisible();
});

test("opening any page removes stored orders over seven days old", async ({ page }) => {
  await setup(page);
  await seedOrders(page, [{ owner: "old", ageDays: 8 }, { owner: "recent", ageDays: 6 }]);
  await page.goto("/privacy");
  await expect(page.getByRole("heading", { name: "Privacy Policy", exact: true })).toBeVisible();
  await expect.poll(async () => (await storedOrders(page)).orders).toEqual(["recent"]);
});

test("starting the app creates no order storage of its own", async ({ page }) => {
  await setup(page);
  await expect(limit(page)).toBeVisible();
  expect(await page.evaluate(async () => (await indexedDB.databases()).map((db) => db.name))).toEqual([]);
});
