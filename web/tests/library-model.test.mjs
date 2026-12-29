import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import {
  createShuffleDraft,
  selectMethod,
  setParameter,
  shuffleForm,
  shuffleMethod,
  showsStart,
  validateShuffle,
  placeRow,
  moveRow,
  orderedIds,
  greeting,
  savedBefore,
} from "../src/pages/library/model.ts";
const settings = JSON.parse(
  await readFile(
    new URL("../fixtures/settings/initial.json", import.meta.url),
    "utf8",
  ),
);
const algorithms = settings.algorithms;
const row = (id, extra = {}) => ({
  id,
  name: id,
  image_url: null,
  track_count: 3,
  spotify_url: `https://open.spotify.com/playlist/${id}`,
  public: false,
  pinned: false,
  hidden: false,
  can_undo: false,
  ...extra,
});
test("server defaults are validated, keep_first is capped by track count, unknown method stays unselected", () => {
  const saved = { algorithm: "BasicShuffle", params: { keep_first: 20 } };
  const draft = createShuffleDraft(row("alice"), algorithms, saved);
  assert.equal(draft.algorithm, "BasicShuffle");
  assert.equal(draft.values.BasicShuffle.keep_first, "3");
  assert.equal(
    createShuffleDraft(row("alice"), algorithms, {
      algorithm: "Missing",
      params: {},
    }).algorithm,
    "",
  );
  const invalid = createShuffleDraft(row("alice"), algorithms, {
    algorithm: "BasicShuffle",
    params: { keep_first: -2 },
  });
  assert.equal(invalid.values.BasicShuffle.keep_first, "0");
});
const none = { algorithm: null, params: {} };
test("a playlist starts from its own method, then the user's default, then no selection", () => {
  const own = { algorithm: "PercentageShuffle", params: { shuffle_percentage: 25.5 } };
  const usual = { algorithm: "BasicShuffle", params: { keep_first: 2 } };
  const mine = row("alice", { shuffle_method: own });
  const start = (playlist, defaults) => createShuffleDraft(playlist, algorithms, defaults);
  assert.equal(start(mine, usual).algorithm, "PercentageShuffle");
  assert.equal(start(row("alice"), usual).algorithm, "BasicShuffle");
  assert.equal(start(row("alice"), none).algorithm, "");
  // An option that is not saved takes the method's own default.
  assert.deepEqual(start(mine, usual).values.PercentageShuffle, {
    shuffle_percentage: "25.5",
    shuffle_location: "front",
  });
  const chosen = selectMethod(start(mine, usual), "BasicShuffle", mine, algorithms, usual);
  assert.equal(chosen.values.BasicShuffle.keep_first, "2");
  const retired = row("alice", { shuffle_method: { algorithm: "RetiredShuffle", params: {} } });
  assert.equal(start(retired, usual).algorithm, "BasicShuffle");
});
test("the method to remember has typed options and counts as saved until a control changes", () => {
  const context = { algorithms, shuffle_defaults: none };
  let draft = createShuffleDraft(row("alice"), algorithms, none);
  draft = selectMethod(draft, "PercentageShuffle", row("alice"), algorithms, none);
  draft = setParameter(draft, "shuffle_percentage", "25.5");
  const method = shuffleMethod(draft, row("alice"), algorithms);
  assert.deepEqual(method, {
    algorithm: "PercentageShuffle",
    params: { shuffle_percentage: 25.5, shuffle_location: "front" },
  });
  const saved = row("alice", { shuffle_method: method });
  assert.equal(showsStart(draft, row("alice"), context), false);
  assert.equal(showsStart(draft, saved, context), true);
  assert.equal(showsStart(setParameter(draft, "shuffle_location", "back"), saved, context), false);
  // The same number in another form is what was saved, an empty field is not 0.
  assert.equal(showsStart(setParameter(draft, "shuffle_percentage", "25.50"), saved, context), true);
  const zero = row("alice", { shuffle_method: { algorithm: "BasicShuffle", params: { keep_first: 0 } } });
  const empty = setParameter(createShuffleDraft(zero, algorithms, none), "keep_first", "");
  assert.equal(showsStart(empty, zero, context), false);
});
test("method changes cache exact user edits without normalizing invalid drafts or sending writes", () => {
  let draft = createShuffleDraft(row("alice"), algorithms, {
    algorithm: null,
    params: {},
  });
  draft = selectMethod(draft, "BasicShuffle", row("alice"), algorithms, {
    algorithm: null,
    params: {},
  });
  draft = setParameter(draft, "keep_first", "2");
  const original = draft.revision;
  draft = selectMethod(draft, "PercentageShuffle", row("alice"), algorithms, {
    algorithm: null,
    params: {},
  });
  draft = setParameter(draft, "shuffle_percentage", "");
  draft = selectMethod(draft, "BasicShuffle", row("alice"), algorithms, {
    algorithm: null,
    params: {},
  });
  assert.equal(draft.values.BasicShuffle.keep_first, "2");
  assert.ok(draft.revision > original);
  draft = selectMethod(draft, "PercentageShuffle", row("alice"), algorithms, {
    algorithm: null,
    params: {},
  });
  assert.equal(draft.values.PercentageShuffle.shuffle_percentage, "");
});
test("shuffle validation respects metadata, full scalar form and integer/float semantics", () => {
  let draft = createShuffleDraft(row("alice"), algorithms, {
    algorithm: "BasicShuffle",
    params: { keep_first: 1 },
  });
  assert.deepEqual(validateShuffle(draft, row("alice"), algorithms), {});
  assert.deepEqual(shuffleForm(draft, row("alice"), algorithms), {
    algorithm: "BasicShuffle",
    keep_first: "1",
  });
  for (const invalid of ["", "-1", "4", "1.5"]) {
    const changed = setParameter(draft, "keep_first", invalid);
    assert.ok(validateShuffle(changed, row("alice"), algorithms).keep_first);
    assert.throws(
      () => shuffleForm(changed, row("alice"), algorithms),
      TypeError,
    );
  }
  draft = selectMethod(draft, "PercentageShuffle", row("alice"), algorithms, {
    algorithm: null,
    params: {},
  });
  draft = setParameter(draft, "shuffle_percentage", "25.5");
  draft = setParameter(draft, "shuffle_location", "back");
  assert.deepEqual(shuffleForm(draft, row("alice"), algorithms), {
    algorithm: "PercentageShuffle",
    shuffle_percentage: "25.5",
    shuffle_location: "back",
  });
  assert.ok(
    validateShuffle(
      setParameter(draft, "shuffle_location", "elsewhere"),
      row("alice"),
      algorithms,
    ).shuffle_location,
  );
});
test("preference placement matches saved flags and prepends ordinary rows without altering hidden pinned state", () => {
  const a = row("alice"),
    b = row("bob"),
    c = row("claire", { pinned: true }),
    h = row("hidden", { hidden: true, pinned: true });
  const sections = { favorites: [c], playlists: [a, b], hidden: [h] };
  let updated = placeRow(sections, "alice", { pinned: true });
  assert.deepEqual(
    updated.favorites.map((p) => p.id),
    ["claire", "alice"],
  );
  assert.deepEqual(
    updated.playlists.map((p) => p.id),
    ["bob"],
  );
  updated = placeRow(updated, "alice", { pinned: false });
  assert.deepEqual(
    updated.playlists.map((p) => p.id),
    ["alice", "bob"],
  );
  updated = placeRow(updated, "hidden", { pinned: false });
  assert.equal(updated.hidden[0].hidden, true);
  assert.equal(updated.hidden[0].pinned, false);
  updated = placeRow(updated, "hidden", { hidden: false });
  assert.deepEqual(
    updated.playlists.map((p) => p.id),
    ["hidden", "alice", "bob"],
  );
  assert.deepEqual(
    sections.playlists.map((p) => p.id),
    ["alice", "bob"],
  );
});
test("moves stay in one ordered section, clamp/truncate positions, and save Favorites then ordinary IDs only", () => {
  const sections = {
    favorites: [row("fav", { pinned: true })],
    playlists: [row("alice"), row("bob"), row("claire")],
    hidden: [row("hidden", { hidden: true })],
  };
  let updated = moveRow(sections, "alice", 3.9);
  assert.deepEqual(orderedIds(updated), ["fav", "bob", "claire", "alice"]);
  updated = moveRow(updated, "alice", -10);
  assert.deepEqual(orderedIds(updated), ["fav", "alice", "bob", "claire"]);
  assert.equal(moveRow(updated, "hidden", 1), updated);
  assert.throws(() => moveRow(updated, "alice", NaN), TypeError);
});
test("greeting preserves first visit, returning singular/plural and unnamed accounts", () => {
  const base = {
    is_new_user: false,
    is_returning_user: true,
    display_name: "Alice",
    activity_since_last_login_count: 1,
  };
  assert.deepEqual(greeting(base), {
    welcome: "Welcome back, Alice!",
    detail: "1 thing happened since your last visit.",
    activity: true,
    onboarding: false,
    problem: null,
  });
  const quiet = greeting({ ...base, activity_since_last_login_count: 0 });
  assert.equal(quiet.detail, "Everything is up to date.");
  assert.equal(quiet.activity, false);
  assert.equal(
    greeting({ ...base, display_name: null, is_returning_user: false }).welcome,
    "Welcome to raccoon.fm!",
  );
});
test("greeting says that a routine went wrong instead of up to date, and where to look", () => {
  const seen = (ids, count = 0, returning = true) => {
    const { detail, problem } = greeting({
      is_new_user: !returning, is_returning_user: returning, display_name: "Alice",
      activity_since_last_login_count: count, problem_routine_ids: ids,
    });
    return [problem?.text, problem?.to, detail];
  };
  const one = ["One of your routines didn’t run as planned.", "/routines?routine_id=12&view=history"];
  assert.deepEqual(seen([12]), [...one, ""]);
  assert.deepEqual(seen([12], 3), [...one, "3 things happened since your last visit."]);
  assert.deepEqual(seen([12, 15]), ["2 of your routines didn’t run as planned.", "/routines", ""]);
  assert.deepEqual(seen([12], 0, false).slice(0, 2), one);
  assert.deepEqual(seen([]), [undefined, undefined, "Everything is up to date."]);
});

test("Library scenario corpus satisfies the unchanged generated schema without defaults or coercion", async () => {
  const { default: Ajv } = await import("ajv");
  const schema = JSON.parse(
    await readFile(
      new URL("../schemas/library-context.schema.json", import.meta.url),
      "utf8",
    ),
  );
  const value = JSON.parse(
    await readFile(
      new URL("../fixtures/library/initial.json", import.meta.url),
      "utf8",
    ),
  );
  const ajv = new Ajv({
    strict: true,
    allErrors: true,
    useDefaults: false,
    coerceTypes: false,
  });
  const validate = ajv.compile(schema);
  assert.equal(validate(value), true, JSON.stringify(validate.errors));
  assert.equal(
    validate({
      ...value,
      sections: { favorites: [], playlists: [], hidden: [] },
    }),
    true,
    JSON.stringify(validate.errors),
  );
});
test("a saved version says what it was saved before, also for a reason this page does not know", () => {
  assert.deepEqual(
    ["shuffle", "workshop", "agent", "routine", "collect", "drip", "restore", "change", "later"].map(savedBefore),
    [
      "a shuffle", "a save in the Workshop", "a change by a connected agent", "a routine ran", "Collect ran",
      "Drip ran", "an earlier version was restored", "a change in raccoon.fm", "a change in raccoon.fm",
    ],
  );
});
