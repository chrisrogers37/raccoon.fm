import signedIn from "../../fixtures/valid/session-signed-in.json" with { type: "json" };

export const raccoonScenarios = ["raccoon"] as const;
const json = (body: unknown, status = 200, headers: HeadersInit = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
const failure = (status: number, error_code: string, message: string, headers: HeadersInit = {}) =>
  json({ success: false, error_code, message, category: "error", retryable: status !== 404 }, status, headers);

/** Invented answers. A message that is one of the words below gets that outcome, any other one a sentence. */
export function createRaccoonFixtures(scenario: string) {
  if (!(raccoonScenarios as readonly string[]).includes(scenario)) return () => null;
  return async (path: string, method: string, init?: RequestInit): Promise<Response | null> => {
    if (path === "/api/session" && method === "GET")
      return json({ ...signedIn, features: { mcp_url: null, chat: true } });
    if (path !== "/api/chat" || method !== "POST") return null;
    const { messages } = JSON.parse(String(init?.body)) as { messages: { text: string }[] };
    const { text } = messages.at(-1)!;
    await new Promise((resolve) => setTimeout(resolve, text === "slow" ? 40_000 : 600));
    init?.signal?.throwIfAborted();
    if (text === "nothing") return failure(503, "chat_unavailable", "The raccoon has no answer right now.");
    if (text === "busy")
      return failure(429, "rate_limited", "That was a lot at once. Try again in 10 seconds.", { "Retry-After": "10" });
    if (text === "off") return failure(404, "not_found", "Not found.");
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
