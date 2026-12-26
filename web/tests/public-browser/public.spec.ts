import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { mkdir, readFile } from "node:fs/promises";
import { resolve } from "node:path";
declare global {
  interface Window {
    __publicCspViolations: string[];
    __publicOriginalHeading: Element | null;
    __publicLiveUpdates: string[];
  }
}
const signedOut = JSON.parse(
  await readFile(resolve("fixtures/valid/session-signed-out.json"), "utf8"),
);
const signedIn = JSON.parse(
  await readFile(resolve("fixtures/valid/session-signed-in.json"), "utf8"),
);
const failures = new WeakMap<Page, string[]>();
test.beforeEach(async ({ page }) => {
  const captured: string[] = [];
  failures.set(page, captured);
  page.on("pageerror", (error) => captured.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") captured.push(message.text());
  });
  page.on("request", (request) => {
    if (/^https:\/\/(api|accounts)\.spotify\.com\//.test(request.url()))
      captured.push(`Unexpected Spotify request ${request.url()}`);
  });
  await page.addInitScript(() => {
    window.__publicCspViolations = [];
    window.__publicOriginalHeading = null;
    const observer = new MutationObserver(() => {
      const heading = document.querySelector("main h1");
      if (heading) {
        window.__publicOriginalHeading = heading;
        observer.disconnect();
      }
    });
    observer.observe(document, { childList: true, subtree: true });
    document.addEventListener("securitypolicyviolation", (event) =>
      window.__publicCspViolations.push(
        `${event.violatedDirective}:${event.blockedURI}`,
      ),
    );
  });
  await page.route("**/api/session", (route) =>
    route.fulfill({ json: signedOut }),
  );
  await page.route("**/api/waitlist", (route) =>
    route.fulfill({ json: { open: false } }),
  );
});
test.afterEach(async ({ page }) => {
  expect.soft(failures.get(page) ?? []).toEqual([]);
  if (!page.isClosed()) {
    expect
      .soft(await page.evaluate(() => window.__publicCspViolations ?? []))
      .toEqual([]);
    expect
      .soft(
        await page
          .locator('script:not([src]),style,[style]:not([style=""])')
          .count(),
      )
      .toBe(0);
  }
});
async function stable(page: Page, path = "/") {
  const response = await page.goto(path);
  await expect(page.locator("main h1")).toBeVisible();
  await page.evaluate(async () => {
    await document.fonts.ready;
  });
  return response;
}
async function targets(page: Page) {
  const small = await page
    .locator("a[href],button,input,summary")
    .evaluateAll((nodes) =>
      nodes.flatMap((node) => {
        const target =
          node instanceof HTMLInputElement && node.type === "checkbox"
            ? (node.labels?.[0] ?? node)
            : node;
        if (
          !(target instanceof HTMLElement) ||
          target.closest("[hidden],[inert]") ||
          target.getAttribute("href") === "#main-content" ||
          (target instanceof HTMLAnchorElement &&
            target.closest(".sh-consent"))
        )
          return [];
        const box = target.getBoundingClientRect(),
          style = getComputedStyle(target);
        if (
          box.width === 0 ||
          box.height === 0 ||
          style.visibility === "hidden"
        )
          return [];
        return box.width >= 43.9 && box.height >= 43.9
          ? []
          : [
              {
                name: target.textContent?.trim(),
                width: box.width,
                height: box.height,
              },
            ];
      }),
    );
  expect(small).toEqual([]);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
}

test("landing is prerendered, hydrates without replacing content and keeps the public shell", async ({
  page,
}, info) => {
  let sessions = 0;
  await page.route("**/api/session", (route) => {
    sessions++;
    return route.fulfill({ json: signedOut });
  });
  const response = await stable(page);
  expect(await response?.text()).toContain("Evolve your");
  expect(response?.headers()["content-security-policy"]).toContain(
    "script-src 'self'",
  );
  expect(response?.headers()["content-security-policy"]).not.toContain(
    "unsafe-inline",
  );
  await expect(page).toHaveTitle("raccoon.fm: Evolve your collection.");
  await expect(page.locator("#hero-title")).toBeFocused();
  expect(
    await page
      .locator("#hero-title")
      .evaluate((node) => node === window.__publicOriginalHeading),
  ).toBe(true);
  await expect(
    page.getByRole("navigation", { name: "Public navigation" }),
  ).toBeVisible();
  await expect(
    page.getByRole("navigation", { name: "Main navigation" }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Preview Shuffle", exact: true }),
  ).toBeVisible();
  expect(sessions).toBe(1);
  await targets(page);
  await expect(page.locator("script:not([src]),style,[style]")).toHaveCount(0);
  await mkdir("evidence", { recursive: true });
  await page.screenshot({
    path: resolve("evidence", `${info.project.name}-landing.png`),
    fullPage: true,
    animations: "disabled",
  });
});

for (const item of [
  { path: "/terms", title: "Terms of Service", sections: 11, updated: "December 9, 2026" },
  { path: "/privacy", title: "Privacy Policy", sections: 11, updated: "December 25, 2026" },
])
  test(`${item.path} serves complete legal HTML and accessible current navigation`, async ({
    page,
  }, info) => {
    const response = await stable(page, item.path);
    const html = await response?.text();
    expect(html).toContain(`Last updated: ${item.updated}`);
    expect(html).toMatch(/within five days of the earliest/);
    expect(html).toMatch(/14[- ]day/);
    await expect(page).toHaveTitle(`${item.title} - raccoon.fm`);
    await expect(page.locator("main h1")).toHaveText(item.title);
    await expect(page.locator("main h1")).toBeFocused();
    expect(await page.locator(".legal-copy section").count()).toBe(
      item.sections,
    );
    await expect(
      page.locator('.legal-copy a[href="mailto:support@example.invalid"]'),
    ).toHaveText("support@example.invalid");
    const header = page.getByRole("navigation", { name: "Public navigation" });
    await expect(header.locator('[aria-current="page"]')).toHaveCount(1);
    await targets(page);
    await mkdir("evidence", { recursive: true });
    await page.screenshot({
      path: resolve(
        "evidence",
        `${info.project.name}-${item.path.slice(1)}.png`,
      ),
      fullPage: true,
      animations: "disabled",
    });
    await page
      .getByRole("link", { name: "← Back to raccoon.fm", exact: true })
      .click();
    await expect(page).toHaveURL("/");
    await expect(page.locator("#hero-title")).toBeFocused();
    await expect(page.locator("#hero-title")).toBeInViewport();
  });

test("consent remains keyboard operated and submits only the native login contract", async ({
  page,
}) => {
  let destination = "";
  await page.route("**/login?*", (route) => {
    destination = route.request().url();
    return route.fulfill({
      contentType: "text/html",
      body: "<!doctype html><html><body><h1>Auth handoff</h1></body></html>",
    });
  });
  await stable(page, "/signin");
  const consent = page.getByRole("checkbox"),
    connect = page.getByRole("button", {
      name: "Continue with Google",
      exact: true,
    });
  await expect(connect).toBeDisabled();
  await consent.focus();
  await page.keyboard.press("Space");
  await expect(consent).toBeChecked();
  await expect(connect).toBeEnabled();
  await connect.focus();
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("heading", { name: "Auth handoff" }),
  ).toBeVisible();
  const url = new URL(destination);
  expect(url.pathname).toBe("/login");
  expect([...url.searchParams]).toEqual([["legal_consent", "1"]]);
});

test("consent checkbox is centred on the first text line and label text is not covered by a link", async ({
  page,
}) => {
  await stable(page, "/signin");
  const consent = page.getByRole("checkbox");
  const offset = await consent.evaluate((input) => {
    const box = input.getBoundingClientRect();
    const text = input.nextElementSibling as HTMLElement;
    const range = document.createRange();
    range.setStart(text.firstChild as Node, 0);
    range.setEnd(text.firstChild as Node, 1);
    const line = range.getClientRects()[0]!;
    return Math.abs(box.top + box.height / 2 - (line.top + line.height / 2));
  });
  expect(offset).toBeLessThanOrEqual(3);
  const point = await consent.evaluate((input) => {
      const text = input.nextElementSibling as HTMLElement;
      const range = document.createRange();
      range.setStart(text.firstChild as Node, 0);
      range.setEnd(text.firstChild as Node, 5);
      const r = range.getBoundingClientRect();
      const x = r.left + r.width / 2;
      const y = r.top + r.height / 2;
      return { x, y, onLink: !!document.elementFromPoint(x, y)?.closest("a") };
    });
  expect(point.onLink).toBe(false);
});

test("consent legal links keep the form open in the original page", async ({
  page,
  context,
}) => {
  await stable(page, "/signin");
  const popupPromise = context.waitForEvent("page");
  await page
    .locator(".sh-landing-consent")
    .getByRole("link", { name: "Terms of Service", exact: true })
    .click();
  const popup = await popupPromise;
  await popup.waitForLoadState();
  await expect(popup.locator("main h1")).toHaveText("Terms of Service");
  expect(page.url()).toMatch(/\/signin$/);
  await expect(page.getByRole("checkbox")).not.toBeChecked();
  await popup.close();
});

test("shuffle preview and undo preserve fictional occurrences, focus and reduced motion", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await stable(page);
  const rows = page.locator("[data-demo-track]"),
    names = page.locator(".sh-landing-track-name"),
    before = await names.allTextContents();
  const shuffle = page.getByRole("button", {
    name: "Preview Shuffle",
    exact: true,
  });
  await shuffle.click();
  await expect(page.locator("#shuffle-demo")).toHaveAttribute(
    "data-demo-state",
    "shuffled",
  );
  await expect(page.locator("#shuffle-track-list")).toHaveAttribute(
    "aria-busy",
    "false",
  );
  expect(await names.allTextContents()).toEqual([
    "Golden Hour",
    "Ocean Waves",
    "Midnight Drive",
    "Cosmic Drift",
    "Electric Dreams",
  ]);
  expect(await rows.first().getAttribute("style")).toBeNull();
  await expect(shuffle).toBeFocused();
  await expect(page.locator('[aria-live="polite"]')).toContainText(
    "Sample playlist reordered.",
  );
  const undo = page.getByRole("button", { name: "Undo Changes", exact: true });
  await undo.click();
  await expect(page.locator("#shuffle-demo")).toHaveAttribute(
    "data-demo-state",
    "original",
  );
  expect(await names.allTextContents()).toEqual(before);
  await expect(undo).toBeFocused();
  await expect(page.locator('[aria-live="polite"]')).toContainText(
    "Original sample order restored.",
  );
  expect(
    await page
      .locator("#shuffle-track-list")
      .evaluate((node) => node.getAnimations({ subtree: true }).length),
  ).toBe(0);
});

test("native jump links target the named section and restore the hero", async ({
  page,
}) => {
  await stable(page);
  await page.getByRole("link", { name: "Find new songs", exact: true }).click();
  await expect(page).toHaveURL("/#raid");
  await expect(page.locator("#raid")).toBeFocused();
  await page.getByRole("link", { name: "Back to top", exact: false }).click();
  await expect(page).toHaveURL("/#hero-title");
  await expect(page.locator("#hero-title")).toBeFocused();
});

test("official Spotify attribution and two artwork radius tokens survive responsive layout", async ({
  page,
}) => {
  await stable(page);
  const logo = page.locator(".sh-landing-attribution img");
  await expect(logo).toHaveAttribute("src", "/images/spotify-logo-white.svg");
  expect(
    await logo.evaluate((node) => node.getBoundingClientRect().width),
  ).toBeGreaterThanOrEqual(70);
  await expect(page.locator(".sh-landing-attribution a")).toHaveAttribute(
    "href",
    "https://www.spotify.com/",
  );
  const clearSpace = await logo.evaluate((node) => {
    const image = node.getBoundingClientRect(),
      style = getComputedStyle(node.parentElement!);
    return {
      halfHeight: image.height / 2,
      padding: [
        style.paddingTop,
        style.paddingRight,
        style.paddingBottom,
        style.paddingLeft,
      ].map((value) => Number.parseFloat(value)),
    };
  });
  expect(
    clearSpace.padding.every((value) => value >= clearSpace.halfHeight),
  ).toBe(true);
  const radius = (page.viewportSize()?.width ?? 0) < 1024 ? "4px" : "8px";
  expect(
    await page
      .locator(".sh-landing-cover")
      .first()
      .evaluate((node) => getComputedStyle(node).borderRadius),
  ).toBe(radius);
  expect(
    await page
      .locator(".sh-song-cover")
      .first()
      .evaluate((node) => getComputedStyle(node).borderRadius),
  ).toBe(radius);
  await targets(page);
});

test("all public pages retain useful content, native links and consent with JavaScript disabled", async ({
  browser,
}, info) => {
  const context = await browser.newContext({
    javaScriptEnabled: false,
    viewport: info.project.use.viewport ?? { width: 360, height: 800 },
  });
  const page = await context.newPage();
  try {
    await page.goto("http://127.0.0.1:4174/");
    await expect(page.locator("#hero-title")).toHaveText(
      "Evolve yourcollection.",
    );
    await expect(page.locator("#shuffle-demo-controls")).toBeHidden();
    await expect(page.locator("[data-demo-track]")).toHaveCount(5);
    await expect(page.locator("#shuffle-track-list")).toHaveAttribute(
      "start",
      "753",
    );
    await expect(page.locator("#waitlist").getByRole("textbox")).toHaveCount(0);
    await page.getByRole("navigation", { name: "Public navigation" })
      .getByRole("link", { name: "Sign in", exact: true }).click();
    await expect(page.locator("main h1")).toHaveText("Sign in to raccoon.fm");
    const consent = page.getByRole("checkbox"),
      connect = page.getByRole("button", {
        name: "Continue with Google",
        exact: true,
      });
    await expect(connect).toBeEnabled();
    await connect.click();
    expect(page.url()).toBe("http://127.0.0.1:4174/signin");
    expect(
      await consent.evaluate(
        (node) => (node as HTMLInputElement).validity.valueMissing,
      ),
    ).toBe(true);
    await page
      .getByRole("navigation", { name: "Public navigation" })
      .getByRole("link", { name: "Terms", exact: true })
      .click();
    await expect(page.locator("main h1")).toHaveText("Terms of Service");
    await page
      .getByRole("navigation", { name: "Public navigation" })
      .getByRole("link", { name: "Privacy", exact: true })
      .click();
    await expect(page.locator("main h1")).toHaveText("Privacy Policy");
    await expect(
      page.getByText("Last updated: December 25, 2026", { exact: true }),
    ).toBeVisible();
    await page
      .getByRole("link", { name: "raccoon.fm home", exact: true })
      .click();
    await page.getByRole("navigation", { name: "Public navigation" })
      .getByRole("link", { name: "Sign in", exact: true }).click();
    await expect(page.locator("main h1")).toHaveText("Sign in to raccoon.fm");
    let loginUrl = "";
    await page.route("**/login?*", (route) => {
      loginUrl = route.request().url();
      return route.fulfill({
        contentType: "text/html",
        body: "<!doctype html><html><body><h1>Native auth handoff</h1></body></html>",
      });
    });
    await page.getByRole("checkbox").check();
    await page
      .getByRole("button", {
        name: "Continue with Google",
        exact: true,
      })
      .click();
    await expect(
      page.getByRole("heading", { name: "Native auth handoff", exact: true }),
    ).toBeVisible();
    expect([...new URL(loginUrl).searchParams]).toEqual([
      ["legal_consent", "1"],
    ]);
  } finally {
    await context.close();
  }
});

test("signed-in index waits for the authoritative session then navigates to the fixed local library", async ({
  page,
}) => {
  let release: () => void = () => {};
  const ready = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/session", async (route) => {
    await ready;
    await route.fulfill({ json: signedIn });
  });
  const library = JSON.parse(await readFile(resolve("fixtures/valid/library-context.json"), "utf8"));
  await page.route("**/api/library", (route) => route.fulfill({
    json: { ...library, sections: { favorites: [], playlists: [], hidden: [] } },
  }));
  await page.goto("/?return_to=https://example.invalid");
  await expect(page.locator("#hero-title")).toBeVisible();
  expect(new URL(page.url()).pathname).toBe("/");
  release();
  await expect(page).toHaveURL("/library");
});

test("normal-motion demo animates the existing rows once and leaves no inline style or busy state", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await stable(page);
  const list = page.locator("#shuffle-track-list"),
    shuffle = page.getByRole("button", {
      name: "Preview Shuffle",
      exact: true,
    });
  await shuffle.click();
  await expect(list).toHaveAttribute("aria-busy", "true");
  expect(
    await list.evaluate((node) => node.getAnimations({ subtree: true }).length),
  ).toBeGreaterThan(0);
  await expect(list).toHaveAttribute("aria-busy", "false");
  await expect(shuffle).toBeFocused();
  expect(await page.locator("[data-demo-track][style]").count()).toBe(0);
  await expect(page.locator('[aria-live="polite"]')).toContainText(
    "Sample playlist reordered.",
  );
});

test("control accessible names retain their visible labels and public aliases serve the right HTML", async ({
  page,
}) => {
  await stable(page);
  const mismatches = await page
    .locator("a[aria-label],button[aria-label],input[aria-label]")
    .evaluateAll((nodes) =>
      nodes.flatMap((node) => {
        const clone = node.cloneNode(true) as HTMLElement;
        clone
          .querySelectorAll('[aria-hidden="true"]')
          .forEach((hidden) => hidden.remove());
        const text =
          clone.textContent?.replace(/\s+/g, " ").trim().toLowerCase() ?? "";
        const name = node.getAttribute("aria-label")?.toLowerCase() ?? "";
        return text && !name.includes(text) ? [{ text, name }] : [];
      }),
    );
  expect(mismatches).toEqual([]);
  for (const path of ["/terms/", "/privacy/"]) {
    const response = await page.goto(path);
    expect(await response?.text()).toContain(
      path === "/terms/"
        ? "Terms of Service - raccoon.fm"
        : "Privacy Policy - raccoon.fm",
    );
    await expect(page.locator("main h1")).toHaveText(
      path === "/terms/" ? "Terms of Service" : "Privacy Policy",
    );
  }
});

test("returning to the landing announces a new identical demo outcome once", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await stable(page);
  await page.locator('[aria-live="polite"]').evaluate((node) => {
    window.__publicLiveUpdates = [];
    const observer = new MutationObserver(() => {
      if (node.textContent?.includes("Sample playlist reordered."))
        window.__publicLiveUpdates.push(node.textContent);
    });
    observer.observe(node, {
      childList: true,
      subtree: true,
      characterData: true,
    });
  });
  await page
    .getByRole("button", { name: "Preview Shuffle", exact: true })
    .click();
  await expect
    .poll(() => page.evaluate(() => window.__publicLiveUpdates.length))
    .toBe(1);
  await page
    .getByRole("navigation", { name: "Public navigation" })
    .getByRole("link", { name: "Terms", exact: true })
    .click();
  await page
    .getByRole("link", { name: "← Back to raccoon.fm", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Preview Shuffle", exact: true })
    .click();
  await expect
    .poll(() => page.evaluate(() => window.__publicLiveUpdates.length))
    .toBe(2);
});

test("an uninvited visitor can opt into the waitlist from a dedicated sign-in notice", async ({ page }, testInfo) => {
  const payloads: unknown[] = [];
  await page.route("**/api/waitlist", async (route) => {
    if (route.request().method() === "GET") {
      await route.fulfill({ json: { open: true } });
      return;
    }
    expect(route.request().method()).toBe("POST");
    payloads.push(route.request().postDataJSON());
    await route.fulfill({ status: 202, json: { accepted: true } });
  });
  await page.route("**/api/session", (route) => route.fulfill({
    json: { ...signedOut, notice: { category: "error", code: "invitation_required", message: "Invitation required." } },
  }));
  await stable(page, "/signin?error=not_admitted");
  await expect(page.locator(".sh-toast")).toHaveCount(0);
  await expect(page.getByRole("alert")).toContainText("This Google account needs an invitation");
  await page.screenshot({ path: testInfo.outputPath("signin-notice.png") });
  await page.getByRole("main").getByRole("link", { name: "Join the waitlist" }).click();
  await expect(page).toHaveURL("/#waitlist");
  const waitlist = page.getByRole("region", { name: "Join the waitlist" });
  await expect(waitlist).toBeFocused();
  await expect(waitlist.getByRole("link", { name: "Privacy Policy" })).toHaveAttribute("href", "/privacy#data-we-collect");
  await expect(waitlist.getByRole("textbox", { name: "Email address" })).toBeEmpty();
  expect(payloads).toEqual([]);
  await waitlist.screenshot({ path: testInfo.outputPath("waitlist.png") });
  await waitlist.getByRole("textbox", { name: "Email address" }).fill("listener@example.invalid");
  await waitlist.getByRole("button", { name: "Join the waitlist" }).click();
  await expect(waitlist.getByRole("status")).toContainText("If invited");
  expect(payloads).toEqual([{ email: "listener@example.invalid" }]);
});

test("hero and closing signup share confirmation, allow correction, and remember only signup status", async ({ page }, testInfo) => {
  const payloads: unknown[] = [];
  await page.route("**/api/waitlist", async (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { open: true } });
    payloads.push(route.request().postDataJSON());
    await route.fulfill({ status: 202, json: { accepted: true } });
  });
  await stable(page);
  const hero = page.locator("#waitlist");
  const footer = page.locator("#waitlist-footer");
  const form = footer.getByRole("textbox", { name: "Email address" });
  const join = footer.getByRole("button", { name: "Join the waitlist" });
  await expect(hero.getByRole("textbox")).toBeInViewport();
  await expect(page.getByRole("navigation", { name: "Public navigation" }).getByRole("link", { name: "Sign in" })).toBeInViewport();
  await targets(page);
  await page.screenshot({ path: testInfo.outputPath("signup.png") });
  await form.fill("Listener@gmial.com");
  await join.click();
  await expect(footer.getByRole("status")).toContainText("Did you mean");
  expect(payloads).toEqual([]);
  await join.click();
  await expect(footer.getByRole("status")).toContainText("Signed up as Listener@gmial.com");
  await expect(hero.getByRole("status")).toContainText("already on the list");
  await footer.getByRole("button", { name: "Wrong address?" }).click();
  await expect(form).toBeFocused();
  await join.click();
  await footer.getByRole("button", { name: "Listener@gmail.com" }).click();
  await expect(form).toHaveValue("Listener@gmail.com");
  await join.click();
  await expect(footer.getByRole("status")).toContainText("Signed up as Listener@gmail.com");
  expect(payloads).toEqual([{ email: "Listener@gmial.com" }, { email: "Listener@gmail.com" }]);
  expect(await page.evaluate(() => Object.entries(localStorage))).toEqual([["raccoon-waitlist-registered", "true"]]);
  await page.reload();
  await expect(hero.getByRole("status")).toContainText("already on the list");
  await expect(footer.getByRole("status")).toContainText("already on the list");
  await expect(page.getByText("Listener@gmail.com")).toHaveCount(0);
  await hero.getByRole("button", { name: "Use another email address" }).click();
  const otherEmail = hero.getByRole("textbox", { name: "Email address" });
  await expect(otherEmail).toBeFocused();
  await expect(otherEmail).toBeEmpty();
  await otherEmail.fill("another@example.invalid");
  await hero.getByRole("button", { name: "Join the waitlist" }).click();
  await expect(hero.getByRole("status")).toContainText("Signed up as another@example.invalid");
  expect(payloads.at(-1)).toEqual({ email: "another@example.invalid" });
  await expect(footer.getByRole("status")).toContainText("already on the list");
});

test("invite asks for consent before claiming and hands off to Google sign-in", async ({ page }) => {
  const calls: unknown[] = [];
  await page.route("**/api/waitlist/claim", async (route) => {
    calls.push(route.request().postDataJSON());
    expect(route.request().url()).not.toContain("test-invite");
    await route.fulfill({ json: { accepted: true } });
  });
  await page.route("**/login?legal_consent=1", (route) =>
    route.fulfill({ contentType: "text/html", body: "<p>Synthetic Google sign-in handoff</p>" }),
  );
  await stable(page, "/invite#token=test-invite");
  await expect(page).toHaveURL(/\/invite$/);
  await page.getByRole("button", { name: "Continue with Google" }).click();
  expect(calls).toEqual([]);
  await page.getByRole("checkbox").check();
  await page.evaluate(() => { window.location.hash = "token=replacement-test-invite"; });
  await expect(page.getByRole("checkbox")).not.toBeChecked();
  await expect(page).toHaveURL(/\/invite$/);
  await page.getByRole("checkbox").check();
  await page.getByRole("button", { name: "Continue with Google" }).click();
  await expect(page.getByText("Synthetic Google sign-in handoff")).toBeVisible();
  expect(calls).toEqual([{ token: "replacement-test-invite" }]);
  await page.goBack();
  await expect(page).toHaveURL(/\/invite$/);
});


test("closed intake leaves the waitlist form hidden", async ({ page }) => {
  const status = page.waitForResponse("**/api/waitlist");
  await stable(page);
  expect(await (await status).json()).toEqual({ open: false });
  await expect(page.getByRole("textbox", { name: "Email address" })).toHaveCount(0);
});

test("the guide renders the setup and playlist example", async ({ page }, testInfo) => {
  await stable(page, "/guide");
  await expect(page.getByRole("heading", { name: "Get started with Spotify" })).toBeVisible();
  await expect(page.getByText(/For your first sign-in, open the invitation link in your email/)).toBeVisible();
  await expect(page.getByRole("link", { name: "Sign in to an existing account" })).toHaveAttribute("href", "/signin");
  await expect(page.getByRole("heading", { name: "Example playlist routine" })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("playlist-guide.png") });
});


test("the invitation result survives a reload with intake closed", async ({ page }) => {
  await stable(page, "/#request-access");
  await page.reload();
  await expect(page.getByRole("heading", { name: "This Google account needs an invitation" })).toBeInViewport();
  await expect(page.locator("#waitlist").getByText("The waitlist is currently closed.")).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Email address" })).toHaveCount(0);
  await stable(page);
  await expect(page.getByText("This Google account needs an invitation")).toBeHidden();
});

test("an unusable invitation shows a recovery notice after reload", async ({ page }) => {
  await page.route("**/api/session", (route) => route.fulfill({
    json: { ...signedOut, notice: { category: "error", code: "invitation_required", message: "Invitation required." } },
  }));
  await stable(page, "/signin?error=claim_refused");
  await page.reload();
  await expect(page.getByRole("alert")).toContainText("We couldn’t use that invitation.");
  await expect(page.locator(".sh-toast")).toHaveCount(0);
  await expect(page.getByRole("main").getByRole("link", { name: "Join the waitlist" })).toHaveAttribute("href", "/#waitlist");
});

test("sign-in carries the operator return only when requested", async ({ page }) => {
  await stable(page, "/signin?next=waitlist");
  await expect(page.locator('form input[name="next"]')).toHaveValue("waitlist");
  await stable(page, "/signin?next=https://example.test");
  await expect(page.locator('form input[name="next"]')).toHaveCount(0);
});
