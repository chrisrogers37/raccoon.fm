import { ApiRequestError, ProtocolError, retryDeadline } from "../api/errors.ts";
import { record } from "../api/guards.ts";
import { limits, ownPath, parseChoices, parseReview } from "./model.ts";
import type { Answer, Choice, Message, Outcome, Review } from "./model.ts";

/** How a review ended. `over`: refused, or nobody knows, so its button stays off. `reloaded`: open when the page left. */
export type Closed = Outcome["status"] | "over" | "reloaded";
export type Entry = Message & {
  id: number;
  choices?: Choice[];
  review?: Review;
  closed?: Closed;
  /** One of the app's own pages, where the person can see more. */
  path?: string;
};
export type Problem = { text: string; until: number | null };
export type ConversationState = {
  open: boolean;
  entries: Entry[];
  draft: string;
  thinkingSince: number | null;
  /** The review whose confirm or cancel is on its way. */
  settling: number | null;
  problem: Problem | null;
  /** What the raccoon said when a cap was reached. The box stays closed until the page is loaded again. */
  full: string | null;
  /** Something came while the raccoon was small. */
  unread: boolean;
  /** Switched off, or not for this person. */
  gone: boolean;
};
export type ConversationOptions = {
  key: string;
  storage: Pick<Storage, "getItem" | "setItem" | "removeItem">;
  ask: (messages: Message[], signal: AbortSignal) => Promise<Answer>;
  settle: (what: "confirm" | "cancel", ref: string, signal: AbortSignal) => Promise<Outcome>;
  now?: () => number;
  /** Runs the work alone in this browser, or answers false without running it. */
  lock?: (work: () => Promise<void>) => Promise<boolean>;
};

const said = {
  noAnswer: ["No answer came. Your message is back in the box, so you can send it again.",
    "No answer came. You can choose again."],
  unreadable: ["An answer came, but the page can’t show it. Your message is back in the box.",
    "An answer came, but the page can’t show it. You can choose again."],
  interrupted: ["The page was loaded again before an answer came. Your message is back in the box.",
    "The page was loaded again before an answer came. You can choose again."],
  otherTab: ["The raccoon is busy in another tab. Send this when it is done there.",
    "The raccoon is busy in another tab. You can choose again when it is done there."],
} as const;
const unclear = "I can’t tell whether that went through. Look in Activity before you ask again.";
const leftAlone = "Okay, I left it alone.";
/** What went wrong with the last message, a written one or a choice. */
const sayOf = (state: ConversationState, what: keyof typeof said) => said[what][state.entries.at(-1)?.picked ? 1 : 0];
const fresh: ConversationState = {
  open: false, entries: [], draft: "", thinkingSince: null, settling: null, problem: null, full: null, unread: false, gone: false,
};

export const tooLong = (draft: string) => draft.trim().length > limits.text;
/** Nothing is on its way, and no wait is open. */
const free = (state: ConversationState, now: number) =>
  state.thinkingSince === null && state.settling === null && !state.gone &&
  !(state.problem?.until && now < state.problem.until);
/** Whether the raccoon listens now. */
export const canAsk = (state: ConversationState, now: number): boolean => free(state, now) && state.full === null;
export const tooOld = (review: Review, now: number) => now >= Date.parse(review.expires_at);
/** Whether a press can confirm this review now: only the newest one, while it is open and fresh. */
export function canSettle(state: ConversationState, id: number, now: number): boolean {
  const newest = state.entries.findLast((entry) => entry.review);
  return newest?.id === id && !newest.closed && !tooOld(newest.review!, now) && free(state, now);
}
/** Whether a press sends the text in the box. The box takes more than the server does. */
export const canSend = (state: ConversationState, now: number): boolean =>
  canAsk(state, now) && state.draft.trim() !== "" && !tooLong(state.draft);

function restore(stored: string | null): ConversationState {
  let value: unknown;
  try {
    value = JSON.parse(stored ?? "null");
  } catch {
    return fresh;
  }
  if (
    !record(value) || value.v !== 1 || typeof value.open !== "boolean" || typeof value.draft !== "string" ||
    typeof value.thinking !== "boolean" || !Array.isArray(value.entries) ||
    !value.entries.every((entry) => record(entry) && typeof entry.id === "number" &&
      (entry.from === "person" || entry.from === "raccoon") && typeof entry.text === "string" &&
      (entry.picked === undefined || typeof entry.picked === "string") &&
      (entry.choices === undefined || parseChoices(entry.choices) !== null) &&
      (entry.review === undefined || parseReview(entry.review) !== null) &&
      (entry.path === undefined || ownPath(entry.path) !== null))
  )
    return fresh;
  // No button that changes something comes out of the tab's memory.
  const entries = (value.entries as Entry[]).map((entry): Entry =>
    entry.review && !entry.closed ? { ...entry, closed: "reloaded" } : entry);
  const state = { ...fresh, open: value.open, draft: value.draft, entries };
  if (typeof value.settling === "number")
    return {
      ...state,
      entries: close(
        state.entries, value.settling, "over", { text: unclear, path: "/activity" }, lastId(state.entries) + 1,
      ),
    };
  return value.thinking ? takeBack(state, { text: sayOf(state, "interrupted"), until: null }) : state;
}

const lastId = (entries: Entry[]) => entries.at(-1)?.id ?? 0;

/** Ends a review for good, and says how in the raccoon's words. */
const close = (
  entries: Entry[], id: number, closed: Closed, { text, path }: { text: string; path: string | null }, next: number,
): Entry[] => [
  ...entries.map((entry) => (entry.id === id ? { ...entry, closed } : entry)),
  { id: next, from: "raccoon", text, ...(path ? { path } : {}) },
];

/** The unanswered message leaves the conversation. A written one stands in the box again. */
function takeBack(state: ConversationState, problem: Problem | null): ConversationState {
  const last = state.entries.at(-1);
  return {
    ...state,
    thinkingSince: null,
    problem,
    ...(last?.from === "person"
      ? {
          entries: state.entries.slice(0, -1),
          draft: last.picked ? state.draft : [last.text, state.draft].filter(Boolean).join("\n"),
        }
      : {}),
  };
}

/** One person's conversation in one tab. It asks only on a call of `send`, `pick` or `settle`, and never twice. */
export function createConversation({
  key, storage, ask, settle: end, now = Date.now, lock = async (work) => (await work(), true),
}: ConversationOptions) {
  let state = fresh;
  let running = false;
  let request: AbortController | null = null;
  const listeners = new Set<() => void>();
  try {
    state = restore(storage.getItem(key));
  } catch {
    // Without storage the conversation lasts as long as the page.
  }
  // Goes on after "Start over": the page reads each number out once.
  let id = lastId(state.entries);
  const save = () => {
    try {
      if (state.gone) storage.removeItem(key);
      else
        storage.setItem(key, JSON.stringify({
          v: 1, open: state.open, draft: state.draft, thinking: state.thinkingSince !== null,
          settling: state.settling, entries: state.entries,
        }));
    } catch {
      // As above.
    }
  };
  const update = (change: Partial<ConversationState>) => {
    if (!running) return;
    state = { ...state, ...change };
    save();
    listeners.forEach((listener) => listener());
  };
  const giveBack = (problem: Problem | null, full: string | null = null) =>
    update({ ...takeBack(state, problem), full, unread: !state.open });
  async function turn(message: Omit<Message, "from">, draft: string) {
    const mine = (request = new AbortController());
    update({
      entries: [...state.entries, { id: ++id, from: "person", ...message }], draft, thinkingSince: now(), problem: null,
    });
    const current = () => running && request === mine;
    try {
      const alone = await lock(async () => {
        const answer = await ask(state.entries, mine.signal);
        if (!current()) return;
        if (answer.status === "month_full") giveBack(null, answer.text);
        else
          update({
            entries: [...state.entries, {
              id: ++id,
              from: "raccoon",
              text: answer.text,
              ...(answer.choices ? { choices: answer.choices } : {}),
              ...(answer.review ? { review: answer.review } : {}),
              ...(answer.path ? { path: answer.path } : {}),
            }],
            thinkingSince: null,
            unread: !state.open,
          });
      });
      if (!alone && current()) giveBack({ text: sayOf(state, "otherTab"), until: null });
    } catch (error) {
      if (!current()) return;
      if (error instanceof ApiRequestError && error.status === 404) update({ ...fresh, gone: true });
      else
        giveBack({
          text: error instanceof ApiRequestError ? error.message
            : sayOf(state, error instanceof ProtocolError && error.status === 200 ? "unreadable" : "noAnswer"),
          until: retryDeadline(error, now()),
        });
    }
  }
  const send = async () => {
    if (running && canSend(state, now())) await turn({ text: state.draft.trim() }, "");
  };
  /** A press on one of the newest answer's choices. */
  const pick = async (ref: string) => {
    const choice = state.entries.at(-1)?.choices?.find((option) => option.ref === ref);
    if (choice && running && canAsk(state, now())) await turn({ text: choice.name, picked: ref }, state.draft);
  };
  /** The person's press on a review's own button. The change happens at most once, so an unclear end closes it too. */
  const settle = async (which: number, what: "confirm" | "cancel") => {
    const review = state.entries.find((entry) => entry.id === which)?.review;
    if (!review || !running || !canSettle(state, which, now())) return;
    const mine = (request = new AbortController());
    update({ settling: which, problem: null });
    const finish = (closed: Closed, said: { text: string; path: string | null }) => {
      if (running && request === mine)
        update({ settling: null, entries: close(state.entries, which, closed, said, ++id), unread: !state.open });
    };
    try {
      const outcome = await end(what, review.ref, mine.signal);
      finish(outcome.status, outcome);
    } catch (error) {
      if (!running || request !== mine) return;
      const status = error instanceof ApiRequestError ? error.status : null;
      if (status === 404) update({ ...fresh, gone: true });
      else if (status === 429)
        update({
          settling: null, problem: { text: (error as Error).message, until: retryDeadline(error, now()) }, unread: !state.open,
        });
      // Without an answer to a cancel nothing confirms the review any more either.
      else if (status === null && what === "cancel") finish("cancelled", { text: leftAlone, path: null });
      else if (status === null) finish("over", { text: unclear, path: "/activity" });
      else finish("over", { text: (error as Error).message, path: status >= 500 ? "/activity" : null });
    }
  };
  return {
    getSnapshot: () => state,
    subscribe: (listener: () => void) => {
      listeners.add(listener);
      return () => void listeners.delete(listener);
    },
    start: () => {
      running = true;
    },
    /** Nothing is shown, sent or written after this. */
    stop: () => {
      running = false;
      request?.abort();
      request = null;
    },
    setDraft: (draft: string) =>
      update({ draft, problem: state.problem?.until && now() < state.problem.until ? state.problem : null }),
    show: (open: boolean) => update({ open, unread: open ? false : state.unread }),
    startOver: () => {
      // The outcome of a change must not get lost.
      if (state.settling !== null) return;
      request?.abort();
      request = null;
      update({ entries: [], thinkingSince: null, problem: null, unread: false });
    },
    send,
    pick,
    settle,
  };
}
export type Conversation = ReturnType<typeof createConversation>;
