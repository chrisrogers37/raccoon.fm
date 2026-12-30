import {
  activate,
  deferred,
  destination,
  enterInbox,
  evening,
  expect,
  fulfill,
  error,
  inboxPanel,
  morning,
  pending,
  test,
} from "./fixtures";
import type { Page } from "@playwright/test";
import { createWorkshopFixtures, workshopContext, workshopTrack } from "../../src/fixtures/workshop";

const heading = (page: Page, name: string) =>
  page.getByRole("heading", { name, exact: true });
const pendingReads = (calls: string[], id: string) =>
  calls.filter((path) => path === `/api/playlist/${id}/pending-raids`).length;
async function closeInbox(page: Page) {
  await page.keyboard.press("Escape");
  await expect(inboxPanel(page)).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Playlist tools", exact: true }),
  ).toBeFocused();
}

test("Library to Workshop by keyboard, routine promotion, remote dismissal and refreshed previews on return", async ({
  page,
  backend,
}, info) => {
  await page.goto("/library");
  await enterInbox(page);
  await expect(heading(page, evening)).toBeVisible();
  await expect(heading(page, morning)).toBeVisible();
  await expect(page.getByText("Older discovery", { exact: true })).toHaveCount(
    0,
  );
  await expect(page.getByText(/Unknown source/i)).toBeVisible();
  await expect(page.getByText(/Artist unavailable/i)).toBeVisible();
  const handoff = destination(page, evening);
  await expect(handoff).toHaveText("Review in Workshop");
  await expect(handoff).toHaveAttribute("href", "/workshop/target?tool=inbox");
  await expect(page.getByText(/\b4 pending/i)).toBeVisible();
  await expect(page.getByText(/\b2 pending/i)).toBeVisible();
  await page.screenshot({
    path: info.outputPath("populated-inbox.png"),
    fullPage: true,
  });

  // External outcomes happen after the preview was read, before either Workshop opens.
  backend.rows.find((row) => row.id === 14)!.status = "promoted";
  backend.rows.find((row) => row.id === 24)!.status = "dismissed";
  const release = deferred();
  await page.route("**/api/playlist/target/pending-raids", async (route) => {
    await release.promise;
    await route.fallback();
  });
  const panel = inboxPanel(page);
  try {
    await expect(heading(page, "New finds")).toBeFocused();
    // Follow the rendered tab order from the page heading to the destination.
    for (
      let i = 0;
      i < 12 &&
      !(await handoff.evaluate((el) => el === document.activeElement));
      i++
    ) {
      await page.keyboard.press("Tab");
    }
    await expect(handoff).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(
      panel.getByRole("heading", { name: "Inbox", exact: true }),
    ).toBeFocused();
    await expect(panel.locator("[data-pending-id]")).toHaveCount(0);
  } finally {
    release.resolve();
  }
  await expect(
    panel.getByRole("heading", { name: "Pending tracks (3)" }),
  ).toBeVisible();
  await expect(panel.getByText("Evening arrival", { exact: true })).toHaveCount(
    0,
  );
  await expect(
    panel.getByText("Older discovery", { exact: true }),
  ).toBeVisible();
  expect(pendingReads(backend.calls, "target")).toBe(1);
  await closeInbox(page);
  await expect(
    page
      .getByRole("list", { name: "Draft tracks" })
      .getByText("Evening arrival", { exact: true }),
  ).toBeVisible();

  await page.goBack();
  await expect(heading(page, "New finds")).toBeFocused();
  await expect(
    page.getByText("Older discovery", { exact: true }),
  ).toBeVisible();
  await expect(page.getByText("Evening arrival", { exact: true })).toHaveCount(
    0,
  );
  await expect(page.getByText("Morning arrival", { exact: true })).toHaveCount(
    0,
  );
  await expect(page.getByText(/\b3 pending/i)).toBeVisible();
  await expect(page.getByText(/\b1 pending/i)).toBeVisible();
  await activate(destination(page, morning));
  await expect(panel.getByText("First train", { exact: true })).toBeVisible();
  await expect(panel.getByText("Morning arrival", { exact: true })).toHaveCount(
    0,
  );
  expect(pendingReads(backend.calls, "morning")).toBe(1);
});

test("same-target history handoff refreshes a surviving controller and preserves a staged row and an unsaved removal", async ({
  page,
  backend,
  context,
}) => {
  await page.goto("/inbox");
  await activate(destination(page, evening));
  await expect(
    inboxPanel(page).getByText("Evening arrival", { exact: true }),
  ).toBeVisible();
  await closeInbox(page);
  await page.getByRole("button", { name: "Switch playlist", exact: true }).click();
  await page.getByRole("link", { name: /^Morning Collection/ }).click();
  await page.getByRole("button", { name: "Switch playlist", exact: true }).click();
  await page
    .getByRole("link", { name: /^Evening Collection/ })
    .click();
  const tools = page.getByRole("button", { name: "Playlist tools", exact: true });
  await tools.click();
  await page.getByRole("button", { name: "Inbox", exact: true }).click();
  const panel = inboxPanel(page);
  await panel
    .locator('[data-pending-id="14"]')
    .getByRole("button", { name: "Add to draft" })
    .click();
  await expect(panel.locator('[data-pending-id="14"]')).toHaveCount(0);
  await page.keyboard.press("Escape");
  await page.keyboard.press("Escape");
  const draft = page.getByRole("list", { name: "Draft tracks" });
  await draft.getByRole("button", { name: /Actions for Night Drive/ }).click();
  await page.locator("#workshop-selection").getByRole("button", { name: "Remove from draft" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Remove and archive" }).click();
  await expect(draft.getByText("Night Drive", { exact: true })).toHaveCount(0);

  const overview = await context.newPage();
  await overview.goto("/inbox");
  await expect(overview.getByText(/\b4 pending/i)).toBeVisible();
  await expect(
    overview.getByText("Evening arrival", { exact: true }),
  ).toHaveCount(1);
  await overview.close();

  const before = pendingReads(backend.calls, "target");
  backend.rows.find((row) => row.id === 13)!.status = "dismissed";
  // Return directly from the plain target URL to its earlier handoff entry.
  await page.evaluate(() => history.go(-2));
  await expect(page).toHaveURL(/\/workshop\/target\?tool=inbox$/);
  await expect(
    panel.getByRole("heading", { name: "Left to review (2)" }),
  ).toBeVisible();
  await expect(panel).toContainText("1 find reviewed · 1 song added to draft · 0 already present");
  await expect(
    panel.locator('[data-pending-id="14"],[data-pending-id="13"]'),
  ).toHaveCount(0);
  expect(pendingReads(backend.calls, "target")).toBe(before + 1);
  await closeInbox(page);
  await expect(draft.getByText("Evening arrival", { exact: true })).toHaveCount(
    1,
  );
  await expect(draft.getByText("Night Drive", { exact: true })).toHaveCount(0);
});

for (const { added, selected } of [{ added: 6 }, { added: 0 }, { added: 0, selected: true }]) {
  test(`${selected ? "selected " : ""}review keeps seven finds pending with ${added} draft additions and separate collection cleanup`, async ({
    page,
    backend,
  }) => {
    const songs = [1, 3, 4, 5, 6, 7, 8];
    backend.rows = songs.map((id) => pending("target", id, workshopTrack(id).name));
    if (!added) {
      const target = workshopContext();
      target.tracks.push(...songs.slice(1).map((id) => workshopTrack(id)));
      target.playlist.total_tracks = target.tracks.length;
      await page.route("**/api/workshop/target", (route) => route.fulfill({ json: target }));
    }
    await page.route("**/api/workshop/target/source-context?*", (route) =>
      route.fulfill({
        json: {
          success: true,
          target: { id: "target", name: evening },
          raid: {
            id: "collection",
            name: "Collected discoveries",
            snapshot_id: "collection-1",
            baseline_track_uris: [workshopTrack(1).uri, workshopTrack(4).uri],
          },
          archive: null,
        },
      }),
    );
    await page.goto("/workshop/target?tool=inbox");
    const panel = inboxPanel(page);
    if (selected) {
      await panel.getByRole("button", { name: "Select finds" }).click();
      for (const id of songs)
        await panel.locator(`[data-pending-id="${id}"]`).getByRole("checkbox").check();
      await panel.getByRole("button", { name: "Review 7 finds" }).click();
      await page.getByRole("button", { name: "Stage 7 with no new tracks" }).click();
    } else {
      await panel.getByRole("button", { name: "Add all to draft" }).click();
    }
    const counts = `7 finds reviewed · ${added} songs added to draft · ${7 - added} already present`;
    await expect(panel).toContainText(counts);
    await expect(panel.getByRole("heading", { name: "Left to review (0)" })).toBeVisible();
    await expect(panel).toContainText("Reviewed finds stay pending");
    await expect(panel.locator("[data-pending-id]")).toHaveCount(0);
    await closeInbox(page);
    await expect(page.locator("[data-occurrence]")).toHaveCount(9);
    if (selected) {
      await page.getByRole("button", { name: "Undo Inbox group" }).click();
      await expect(page.getByRole("button", { name: "Review changes" })).toBeDisabled();
      await expect(page.locator("[data-occurrence]")).toHaveCount(9);
      await page.getByRole("button", { name: "Redo Inbox group" }).click();
    }
    await page.getByRole("button", { name: "Review changes", exact: true }).click();
    const sources = page.getByRole("region", { name: "Source changes after target save" });
    await expect(sources).toContainText(counts);
    await expect(sources).toContainText("All 7 stay pending until Workshop saves the playlist, cleans up the collection and updates the Inbox.");
    await expect(sources).toContainText("2 tracks will be removed from Collected discoveries.");
    await sources.getByText("Tracks leaving this source").click();
    await expect(sources.locator("details li")).toHaveText([/First Light/, /Example Track 4/]);
    await expect(page.getByRole("button", { name: "Save to Spotify", exact: true })).toBeEnabled();
  });
}

for (const [interrupted, linked] of [
  ["a lost reply", false],
  ["an unknown Inbox update", true],
] as const) {
  test(`retained finds stay separate from the review count after ${interrupted}`, async ({
    page, backend,
  }) => {
    backend.rows = [pending("target", 1, "First Light")];
    const raid = linked ? {
      id: "collection", name: "Collected discoveries",
      snapshot_id: "collection-1", baseline_track_uris: [workshopTrack(1).uri],
    } : null;
    if (!linked) {
      const unlinked = createWorkshopFixtures("workshop-happy");
      await page.route("**/api/playlist/target/raid-status", async (route) =>
        fulfill(route, (await unlinked("/api/playlist/target/raid-status", "GET"))!),
      );
    }
    await page.route("**/api/workshop/target/source-context?*", (route) => route.fulfill({
      json: { success: true, target: { id: "target", name: evening }, raid, archive: null },
    }));
    const writes: number[] = [];
    for (const [id, path, kind] of [
      [801, "workshop/target/commit", "workshop_commit"],
      [802, "playlist/target/pending-raids/finalize", "workshop_finalize_raids"],
    ] as const) {
      const operation = {
        id, kind, state: "queued", targets: id === 801 ? ["target"] : ["target", "collection"],
        started_at: null, completed_at: null, progress: {}, result: null,
        recovery: { available: false, action: null, reason: null },
      };
      await page.route(`**/api/${path}`, (route) => {
        writes.push(id);
        if (id === 802) {
          expect(route.request().postDataJSON()).toMatchObject({
            track_ids: [1], source_playlist_id: raid?.id ?? null,
          });
          if (!linked) return fulfill(route, error(503, "Source admission reply unavailable.", "upstream"));
        }
        return route.fulfill({ status: 202, json: { success: true, operation_id: id, operation } });
      });
      await page.route(`**/api/operations/${id}`, (route) => route.fulfill({
        json: { success: true, operation: {
          ...operation,
          state: id === 801 ? "succeeded" : "needs_attention",
          result: id === 801 ? {
            success: true, target_status: "saved", confirmed_batches: 1, total_batches: 1,
            saved_track_uris: workshopContext().tracks.map(({ uri }) => uri),
            message: "Target order verified.",
          } : {
            success: false, resource: raid?.id, status: "unknown", retryable: false,
            source_status: "complete", database_status: "unknown", error_code: "database_update_pending",
            message: "Source removal is verified. The inbox update still needs review.",
          },
        } },
      }));
    }

    await page.goto("/workshop/target?tool=inbox");
    const panel = inboxPanel(page);
    await panel.getByRole("button", { name: "Add all to draft" }).click();
    await closeInbox(page);
    await page.getByRole("button", { name: "Review changes", exact: true }).click();
    await page.getByRole("button", { name: "Save to Spotify", exact: true }).click();
    const retained = page.getByRole("region", { name: "Linked updates" });
    await expect(retained).toContainText("We couldn’t confirm the update for 1 Inbox find");
    await retained.getByRole("button", { name: "Review Inbox update", exact: true }).click();
    const step = page.getByRole("region", { name: "Review Inbox update", exact: true });
    await expect(step.getByRole("heading", { name: "Review Inbox update" })).toBeFocused();
    await expect(step.getByRole("link", { name: /View save #801 in Activity/ }))
      .toHaveAttribute("href", "/activity#run-801");
    const child = step.getByRole("link", { name: /Open source operation/ });
    if (linked) await expect(child).toHaveAttribute("href", "/activity#run-802");
    else await expect(child).toHaveCount(0);
    await expect(step.getByRole("button", {
      name: /Finish Inbox|Retry|Review failed|Check the same/,
    })).toHaveCount(0);
    await step.getByRole("button", { name: "Close", exact: true }).click();
    await expect(retained.getByRole("button", { name: "Review Inbox update" })).toBeFocused();
    await page.getByRole("region", { name: "Save result", exact: true })
      .getByRole("button", { name: "Close", exact: true }).click();
    await page.getByRole("button", { name: "Playlist tools", exact: true }).click();
    await page.getByRole("button", { name: "Inbox", exact: true }).click();
    await expect(panel.getByRole("heading", { name: "Left to review (0)" })).toBeVisible();
    await expect(panel).not.toContainText("No pending tracks");
    await expect(panel).toContainText("Workshop hasn’t confirmed the Inbox update.");
    await expect(panel).toContainText("1 selected · unknown");
    if (linked) {
      const facts = panel.locator("dl").first();
      await expect(facts.locator("div").filter({ hasText: "Source playlist" }).locator("dd")).toHaveText("complete");
      await expect(facts.locator("div").filter({ hasText: "Inbox / database" }).locator("dd")).toHaveText("unknown");
      await expect(panel.getByText("failed", { exact: true })).toHaveCount(0);
      await expect(panel.getByRole("button", { name: /Retry|Review failed|Check the same/ })).toHaveCount(0);
    }
    await expect(panel.locator("[data-pending-id]")).toHaveCount(0);
    expect(writes).toEqual([801, 802]);
  });
}

for (const timing of [
  "immediately after editing",
  "after row focus returns",
] as const) {
  test(`Back ${timing} lets the user cancel or discard the draft before opening the other Inbox`, async ({
    page,
    backend,
  }) => {
    await page.goto("/inbox");
    await activate(destination(page, morning));
    await expect(
      inboxPanel(page).getByText("Morning arrival", { exact: true }),
    ).toBeVisible();
    await closeInbox(page);
    await page.getByRole("button", { name: "Switch playlist", exact: true }).click();
    await page
      .getByRole("link", { name: /^Evening Collection/ })
      .click();
    const draft = page.getByRole("list", { name: "Draft tracks" });
    await draft
      .getByRole("button", { name: /Actions for Night Drive/ })
      .click();
    const before = pendingReads(backend.calls, "morning");
    await page.locator("#workshop-selection").getByRole("button", { name: "Remove from draft" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Remove and archive" }).click();
    await expect(draft.getByText("Night Drive", { exact: true })).toHaveCount(0);
    if (timing === "after row focus returns") {
      await expect(
        draft.getByRole("button", {
          name: "Actions for First Light occurrence 2",
        }),
      ).toBeFocused();
    }
    await page.goBack({ waitUntil: "commit" });
    const guard = page.getByRole("dialog", { name: "Keep your local draft?" });
    await expect(guard.getByRole("button", { name: "Stay" })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(guard).toHaveCount(0);
    await expect(page).toHaveURL(/\/workshop\/target$/);
    await expect(draft.getByText("Night Drive", { exact: true })).toHaveCount(
      0,
    );
    expect(pendingReads(backend.calls, "morning")).toBe(before);

    await page.goBack({ waitUntil: "commit" });
    await guard.getByRole("button", { name: "Discard" }).click();
    await expect(page).toHaveURL(/\/workshop\/morning\?tool=inbox$/);
    const panel = inboxPanel(page);
    await expect(
      panel.getByText("Morning arrival", { exact: true }),
    ).toBeVisible();
    await expect(
      panel.getByText("Evening arrival", { exact: true }),
    ).toHaveCount(0);
    expect(pendingReads(backend.calls, "morning")).toBe(before + 1);
    await closeInbox(page);
    await page.getByRole("button", { name: "Switch playlist", exact: true }).click();
    await page
      .getByRole("link", { name: /^Evening Collection/ })
      .click();
    await expect(draft.getByText("Night Drive", { exact: true })).toBeVisible();
  });
}

test("an unavailable target identifies the failed destination and leaves the previous tool closed", async ({
  page,
  backend,
}) => {
  await page.goto("/inbox");
  await activate(destination(page, evening));
  await expect(
    inboxPanel(page).getByText("Evening arrival", { exact: true }),
  ).toBeVisible();
  await page.goBack();
  await page.route("**/api/workshop/morning", (route) =>
    fulfill(route, error(404, "Playlist unavailable.")),
  );
  await activate(destination(page, morning));
  await expect(heading(page, "Playlist unavailable")).toBeVisible();
  await expect(page.getByText(/requested playlist.*morning/i)).toBeVisible();
  await expect(inboxPanel(page)).toHaveCount(0);
  await expect(page.getByText("Evening arrival", { exact: true })).toHaveCount(
    0,
  );
  await activate(page.getByRole("link", { name: /back to new finds/i }));
  await expect(destination(page, morning)).toBeVisible();
  expect(pendingReads(backend.calls, "morning")).toBe(0);
});

test("unknown and duplicate tool intents keep Workshop in its normal view", async ({
  page,
  backend,
}) => {
  for (const query of ["tool=other", "tool=inbox&tool=inbox"]) {
    await page.goto("/workshop/target?" + query);
    await expect(heading(page, evening)).toBeVisible();
    await expect
      .poll(() => pendingReads(backend.calls, "target"))
      .toBe(query === "tool=other" ? 1 : 2);
    await expect(inboxPanel(page)).toHaveCount(0);
  }
});

test("a previously visited playlist that becomes inaccessible cannot reopen cached tracks", async ({
  page,
  backend,
}) => {
  await page.goto("/inbox");
  await activate(destination(page, evening));
  await expect(
    inboxPanel(page).getByText("Evening arrival", { exact: true }),
  ).toBeVisible();
  await page.goBack();
  const handoff = destination(page, evening);
  await expect(handoff).toBeVisible();
  const readsBefore = backend.calls.filter(
    (path) => path === "/api/workshop/target",
  ).length;
  const refused: string[] = [];
  await page.route(
    /\/api\/(workshop\/target(?:\/.*)?|playlist\/target\/.*)$/,
    async (route) => {
      refused.push(new URL(route.request().url()).pathname);
      await fulfill(
        route,
        error(403, "Access to this destination was revoked."),
      );
    },
  );
  await activate(handoff);
  await expect(page.getByText(/requested playlist.*target/i)).toBeVisible();
  await expect(inboxPanel(page)).toHaveCount(0);
  for (const detail of [evening, "Evening arrival", "Night Drive"]) {
    await expect(page.getByText(detail, { exact: true })).toHaveCount(0);
  }
  await activate(page.getByRole("link", { name: /back to new finds/i }));
  await expect(destination(page, morning)).toBeVisible();
  expect(readsBefore).toBeGreaterThan(0);
  expect(refused).toContain("/api/workshop/target");
});

test("visiting a destination preserves an unrelated pending Library review", async ({
  page,
  backend,
}) => {
  await page.goto("/inbox");
  await expect(destination(page, evening)).toBeVisible();
  await activate(page.getByRole("link", { name: "Back to Library" }));
  const row = page.locator('[data-playlist-id="alice-mix"]');
  await row.locator(">details>summary").click();
  await row
    .getByRole("button", { name: "Shuffle now Evening rotation", exact: true })
    .click();
  const review = page.getByRole("region", {
    name: "Playlist action",
    exact: true,
  });
  await expect(
    review.getByRole("button", { name: "Run shuffle", exact: true }),
  ).toBeVisible();
  await page.goBack();
  await activate(destination(page, evening));
  await expect(
    inboxPanel(page).getByText("Evening arrival", { exact: true }),
  ).toBeVisible();
  await expect(review).toHaveCount(0);
  await closeInbox(page);
  await page.goBack();
  await activate(page.getByRole("link", { name: "Back to Library" }));
  await expect(page).toHaveURL(/\/library$/);
  await expect(review).toContainText("Evening rotation");
  await expect(
    review.getByRole("button", { name: "Run shuffle", exact: true }),
  ).toBeEnabled();
  expect(
    backend.calls.filter((path) => path.endsWith("/live-context")),
  ).toHaveLength(1);
});
