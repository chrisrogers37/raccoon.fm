import { ApiRequestError, ProtocolError, retryDeadline } from "../api/errors.ts";
import { record } from "../api/guards.ts";
import { limits, parseChoices } from "./model.ts";
import type { Answer, Choice, Message } from "./model.ts";

export type Entry = Message & { id: number; choices?: Choice[] };
export type Problem = { text: string; until: number | null };
export type ConversationState = {
  open: boolean;
  entries: Entry[];
  draft: string;
  thinkingSince: number | null;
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
/** What went wrong with the last message, a written one or a choice. */
const sayOf = (state: ConversationState, what: keyof typeof said) => said[what][state.entries.at(-1)?.picked ? 1 : 0];
const fresh: ConversationState = {
  open: false, entries: [], draft: "", thinkingSince: null, problem: null, full: null, unread: false, gone: false,
};

export const tooLong = (draft: string) => draft.trim().length > limits.text;
/** Whether the raccoon listens now. */
export const canAsk = (state: ConversationState, now: number): boolean =>
  state.thinkingSince === null && state.full === null && !state.gone &&
  !(state.problem?.until && now < state.problem.until);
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
      (entry.choices === undefined || parseChoices(entry.choices) !== null))
  )
    return fresh;
  const state = { ...fresh, open: value.open, draft: value.draft, entries: value.entries as Entry[] };
  return value.thinking ? takeBack(state, { text: sayOf(state, "interrupted"), until: null }) : state;
}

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

/** One person's conversation in one tab. It asks only on a call of `send` or `pick`, and never twice. */
export function createConversation({
  key, storage, ask, now = Date.now, lock = async (work) => (await work(), true),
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
  let id = state.entries.at(-1)?.id ?? 0;
  const save = () => {
    try {
      if (state.gone) storage.removeItem(key);
      else
        storage.setItem(key, JSON.stringify({
          v: 1, open: state.open, draft: state.draft, thinking: state.thinkingSince !== null, entries: state.entries,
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
      request?.abort();
      request = null;
      update({ entries: [], thinkingSince: null, problem: null, unread: false });
    },
    send,
    pick,
  };
}
export type Conversation = ReturnType<typeof createConversation>;
