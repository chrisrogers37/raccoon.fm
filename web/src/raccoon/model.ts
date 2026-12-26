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
/** The address of one of the app's own pages, or null for everything else. */
export function ownPath(path: unknown): string | null {
  if (typeof path !== "string" || !path.startsWith("/")) return null;
  const here = "https://raccoon.invalid", url = new URL(path, here);
  return url.origin === here && isAppPage(url.pathname) ? url.pathname + url.search + url.hash : null;
}

const pageNames: [RegExp, string][] = [
  [/^\/playlist\/[^/]+\/routines\/new\b/u, "Create routine"],
  [/^\/activity\b/u, "Open Activity"], [/^\/routines\b/u, "Open Routines"], [/^\/workshop\b/u, "Open the Workshop"],
  [/^\/library\b/u, "Open the Library"], [/^\/inbox\b/u, "Open the Inbox"], [/^\/settings\b/u, "Open Settings"],
];
/** What a link to one of the app's pages says. */
export const pageName = (path: string) => pageNames.find(([start]) => start.test(path))?.[1] ?? "Open the page";

export type Choice = {
  ref: string;
  name: string;
  image_url: string | null;
  spotify_url: string | null;
  detail: string | null;
};
/** A change as the server prepared it. Nothing of it happens before the person confirms it. */
export type Review = {
  ref: string;
  expires_at: string;
  title: string;
  playlist: Pick<Choice, "name" | "image_url" | "spotify_url"> | null;
  lines: string[];
  /** The words the raccoon made up. They can reach Spotify. */
  wrote: { label: string; text: string }[];
  confirm: string;
  path: string | null;
};
export type Outcome = { status: "started" | "saved" | "cancelled"; text: string; path: string | null };
/** A pressed choice shows the playlist's name as its text, and only its reference goes to the server. */
export type Message = { from: "person" | "raccoon"; text: string; picked?: string };
export type Answer = {
  status: "answered" | "month_full";
  text: string;
  choices: Choice[] | null;
  review: Review | null;
  /** Where on the site the person can do by hand what the raccoon could not make out. */
  path: string | null;
};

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

/** Read out with the choice. A single one is offered when the name found is not quite the one written. */
export const offered = (count: number) =>
  count === 1 ? "Do you mean this playlist?" : `${count} playlists to choose from.`;

/** The offered playlists, or null when they are not in the agreed shape. */
export function parseChoices(options: unknown): Choice[] | null {
  if (!Array.isArray(options) || options.length < 1 || options.length > 10) return null;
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

/** A change to confirm, or null when a part of it is missing: then the person could not see all of it. */
export function parseReview(value: unknown): Review | null {
  if (
    !record(value) || !words(value.ref) || !words(value.title) || !words(value.confirm) ||
    typeof value.expires_at !== "string" || Number.isNaN(Date.parse(value.expires_at)) ||
    !Array.isArray(value.lines) || !value.lines.every(words) || !Array.isArray(value.wrote)
  )
    return null;
  const wrote = value.wrote.flatMap((part) =>
    record(part) && words(part.label) && typeof part.text === "string" ? [{ label: part.label, text: part.text }] : []);
  const { playlist } = value;
  if (wrote.length !== value.wrote.length || (playlist && !(record(playlist) && words(playlist.name)))) return null;
  return {
    ref: value.ref,
    expires_at: value.expires_at,
    title: value.title,
    playlist: record(playlist)
      ? {
          name: playlist.name as string,
          image_url: wordsOrNull(playlist.image_url),
          spotify_url: spotifyLink(playlist.spotify_url),
        }
      : null,
    lines: value.lines,
    wrote,
    confirm: value.confirm,
    path: ownPath(value.path),
  };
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
  const review = value.review ? parseReview(value.review) : null;
  if (value.review ? !review || choices : value.text === "" && !choices) throw incomplete();
  return { status: value.status, text: value.text, choices, review, path: ownPath(value.path) };
}

/** The playlist whose Workshop is open, so that "this playlist" has a meaning. */
function openPlaylist(path: string) {
  const id = /^\/workshop\/(\w+)$/u.exec(path)?.[1];
  return id ? { here: { playlist_id: id } } : {};
}

/** What an empty conversation offers. Each one works on every account, so none names one of its playlists or routines. */
export const suggestions = (path: string): string[] => [
  "here" in openPlaylist(path) ? "Shuffle this one" : "Shuffle a playlist every week",
  "What runs tomorrow?",
  "Did my routines run last night?",
];

/** One request for one press. It costs money or changes something, so nothing here ever tries again. */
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

export async function settleReview(
  api: ApiClient, what: "confirm" | "cancel", ref: string, signal: AbortSignal,
): Promise<Outcome> {
  const value = await post(api, `/api/chat/${what}`, { ref }, signal);
  if (
    !record(value) || typeof value.text !== "string" ||
    (value.status !== "started" && value.status !== "saved" && value.status !== "cancelled")
  )
    throw incomplete();
  return { status: value.status, text: value.text, path: ownPath(value.path) };
}
