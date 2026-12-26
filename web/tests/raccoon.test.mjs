import test from "node:test";
import assert from "node:assert/strict";
import { createApiClient } from "../src/api/client.ts";
import { ApiRequestError, NetworkError, ProtocolError, RateLimitError } from "../src/api/errors.ts";
import { canSettle, createConversation, tooLong } from "../src/raccoon/conversation.ts";
import { askRaccoon, isAppPage, offered, ownPath, pageName, parseAnswer, settleReview, suggestions, wireMessages } from "../src/raccoon/model.ts";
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
function setup({ storage = memory(), reply, now = () => 1_000, lock, settle } = {}) {
  const asked = [], waiting = [];
  const conversation = createConversation({
    key: raccoonKey("me", 1), storage, now, settle, ...(lock ? { lock } : {}),
    ask: (messages, signal) => {
      asked.push(messages.map(({ from, text, picked }) => (picked ? { from, picked } : { from, text })));
      if (reply) return Promise.resolve().then(() => reply(messages, asked.length));
      return new Promise((resolve, reject) => {
        waiting.push({ resolve: (text, more) => resolve({ status: "answered", text, ...more }), reject, signal });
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
  assert.deepEqual(parseAnswer(good), { status: "answered", text: "<b>Hi</b>", choices: null, review: null, path: null });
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

const spotify = "https://open.spotify.com/playlist/";
const option = (ref, more = {}) => ({ ref, name: `List ${ref}`, image_url: null, spotify_url: spotify + ref, detail: null, ...more });
const choices = { kind: "playlist", options: [option("a"), option("b", { detail: "12 songs" })] };

test("a choice is taken only in the agreed shape, and a cover only with its link to Spotify", () => {
  const answer = { success: true, status: "answered", text: "", choices, review: null };
  assert.deepEqual(parseAnswer(answer).choices, choices.options);
  const parsed = (more) => parseAnswer({ ...answer, choices: { kind: "playlist", options: [option("a", more), option("b")] } }).choices[0];
  assert.deepEqual(parsed({ image_url: "https://i.scdn.co/x" }).image_url, "https://i.scdn.co/x");
  for (const spotify_url of [undefined, null, "https://example.com/playlist/a", "javascript:alert(1)", "https://open.spotify.com.example.com/"])
    assert.equal(parsed({ spotify_url, image_url: "https://i.scdn.co/x" }).spotify_url, null);
  const ten = Array.from({ length: 11 }, (_, n) => option(`${n}`));
  assert.equal(parseAnswer({ ...answer, choices: { kind: "playlist", options: ten.slice(1) } }).choices.length, 10);
  for (const options of [ten, [option("a"), option("a")], [option("a"), { ref: "b" }], [option(""), option("b")]])
    assert.throws(() => parseAnswer({ ...answer, choices: { kind: "playlist", options } }));
  assert.throws(() => parseAnswer({ ...answer, choices: { ...choices, kind: "song" } }));
});
test("a single playlist is a choice too, and is asked about as one", () => {
  const one = { success: true, status: "answered", text: "", review: null,
    choices: { kind: "playlist", options: [option("a")] } };
  assert.deepEqual(parseAnswer(one).choices.map(({ ref }) => ref), ["a"]);
  assert.throws(() => parseAnswer({ ...one, choices: { kind: "playlist", options: [] } }));
  assert.equal(offered(1), "Do you mean this playlist?");
  assert.equal(offered(3), "3 playlists to choose from.");
});

async function choosing(options = {}) {
  const made = setup(options);
  const sent = say(made.conversation, "Shuffle running");
  made.waiting[0].resolve("Which one?", { choices: choices.options });
  await sent;
  return made;
}

test("a press on a choice sends its reference and never its name", async () => {
  const { conversation, asked, waiting } = await choosing();
  conversation.setDraft("half a thought");
  const picked = conversation.pick("b");
  await conversation.pick("a");
  await conversation.pick("b");
  assert.deepEqual(asked.slice(1), [[person("Shuffle running"), raccoon("Which one?"), { from: "person", picked: "b" }]]);
  assert.deepEqual(words(conversation).at(-1), person("List b"));
  assert.equal(conversation.getSnapshot().draft, "half a thought");
  waiting[1].resolve("Good.");
  await picked;
  // Only the newest answer can be chosen from.
  await conversation.pick("a");
  assert.equal(asked.length, 2);
  assert.equal(JSON.stringify(wireMessages(conversation.getSnapshot().entries, "UTC")).includes("List"), false);
});

test("after a failed choice the choices are back, and the box keeps its text", async () => {
  for (const failure of [new NetworkError("POST", new TypeError("offline")), refused(503, "chat_unavailable", "Not now.")]) {
    const { conversation, asked, waiting, storage } = await choosing();
    conversation.setDraft("mine");
    const picked = conversation.pick("a");
    const reloaded = setup({ storage }).conversation.getSnapshot();
    assert.match(reloaded.problem.text, /choose again/);
    waiting[1].reject(failure);
    await picked;
    for (const state of [conversation.getSnapshot(), reloaded]) {
      assert.deepEqual(state.entries.at(-1).choices, choices.options);
      assert.deepEqual([state.draft, state.thinkingSince], ["mine", null]);
      assert.doesNotMatch(state.problem.text, /in the box/);
    }
    assert.equal(asked.length, 2);
  }
});

test("a reference that nobody offered is not sent", async () => {
  const { conversation, asked } = await choosing();
  await conversation.pick("c");
  assert.equal(asked.length, 1);
});

test("a conversation with choices survives a page load", async () => {
  const { storage } = await choosing();
  assert.deepEqual(setup({ storage }).conversation.getSnapshot().entries.at(-1).choices, choices.options);
});

test("a Workshop page names its playlist in the request, no other page does", async () => {
  const bodies = [];
  const api = { request: async (_, init) => (bodies.push(init.json), { status: "completed", data: { success: true, status: "answered", text: "Yes." } }) };
  for (const path of ["/workshop/37i9dQZ", "/workshop", "/workshop/%E0", "/library", "/playlist/x/setup"])
    await askRaccoon(api, [person("Hi")], new AbortController().signal, "UTC", path);
  assert.deepEqual(bodies.map(({ here }) => here), [{ playlist_id: "37i9dQZ" }, undefined, undefined, undefined, undefined]);
  assert.deepEqual(Object.keys(bodies[1]), ["messages", "time_zone"]);
});

test("an empty conversation offers to shuffle the playlist that is open in the Workshop, elsewhere a weekly shuffle", () => {
  const runs = ["What runs tomorrow?", "Did my routines run last night?"];
  for (const path of ["/library", "/workshop", "/workshop/%E0", "/playlist/x/setup"])
    assert.deepEqual(suggestions(path), ["Shuffle a playlist every week", ...runs], path);
  assert.deepEqual(suggestions("/workshop/37i9dQZ"), ["Shuffle this one", ...runs]);
});

test("an answer can bring the page where the person does it by hand, and only one of the app's own", async () => {
  const byHand = "/playlist/a/routines/new?origin=routines", answer = { success: true, status: "answered", text: "Which day?" };
  for (const [path, taken] of [[byHand, byHand], ["/routines?routine_id=5", "/routines?routine_id=5"], [undefined, null], [null, null],
    ["https://example.com/routines", null], ["//example.com/library", null], [5, null], ["/signin", null]])
    assert.equal(parseAnswer({ ...answer, path }).path, taken, String(path));
  const { conversation, waiting, storage } = setup();
  const sent = say(conversation, "Every second full moon");
  waiting[0].resolve("Which day?", { path: byHand });
  await sent;
  const next = say(conversation, "And then?");
  waiting[1].resolve("Then nothing.", { path: null });
  await next;
  for (const { entries } of [conversation.getSnapshot(), setup({ storage }).conversation.getSnapshot()])
    assert.deepEqual(entries.map(({ path }) => path), [undefined, byHand, undefined, undefined]);
  // The address stays on the page.
  assert.equal(JSON.stringify(wireMessages(conversation.getSnapshot().entries, "UTC")).includes("/playlist/"), false);
});

test("a link says which page it opens", () => {
  for (const [path, name] of [
    ["/playlist/a/routines/new?origin=routines", "Create routine"], ["/routines?routine_id=5", "Open Routines"],
    ["/activity/runs/x", "Open Activity"], ["/workshop/a", "Open the Workshop"], ["/playlist/a/setup", "Open the page"],
  ])
    assert.equal(pageName(path), name);
});

const review = {
  ref: "r1", expires_at: "2026-12-25T20:40:00Z", title: "Shuffle Running",
  playlist: { name: "Running", image_url: null, spotify_url: `${spotify}a` },
  lines: ["Random order", "2 pinned songs stay where they are"],
  wrote: [{ label: "Name", text: "Friday shuffle" }], confirm: "Shuffle now", path: "/workshop/a",
};
const expires = Date.parse(review.expires_at);

test("a review is taken only complete, and never together with choices", () => {
  const answer = { success: true, status: "answered", text: "", choices: null, review };
  assert.deepEqual(parseAnswer(answer).review, review);
  assert.equal(parseAnswer({ ...answer, review: { ...review, playlist: null } }).review.playlist, null);
  for (const part of [{ ref: "" }, { expires_at: "soon" }, { title: "" }, { lines: null }, { lines: [1] }, { wrote: null },
    { wrote: [{ label: "Name" }] }, { confirm: "" }, { playlist: { image_url: null } }])
    assert.throws(() => parseAnswer({ ...answer, review: { ...review, ...part } }), JSON.stringify(part));
  assert.throws(() => parseAnswer({ ...answer, choices }));
});

test("a link leads only to one of the app's own pages", () => {
  for (const path of ["/activity/runs/x", "/workshop/a?tool=1#b"]) assert.equal(ownPath(path), path);
  for (const path of [null, 5, "", "activity", "//example.com/library", "/\\example.com/library", "https://example.com/library",
    "/library/../logout", "/logout", "/api/session", "javascript:alert(1)"])
    assert.equal(ownPath(path), null, String(path));
});

async function reviewing({ now = () => expires - 60_000, ...options } = {}) {
  const settled = [], open = [];
  const made = setup({
    now, ...options,
    settle: (what, ref, signal) => {
      settled.push([what, ref]);
      return new Promise((resolve, reject) => open.push({ resolve, reject, signal }));
    },
  });
  const sent = say(made.conversation, "Shuffle running");
  made.waiting[0].resolve("Please check.", { review });
  await sent;
  const id = made.conversation.getSnapshot().entries.at(-1).id;
  return { ...made, settled, open, id };
}
const started = { status: "started", text: "It is running.", path: "/activity/runs/x" };

test("one press confirms once, whatever comes after it", async () => {
  const { conversation, settled, open, asked, id } = await reviewing();
  const pressed = conversation.settle(id, "confirm");
  await conversation.settle(id, "confirm");
  await conversation.settle(id, "cancel");
  await say(conversation, "Hello?");
  assert.deepEqual([settled, asked.length], [[["confirm", "r1"]], 1]);
  assert.equal(conversation.getSnapshot().settling, id);
  open[0].resolve(started);
  await pressed;
  await conversation.settle(id, "confirm");
  assert.equal(settled.length, 1);
  const { entries, settling } = conversation.getSnapshot();
  assert.deepEqual([settling, entries.at(-2).closed], [null, "started"]);
  assert.deepEqual([entries.at(-1).text, entries.at(-1).path], ["It is running.", "/activity/runs/x"]);
});

test("nothing confirms a review by itself, by sending or by a page load", async () => {
  const { conversation, settled, storage, waiting, id } = await reviewing();
  const sent = say(conversation, "yes");
  waiting[1].resolve("Press the button, please.");
  await sent;
  assert.equal(canSettle(conversation.getSnapshot(), id, expires - 60_000), true);
  setup({ storage, now: () => expires - 60_000, settle: async () => (settled.push("by itself"), started) });
  await Promise.resolve();
  assert.deepEqual(settled, []);
});

test("a canceled review is closed", async () => {
  const { conversation, settled, open, id } = await reviewing();
  const pressed = conversation.settle(id, "cancel");
  open[0].resolve({ status: "cancelled", text: "Okay, not now.", path: null });
  await pressed;
  assert.deepEqual([settled, conversation.getSnapshot().entries.at(-2).closed], [[["cancel", "r1"]], "cancelled"]);
});

test("a review that is too old or replaced by a newer one can't be confirmed", async () => {
  let now = expires - 1;
  const { conversation, settled, waiting, id } = await reviewing({ now: () => now });
  assert.equal(canSettle(conversation.getSnapshot(), id, now), true);
  now = expires;
  await conversation.settle(id, "confirm");
  assert.deepEqual([settled, canSettle(conversation.getSnapshot(), id, now)], [[], false]);
  now = expires - 1;
  const sent = say(conversation, "Reversed instead");
  waiting[1].resolve("Please check.", { review: { ...review, ref: "r2" } });
  await sent;
  assert.equal(canSettle(conversation.getSnapshot(), id, now), false);
  assert.equal(canSettle(conversation.getSnapshot(), conversation.getSnapshot().entries.at(-1).id, now), true);
});

test("a refused or unclear confirmation keeps the button off and says what to do", async () => {
  for (const [failure, text, path] of [
    [refused(409, "review_changed", "The playlist has changed. Ask me again."), /has changed/, null],
    [refused(409, "review_expired", "This is too old. Ask me again."), /too old/, null],
    [refused(503, "unclear", "Look in Activity."), /Look in Activity/, "/activity"],
    [new NetworkError("POST", new TypeError("offline")), /can’t tell/, "/activity"],
    [new Error("unexpected"), /can’t tell/, "/activity"],
  ]) {
    const { conversation, settled, open, id } = await reviewing();
    const pressed = conversation.settle(id, "confirm");
    open[0].reject(failure);
    await pressed;
    await conversation.settle(id, "confirm");
    const { entries, settling } = conversation.getSnapshot();
    assert.deepEqual([settled.length, settling, entries.at(-2).closed, entries.at(-1).path ?? null], [1, null, "over", path]);
    assert.match(entries.at(-1).text, text);
  }
});

test("too many at once leaves the review open for a later press", async () => {
  let now = expires - 60_000;
  const { conversation, settled, open, id } = await reviewing({ now: () => now });
  const pressed = conversation.settle(id, "confirm");
  open[0].reject(refused(429, "rate_limited", "One moment, please.", 5_000));
  await pressed;
  assert.equal(conversation.getSnapshot().problem.text, "One moment, please.");
  await conversation.settle(id, "confirm");
  assert.equal(settled.length, 1);
  now += 5_000;
  void conversation.settle(id, "confirm");
  assert.equal(settled.length, 2);
});

test("a cancel without an answer closes the review here, because nothing confirms it any more", async () => {
  const { conversation, open, id } = await reviewing();
  const pressed = conversation.settle(id, "cancel");
  open[0].reject(new NetworkError("POST", new TypeError("offline")));
  await pressed;
  const { entries } = conversation.getSnapshot();
  assert.deepEqual([entries.at(-2).closed, entries.at(-1).path], ["cancelled", undefined]);
});

test("a refused cancel says what the server says, and claims nothing", async () => {
  for (const [failure, text, path] of [
    [refused(409, "review_changed", "It was saved before."), "It was saved before.", undefined],
    [refused(503, "unclear", "Look in Activity."), "Look in Activity.", "/activity"],
  ]) {
    const { conversation, open, id } = await reviewing();
    const pressed = conversation.settle(id, "cancel");
    open[0].reject(failure);
    await pressed;
    const { entries } = conversation.getSnapshot();
    assert.deepEqual([entries.at(-2).closed, entries.at(-1).text, entries.at(-1).path], ["over", text, path]);
  }
});

test("a page load during a confirmation asks nothing again and sends the person to Activity", async () => {
  const { conversation, storage, id } = await reviewing();
  void conversation.settle(id, "confirm");
  const more = [];
  const again = setup({ storage, now: () => expires - 60_000, settle: async () => (more.push("again"), started) }).conversation;
  await again.settle(id, "confirm");
  assert.deepEqual(more, []);
  const { entries, settling } = again.getSnapshot();
  assert.deepEqual([settling, entries.at(-2).closed, entries.at(-1).path], [null, "over", "/activity"]);
});

test("a review comes back from a page load without a way to confirm it", async () => {
  const { conversation, storage, id } = await reviewing();
  assert.equal(canSettle(conversation.getSnapshot(), id, expires - 60_000), true);
  const more = [];
  const again = setup({ storage, now: () => expires - 60_000, settle: async () => (more.push("from memory"), started) }).conversation;
  const state = again.getSnapshot();
  assert.deepEqual([state.entries.at(-1).closed, state.entries.at(-1).review.wrote], ["reloaded", review.wrote]);
  assert.equal(canSettle(state, id, expires - 60_000), false);
  await again.settle(id, "confirm");
  assert.deepEqual(more, []);
  // One that had ended keeps its own ending.
  const ended = await reviewing();
  const pressed = ended.conversation.settle(ended.id, "confirm");
  ended.open[0].resolve(started);
  await pressed;
  assert.equal(setup({ storage: ended.storage }).conversation.getSnapshot().entries.at(-2).closed, "started");
});

test("starting over waits for a running confirmation, so that its outcome is not lost", async () => {
  const { conversation, open, id } = await reviewing();
  const pressed = conversation.settle(id, "confirm");
  conversation.startOver();
  assert.equal(open[0].signal.aborted, false);
  open[0].resolve(started);
  await pressed;
  assert.equal(conversation.getSnapshot().entries.at(-1).text, "It is running.");
  conversation.startOver();
  assert.deepEqual(conversation.getSnapshot().entries, []);
});

test("confirm and cancel are one POST each with the reference alone", async () => {
  const calls = [];
  const api = { request: async (path, init) => (calls.push([path, init.method, init.json]), { status: "completed", data: { success: true, ...started, path: "//example.com" } }) };
  assert.deepEqual(await settleReview(api, "confirm", "r1", new AbortController().signal), { ...started, path: null });
  await settleReview(api, "cancel", "r1", new AbortController().signal);
  assert.deepEqual(calls, [["/api/chat/confirm", "POST", { ref: "r1" }], ["/api/chat/cancel", "POST", { ref: "r1" }]]);
  const odd = { request: async () => ({ status: "completed", data: { success: true, status: "answered", text: "x", path: null } }) };
  await assert.rejects(settleReview(odd, "confirm", "r1", new AbortController().signal));
});
