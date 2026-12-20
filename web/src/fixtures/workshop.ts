import type {
  WorkshopContext,
  WorkshopTrack,
  Operation,
} from "../api/contracts";
import type { NamedDraft } from "../pages/workshop/core/types";
export const workshopScenarios = [
  "workshop-happy",
  "workshop-hold",
  "workshop-empty",
  "workshop-long",
  "workshop-section",
  "workshop-overview",
  "workshop-read-error",
  "workshop-not-found",
  "workshop-lost",
  "workshop-poll-error",
  "workshop-busy",
  "workshop-rate",
  "workshop-failed",
  "workshop-partial",
  "workshop-history-failure",
  "workshop-current-error",
  "workshop-named-error",
  "workshop-named-lost",
  "workshop-auth-loss",
  "workshop-admission-error",
] as const;
const sectionTrackCount = 555;
export const workshopURI = (n: number) =>
  `spotify:track:${String(n).padStart(22, "0")}`;
export function workshopTrack(
  n: number,
  added = "2026-01-01T12:00:00Z",
): WorkshopTrack {
  return {
    id: String(n).padStart(22, "0"),
    uri: workshopURI(n),
    name:
      n === 1 ? "First Light" : n === 2 ? "Night Drive" : `Example Track ${n}`,
    artists: ["Example Artist"],
    artist_urls: [null],
    duration_ms: 183000,
    is_local: false,
    added_at: added,
    album_name: "After Hours",
    album_image_url: null,
    track_url: `https://open.spotify.com/track/${String(n).padStart(22, "0")}`,
  };
}

const overviewTrackCount = 555;

function workshopOverviewTracks(): WorkshopTrack[] {
  const artists = [
    "Mara Vale", "Glassline", "Aster Field", "Mica Lane", "Fern Atlas",
    "North Ferry", "Sable Current", "Juniper Relay", "Threadbare Blue",
    "Selene March", "Dove Street", "Violet Coast", "Kestrel Hours",
  ];
  const descriptors = [
    "Soft", "Late", "Silver", "Quiet", "Paper", "Northern", "Warm", "Lost",
    "Open", "Blue", "Distant", "Slow", "Golden", "Hidden", "Wild", "Early",
    "Empty", "Summer", "Broken", "Faded", "Night", "Small", "Amber", "Clear",
  ];
  const subjects = [
    "Signal", "Windows", "Harbor", "Echoes", "Water", "Sunday", "Horizon",
    "Static", "Roads", "Skies", "Tides", "Weather", "Trains", "Bridges",
    "River", "Rooms", "Orbit", "Gardens", "Lines", "Radio", "Bloom",
    "Mirrors", "Letters", "Dunes",
  ];
  const titles: Record<number, string> = {
    40: "Dawn",
    41: "First Light",
    417: "Reprise",
    418: "First Light",
    510: "First Light",
  };
  const credits: Record<number, (string | null)[]> = {
    41: ["Still Harbor"],
    247: ["Kestrel Hours", "Lumen"],
    248: ["Lumen"],
    249: ["Lumen", "Fern Atlas"],
    250: ["Lumen"],
    251: ["Mica Lane", "Lumen"],
    352: [null, "Mara Vale"],
    353: [""],
    418: ["Still Harbor"],
    510: ["Orchard Glass"],
  };

  return Array.from({ length: overviewTrackCount }, (_, index) => {
    const position = index + 1;
    const track =
      position === 418
        ? workshopTrack(41, "2026-02-01T12:00:00Z")
        : workshopTrack(position);
    const trackArtists = credits[position] ?? [artists[index % artists.length]!];
    const descriptor = descriptors[index % descriptors.length];
    const subject =
      subjects[(index + Math.floor(index / descriptors.length)) % subjects.length];
    return {
      ...track,
      name: titles[position] ?? `${descriptor} ${subject}`,
      artists: trackArtists,
      artist_urls: trackArtists.map(() => null),
    };
  });
}

export function workshopContext(
  id = "target",
  scenario = "workshop-happy",
): WorkshopContext {
  const section = scenario === "workshop-section";
  const overview = scenario === "workshop-overview";
  const tracks = overview
    ? workshopOverviewTracks()
    : section
      ? Array.from({ length: sectionTrackCount }, (_, i) =>
          workshopTrack(i === 23 ? 5 : i + 1),
        )
      : scenario === "workshop-empty"
        ? []
        : scenario === "workshop-long"
          ? Array.from({ length: 60 }, (_, i) => workshopTrack(i + 1))
          : [
              workshopTrack(1),
              workshopTrack(2),
              workshopTrack(1, "2026-02-01T12:00:00Z"),
            ];
  return {
    success: true,
    ...(section ? { snapshot_id: `fixture-${id}-initial` } : {}),
    playlist: {
      id,
      name: id === "target" ? "Evening Collection" : "Morning Collection",
      owner_id: "alice",
      description: "A place for the next arrangement.",
      total_tracks: section || overview ? tracks.length : scenario === "workshop-empty" ? 0 : 3,
      public: false,
    },
    tracks,
    algorithms: [],
    upstream_sources: {},
    previous:
      id === "target" ? null : { id: "target", name: "Evening Collection" },
    next:
      id === "target" ? { id: "morning", name: "Morning Collection" } : null,
    recently_loaded: [],
  };
}
const json = (body: unknown, status = 200, headers: HeadersInit = {}) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
const failure = (
  code: string,
  message: string,
  status = 503,
  extra: Record<string, unknown> = {},
) =>
  json(
    { success: false, error_code: code, message, category: "error", ...extra },
    status,
  );
export function createWorkshopFixtures(scenario: string) {
  if (!scenario.startsWith("workshop-"))
    return async (
      _path: string,
      _method: string,
      _init?: RequestInit,
    ): Promise<Response | null> => null;
  const pickerTrackCount = scenario === "workshop-section"
    ? sectionTrackCount
    : scenario === "workshop-overview" ? overviewTrackCount : 3;
  let authLost = false;
  let held = scenario === "workshop-hold";
  let desired: string[] | null = null,
    baseline: string[] = [],
    reads = 0,
    postCount = 0,
    opReads = 0,
    draftId = 1;
  let sessions: NamedDraft[] = [];
  const draftWrites = new Map<string, string>();
  const keys = new Map<string, number>();
  const operation = (state: Operation["state"] = "queued"): Operation => ({
    id: 2001,
    kind: "workshop_commit",
    state,
    targets: ["target"],
    started_at: null,
    completed_at: ["queued", "running"].includes(state)
      ? null
      : "2026-01-01T12:01:00Z",
    progress: {
      batches_done: ["queued", "running"].includes(state) ? 0 : 1,
      total_batches: 1,
    },
    result: ["queued", "running"].includes(state)
      ? null
      : {
          success: state === "succeeded",
          target_status:
            scenario === "workshop-partial"
              ? "partial"
              : scenario === "workshop-failed"
                ? "not_written"
                : "saved",
          message:
            scenario === "workshop-history-failure"
              ? "The target was saved, but history confirmation failed."
              : state === "succeeded"
                ? "Playlist saved to Spotify."
                : "The save needs attention.",
          error_code:
            state === "succeeded" ? null : "history_confirmation_failed",
          requires_refresh: state !== "succeeded",
          retryable: false,
          confirmed_batches: 1,
          total_batches: 1,
          saved_track_uris: desired ?? [],
          bookkeeping: {
            history:
              scenario === "workshop-history-failure" ? "failed" : "confirmed",
          },
        },
    recovery: { available: false, action: null, reason: null },
  });
  return async (
    path: string,
    method: string,
    init?: RequestInit,
  ): Promise<Response | null> => {
    const parsed = new URL(path, "https://fixture.invalid"),
      url = parsed.pathname;
    if (url === "/api/playlist/target/operation-review" && scenario === "workshop-hold") {
      if (method === "POST") held = false;
      return json({
        success: true,
        message: method === "POST" ? "Released the reviewed hold on this playlist." : "Playlist review loaded.",
        review: held ? { version: 1, issued_at: 1, signature: "a".repeat(64) } : null,
        current_metadata: held ? { name: "Evening Collection", description: "After dark", public: false } : null,
        evidence: held ? { history: "verified", version_matches: false, order_matches: false } : null,
      });
    }
    if (method === "GET" && /^\/api\/playlist\/[^/]+\/pair$/.test(url))
      return json({ success: true, paired: false });
    if (method === "GET" && url.endsWith("/raid-status"))
      return json({
        success: true,
        raid_status: {
          sources: [],
          raid_link: null,
          source_count: 0,
          max_sources: 10,
          raid_count_range: [1, 100],
          drip_count_range: [1, 50],
        },
      });
    if (method === "GET" && url.endsWith("/pending-raids"))
      return json({ success: true, tracks: [] });

    if (url === "/api/session" && scenario === "workshop-auth-loss")
      return json(
        authLost
          ? {
              success: true,
              signed_in: false,
              user: null,
              workspace: null,
              setup: null,
              notice: null,
            }
          : {
              success: true,
              signed_in: true,
              user: { id: "alice", display_name: "Alice", image_url: null },
              workspace: { id: 1, name: "My workspace" },
              setup: {
                spotify_app: "ok",
                spotify_connected: true,
                spotify_app_pending: false,
                redirect_url: null,
                connect_notice: null,
                broken_reason: null,
                enabled_schedule_count: 0,
              },
              csrf_token: "fixture-csrf-token",
              notice: null,
            },
      );
    if (
      (url === "/api/user-playlists" ||
        url === "/api/user-playlists?refresh=1") &&
      method === "GET"
    )
      return json({
        success: true,
        playlists: [
          {
            id: "target",
            name: "Evening Collection",
            image_url: "https://i.scdn.co/image/target",
            track_count: pickerTrackCount,
            spotify_url: "https://open.spotify.com/playlist/target",
          },
          {
            id: "morning",
            name: "Morning Collection",
            image_url: "https://i.scdn.co/image/morning",
            track_count: pickerTrackCount,
            spotify_url: "https://open.spotify.com/playlist/morning",
          },
        ],
      });
    if (/^\/api\/workshop\/[^/]+\/locks$/u.test(url) && method === "GET")
      return json({ success: true, locks: [] });
    if (/^\/api\/workshop\/(target|morning)$/u.test(url) && method === "GET") {
      reads++;
      if (scenario === "workshop-auth-loss" && reads > 1)
        return failure("authentication_required", "Your session ended.", 401);
      if (scenario === "workshop-not-found")
        return failure("not_found", "Playlist cannot be opened.", 404);
      if (scenario === "workshop-read-error" && reads === 1)
        return failure(
          "upstream_unavailable",
          "The playlist could not be read.",
        );
      return json(workshopContext(url.split("/")[3], scenario));
    }
    if (url.endsWith("/source-context") && url.includes("/workshop/"))
      return json({
        success: true,
        target: { id: url.split("/")[3], name: "Evening Collection" },
        raid: null,
        archive: null,
      });
    if (url.endsWith("/current-state") && url.includes("/workshop/")) {
      if (scenario === "workshop-current-error")
        return failure(
          "upstream_unavailable",
          "The current order could not be read.",
        );
      const original = desired === null
        ? workshopContext(url.split("/")[3], scenario).tracks
        : [];
      const order = desired ?? original.map((track) => track.uri);
      const observed = desired === null
        ? original
        : order.map((uri) => workshopTrack(Number(uri.split(":")[2])));
      return json({
        success: true,
        representable: true,
        current_track_uris: order,
        ...((scenario === "workshop-section" || new Headers(init?.headers).has("X-Spotify-Grant-Scope")) && {
          snapshot_id: `fixture-${url.split("/")[3]}-${desired === null ? "initial" : "saved"}`,
        }),
        recovery_blocked: scenario === "workshop-hold",
        current_tracks: observed.map(({ artist_urls: _urls, ...track }) => track),
        loaded_at: scenario === "workshop-overview"
          ? "2026-02-02T12:02:00Z"
          : "2026-01-01T12:02:00Z",
      });
    }
    if (url.endsWith("/commit") && method === "POST") {
      postCount++;
      if (scenario === "workshop-admission-error")
        return failure(
          "internal_error",
          "The save admission reply is unavailable.",
          500,
        );
      if (scenario === "workshop-auth-loss") {
        authLost = true;
        return failure("authentication_required", "Your session ended.", 401);
      }
      const body = JSON.parse(String(init?.body ?? "{}")) as {
        baseline_track_uris: string[];
        track_uris: string[];
      };
      const key = new Headers(init?.headers).get("Idempotency-Key");
      if (!key)
        return failure("invalid_request", "A request key is required.", 400);
      if (scenario === "workshop-rate")
        return failure(
          "rate_limited",
          "Wait before saving this reviewed draft.",
          429,
          { retry_after: 2 },
        );
      if (scenario === "workshop-busy")
        return failure(
          "playlist_busy",
          "This playlist has an operation in progress.",
          409,
          { operation_id: 2001 },
        );
      if (!keys.has(key)) {
        keys.set(key, 2001);
        desired = [...body.track_uris];
        baseline = [...body.baseline_track_uris];
      }
      if (scenario === "workshop-lost" && postCount === 1)
        return new Response("lost admission reply", {
          headers: { "Content-Type": "application/json" },
        });
      return json(
        {
          success: true,
          category: "info",
          message: "Accepted.",
          operation_id: 2001,
          operation: operation(),
        },
        202,
      );
    }
    if (url === "/api/operations/2001" && method === "GET") {
      opReads++;
      if (scenario === "workshop-poll-error")
        return failure(
          "upstream_unavailable",
          "Status is temporarily unavailable.",
        );
      return json({
        success: true,
        operation: operation(
          opReads < 2
            ? "running"
            : scenario === "workshop-history-failure" ||
                scenario === "workshop-partial"
              ? "needs_attention"
              : scenario === "workshop-failed"
                ? "failed"
                : "succeeded",
        ),
      });
    }
    const draftList = url === "/api/workshop/target/sessions";
    const match = /^\/api\/workshop\/sessions\/(\d+)$/u.exec(url);
    if (draftList && method === "GET") {
      const writeId = parsed.searchParams.get("draft_write_id");
      return scenario === "workshop-named-error"
        ? failure("database_unavailable", "Saved drafts could not be loaded.")
        : json({
            success: true,
            sessions,
            ...(writeId ? { applied_write_id: draftWrites.has(writeId) ? writeId : null } : {}),
          });
    }
    if (draftList || match) {
      const id = match ? Number(match[1]) : null,
        d = sessions.find((session) => session.id === id);
      if (method === "GET")
        return d ? json({ success: true, session: d }) : failure("not_found", "Saved draft not found.", 404);
      const body = JSON.parse(String(init?.body)) as {
        session_name: string;
        draft_write_id: string;
        expected_revision?: string;
        occurrence_map: NonNullable<NamedDraft["occurrence_map"]>;
        track_uris: string[];
      };
      const key = body.draft_write_id,
        request = JSON.stringify([method, url, body]),
        prior = draftWrites.get(key);
      if (prior)
        return prior === request
          ? json({ success: true, draft_write_id: key })
          : failure("draft_revision_conflict", "This request ID was used for a different draft change.", 409);
      if (method !== "POST") {
        if (!d) return failure("saved_draft_not_found", "Saved draft not found.", 404);
        if (body.expected_revision !== d.revision)
          return failure("draft_revision_conflict", "This saved draft changed. Refresh and review it again.", 409);
      }
      draftWrites.set(key, request);
      if (method === "DELETE") {
        sessions = sessions.filter((session) => session.id !== id);
        return json({ success: true, draft_write_id: key });
      }
      const saved: NamedDraft = {
        id: d?.id ?? draftId++,
        playlist_id: "target",
        session_name: body.session_name,
        track_uris: body.track_uris,
        occurrence_map: body.occurrence_map,
        draft_write_id: key,
        revision: crypto.randomUUID(),
        track_count: body.track_uris.length,
        created_at: d?.created_at ?? "2026-01-01T12:00:00Z",
        updated_at: "2026-01-01T12:00:00Z",
      };
      sessions = [saved, ...sessions.filter((session) => session.id !== id)];
      if (scenario === "workshop-named-lost" && method === "POST")
        return new Response("lost local save reply");
      return json({ success: true, draft_write_id: key, session: saved });
    }
    return null;
  };
}
