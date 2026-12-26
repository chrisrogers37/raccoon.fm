import signedIn from "../../fixtures/valid/session-signed-in.json" with { type: "json" };

export const raccoonScenarios = ["raccoon"] as const;
const json = (body: unknown, status = 200, headers: HeadersInit = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
const failure = (status: number, error_code: string, message: string, headers: HeadersInit = {}) =>
  json({ success: false, error_code, message, category: "error", retryable: status !== 404 }, status, headers);

const cover = "data:image/svg+xml," + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2 2"><path fill="#7a5cff" d="M0 0h2v2H0z"/><path fill="#cba3ff" d="M0 2 2 0v2z"/></svg>',
);

/** Invented answers. A message that is one of the words below gets that outcome, any other one a sentence. */
export function createRaccoonFixtures(scenario: string) {
  if (!(raccoonScenarios as readonly string[]).includes(scenario)) return () => null;
  let allowed = true;
  return async (path: string, method: string, init?: RequestInit): Promise<Response | null> => {
    if (path === "/api/chat/access") {
      if (method === "POST") ({ allowed } = JSON.parse(String(init?.body)) as { allowed: boolean });
      return json({ success: true, allowed, last_used_at: "2026-12-25T20:40:00+00:00" });
    }
    if (path === "/api/session" && method === "GET")
      return json({ ...signedIn, features: { mcp_url: null, chat: true } });
    if (path !== "/api/chat" || method !== "POST") return null;
    const { messages } = JSON.parse(String(init?.body)) as { messages: { text?: string; picked?: string }[] };
    const { text, picked } = messages.at(-1)!;
    await new Promise((resolve) => setTimeout(resolve, text === "slow" ? 40_000 : 600));
    init?.signal?.throwIfAborted();
    if (text === "nothing") return failure(503, "chat_unavailable", "The raccoon has no answer right now.");
    if (text === "busy")
      return failure(429, "rate_limited", "That was a lot at once. Try again in 10 seconds.", { "Retry-After": "10" });
    if (text === "off") return failure(404, "not_found", "Not found.");
    if (text === "choose")
      return json({
        success: true, status: "answered", text: "There are three of those. Which one?", review: null,
        choices: {
          kind: "playlist",
          options: [
            { ref: "one", name: "Running", detail: "42 songs" },
            { ref: "two", name: "Running, slowly, with a name that is much longer than the others", detail: "7 songs" },
            { ref: "three", name: "Running (old)", detail: null },
          ].map((option, index) => ({
            ...option,
            image_url: index ? null : cover,
            spotify_url: index === 2 ? null : "https://open.spotify.com/playlist/fixture",
          })),
        },
      });
    if (picked)
      return json({
        success: true, status: "answered", choices: null, review: null,
        text: "That one has a routine every Friday at 7:00 AM. The last run was fine.",
      });
    if (text === "markup")
      return json({
        success: true, status: "answered", choices: null, review: null,
        text: '<img src="/images/mark.svg"> <a href="https://example.com">Click</a> **bold**',
      });
    if (text === "month")
      return json({ success: true, status: "month_full", text: "I have talked enough for this month. See you on the 1st." });
    return json({
      success: true, status: "answered", choices: null, review: null,
      text: "Collect looks at the playlists and searches you chose as sources and brings new songs from them " +
        "into your Inbox.\n\nNothing changes in your playlist until you add them.",
    });
  };
}
