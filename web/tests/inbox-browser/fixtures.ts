import { expect, test as base } from "@playwright/test";
import type { Locator, Page, Route } from "@playwright/test";
import signedIn from "../../fixtures/valid/session-signed-in.json" with { type: "json" };
import signedOut from "../../fixtures/valid/session-signed-out.json" with { type: "json" };
import { createLibraryFixtures } from "../../src/fixtures/library";
import {
  createWorkshopFixtures,
  workshopContext,
  workshopTrack,
} from "../../src/fixtures/workshop";
import { createWorkshopSourcesFixtures } from "../../src/fixtures/workshop-sources";
import type { PendingTrack } from "../../src/pages/workshop/sources/types";

export { expect, signedIn, signedOut };
export const evening = "Evening Collection";
export const morning = "Morning Collection";

export function pending(
  target: string,
  id: number,
  title: string,
): PendingTrack {
  return {
    target_playlist_id: target,
    id,
    track_name: title,
    track_uri: workshopTrack(id).uri,
    track_artists: "Night Artist",
    track_album: null,
    track_image_url: null,
    track_duration_ms: null,
    source_name: "Night discoveries",
    source_playlist_id: "watched",
    status: "pending",
    created_at: "2026-12-10T10:00:00Z",
    resolved_at: null,
  };
}

export function json(
  body: unknown,
  status = 200,
  headers: Record<string, string> = {},
) {
  return Response.json(body, {
    status,
    headers: { "Cache-Control": "no-store", ...headers },
  });
}
export function error(status: number, message: string, code = "read_failed") {
  return json(
    { success: false, category: "error", error_code: code, message },
    status,
  );
}

type Setup = (typeof signedIn)["setup"];
type SignedIn = Omit<typeof signedIn, "setup"> & {
  setup: Omit<Setup, "broken_reason"> & { broken_reason: string | null };
};

export class InboxBackend {
  session: SignedIn | typeof signedOut = structuredClone(signedIn);
  account = {
    state: "active",
    connected: true,
    paused: false,
    reconnect_ready: false,
    requested_at: null,
    settled_at: null,
    purge_at: null,
  };
  names = new Map([
    ["target", evening],
    ["morning", morning],
  ]);
  rows = [
    pending("target", 14, "Evening arrival"),
    pending("target", 13, "Silent avenue"),
    {
      ...pending("target", 12, "Open window"),
      source_name: null,
      source_playlist_id: null,
      track_artists: null,
    },
    pending("target", 11, "Older discovery"),
    pending("morning", 24, "Morning arrival"),
    pending("morning", 23, "First train"),
  ];
  calls: string[] = [];
  unexpected: string[] = [];
  private library = createLibraryFixtures("happy");
  private workshop = createWorkshopFixtures("workshop-happy");
  private sources = createWorkshopSourcesFixtures("workshop-sources");

  summary(after: string | null) {
    if (!this.session.signed_in) return error(401, "Sign in to continue.");
    if (
      !this.session.setup?.spotify_connected ||
      !this.account.connected ||
      this.account.state !== "active"
    ) {
      return error(403, "Spotify details are unavailable for this workspace.");
    }
    const ids = [
      ...new Set(
        this.rows
          .filter((row) => row.status === "pending")
          .map((row) => row.target_playlist_id),
      ),
    ]
      .sort()
      .filter((id) => after === null || id > after);
    const page = ids.slice(0, 20);
    return json({
      success: true,
      workspace_id: this.session.workspace?.id,
      next_cursor: ids.length > page.length ? page.at(-1) : null,
      destinations: page.map((id) => {
        const rows = this.rows.filter(
          (row) => row.target_playlist_id === id && row.status === "pending",
        );
        return {
          target_playlist_id: id,
          target_playlist_name: this.names.get(id) ?? id,
          pending_count: rows.length,
          tracks: rows
            .slice(0, 3)
            .map(
              ({
                id,
                track_name,
                track_artists,
                source_name,
                source_playlist_id,
                created_at,
              }) => ({
                id,
                track_name,
                track_artists,
                source_name,
                source_playlist_id,
                created_at,
              }),
            ),
        };
      }),
    });
  }

  private async read(url: URL) {
    const { pathname } = url;
    if (pathname === "/api/session") return json(this.session);
    if (pathname === "/api/user-playlists") return this.workshop(pathname, "GET");
    if (pathname === "/api/account/status") {
      return this.session.signed_in
        ? json({
            ...this.account,
            workspace_id: this.session.workspace?.id,
            user_id: this.session.user?.id,
            connected: this.account.connected && this.session.setup?.spotify_connected,
          })
        : error(401, "Sign in to continue.");
    }
    if (pathname === "/api/inbox")
      return this.summary(url.searchParams.get("after"));
    if (pathname === "/api/library")
      return this.library(pathname + url.search, "GET");

    const pending = /^\/api\/playlist\/([^/]+)\/pending-raids$/.exec(pathname);
    if (pending) {
      const id = decodeURIComponent(pending[1]!);
      return json({
        success: true,
        tracks: this.rows.filter(
          (row) => row.target_playlist_id === id && row.status === "pending",
        ),
      });
    }
    if (/^\/api\/playlist\/[^/]+\/(pair|raid-status)$/.test(pathname)) {
      return (
        (await this.sources(pathname, "GET")) ?? this.workshop(pathname, "GET")
      );
    }
    if (/^\/api\/workshop\/[^/]+\/locks$/.test(pathname))
      return json({ success: true, locks: [] });
    const workshop = /^\/api\/workshop\/([^/]+)$/.exec(pathname);
    if (!workshop) return null;
    const id = decodeURIComponent(workshop[1]!);
    const context = workshopContext(id);
    for (const row of this.rows.filter(
      (row) => row.target_playlist_id === id && row.status === "promoted",
    )) {
      context.tracks.push({ ...workshopTrack(row.id), name: row.track_name });
    }
    context.playlist.total_tracks = context.tracks.length;
    return json(context);
  }

  async handle(route: Route) {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname + url.search;
    this.calls.push(path);
    let response = request.method() === "GET" ? await this.read(url) : null;
    if (
      request.method() === "POST" &&
      path === "/api/playlist/alice-mix/live-context"
    ) {
      response = await this.library(path, "POST", { body: request.postData() });
    }
    if (!response) {
      this.unexpected.push(`${request.method()} ${path}`);
      response = error(404, "Unhandled browser fixture");
    }
    await fulfill(route, response);
  }
}

export function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

export async function fulfill(route: Route, response: Response) {
  await route.fulfill({
    status: response.status,
    headers: Object.fromEntries(response.headers),
    body: await response.text(),
  });
}

export const test = base.extend<{ backend: InboxBackend }>({
  backend: async ({ context }, use) => {
    const backend = new InboxBackend();
    await context.route("**/api/**", (route) => backend.handle(route));
    await use(backend);
    expect(backend.unexpected).toEqual([]);
  },
});

export function destination(page: Page, name: string) {
  return page
    .getByRole("link", { name: /Review in Workshop/i })
    .and(page.getByRole("link", { name: new RegExp(name, "i") }));
}
export function inboxPanel(page: Page) {
  return page.getByRole("region", { name: "Inbox", exact: true });
}
export async function activate(locator: Locator) {
  await locator.focus();
  await locator.press("Enter");
}
export async function enterInbox(page: Page) {
  const link = page.getByRole("link", { name: /New finds/i });
  await expect(link).toHaveCount(1);
  await expect(link).toHaveAttribute("href", "/inbox");
  await activate(link);
}
