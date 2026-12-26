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

export type Choice = {
  ref: string;
  name: string;
  image_url: string | null;
  spotify_url: string | null;
  detail: string | null;
};
/** A pressed choice shows the playlist's name as its text, and only its reference goes to the server. */
export type Message = { from: "person" | "raccoon"; text: string; picked?: string };
export type Answer = { status: "answered" | "month_full"; text: string; choices: Choice[] | null };

const bytes = new TextEncoder();
const wire = ({ from, text, picked }: Message) => (picked ? { from, picked } : { from, text });
type Wire = ReturnType<typeof wire>;

/** The newest messages that fit into one request. The last one always goes. */
export function wireMessages(conversation: Message[], timeZone: string, here = {}): Wire[] {
  const messages = conversation.filter(({ text, picked }) => picked || text !== "").map(wire).slice(-limits.messages);
  const size = () => bytes.encode(JSON.stringify({ messages, time_zone: timeZone, ...here })).length;
  while (messages.length > 1 && size() > limits.bytes) messages.shift();
  return messages;
}

const words = (value: unknown): value is string => typeof value === "string" && value !== "";
const wordsOrNull = (value: unknown) => (words(value) ? value : null);
/** Spotify wants its link beside a cover, so a cover without one is not shown. */
const spotifyLink = (value: unknown) =>
  words(value) && value.startsWith("https://open.spotify.com/") ? value : null;

/** The offered playlists, or null when they are not in the agreed shape. */
export function parseChoices(options: unknown): Choice[] | null {
  if (!Array.isArray(options) || options.length < 2 || options.length > 10) return null;
  const choices = options.flatMap((option): Choice[] =>
    record(option) && words(option.ref) && words(option.name)
      ? [{
          ref: option.ref,
          name: option.name,
          image_url: wordsOrNull(option.image_url),
          spotify_url: spotifyLink(option.spotify_url),
          detail: wordsOrNull(option.detail),
        }]
      : []);
  return new Set(choices.map(({ ref }) => ref)).size === options.length ? choices : null;
}

const incomplete = () => new ProtocolError("The raccoon's answer is incomplete.", 200);

export function parseAnswer(value: unknown): Answer {
  if (
    !record(value) ||
    (value.status !== "answered" && value.status !== "month_full") ||
    typeof value.text !== "string"
  )
    throw incomplete();
  let choices: Choice[] | null = null;
  if (value.choices) {
    choices = record(value.choices) && value.choices.kind === "playlist" ? parseChoices(value.choices.options) : null;
    if (!choices) throw incomplete();
  }
  if (value.text === "" && !choices) throw incomplete();
  return { status: value.status, text: value.text, choices };
}

/** The playlist whose Workshop is open, so that "this playlist" has a meaning. */
function openPlaylist(path: string) {
  const id = /^\/workshop\/(\w+)$/u.exec(path)?.[1];
  return id ? { here: { playlist_id: id } } : {};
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
  path = "",
): Promise<Answer> {
  const here = openPlaylist(path);
  const json = { messages: wireMessages(conversation, timeZone, here), time_zone: timeZone, ...here };
  return parseAnswer(await post(api, "/api/chat", json, signal));
}
