import test from "node:test";
import assert from "node:assert/strict";
import { createApiClient } from "../src/api/client.ts";
import { ApiRequestError, NetworkError, ProtocolError, RateLimitError } from "../src/api/errors.ts";
import { createConversation, tooLong } from "../src/raccoon/conversation.ts";
import { askRaccoon, isAppPage, parseAnswer, wireMessages } from "../src/raccoon/model.ts";
import { liftOver } from "../src/raccoon/place.ts";
import { clearRaccoon, onRaccoonCleared, raccoonKey } from "../src/auth/browser-storage.ts";

const person = (text) => ({ from: "person", text });
const raccoon = (text) => ({ from: "raccoon", text });
const words = (conversation) => conversation.getSnapshot().entries.map(({ from, text }) => ({ from, text }));

/** Like the browser's storage: the keys are the object's own. */
const memory = (initial = {}) => Object.defineProperties({ ...initial }, {
  getItem: { value(key) { return Object.hasOwn(this, key) ? this[key] : null; } },
  setItem: { value(key, value) { this[key] = value; } },
  removeItem: { value(key) { delete this[key]; } },
});
const keysOf = (storage) => Object.keys(storage);
function setup({ storage = memory(), reply, now = () => 1_000, lock } = {}) {
  const asked = [], waiting = [];
  const conversation = createConversation({
    key: raccoonKey("me", 1), storage, now, ...(lock ? { lock } : {}),
    ask: (messages, signal) => {
      asked.push(messages.map(({ from, text }) => ({ from, text })));
      if (reply) return Promise.resolve().then(() => reply(messages, asked.length));
      return new Promise((resolve, reject) => {
        waiting.push({ resolve: (text) => resolve({ status: "answered", text }), reject, signal });
      });
    },
  });
  conversation.start();
  return { conversation, asked, waiting, storage };
}
const say = (conversation, text) => {
  conversation.setDraft(text);
  return conversation.send();
};
const refused = (status, error_code, message, wait = null) => {
  const error = { success: false, error_code, message, category: "error", retryable: true };
  return status === 429 ? new RateLimitError(error, wait) : new ApiRequestError(status, error, wait);
};

test("a message goes out once and its answer joins the conversation", async () => {
  const { conversation, asked, waiting } = setup();
  const sent = say(conversation, "  What does Collect do?\n");
  assert.deepEqual(words(conversation), [person("What does Collect do?")]);
  assert.equal(conversation.getSnapshot().draft, "");
  assert.equal(conversation.getSnapshot().thinkingSince, 1_000);
  waiting[0].resolve("It gathers songs.");
  await sent;
  assert.deepEqual(asked, [[person("What does Collect do?")]]);
  assert.deepEqual(words(conversation), [person("What does Collect do?"), raccoon("It gathers songs.")]);
  assert.equal(conversation.getSnapshot().thinkingSince, null);
});

test("a second press while the raccoon thinks sends nothing", async () => {
  const { conversation, asked, waiting } = setup();
  const first = say(conversation, "One");
  await conversation.send();
  await say(conversation, "Two");
  assert.equal(asked.length, 1);
  waiting[0].resolve("Yes.");
  await first;
  assert.equal(asked.length, 1);
  assert.deepEqual(words(conversation), [person("One"), raccoon("Yes.")]);
});

test("nothing is sent that the server would refuse", async () => {
  const { conversation, asked } = setup();
  for (const text of ["", "   \n", "x".repeat(1001)]) await say(conversation, text);
  assert.equal(asked.length, 0);
  assert.equal(conversation.getSnapshot().draft.length, 1001);
  assert.deepEqual([tooLong("x".repeat(1000)), tooLong("x".repeat(1001))], [false, true]);
});

test("after each failure the text is back in the box and nothing goes out again by itself", async () => {
  const failures = [
    [refused(503, "chat_unavailable", "The raccoon has no answer right now."), "The raccoon has no answer right now."],
    [refused(400, "invalid_input", "That message is too long."), "That message is too long."],
    [new NetworkError("POST", new TypeError("offline")), /No answer came/],
    [new Error("unexpected"), /No answer came/],
    // The message was answered, and paid for: the page must not say otherwise.
    [new ProtocolError("incomplete", 200), /An answer came, but/],
  ];
  for (const [failure, expected] of failures) {
    const { conversation, asked } = setup({ reply: () => { throw failure; } });
    await say(conversation, "Hello");
    const state = conversation.getSnapshot();
    assert.deepEqual([state.draft, state.entries, state.thinkingSince, asked.length], ["Hello", [], null, 1]);
    assert.equal(state.unread, true);
    if (typeof expected === "string") assert.equal(state.problem.text, expected);
    else assert.match(state.problem.text, expected);
    conversation.setDraft("Hello!");
    assert.equal(conversation.getSnapshot().problem, null);
  }
});

test("too many at once waits for the time the server names, then a press sends", async () => {
  let now = 5_000;
  const { conversation, asked } = setup({
    now: () => now,
    reply: (_, call) => {
      if (call === 1) throw refused(429, "rate_limited", "One moment, please.", 30_000);
      return { status: "answered", text: "Here I am." };
    },
  });
  await say(conversation, "Hello");
  assert.deepEqual(conversation.getSnapshot().problem, { text: "One moment, please.", until: 35_000 });
  await conversation.send();
  assert.equal(asked.length, 1);
  // Typing does not shorten the wait.
  conversation.setDraft("Hello there");
  await conversation.send();
  assert.equal(asked.length, 1);
  now = 35_000;
  await conversation.send();
  assert.equal(asked.length, 2);
  assert.deepEqual(words(conversation), [person("Hello there"), raccoon("Here I am.")]);
});

test("a full month closes the box until the page is loaded again", async () => {
  const reply = () => ({ status: "month_full", text: "This month is used up." });
  const { conversation, asked, storage } = setup({ reply });
  await say(conversation, "Hello");
  const state = conversation.getSnapshot();
  assert.deepEqual([state.full, state.draft, state.entries], ["This month is used up.", "Hello", []]);
  await conversation.send();
  assert.equal(asked.length, 1);
  const again = setup({ storage }).conversation.getSnapshot();
  assert.deepEqual([again.full, again.draft], [null, "Hello"]);
});

test("a raccoon that was switched off goes and leaves nothing behind", async () => {
  const { conversation, storage } = setup({ reply: () => { throw refused(404, "not_found", "Not found."); } });
  await say(conversation, "Hello");
  assert.equal(conversation.getSnapshot().gone, true);
  assert.equal(keysOf(storage).length, 0);
  conversation.setDraft("Hello?");
  assert.equal(keysOf(storage).length, 0);
});

test("the conversation, the text in the box and its size survive a page load in this tab", async () => {
  const { conversation, storage } = setup({ reply: () => ({ status: "answered", text: "Yes." }) });
  conversation.show(true);
  await say(conversation, "Hello");
  conversation.setDraft("And then?");
  const again = setup({ storage }).conversation;
  assert.deepEqual(words(again), [person("Hello"), raccoon("Yes.")]);
  assert.deepEqual([again.getSnapshot().draft, again.getSnapshot().open], ["And then?", true]);
});

test("a page load while the raccoon thinks asks nothing again and gives the text back", async () => {
  const { conversation, storage } = setup();
  void say(conversation, "Hello");
  const again = setup({ storage });
  const state = again.conversation.getSnapshot();
  assert.deepEqual([state.entries, state.draft, state.thinkingSince, again.asked.length], [[], "Hello", null, 0]);
  assert.match(state.problem.text, /back in the box/);
});

test("a conversation from an earlier version of the page goes on", () => {
  const stored = JSON.stringify({ v: 1, open: true, draft: "", thinking: false, entries: [{ id: 1, from: "person", text: "Hello" }] });
  assert.equal(words(setup({ storage: memory({ [raccoonKey("me", 1)]: stored }) }).conversation).length, 1);
});

test("broken or foreign stored text starts a new conversation", () => {
  const key = raccoonKey("me", 1);
  for (const stored of ["{", "null", "[]", '{"v":2}', '{"v":1,"entries":[{"from":"system","text":"x"}]}'])
    assert.deepEqual(setup({ storage: memory({ [key]: stored }) }).conversation.getSnapshot().entries, []);
});

test("a browser without storage still talks", async () => {
  const storage = { getItem() { throw Error("blocked"); }, setItem() { throw Error("blocked"); }, removeItem() { throw Error("blocked"); } };
  const { conversation } = setup({ storage, reply: () => ({ status: "answered", text: "Yes." }) });
  await say(conversation, "Hello");
  assert.equal(words(conversation).length, 2);
});

test("starting over drops the conversation and an answer that comes too late", async () => {
  const { conversation, waiting, storage } = setup();
  const sent = say(conversation, "Hello");
  conversation.setDraft("Next");
  conversation.startOver();
  assert.equal(waiting[0].signal.aborted, true);
  waiting[0].resolve("Too late.");
  await sent;
  const state = conversation.getSnapshot();
  assert.deepEqual([state.entries, state.draft, state.thinkingSince, state.problem], [[], "Next", null, null]);
  assert.deepEqual(JSON.parse(Object.values(storage)[0]).entries, []);
});

test("messages after starting over get new numbers, so that each one is read out", async () => {
  const { conversation } = setup({ reply: () => ({ status: "answered", text: "Yes." }) });
  await say(conversation, "Hello");
  const before = conversation.getSnapshot().entries.at(-1).id;
  conversation.startOver();
  await say(conversation, "Hello again");
  assert.ok(conversation.getSnapshot().entries.every(({ id }) => id > before));
});

test("signing out stops the open conversation, so that nothing is written back", async () => {
  const { conversation, waiting, storage } = setup();
  const forget = onRaccoonCleared(conversation.stop);
  const sent = say(conversation, "Hello");
  // Tidying up beside it does not end it.
  clearRaccoon(raccoonKey("me", 1), storage);
  assert.equal(waiting[0].signal.aborted, false);
  clearRaccoon(undefined, storage);
  assert.equal(waiting[0].signal.aborted, true);
  waiting[0].resolve("Too late.");
  await sent;
  conversation.setDraft("x");
  assert.equal(keysOf(storage).length, 0);
  forget();
});

test("clearing takes every conversation of the tab, or all but one", () => {
  const storage = memory({ [raccoonKey("me", 1)]: "a", [raccoonKey("me", 2)]: "b", other: "c" });
  clearRaccoon(raccoonKey("me", 2), storage);
  assert.deepEqual(keysOf(storage), [raccoonKey("me", 2), "other"]);
  clearRaccoon(undefined, storage);
  assert.deepEqual(keysOf(storage), ["other"]);
});

test("a second tab in a hurry sends nothing while the first one waits", async () => {
  let taken = false;
  const lock = async (work) => {
    if (taken) return false;
    taken = true;
    try { await work(); } finally { taken = false; }
    return true;
  };
  const first = setup({ lock }), second = setup({ lock });
  const sent = say(first.conversation, "One");
  await say(second.conversation, "Two");
  assert.equal(second.asked.length, 0);
  assert.equal(second.conversation.getSnapshot().draft, "Two");
  assert.match(second.conversation.getSnapshot().problem.text, /another tab/);
  first.waiting[0].resolve("Yes.");
  await sent;
  assert.equal(words(first.conversation).length, 2);
});

test("an answer that comes while the raccoon is small is marked as new until it is opened", async () => {
  const { conversation } = setup({ reply: () => ({ status: "answered", text: "Yes." }) });
  await say(conversation, "Hello");
  assert.equal(conversation.getSnapshot().unread, true);
  conversation.show(true);
  assert.equal(conversation.getSnapshot().unread, false);
  await say(conversation, "Hello again");
  assert.equal(conversation.getSnapshot().unread, false);
});

test("a request carries the newest messages that fit, and always the last one", () => {
  const long = Array.from({ length: 30 }, (_, n) => (n % 2 ? raccoon : person)(`${n}`));
  assert.deepEqual(wireMessages(long, "UTC").map(({ text }) => text), long.slice(-20).map(({ text }) => text));
  const heavy = [...Array(19).fill(raccoon("ü".repeat(2000))), person("last")];
  const fitting = wireMessages(heavy, "UTC");
  assert.ok(fitting.length > 1 && fitting.length < 20);
  assert.ok(new TextEncoder().encode(JSON.stringify({ messages: fitting, time_zone: "UTC" })).length <= 32_000);
  assert.deepEqual(fitting.at(-1), person("last"));
  // An answer without words has nothing to say in the history.
  assert.deepEqual(wireMessages([person("a"), raccoon(""), person("b")], "UTC"), [person("a"), person("b")]);
});

test("an answer is taken only in the agreed shape, and only as text", () => {
  const good = { success: true, status: "answered", text: "<b>Hi</b>", choices: null, review: null, later: 1 };
  assert.deepEqual(parseAnswer(good), { status: "answered", text: "<b>Hi</b>" });
  for (const bad of [null, {}, { ...good, status: "done" }, { ...good, text: 5 }, { ...good, text: "" }])
    assert.throws(() => parseAnswer(bad));
});

test("the request is one POST with the agreed fields, and it gives up after 75 seconds", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const calls = [];
  const api = createApiClient({
    getCsrfToken: () => "token",
    transport: (path, init) => {
      calls.push([path, init.method, JSON.parse(init.body), init.headers.get("X-CSRFToken")]);
      return new Promise((_, reject) => init.signal.addEventListener("abort", () => reject(init.signal.reason)));
    },
  });
  const outcome = askRaccoon(api, [{ ...person("Hi"), id: 1 }], new AbortController().signal, "Europe/Berlin").then(
    () => "answered", (error) => error.name,
  );
  t.mock.timers.tick(74_999);
  await Promise.resolve();
  assert.equal(calls.length, 1);
  t.mock.timers.tick(1);
  assert.equal(await outcome, "NetworkError");
  assert.deepEqual(calls, [["/api/chat", "POST", { messages: [person("Hi")], time_zone: "Europe/Berlin" }, "token"]]);
});

test("a request ends with its conversation, also in a browser that cannot join two signals", async (t) => {
  t.mock.method(AbortSignal, "any", () => assert.fail("not in Safari before 17.4"));
  let sent = 0;
  const api = createApiClient({
    getCsrfToken: () => "token",
    transport: (_, { signal }) => new Promise((_, reject) => {
      sent++;
      signal.addEventListener("abort", () => reject(signal.reason));
    }),
  });
  const conversation = new AbortController();
  const outcome = askRaccoon(api, [person("Hi")], conversation.signal, "UTC").then(() => "answered", () => "ended");
  await new Promise((resolve) => setTimeout(resolve));
  conversation.abort();
  assert.deepEqual([await outcome, sent], ["ended", 1]);
});

test("the button stands on top of a bar in its corner, and nowhere else", () => {
  const button = { left: 288, right: 344, top: 728, bottom: 784 };
  const bar = (top, bottom, left = 0, right = 360) => ({ top, bottom, left, right });
  assert.equal(liftOver([], button, 800), 0);
  assert.equal(liftOver([bar(700, 800)], button, 800), 100);
  assert.equal(liftOver([bar(700, 800), bar(640, 800)], button, 800), 160);
  // Scrolled past, still below the screen, or beside the button.
  for (const away of [bar(300, 400), bar(800, 900), bar(700, 800, 0, 280)])
    assert.equal(liftOver([away], button, 800), 0);
});

test("the raccoon is on the app's own pages, and not on public, legal and setup pages", () => {
  for (const path of ["/library", "/inbox", "/workshop", "/workshop/x", "/routines/starter", "/playlist/x/setup",
    "/playlist/x/routines/new", "/activity/runs/x", "/settings", "/settings/agent-connections"])
    assert.equal(isAppPage(path), true, path);
  for (const path of ["/", "/signin", "/invite", "/guide", "/terms", "/privacy", "/setup/3", "/libraryish", "/ops/waitlist",
    "/settings/agent-connections/authorize", "/settings/agent-connections/authorize/"])
    assert.equal(isAppPage(path), false, path);
});
