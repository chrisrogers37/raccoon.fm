import { test, expect } from "@playwright/test";
import type { Locator, Page, TestInfo } from "@playwright/test";

const opener = (page: Page) => page.getByRole("button", { name: /^Ask the raccoon/ });
const card = (page: Page) => page.getByRole("dialog", { name: "The raccoon", exact: true });
const box = (page: Page) => card(page).getByRole("textbox", { name: "Your message to the raccoon", exact: true });
const send = (page: Page) => card(page).getByRole("button", { name: "Send", exact: true });
const answer = (page: Page) => card(page).getByText("Nothing changes in your playlist until you add them.");
async function open(page: Page, path = "/library") {
  await page.goto(`${path}?scenario=raccoon`);
  await opener(page).click();
  await expect(card(page)).toBeVisible();
}
async function say(page: Page, text: string) {
  await box(page).fill(text);
  await box(page).press("Enter");
}
/** One picture of each state goes to the uploaded screens. */
const picture = (page: Page, testInfo: TestInfo, name: string) =>
  page.screenshot({ path: testInfo.outputPath(`raccoon-${name}.png`) });
const boxOf = async (locator: Locator) => (await locator.boundingBox())!;

test("the raccoon answers, and the conversation survives a page load and the way to the next page", async ({ page }, testInfo) => {
  await open(page);
  await card(page).getByRole("button", { name: "Shuffle a playlist every week", exact: true }).click();
  await expect(box(page)).toHaveValue("Shuffle a playlist every week");
  await expect(card(page).getByRole("listitem").filter({ hasText: "You: " })).toHaveCount(0);
  await box(page).press("Enter");
  await expect(card(page).getByText(/^Thinking/)).toBeVisible();
  await expect(box(page)).toHaveValue("");
  await expect(answer(page)).toBeVisible();
  await picture(page, testInfo, "answer");
  await box(page).fill("And then?");
  await page.reload();
  await expect(answer(page)).toBeVisible();
  await expect(box(page)).toHaveValue("And then?");
  await card(page).getByRole("button", { name: "Make small", exact: true }).click();
  await expect(card(page)).toHaveCount(0);
  await expect(opener(page)).toBeFocused();
  await page.getByRole("link", { name: "Privacy Policy", exact: true }).first().click();
  await expect(page).toHaveURL(/\/privacy$/);
  await expect(opener(page)).toBeHidden();
  await page.goBack();
  await opener(page).click();
  await expect(answer(page)).toBeVisible();
  await card(page).getByRole("button", { name: "Start over", exact: true }).click();
  await expect(answer(page)).toHaveCount(0);
  await expect(box(page)).toHaveValue("And then?");
});

test("the card fits the screen and the keyboard makes it small", async ({ page }, testInfo) => {
  await open(page);
  // The examples stand next to the box, and the raccoon has the space above them.
  const words = await boxOf(card(page).getByText("Hi, I’m the raccoon.", { exact: false }));
  const stage = await boxOf(card(page).locator(".sh-raccoon-stage img"));
  const example = await boxOf(card(page).getByRole("button", { name: "Did my routines run last night?", exact: true }));
  expect(stage.y + stage.height).toBeLessThanOrEqual(words.y);
  expect((await boxOf(box(page))).y - (example.y + example.height)).toBeLessThan(48);
  await picture(page, testInfo, "open");
  const { width, height } = page.viewportSize()!, place = await boxOf(card(page));
  expect(place.x).toBeGreaterThanOrEqual(0);
  expect(place.y).toBeGreaterThanOrEqual(0);
  expect(place.x + place.width).toBeLessThanOrEqual(width);
  expect(place.y + place.height).toBeLessThanOrEqual(height);
  if (width < 640) expect(place.height).toBeGreaterThan(height * 0.9);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  for (const button of await card(page).getByRole("button").all())
    expect((await boxOf(button)).height).toBeGreaterThanOrEqual(44);
  // On a phone the card covers the page, so nothing behind it can be reached.
  await expect(page.locator(".sh-app-shell")).toHaveJSProperty("inert", width < 640);
  await box(page).press("Escape");
  await expect(card(page)).toHaveCount(0);
  await expect(opener(page)).toBeFocused();
  await expect(page.locator(".sh-app-shell")).toHaveJSProperty("inert", false);
});

test("a refusal gives the text back and waits, a full month closes the box, switched off takes it away", async ({ page }, testInfo) => {
  await open(page);
  await say(page, "nothing");
  await expect(card(page).getByText("The raccoon has no answer right now.")).toBeVisible();
  await expect(box(page)).toHaveValue("nothing");
  await picture(page, testInfo, "no-answer");
  await say(page, "busy");
  await expect(card(page).getByText("That was a lot at once.", { exact: false })).toBeVisible();
  await expect(send(page)).toHaveAttribute("aria-disabled", "true");
  await page.reload();
  await say(page, "month");
  await expect(card(page).getByText("I have talked enough for this month.", { exact: false })).toBeVisible();
  await expect(box(page)).not.toBeEditable();
  await expect(box(page)).toBeFocused();
  await page.reload();
  await say(page, "off");
  await expect(page.locator(".sh-raccoon")).toHaveCount(0);
});

test("what the raccoon says is text and never markup", async ({ page }) => {
  await open(page);
  await say(page, "markup");
  const said = card(page).getByRole("listitem").filter({ hasText: "The raccoon: " });
  await expect(said).toContainText('<a href="https://example.com">Click</a> **bold**');
  await expect(said.locator("img, a")).toHaveCount(0);
});

test("a playlist is chosen with one press, and its name stays on the page", async ({ page }, testInfo) => {
  await open(page);
  await box(page).fill("choose");
  await box(page).press("Enter");
  const option = (name: string) => card(page).getByRole("button", { name });
  await expect(option("Running 42 songs")).toBeVisible();
  await picture(page, testInfo, "choice");
  await expect(card(page).getByRole("link", { name: "Open Running on Spotify", exact: true })).toHaveAttribute(
    "href", "https://open.spotify.com/playlist/fixture",
  );
  for (const button of await card(page).locator(".sh-raccoon-choices button").all())
    expect((await boxOf(button)).height).toBeGreaterThanOrEqual(44);
  expect(await page.locator(".sh-raccoon-log").evaluate((log) => log.scrollWidth <= log.clientWidth)).toBe(true);
  await option("Running 42 songs").click();
  await expect(card(page).getByText("That one has a routine every Friday", { exact: false })).toBeVisible();
  await expect(card(page).locator(".sh-raccoon-choices")).toHaveCount(0);
  await expect(card(page).getByRole("listitem").filter({ hasText: "You: " }).last()).toContainText("Running");
});

const confirm = (page: Page) => card(page).getByRole("button", { name: "Save this routine", exact: true });
const review = (page: Page) => card(page).getByRole("region", { name: "A new routine for Running", exact: true });

test("a change shows everything first, and only its own button saves it", async ({ page }, testInfo) => {
  await open(page);
  await say(page, "review");
  await expect(review(page)).toContainText("so that it never starts with the same song twice.");
  expect(await page.locator(".sh-raccoon-log").evaluate((log) => log.scrollWidth <= log.clientWidth)).toBe(true);
  // Enter in the box confirms nothing, and no button has taken the focus.
  await box(page).press("Enter");
  await expect(confirm(page)).not.toBeFocused();
  await expect(card(page).getByText("Saved. It runs on Friday", { exact: false })).toHaveCount(0);
  await confirm(page).scrollIntoViewIfNeeded();
  await expect(confirm(page)).not.toHaveAttribute("aria-disabled", "true");
  await picture(page, testInfo, "review");
  await confirm(page).dblclick();
  await expect(card(page).getByText("Saved. It runs on Friday", { exact: false })).toHaveCount(1);
  await expect(card(page).getByText("This was confirmed twice.", { exact: false })).toHaveCount(0);
  await expect(review(page).getByText("Saved", { exact: true })).toBeVisible();
  await expect(confirm(page)).toHaveCount(0);
  await picture(page, testInfo, "saved");
  await card(page).getByRole("link", { name: "Open Routines", exact: true }).last().click();
  await expect(page).toHaveURL(/\/routines$/);
  await expect(card(page)).toHaveCount(page.viewportSize()!.width < 640 ? 0 : 1);
});

/** Presses the confirm button in the same moment in which something new stands in the card. */
const pressAtOnce = (page: Page, news: string) =>
  page.evaluate((text) => {
    new MutationObserver((_, observer) => {
      const button = document.querySelector<HTMLElement>(".sh-raccoon-settle button");
      if (!button || !document.querySelector(".sh-raccoon-log ol")?.textContent?.includes(text)) return;
      observer.disconnect();
      button.click();
      document.documentElement.dataset.pressed = text;
    }).observe(document.body, { childList: true, subtree: true });
  }, news);

test("a review can be confirmed where its buttons are higher than the messages' place", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 300 });
  await open(page);
  await say(page, "review");
  // Two lines of buttons need more than what is left between the title and the box.
  await page.locator(".sh-raccoon-settle").evaluate((row) => { row.style.minHeight = "20rem"; });
  await expect(confirm(page)).toHaveAttribute("aria-disabled", "true");
  await page.locator(".sh-raccoon-log").evaluate((log) => { log.scrollTop = log.scrollHeight; });
  await expect(confirm(page)).toHaveAttribute("aria-disabled", "false");
});

test("a press in the moment in which the confirm button appears or moves saves nothing", async ({ page }) => {
  await open(page);
  for (const [word, news] of [
    ["review", "This is what I would do."],
    ["What does Collect do?", "Nothing changes in your playlist until you add them."],
  ] as const) {
    await pressAtOnce(page, news);
    await say(page, word);
    await expect(page.locator("html")).toHaveAttribute("data-pressed", news);
    await confirm(page).scrollIntoViewIfNeeded();
    await expect(confirm(page)).toHaveAttribute("aria-disabled", "false");
    await expect(card(page).locator(".sh-raccoon-ended")).toHaveCount(0);
  }
});

test("a canceled, changed, unclear or old review has no button any more", async ({ page }) => {
  await open(page);
  for (const [word, press, ending] of [
    ["review", "Not now", "Okay, I left everything as it is."],
    ["changed", "Save this routine", "The playlist has changed in the meantime. Ask me again."],
    ["unclear", "Save this routine", "I can’t tell whether it was saved. Look in Activity before you ask again."],
  ] as const) {
    await say(page, word);
    const button = card(page).getByRole("button", { name: press, exact: true });
    await button.scrollIntoViewIfNeeded();
    await expect(button).not.toHaveAttribute("aria-disabled", "true");
    await button.click();
    await expect(card(page).getByText(ending, { exact: true })).toBeVisible();
    await expect(card(page).locator(".sh-raccoon-settle")).toHaveCount(0);
    await card(page).getByRole("button", { name: "Start over", exact: true }).click();
  }
  await say(page, "old");
  await expect(review(page).getByText("This is too old. Ask me again.", { exact: true })).toBeVisible();
  await expect(confirm(page)).toHaveAttribute("aria-disabled", "true");
  await card(page).getByRole("button", { name: "Start over", exact: true }).click();
  await say(page, "review");
  await expect(card(page).locator(".sh-raccoon-settle")).toHaveCount(1);
  await page.reload();
  await expect(review(page).getByText("The page was loaded again.", { exact: false })).toBeVisible();
  await expect(card(page).locator(".sh-raccoon-settle")).toHaveCount(0);
});

test("with a playlist open in the Workshop, the raccoon offers to shuffle it", async ({ page }) => {
  await open(page, "/workshop/target");
  await card(page).getByRole("button", { name: "Shuffle this one", exact: true }).click();
  await expect(box(page)).toHaveValue("Shuffle this one");
  await expect(card(page).getByRole("listitem").filter({ hasText: "You: " })).toHaveCount(0);
});

test("an answer can lead to the page where the person does it by hand", async ({ page }) => {
  await open(page);
  await say(page, "link");
  await card(page).getByRole("link", { name: "Create routine", exact: true }).click();
  await expect(page).toHaveURL(/\/playlist\/target\/routines\/new\?origin=routines$/);
  await expect(card(page)).toHaveCount(page.viewportSize()!.width < 640 ? 0 : 1);
});

test("the button stays clear of the page's last links, the Workshop's bar and open dialogs", async ({ page }, testInfo) => {
  await page.goto("/library?scenario=raccoon");
  await expect(opener(page)).toBeVisible();
  await page.evaluate(() => scrollTo(0, document.documentElement.scrollHeight));
  const corner = await boxOf(opener(page));
  for (const link of await page.locator(".sh-footer a").all()) {
    const { x, y, width, height } = await boxOf(link);
    expect(x + width <= corner.x || y + height <= corner.y).toBe(true);
  }
  await page.goto("/workshop/target?scenario=raccoon");
  const bar = page.locator(".sh-workshop-draft-footer");
  await expect(bar).toBeVisible();
  await expect.poll(async () => {
    const button = await boxOf(opener(page)), footer = await boxOf(bar);
    const beside = button.x >= footer.x + footer.width || footer.y + footer.height <= button.y;
    return beside || button.y + button.height <= footer.y;
  }).toBe(true);
  await picture(page, testInfo, "small");
  await page.goto("/settings?scenario=raccoon");
  await page.getByRole("button", { name: "Close account", exact: true }).click();
  await expect(page.locator("dialog[open]")).toBeVisible();
  await expect(opener(page)).toBeHidden();
});

test("on a narrow, low screen nothing is cut off and Send can be reached", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 320, height: 400 });
  await open(page);
  await expect(card(page).locator(".sh-raccoon-stage")).toBeHidden();
  await card(page).getByRole("button", { name: "What runs tomorrow?", exact: true }).click();
  await expect(box(page)).toHaveValue("What runs tomorrow?");
  await send(page).scrollIntoViewIfNeeded();
  const place = await boxOf(send(page));
  expect(place.x + place.width).toBeLessThanOrEqual(320);
  expect(place.y + place.height).toBeLessThanOrEqual(400);
  await box(page).press("Enter");
  await expect(answer(page)).toBeVisible();
  expect(await card(page).evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
  await picture(page, testInfo, "low-screen");
});

test("nothing moves for a person who turned movement off", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page);
  await say(page, "slow");
  const dot = card(page).locator(".sh-raccoon-dots i").first();
  await expect(dot).toBeVisible();
  expect(await dot.evaluate((node) => getComputedStyle(node).animationName)).toBe("none");
});

test("without the feature, and signed out, there is no raccoon", async ({ page }) => {
  await page.goto("/library");
  await expect(page.locator("[data-playlist-id]").first()).toBeVisible();
  await expect(page.locator(".sh-raccoon")).toHaveCount(0);
  await page.goto("/library?scenario=signed-out");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await expect(page.locator(".sh-raccoon")).toHaveCount(0);
});

test("Settings says whether the raccoon may look things up, and turns it off", async ({ page }) => {
  await page.goto("/settings?scenario=raccoon");
  const line = page.getByRole("region", { name: "The raccoon", exact: true });
  const allowed = line.getByRole("checkbox", { name: "The raccoon can look things up in my account and prepare changes", exact: true });
  await expect(allowed).toBeChecked();
  await expect(line).toContainText("It last looked something up on");
  await allowed.click();
  await expect(allowed).not.toBeChecked();
  await expect(line.getByText("Off. The raccoon still talks with you.", { exact: true })).toBeVisible();
  await page.goto("/settings");
  await expect(page.getByRole("heading", { name: "Account", exact: true })).toBeVisible();
  await expect(line).toHaveCount(0);
});
