import { expect, test } from "@playwright/test";
import signedIn from "../../../fixtures/valid/session-signed-in.json" with { type: "json" };

test("an owner opts in one connection and can turn its confirmed changes off", async ({ page, baseURL }) => {
  const ref = "Manual0123456789abcdEF";
  const oauthRef = "Browser123456789abcdEF";
  const when = "2026-12-04T10:00:00";
  const grant = {
    ref, label: "Laptop", scope: "workspace:read", token_class: "manual", state: "active",
    created_at: when, expires_at: "2027-01-03T10:00:00", last_used_at: null,
    verified_read_at: when, ended_at: null, end_reason: null,
  };
  const requests: boolean[] = [];
  let enabled = false;

  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    return url.origin === baseURL && !url.pathname.startsWith("/api/") ? route.continue() : route.abort();
  });
  await page.route("**/api/session", route => route.fulfill({
    json: { ...signedIn, features: { mcp_url: "http://127.0.0.1:5000/mcp" } },
  }));
  await page.route("**/api/agent-connections", route => route.fulfill({ json: {
    enabled: true, oauth_enabled: true, scopes: ["workspace:read"],
    limits: { max_active_grants: 5, default_lifetime_days: 30, max_lifetime_days: 90, history_retention_days: 90 },
    grants: [
      { ...grant, write_enabled: enabled },
      { ...grant, ref: oauthRef, label: "Claude", token_class: "oauth", write_enabled: false },
    ],
  } }));
  await page.route(`**/api/agent-connections/grants/${ref}/write-access`, route => {
    const request = route.request();
    expect(request.method()).toBe("POST");
    expect(request.headers()["x-csrftoken"]).toBe(signedIn.csrf_token);
    const body = request.postDataJSON();
    expect(body).toEqual({ write_enabled: !enabled });
    enabled = body.write_enabled;
    requests.push(enabled);
    return route.fulfill({ json: { success: true, grant: { ...grant, write_enabled: enabled } } });
  });
  await page.route("**/api/agent-connections/history*", route => route.fulfill({ json: {
    next_cursor: null,
    items: [
      ...requests.map((on) => ({
        kind: on ? "grant_write_enabled" : "grant_write_disabled",
        grant_ref: ref, occurred_at: when, tool: null, result_class: null, duration_ms: null, run_ref: null,
      })).reverse(),
      ...["preview_reorder", "preview_playlist_setup", "apply_preview", "cancel_preview"].map((tool) => ({
        kind: "call", grant_ref: ref, occurred_at: when, tool, result_class: "ok", duration_ms: 4, run_ref: null,
      })),
    ],
  } }));

  await page.goto("/settings/agent-connections");
  const laptop = page.getByRole("switch", { name: "Allow confirmed changes for Laptop, ref Manual" });
  const oauth = page.getByRole("switch", { name: "Allow confirmed changes for Claude, ref Browse" });
  await expect(laptop).not.toBeChecked();
  await expect(oauth).not.toBeChecked();
  await expect(page.getByText(/Turning permission off invalidates pending previews/)).toContainText(
    "Changes already accepted and schedules already approved can continue.",
  );

  await laptop.click();
  const dialog = page.getByRole("dialog", { name: "Allow confirmed changes for “Laptop”?" });
  await expect(dialog).toContainText("say yes in your agent conversation before each change");
  await dialog.getByRole("button", { name: "Cancel" }).click();
  expect(requests).toEqual([]);
  await expect(laptop).not.toBeChecked();

  await laptop.click();
  await dialog.getByRole("button", { name: "Allow confirmed changes" }).click();
  await expect(laptop).toBeChecked();
  await expect(oauth).not.toBeChecked();
  await expect(page.getByRole("heading", { name: /Laptop.*confirmed changes allowed/ })).toBeVisible();
  await expect(page.getByText("Refresh the tools in your agent or start a new chat. Authorizing a new connection resets write access.")).toBeVisible();

  await page.reload();
  await expect(laptop).toBeChecked();
  await laptop.click();
  await expect(laptop).not.toBeChecked();
  await expect(page.getByRole("heading", { name: /Laptop.*read-only/ })).toBeVisible();
  expect(requests).toEqual([true, false]);
  const history = page.getByRole("region", { name: "History" });
  await expect(history.getByText("Apply confirmed preview: Succeeded")).toHaveCount(0);
  for (const label of [
    "Confirmed changes turned on", "Confirmed changes turned off", "Preview playlist reorder",
    "Preview playlist setup", "Confirmation received. Check Activity for the outcome.", "Cancel preview",
  ]) {
    await expect(history.getByText(new RegExp(label))).toBeVisible();
  }
});
