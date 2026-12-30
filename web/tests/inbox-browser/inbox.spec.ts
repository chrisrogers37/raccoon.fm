import {
  activate,
  deferred,
  destination,
  enterInbox,
  error,
  evening,
  expect,
  fulfill,
  json,
  morning,
  pending,
  signedIn,
  signedOut,
  test,
} from "./fixtures";
import type { Page } from "@playwright/test";

const button = (page: Page, name: string) =>
  page.getByRole("button", { name, exact: true });
const heading = (page: Page, name: string) =>
  page.getByRole("heading", { name, exact: true });
const stateError = "New finds unavailable";
const stale = "Showing stale results";

test("initial failure honors Retry-After, then Retry recovers", async ({
  page,
  backend,
}) => {
  let tries = 0;
  await page.route("**/api/inbox", async (route) => {
    if (++tries === 1) {
      await route.fulfill({ status: 429, headers: { "Retry-After": "2" }, body: "" });
    } else await route.fallback();
  });
  await page.goto("/inbox");
  await expect(heading(page, stateError)).toBeVisible();
  await expect(heading(page, "No pending finds")).toHaveCount(0);
  await expect(heading(page, stale)).toHaveCount(0);
  const retry = button(page, "Retry");
  await expect(retry).toBeDisabled();
  await retry.focus();
  await page.keyboard.press("Enter");
  expect(tries).toBe(1);
  await expect(retry).toBeEnabled();
  await activate(retry);
  await expect(destination(page, evening)).toBeVisible();
  await expect(retry).toHaveCount(0);
  expect(backend.calls.filter((path) => path === "/api/inbox")).toHaveLength(1);
});

for (const empty of [false, true]) {
  test(`same-scope failure on return labels a previously ${empty ? "empty" : "populated"} summary stale`, async ({
    page,
    backend,
  }) => {
    if (empty) backend.rows = [];
    await page.goto("/inbox");
    if (empty) await expect(heading(page, "No pending finds")).toBeVisible();
    else await expect(destination(page, evening)).toBeVisible();
    await activate(page.getByRole("link", { name: "Back to Library" }));
    await page.route(
      "**/api/inbox",
      (route) => fulfill(route, error(503, "Temporarily unavailable.")),
      { times: 1 },
    );
    await enterInbox(page);
    await expect(heading(page, stale)).toBeVisible();
    if (empty) {
      await expect(
        page.getByText(/last check found no pending finds/i),
      ).toBeVisible();
      await expect(heading(page, "No pending finds")).toHaveCount(0);
    } else {
      await expect(destination(page, evening)).toBeVisible();
      await expect(page.getByText("Evening arrival")).toBeVisible();
    }
    backend.rows = [pending("new-target", 41, "After recovery")];
    await activate(button(page, "Retry"));
    await expect(page.getByText("After recovery")).toBeVisible();
    await expect(heading(page, stale)).toHaveCount(0);
    await expect(destination(page, evening)).toHaveCount(0);
  });
}

test("cursor pagination survives earlier removals, restarts on return and recovers an empty continuation", async ({
  page,
  backend,
}) => {
  backend.rows = Array.from({ length: 21 }, (_, n) => {
    const id = "mix-" + String(n + 1).padStart(2, "0");
    return pending(id, n + 100, `Find for ${id}`);
  });
  await page.goto("/inbox");
  const links = page.getByRole("link", { name: /Review in Workshop/i });
  await expect(links).toHaveCount(20);
  await expect(destination(page, "mix-20")).toBeVisible();
  backend.rows.shift();
  const next = button(page, "Next page");
  await activate(next);
  await expect(links).toHaveCount(1);
  await expect(destination(page, "mix-21")).toBeVisible();
  expect(backend.calls.filter((path) => path.includes("/api/inbox"))).toEqual([
    "/api/inbox",
    "/api/inbox?after=mix-20",
  ]);
  const refreshedPage = page.waitForResponse(
    (response) => response.url().endsWith("/api/inbox?after=mix-20"),
  );
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await refreshedPage;
  await expect(destination(page, "mix-21")).toBeVisible();
  await activate(destination(page, "mix-21"));
  await expect(heading(page, "Pending tracks (1)")).toBeVisible();
  backend.rows.unshift(pending("mix-00", 500, "Newly arrived destination"));
  await page.goBack();
  await expect(page.getByText("Newly arrived destination")).toBeVisible();
  await expect(links).toHaveCount(20);
  await activate(next);
  await expect(destination(page, "mix-21")).toBeVisible();
  backend.rows = backend.rows.filter(
    (row) => row.target_playlist_id !== "mix-21",
  );
  await activate(button(page, "Refresh"));
  await expect(links).toHaveCount(20);
  await expect(heading(page, "No pending finds")).toHaveCount(0);
  await expect(next).toHaveCount(0);
  expect(
    backend.calls.filter((path) => path.startsWith("/api/inbox")).slice(-2),
  ).toEqual(["/api/inbox?after=mix-20", "/api/inbox"]);
  backend.rows = [];
  await activate(button(page, "Refresh"));
  await expect(heading(page, "No pending finds")).toBeVisible();
  await expect(links).toHaveCount(0);
});

for (const loss of ["signed out", "disconnected", "broken", "blocked"] as const) {
  test(`a previously successful read clears its details when access becomes ${loss}`, async ({
    page,
    backend,
  }) => {
    await page.goto("/inbox");
    await expect(page.getByText("Evening arrival")).toBeVisible();
    if (loss === "blocked") {
      await page.route(
        "**/api/inbox",
        (route) =>
          fulfill(
            route,
            error(403, "Spotify details are unavailable for this workspace."),
          ),
        { times: 1 },
      );
    } else {
      backend.session =
        loss === "signed out"
          ? signedOut
          : {
              ...signedIn,
              setup: {
                ...signedIn.setup,
                spotify_connected: false,
                ...(loss === "broken"
                  ? { spotify_app: "broken", broken_reason: "access_revoked" }
                  : {}),
              },
            };
    }
    await activate(button(page, "Refresh"));
    await expect(
      heading(
        page,
        loss === "signed out"
          ? "Sign in to continue"
          : loss === "disconnected"
            ? "Connect Spotify"
            : loss === "broken"
              ? "Your Spotify connection is broken"
              : stateError,
      ),
    ).toBeVisible();
    for (const text of [
      evening,
      morning,
      "Evening arrival",
      "Morning arrival",
      "Night discoveries",
    ]) {
      await expect(page.getByText(text, { exact: false })).toHaveCount(0);
    }
    if (loss === "blocked") {
      await page.route(
        "**/api/inbox",
        (route) => fulfill(route, error(503, "Temporary read failure.")),
        { times: 1 },
      );
      await activate(button(page, "Retry"));
      await expect(
        page.getByText("New finds could not be loaded."),
      ).toBeVisible();
      await expect(heading(page, stale)).toHaveCount(0);
      await expect(page.getByText("Evening arrival")).toHaveCount(0);
    }
  });
}

for (const change of ["workspace", "actor"] as const) {
  test(`a delayed A response cannot replace failed B results when the ${change} changes`, async ({
    page,
    backend,
  }) => {
    await page.goto("/inbox");
    await expect(page.getByText("Evening arrival")).toBeVisible();
    const oldSummary = backend.summary(null);
    const release = deferred();
    const completed = deferred();
    let count = 0;
    const failedReads: number[] = [];
    await page.route("**/api/inbox", async (route) => {
      if (++count === 1) {
        await release.promise;
        try {
          await fulfill(route, oldSummary);
        } finally {
          completed.resolve();
        }
      } else {
        failedReads.push(backend.session.workspace!.id);
        await fulfill(route, error(503, "Unable to read B."));
      }
    });
    const started = page.waitForRequest("**/api/inbox");
    await activate(button(page, "Refresh"));
    await started;
    try {
      await activate(page.getByRole("link", { name: "Back to Library" }));
      backend.session =
        change === "workspace"
          ? { ...signedIn, workspace: { id: 2, name: "Second workspace" } }
          : {
              ...signedIn,
              user: { ...signedIn.user, id: "bob", display_name: "Bob" },
            };
      await enterInbox(page);
      await expect(heading(page, stateError)).toBeVisible();
    } finally {
      release.resolve();
    }
    await completed.promise;
    await page.evaluate(
      () =>
        new Promise<void>((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
        ),
    );
    await expect(heading(page, stateError)).toBeVisible();
    await expect(heading(page, stale)).toHaveCount(0);
    await expect(page.getByText("Evening arrival")).toHaveCount(0);
    await expect(destination(page, evening)).toHaveCount(0);
    expect(failedReads.length).toBeGreaterThan(0);
    expect(new Set(failedReads)).toEqual(
      new Set([backend.session.workspace!.id]),
    );
  });
}

test("mismatched summary workspace never displays its protected metadata", async ({
  page,
  backend,
}) => {
  backend.session = {
    ...signedIn,
    workspace: { id: 2, name: "Second workspace" },
  };
  const foreign = await backend.summary(null).json();
  await page.route("**/api/inbox", (route) =>
    fulfill(route, json({ ...foreign, workspace_id: 1 })),
  );
  await page.goto("/inbox");
  await expect(heading(page, stateError)).toBeVisible();
  await expect(heading(page, stale)).toHaveCount(0);
  await expect(page.getByText("Evening arrival")).toHaveCount(0);
  await expect(destination(page, evening)).toHaveCount(0);
});

test("a failed read can show cached tracks only after confirming the session still owns them", async ({
  page,
  backend,
}) => {
  await page.goto("/inbox");
  await expect(page.getByText("Evening arrival")).toBeVisible();
  const release = deferred();
  let attempts = 0;
  await page.route("**/api/inbox", async (route) => {
    if (++attempts === 1) await release.promise;
    await fulfill(route, error(503, "Read failed."));
  });
  const reading = page.waitForRequest("**/api/inbox");
  await activate(button(page, "Refresh"));
  await reading;
  // The session changed after the successful pre-read access check.
  backend.session = {
    ...signedIn,
    workspace: { id: 2, name: "Second workspace" },
  };
  release.resolve();
  await expect(heading(page, stateError)).toBeVisible();
  await expect(heading(page, stale)).toHaveCount(0);
  await expect(page.getByText("Evening arrival")).toHaveCount(0);
  expect(attempts).toBe(2);
});

test("an unavailable summary cannot reveal cached tracks after the account status reports a withdrawn grant", async ({
  page,
  backend,
}) => {
  await page.goto("/inbox");
  await expect(page.getByText("Evening arrival")).toBeVisible();
  backend.account.connected = false;
  await page.route("**/api/inbox", (route) =>
    fulfill(route, error(503, "Summary unavailable.")),
  );
  await activate(button(page, "Refresh"));
  await expect(page.getByText(/does not have access/i)).toBeVisible();
  await expect(heading(page, stale)).toHaveCount(0);
  await expect(destination(page, evening)).toHaveCount(0);
  await expect(page.getByText("Evening arrival")).toHaveCount(0);
  expect(backend.calls).toContain("/api/account/status");
  backend.account.connected = true;
  await activate(button(page, "Retry"));
  await expect(page.getByText("New finds could not be loaded.")).toBeVisible();
  await expect(heading(page, stale)).toHaveCount(0);
  await expect(page.getByText("Evening arrival")).toHaveCount(0);
});

test("a shared target ID takes its label and preview from the newly confirmed workspace", async ({
  page,
  backend,
}) => {
  await page.goto("/inbox");
  await expect(destination(page, evening)).toBeVisible();
  backend.session = {
    ...signedIn,
    workspace: { id: 2, name: "Second workspace" },
  };
  backend.rows = [pending("target", 14, "Second workspace arrival")];
  backend.names.set("target", "Second workspace playlist");
  await activate(button(page, "Refresh"));
  await expect(destination(page, "Second workspace playlist")).toBeVisible();
  await expect(page.getByText("Second workspace arrival")).toBeVisible();
  await expect(destination(page, evening)).toHaveCount(0);
  await expect(page.getByText("Evening arrival")).toHaveCount(0);
});

test("a refused Workshop handoff hides a retained receipt and allows leaving until access is confirmed again", async ({
  page, backend,
}) => {
  await page.route("**/api/workshop/target/source-context?*", route =>
    fulfill(route, json({ success: true, target: { id: "target", name: evening }, raid: null, archive: null })),
  );
  await page.route("**/api/workshop/target/commit", route => route.abort());
  await page.goto("/inbox");
  const handoff = destination(page, evening);
  await activate(handoff);
  await expect(heading(page, "Pending tracks (4)")).toBeVisible();
  await page.keyboard.press("Escape");
  const draft = page.getByRole("list", { name: "Draft tracks" });
  await draft.getByRole("button", { name: /Actions for Night Drive/ }).click();
  await button(page, "Move up").click();
  await button(page, "Review changes").click();
  await button(page, "Save to Spotify").click();
  const checkSave = button(page, "Check save status");
  await expect(checkSave).toBeVisible();
  await page.goBack({ waitUntil: "commit" });
  await page.getByRole("dialog").getByRole("button", { name: "Leave page" }).click();
  await expect(handoff).toBeVisible();

  const contextPath = "**/api/workshop/target";
  await page.route(contextPath, route => fulfill(route, error(403, "Access withdrawn.")));
  await activate(handoff);
  await expect(page.getByText("Access withdrawn.", { exact: true })).toBeVisible();
  await expect(checkSave).toHaveCount(0);
  await expect(button(page, "Review save results")).toHaveCount(0);
  await activate(page.getByRole("link", { name: "Back to New finds" }));
  await expect(handoff).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);

  await page.unroute(contextPath);
  await activate(handoff);
  await expect(heading(page, "Pending tracks (4)")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(draft.getByRole("listitem").first()).toContainText("Night Drive");
  await button(page, "Review save results").click();
  await expect(checkSave).toBeVisible();
  expect(backend.unexpected).toEqual([]);
});

test("a clean return to the same Workshop shows tracks promoted since the first visit", async ({
  page, backend,
}) => {
  await page.goto("/inbox");
  const handoff = destination(page, evening);
  await activate(handoff);
  await expect(heading(page, "Pending tracks (4)")).toBeVisible();
  await page.keyboard.press("Escape");
  const draft = page.getByRole("list", { name: "Draft tracks" });
  await expect(draft.getByRole("listitem")).toHaveCount(3);

  await page.goBack();
  await expect(handoff).toBeVisible();
  backend.rows.find(row => row.id === 14)!.status = "promoted";
  await activate(handoff);
  await expect(heading(page, "Pending tracks (3)")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(draft.getByRole("listitem")).toHaveCount(4);
  await expect(draft.getByText("Evening arrival", { exact: true })).toBeVisible();
  await expect(button(page, "Discard draft changes")).toHaveCount(0);
});

test("Workshop context 401 waits for manual retry after the same session reconnects", async ({
  page, backend,
}) => {
  await page.goto("/inbox");
  const handoff = destination(page, evening);
  await activate(handoff);
  await expect(heading(page, "Pending tracks (4)")).toBeVisible();
  await page.goBack();
  await expect(handoff).toBeVisible();

  let contexts = 0, refreshes = 0;
  const releases = [deferred(), deferred()];
  await page.route("**/api/workshop/target", route => {
    contexts++;
    return fulfill(route, error(401, "Workshop access denied."));
  });
  await page.route("**/api/session", async route => {
    const release = releases[refreshes++];
    if (!release) return fulfill(route, error(503, "Unexpected session refresh."));
    await release.promise;
    await fulfill(route, json(backend.session));
  });

  const retry = button(page, "Try again");
  try {
    await activate(handoff);
    for (const [index, release] of releases.entries()) {
      if (index > 0) await activate(retry);
      await expect(heading(page, "Connecting your session…")).toBeVisible();
      await expect(heading(page, evening)).toBeHidden();
      await expect(page.getByRole("list", { name: "Draft tracks" })).toBeHidden();
      await expect(page.getByRole("region", { name: "Inbox", exact: true })).toBeHidden();
      await expect(retry).toBeHidden();
      release.resolve();
      await expect(page.getByText("Workshop access denied.", { exact: true })).toBeVisible();
      await expect(retry).toBeEnabled();
      expect(contexts).toBe(index + 1);
      expect(refreshes).toBe(index + 1);
    }
    await page.unroute("**/api/session");
    await activate(page.getByRole("link", { name: "Back to New finds" }));
    await expect(handoff).toBeVisible();
    expect(contexts).toBe(2);
  } finally {
    releases.forEach(release => release.resolve());
  }
});
