import { useEffect, useId, useLayoutEffect, useReducer, useRef, useState, useSyncExternalStore } from "react";
import type { FormEvent, RefObject } from "react";
import { useLocation } from "react-router";
import { useAnnouncer } from "../a11y/Announcer";
import { restoreFocus } from "../a11y/focus";
import type { SessionContext } from "../api/contracts";
import { clearRaccoon, onRaccoonCleared, raccoonKey } from "../auth/browser-storage";
import { useServices, useSession } from "../auth/SessionProvider";
import { Button } from "../components/ui/controls";
import { canAsk, canSend, canSettle, createConversation, tooLong, tooOld } from "./conversation";
import type { Conversation, ConversationState } from "./conversation";
import { Choices } from "./Choices";
import { askRaccoon, isAppPage, limits, offered, settleReview } from "./model";
import { coversPage, useCoveredPage, useFreePlace } from "./place";
import { RaccoonFace } from "./RaccoonFace";
import { PageLink, ReviewCard } from "./ReviewCard";
import "../components/raccoon/raccoon.css";

/** What it can do today. It changes with what the server can. */
const abilities =
  "I can explain raccoon.fm, look up your routines and runs, and prepare a shuffle, unless you turned that off in Settings. Nothing changes until you press the button.";
const examples = [
  "What does Collect do?",
  "How do I keep a song in its place?",
  "Can a routine run every Friday?",
];

const keyOf = (session: SessionContext) =>
  session.signed_in && session.features?.chat === true ? raccoonKey(session.user.id, session.workspace.id) : null;

/** The raccoon in the corner, once the session says that this person can talk to it. */
export function Raccoon() {
  const snapshot = useSession();
  const { pathname } = useLocation();
  const session = snapshot.status === "ready" ? snapshot.session : null;
  // While the session is read again, the conversation waits out of sight.
  const [key, setKey] = useState<string | null>(null);
  const current = session ? keyOf(session) : key;
  if (current !== key) setKey(current);
  useEffect(() => {
    if (session) clearRaccoon(current ?? undefined);
  }, [session, current]);
  return current && <Companion key={current} owner={current} hidden={!session || !isAppPage(pathname)} />;
}

function Companion({ owner, hidden }: { owner: string; hidden: boolean }) {
  const { api } = useServices();
  const { pathname } = useLocation();
  const path = useRef(pathname);
  useEffect(() => {
    path.current = pathname;
  }, [pathname]);
  const [conversation] = useState(() => createConversation({
    key: owner,
    // Reached only when it is used: a browser that blocks storage refuses the name itself.
    storage: {
      getItem: (name) => window.sessionStorage.getItem(name),
      setItem: (name, value) => window.sessionStorage.setItem(name, value),
      removeItem: (name) => window.sessionStorage.removeItem(name),
    },
    ask: (messages, signal) =>
      askRaccoon(api, messages, signal, Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC", path.current),
    settle: (what, ref, signal) => settleReview(api, what, ref, signal),
    ...(navigator.locks
      ? {
          lock: (work: () => Promise<void>) =>
            navigator.locks.request("raccoon.chat", { ifAvailable: true }, async (lock) => {
              if (lock) await work();
              return lock !== null;
            }),
        }
      : {}),
  }));
  const state = useSyncExternalStore(conversation.subscribe, conversation.getSnapshot);
  useEffect(() => {
    conversation.start();
    const forget = onRaccoonCleared(conversation.stop);
    return () => {
      forget();
      conversation.stop();
    };
  }, [conversation]);
  const place = useRef<HTMLDivElement>(null), opener = useRef<HTMLButtonElement>(null), pressed = useRef(false);
  useFreePlace(place, opener, hidden);
  useCoveredPage(state.open && !hidden && !state.gone);
  useAnnouncements(state);
  if (state.gone) return null;
  const minimize = () => {
    conversation.show(false);
    restoreFocus(opener.current, null);
  };
  return (
    <div className="sh-raccoon" ref={place} hidden={hidden} data-open={state.open || undefined}>
      {state.open && <Card conversation={conversation} state={state} minimize={minimize} pressed={pressed} />}
      <button
        type="button"
        className="sh-raccoon-button"
        ref={opener}
        aria-expanded={state.open}
        aria-label={state.open ? "Make the raccoon small" : state.unread ? "Ask the raccoon, something new" : "Ask the raccoon"}
        onClick={(event) => {
          // The second half of a double click would close it again.
          if (event.detail > 1) return;
          if (state.open) return minimize();
          pressed.current = true;
          conversation.show(true);
        }}
      >
        <RaccoonFace size={40} />
        {state.unread && <span className="sh-raccoon-new" aria-hidden="true" />}
      </button>
    </div>
  );
}

/** Each thing the raccoon says is read out once, when it comes. The conversation itself is not a live region. */
function useAnnouncements({ open, entries, thinkingSince, problem, full, gone }: ConversationState) {
  const announce = useAnnouncer();
  const scope = useId();
  const heard = useRef(entries.at(-1)?.id ?? 0);
  const last = entries.at(-1);
  useEffect(() => {
    if (last?.from === "raccoon" && last.id > heard.current)
      announce(
        open
          ? [
              last.text,
              last.choices && offered(last.choices.length),
              last.review && `Please check: ${last.review.title}.`,
            ].filter(Boolean).join(" ")
          : "The raccoon has answered.",
        `${scope}-${last.id}`,
      );
    if (last) heard.current = last.id;
  }, [announce, scope, last, open]);
  useEffect(() => {
    if (thinkingSince !== null) announce("The raccoon is thinking.", `${scope}-thinking-${thinkingSince}`);
  }, [announce, scope, thinkingSince]);
  const trouble = full ?? problem?.text;
  const count = useRef(0);
  useEffect(() => {
    if (trouble) announce(trouble, `${scope}-problem-${++count.current}`, "assertive");
  }, [announce, scope, trouble, problem]);
  useEffect(() => {
    if (!gone) return;
    announce("The raccoon is not available right now.", `${scope}-gone`, "assertive");
    if (document.activeElement === document.body) document.getElementById("main-content")?.focus({ preventScroll: true });
  }, [announce, scope, gone]);
}

function Card({ conversation, state, minimize, pressed }: {
  conversation: Conversation; state: ConversationState; minimize: () => void; pressed: RefObject<boolean>;
}) {
  const id = useId();
  const { entries, thinkingSince, settling, problem, full } = state;
  const opened = useRef(0), heading = useRef<HTMLHeadingElement>(null), box = useRef<HTMLTextAreaElement>(null),
    log = useRef<HTMLDivElement>(null);
  const newestReview = entries.findLast((entry) => entry.review);
  const now = useNow(problem?.until, newestReview && Date.parse(newestReview.review!.expires_at));
  const thinking = thinkingSince !== null;
  // A wait that is over needs no words any more.
  const trouble = full ?? (problem?.until && now >= problem.until ? null : problem?.text);
  // On a phone the box would bring up the keyboard, which covers half of the card.
  const byTouch = () => matchMedia("(pointer: coarse)").matches;
  const takeFocus = () => (byTouch() ? heading : box).current?.focus({ preventScroll: true });
  // Opened with a press, the card takes the focus. Open since the last page, it leaves it where it is.
  useEffect(() => {
    if (pressed.current) takeFocus();
    pressed.current = false;
    opened.current = Date.now();
  }, [pressed]);
  // On a phone Send and the choices can appear under the finger that opens the card.
  const secondTap = () => Date.now() - opened.current < 500;
  useLayoutEffect(() => {
    // The newest message begins at the top of the conversation if it is longer than that.
    const newest = log.current?.querySelector<HTMLElement>("[data-newest]");
    if (log.current && newest)
      log.current.scrollTop += newest.getBoundingClientRect().top - log.current.getBoundingClientRect().top;
  }, [entries, thinking]);
  // On a phone the card would cover the page that the link opens.
  const leave = (samePage: boolean) => {
    if (!coversPage()) return;
    if (samePage) minimize();
    else conversation.show(false);
  };
  return (
    <section
      className="sh-raccoon-card"
      role="dialog"
      aria-labelledby={`${id}-title`}
      onKeyDown={(event) => {
        if (event.key !== "Escape" || event.defaultPrevented) return;
        event.preventDefault();
        minimize();
      }}
    >
      <header className="sh-raccoon-header">
        <h2 id={`${id}-title`} className="sh-heading" ref={heading} tabIndex={-1}>The raccoon</h2>
        <Button variant="secondary" onClick={minimize}>Make small</Button>
        {(entries.length > 0 || thinking) && (
          <Button
            variant="secondary"
            aria-disabled={settling !== null}
            onClick={() => {
              conversation.startOver();
              takeFocus();
            }}
          >
            Start over
          </Button>
        )}
      </header>
      <div className="sh-raccoon-log" ref={log} role="group" aria-label="Conversation" tabIndex={0}>
        {entries.length === 0 && (
          <div className="sh-raccoon-hello">
            <div className="sh-raccoon-stage"><RaccoonFace size={96} /></div>
            <p>Hi, I’m the raccoon. Ask me anything about raccoon.fm.</p>
            <p className="sh-field-help">{abilities}</p>
            <ul>
              {examples.map((example) => (
                <li key={example}>
                  <button
                    type="button"
                    className="sh-raccoon-example"
                    disabled={full !== null}
                    onClick={() => {
                      conversation.setDraft(example);
                      if (!byTouch()) box.current?.focus();
                    }}
                  >
                    {example}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
        <ol>
          {entries.map((entry, index) => (
            <li
              key={entry.id}
              className={`sh-raccoon-${entry.from}`}
              data-newest={index === entries.length - 1 && !thinking ? "" : undefined}
            >
              <span className="sr-only">{entry.from === "person" ? "You: " : "The raccoon: "}</span>
              {entry.text && <p>{entry.text}</p>}
              {entry.choices && index === entries.length - 1 && (
                <Choices
                  choices={entry.choices}
                  off={!canAsk(state, now)}
                  pick={(ref) => {
                    if (secondTap()) return;
                    // The buttons go with the press, so the focus moves first.
                    takeFocus();
                    void conversation.pick(ref);
                  }}
                />
              )}
              {entry.review && (
                <ReviewCard
                  review={entry.review}
                  closed={entry.closed}
                  replaced={entry !== newestReview}
                  old={tooOld(entry.review, now)}
                  busy={settling === entry.id}
                  since={entries.length}
                  off={!canSettle(state, entry.id, now)}
                  settle={(what) => {
                    takeFocus();
                    void conversation.settle(entry.id, what);
                  }}
                  leave={leave}
                />
              )}
              {entry.path && <PageLink path={entry.path} leave={leave} />}
            </li>
          ))}
          {thinking && <li className="sh-raccoon-raccoon" data-newest=""><Thinking since={thinkingSince} /></li>}
        </ol>
      </div>
      <form
        className="sh-raccoon-form"
        onSubmit={(event: FormEvent) => {
          event.preventDefault();
          if (!secondTap()) void conversation.send();
        }}
      >
        {trouble && <p className="sh-raccoon-problem">{trouble}</p>}
        <label className="sr-only" htmlFor={`${id}-box`}>Your message to the raccoon</label>
        <textarea
          id={`${id}-box`}
          className="sh-input"
          ref={box}
          rows={2}
          value={state.draft}
          placeholder="Say what you want"
          enterKeyHint="send"
          readOnly={full !== null}
          aria-describedby={`${id}-note`}
          aria-invalid={tooLong(state.draft) || undefined}
          onChange={(event) => conversation.setDraft(event.currentTarget.value)}
          onKeyDown={(event) => {
            // Safari ends an input method's composition before this Enter, and marks it with 229.
            if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || event.keyCode === 229) return;
            event.preventDefault();
            if (!event.repeat) void conversation.send();
          }}
        />
        <div className="sh-raccoon-send">
          <p id={`${id}-note`} className="sh-field-help">
            {tooLong(state.draft)
              ? `${state.draft.trim().length.toLocaleString("en-US")} of ${limits.text.toLocaleString("en-US")} characters. Please make it shorter.`
              : "Your messages go to an AI model, and it can be wrong."}
          </p>
          <Button type="submit" aria-disabled={!canSend(state, now)}>Send</Button>
        </div>
      </form>
    </section>
  );
}

function Thinking({ since }: { since: number }) {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const read = () => setSeconds((Date.now() - since) / 1000);
    read();
    const timer = setInterval(read, 1000);
    return () => clearInterval(timer);
  }, [since]);
  return (
    <p className="sh-raccoon-thinking">
      {seconds < 10 ? "Thinking" : seconds < 30 ? "Still thinking" : "Still thinking. This can take a minute"}
      <span className="sh-raccoon-dots" aria-hidden="true"><i /><i /><i /></span>
    </p>
  );
}

/** The time, read again at each of these moments. */
function useNow(...moments: (number | null | undefined)[]) {
  const [reads, read] = useReducer((count: number) => count + 1, 0);
  const key = moments.join();
  useEffect(() => {
    const now = Date.now(), next = Math.min(...key.split(",").map(Number).filter((moment) => moment > now));
    if (next === Infinity) return;
    const timer = setTimeout(read, next - now + 1);
    return () => clearTimeout(timer);
  }, [key, reads]);
  return Date.now();
}
