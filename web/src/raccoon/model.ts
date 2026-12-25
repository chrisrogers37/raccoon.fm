import type { ApiClient } from "../api/client.ts";
import { ProtocolError } from "../api/errors.ts";
import { record } from "../api/guards.ts";

/** What the server takes. It counts characters, so JavaScript's length never lets more through. */
export const limits = { text: 1_000, messages: 20, bytes: 32_000 };
/** The server ends a turn after 60 seconds. */
const patience = 75_000;

const pages = ["/library", "/inbox", "/workshop", "/playlist", "/routines", "/activity", "/settings"];
/** The app's own pages. The question whether an agent may connect stays alone on its page. */
export const isAppPage = (path: string) =>
  pages.some((page) => path === page || path.startsWith(`${page}/`)) &&
  !path.startsWith("/settings/agent-connections/authorize");

export type Message = { from: "person" | "raccoon"; text: string };
export type Answer = { status: "answered" | "month_full"; text: string };

const bytes = new TextEncoder();

/** The newest messages that fit into one request. The last one always goes. */
export function wireMessages(conversation: Message[], timeZone: string): Message[] {
  const messages = conversation
    .filter(({ text }) => text !== "")
    .map(({ from, text }) => ({ from, text }))
    .slice(-limits.messages);
  const size = () => bytes.encode(JSON.stringify({ messages, time_zone: timeZone })).length;
  while (messages.length > 1 && size() > limits.bytes) messages.shift();
  return messages;
}

const incomplete = () => new ProtocolError("The raccoon's answer is incomplete.", 200);

export function parseAnswer(value: unknown): Answer {
  if (
    !record(value) ||
    (value.status !== "answered" && value.status !== "month_full") ||
    typeof value.text !== "string" ||
    value.text === ""
  )
    throw incomplete();
  return { status: value.status, text: value.text };
}

/** One request for one press. It costs money, so nothing here ever tries again. */
async function post(api: ApiClient, path: string, json: unknown, signal: AbortSignal): Promise<unknown> {
  // Ends with the conversation or after the patience. AbortSignal.any would do both, but not in Safari before 17.4.
  const request = new AbortController(), end = () => request.abort();
  const timer = setTimeout(end, patience);
  signal.addEventListener("abort", end);
  if (signal.aborted) end();
  try {
    const result = await api.request<unknown>(path, {
      method: "POST", json, signal: request.signal,
    });
    if (result.status !== "completed") throw incomplete();
    return result.data;
  } finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", end);
  }
}

export async function askRaccoon(
  api: ApiClient,
  conversation: Message[],
  signal: AbortSignal,
  timeZone: string,
): Promise<Answer> {
  const json = { messages: wireMessages(conversation, timeZone), time_zone: timeZone };
  return parseAnswer(await post(api, "/api/chat", json, signal));
}
