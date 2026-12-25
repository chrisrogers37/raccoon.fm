import test from "node:test";
import assert from "node:assert/strict";
import algorithms from "../fixtures/workshop-tools/algorithms.json" with { type: "json" };
const uri = (n) => `spotify:track:${String(n).padStart(22, "0")}`;
test("any unknown addition date requires a snapshot for every copy of the URI", async () => {
  const { requiresPinSnapshot } = await import("../src/pages/workshop/tools/model.ts");
  const date = "2026-01-01T00:00:00Z";
  const later = "2026-01-02T00:00:00Z";
  const copies = [
    [1, date], [1, null], [1, later],
    [2, "not-a-date"], [2, date],
    [3, date], [3, "2025-12-31T19:00:00-05:00"], [3, later],
    [4, date], [4, later],
  ].map(([n, added_at], i) => ({ key: String(i), uri: uri(n), track: { added_at } }));
  assert.deepEqual(
    copies.map(({ key }) => requiresPinSnapshot(copies, key)),
    [true, true, true, true, true, true, true, false, false, false],
  );
  const observed = copies.filter(({ key }) => key !== "1" && key !== "3");
  assert.equal(requiresPinSnapshot(observed, "0"), false);
  assert.equal(requiresPinSnapshot(observed, "4"), false);
});

test("an undated pin needs matching revision and slot evidence", async () => {
  const { observePinGroups, resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const dated = { key: "dated", uri: uri(1), added_at: "2026-01-01T00:00:00Z" };
  const undated = { key: "undated", uri: uri(1), added_at: null };
  const sibling = { ...undated, key: "sibling" };
  const baseline = [dated, undated, sibling];
  const legacy = {
    id: 1, track_uri: uri(1), position: 1, lock_tier: "super",
    expires_at: null, created_at: "2026-02-01T00:00:00Z", added_at: null,
  };
  const pin = { ...legacy, occurrence_snapshot_id: "verified-revision" };
  const resolve = (lock, snapshotId, rows = baseline, groups) =>
    resolveLocks(rows, rows, [lock], new Map([[pin.id, undated.key]]), undefined, groups, snapshotId);

  assert.deepEqual(resolve(pin, "verified-revision").held, { undated: true });
  for (const result of [
    resolve(legacy, "verified-revision"),
    resolve(pin, undefined),
    resolve(pin, "another-revision"),
    resolve({ ...pin, position: 3 }, "verified-revision"),
    resolve(pin, "verified-revision", [dated, { ...undated, added_at: "not-a-date" }, sibling]),
  ]) {
    assert.deepEqual(result.held, {});
    assert.match(result.conflicts[pin.id], /cannot tell which copy/);
  }

  const groups = observePinGroups(baseline, [pin], new Map());
  const changed = [dated, { ...undated, added_at: "2026-03-01T00:00:00Z" }];
  assert.deepEqual(resolve(legacy, "another-revision", changed).held, { dated: true });
  for (const unverified of [legacy, { ...legacy, added_at: "not-a-date" }]) {
    const missingProof = observePinGroups(changed, [unverified], groups);
    const result = resolve(unverified, "another-revision", changed, missingProof);
    assert.deepEqual(result.held, {});
    assert.match(result.conflicts[pin.id], /Reload from Spotify/);
  }
  const datedPin = { ...legacy, added_at: changed[1].added_at };
  const recovered = observePinGroups(changed, [datedPin], groups);
  assert.deepEqual(resolve(datedPin, "another-revision", changed, recovered).held, { undated: true });
});

test("a dated snapshot-bound pin refuses an old slot even when the URI and date still match", async () => {
  const { observePinGroups, resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const first = { key: "first", uri: uri(1), added_at: "2026-01-01T00:00:00Z" };
  const second = { ...first, key: "second" };
  const baseline = [first, second];
  const dated = {
    id: 1, track_uri: uri(1), position: 1, lock_tier: "super",
    expires_at: null, created_at: "2026-02-01T00:00:00Z", added_at: "2025-12-31T19:00:00-05:00",
  };
  const proved = { ...dated, occurrence_snapshot_id: "proved-revision" };
  const moved = [{ key: "new", uri: uri(2), added_at: first.added_at }, first, second];
  const groups = observePinGroups(baseline, [proved], new Map());
  const resolve = (rows, lock, snapshotId, evidence = groups) =>
    resolveLocks(rows, rows, [lock], undefined, undefined, evidence, snapshotId);
  assert.deepEqual(resolve(baseline, proved, "proved-revision").held, { second: true });
  const withoutDate = [first, { ...second, added_at: null }];
  assert.deepEqual(resolve(withoutDate, proved, "proved-revision").held, { second: true });

  for (const result of [
    resolve(moved, dated, "external-revision", new Map()),
    resolve(baseline, dated, "proved-revision", new Map()),
    resolve(moved, proved, "external-revision"),
    resolve(withoutDate, proved, "external-revision"),
    resolve(baseline, proved, undefined),
    resolve([first, { ...second, added_at: "2026-01-02T00:00:00Z" }], proved, "proved-revision"),
    resolve([first, { ...second, added_at: "not-a-date" }], proved, "proved-revision"),
    resolve(baseline, { ...proved, added_at: "2026-01-02T00:00:00Z" }, "proved-revision"),
    resolve(baseline, { ...proved, added_at: "not-a-date" }, "proved-revision"),
    resolve(baseline, { ...proved, track_uri: uri(2) }, "proved-revision"),
    resolve(moved, dated, "external-revision", observePinGroups(moved, [dated], groups)),
    resolve([first, { ...second, added_at: null }], dated, "external-revision",
      observePinGroups([first, { ...second, added_at: null }], [dated], groups)),
  ]) {
    assert.deepEqual(result.held, {});
    assert.match(result.conflicts[proved.id], /cannot tell which copy/);
  }

  const movedPin = { ...proved, position: 2, occurrence_snapshot_id: "reconciled-revision" };
  assert.deepEqual(resolve(moved, movedPin, "reconciled-revision").held, { second: true });
});

test("snapshot-bound dates accept either explicit null and reject invalid values or disagreement", async () => {
  const { resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const date = "2026-01-01T00:00:00Z";
  const equivalent = "2025-12-31T19:00:00-05:00";
  const different = "2026-02-01T00:00:00Z";
  const invalid = "not-a-date";
  const cases = [
    [date, equivalent, true],
    [date, null, true],
    [null, date, true],
    [null, null, true],
    [date, different, false],
    [different, date, false],
    [invalid, date, false],
    [date, invalid, false],
    [invalid, null, false],
    [null, invalid, false],
    [invalid, invalid, false],
    [undefined, null, false],
    [null, undefined, false],
  ];
  for (const [pinned, observed, compatible] of cases) {
    for (const snapshot of ["verified-revision", "changed-revision"]) {
      const row = { key: "row", uri: uri(1), added_at: observed };
      const pin = {
        id: 1, track_uri: row.uri, position: 0, lock_tier: "super", expires_at: null,
        added_at: pinned, occurrence_snapshot_id: "verified-revision",
      };
      const result = resolveLocks([row], [row], [pin], undefined, undefined, undefined, snapshot);
      const held = compatible && snapshot === "verified-revision";
      const description = JSON.stringify({ pinned, observed, snapshot });
      assert.deepEqual(result.held, held ? { row: true } : {}, description);
      assert.equal(Boolean(result.conflicts[pin.id]), !held, description);
    }
  }
});

test("one visible date match with an unknown sibling needs proof for this Spotify revision", async () => {
  const { observePinGroups, resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const matched = { key: "matched", uri: uri(1), added_at: "2026-01-01T00:00:00Z" };
  const sibling = { ...matched, key: "sibling", added_at: "2026-01-02T00:00:00Z" };
  const complete = [matched, sibling];
  const incomplete = [matched, { ...sibling, added_at: null }];
  const pin = {
    id: 1, track_uri: matched.uri, position: 0, lock_tier: "super",
    expires_at: null, added_at: matched.added_at,
  };
  const observe = (rows, previous = new Map(), snapshotId) =>
    observePinGroups(rows, [pin], previous, undefined, snapshotId);
  const resolve = (rows, groups, snapshotId, known) =>
    resolveLocks(rows, rows, [pin], known, undefined, groups, snapshotId);
  const verified = observe(complete, undefined, "revision");
  assert.deepEqual(resolve(complete, verified, "revision").held, { matched: true });
  const confirmedRow = new Map([[pin.id, matched.key]]);
  const guessedRow = new Map([[pin.id, sibling.key]]);
  const incompleteRead = observe(incomplete, undefined, "revision");
  assert.deepEqual(resolve(incomplete, incompleteRead, "revision", confirmedRow).held, { matched: true });
  const verifiedIncompleteRead = observe(incomplete, verified, "revision");
  assert.deepEqual(resolve(incomplete, verifiedIncompleteRead, "revision").held, { matched: true });

  for (const unresolved of [
    resolve(incomplete, incompleteRead, "revision"),
    resolve(incomplete, incompleteRead, "revision", guessedRow),
    resolve(incomplete, verifiedIncompleteRead, "different-revision"),
    resolve(incomplete, verifiedIncompleteRead),
    resolve([...incomplete].reverse(), verifiedIncompleteRead, "revision"),
    resolve(incomplete, observe(incomplete, observe(complete), "revision"), "revision"),
  ]) {
    assert.deepEqual(unresolved.held, {});
    assert.match(unresolved.conflicts[pin.id], /cannot tell which copy/);
  }
});

test("all pins that claim the same saved row are unresolved regardless of read order", async () => {
  const { resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const newer = { key: "newer", uri: uri(1), added_at: "2026-02-01T00:00:00Z" };
  const older = { key: "older", uri: uri(1), added_at: "2026-01-01T00:00:00Z" };
  const other = { key: "other", uri: uri(2), added_at: older.added_at };
  const rows = [newer, other, older];
  const dated = {
    id: 41, track_uri: older.uri, position: 0, lock_tier: "super",
    expires_at: null, added_at: older.added_at,
  };
  const legacy = {
    ...dated, id: 42, position: 2, added_at: null, created_at: "2026-01-15T00:00:00Z",
  };
  const unrelated = { ...dated, id: 43, track_uri: other.uri, position: 1 };
  const locks = [dated, legacy, unrelated];
  const result = resolveLocks(rows, rows, locks);
  assert.deepEqual(result, resolveLocks(rows, rows, [...locks].reverse()));
  assert.deepEqual(result.held, { other: true });
  assert.deepEqual(result.byKey, { other: unrelated });
  assert.deepEqual(result.keysByLock, { 41: [], 42: [], 43: ["other"] });
  assert.deepEqual(Object.keys(result.conflicts), ["41", "42"]);
  assert.match(result.overlappingRows.older, /Remove this lock/);
  assert.deepEqual(resolveLocks(rows, [newer, other], locks).conflicts, result.conflicts);
});

test("all seven algorithms use server defaults and metadata constraints", async () => {
  const m = await import("../src/pages/workshop/tools/model.ts");
  assert.equal(algorithms.length, 7);
  for (const algorithm of algorithms) {
    const values = m.parameterDefaults(algorithm);
    assert.deepEqual(Object.keys(values), Object.keys(algorithm.parameters));
    assert.deepEqual(m.parameterErrors(algorithm, values), {});
  }
  const balanced = algorithms.find((a) => a.class_name === "BalancedShuffle");
  assert.deepEqual(
    m.parameterErrors(balanced, { keep_first: "-1", section_count: "2.5" }),
    { keep_first: "Enter at least 0.", section_count: "Enter a whole number." },
  );
  assert.equal(
    m.parameterErrors(balanced, { keep_first: "0", section_count: "11" })
      .section_count,
    "Enter at most 10.",
  );
  const percentage = algorithms.find(
    (a) => a.class_name === "PercentageShuffle",
  );
  assert.equal(
    m.parameterErrors(percentage, {
      shuffle_percentage: "",
      shuffle_location: "middle",
    }).shuffle_percentage,
    "Enter a number.",
  );
  assert.equal(
    m.parameterErrors(percentage, {
      shuffle_percentage: "12.5",
      shuffle_location: "back",
    }).shuffle_percentage,
    undefined,
  );
});
test("the tool starts from the playlist's method, then the default, then the first in the list", async () => {
  const m = await import("../src/pages/workshop/tools/model.ts");
  const own = { algorithm: "BalancedShuffle", params: { section_count: 6 } };
  const mine = { algorithm: "ArtistSpacingShuffle", params: { min_spacing: 3 } };
  const retired = { algorithm: "RetiredShuffle", params: {} };
  const none = { algorithm: null, params: {} };
  const start = (shuffle_method, shuffle_defaults) =>
    m.startingShuffle({ algorithms, shuffle_method, shuffle_defaults });
  const fromOwn = {
    selected: "BalancedShuffle",
    values: { keep_first: "0", section_count: "6" },
  };
  const fromDefault = {
    selected: "ArtistSpacingShuffle",
    values: { min_spacing: "3" },
  };
  const first = { selected: "BasicShuffle", values: { keep_first: "0" } };
  assert.deepEqual(start(own, mine), fromOwn);
  assert.deepEqual(start(undefined, mine), fromDefault);
  assert.deepEqual(start(retired, mine), fromDefault);
  assert.deepEqual(start(none, none), first);
  assert.deepEqual(start(undefined, undefined), first);
  assert.equal(m.startingShuffle({ algorithms: [] }), undefined);
  const spacing = algorithms.find(
    (a) => a.class_name === "ArtistSpacingShuffle",
  );
  assert.deepEqual(
    m.startingValues(
      { algorithms, shuffle_method: own, shuffle_defaults: mine },
      spacing,
    ),
    { min_spacing: "3" },
  );
});
test("the controls read as saved only when they show the playlist's own method", async () => {
  const { showsSaved } = await import("../src/pages/workshop/tools/model.ts");
  const own = { algorithm: "BalancedShuffle", params: { section_count: 6 } };
  const mine = { algorithm: "ArtistSpacingShuffle", params: { min_spacing: 3 } };
  const context = { algorithms, shuffle_method: own, shuffle_defaults: mine };
  const values = { keep_first: "0", section_count: "6" };
  assert.equal(showsSaved(context, "BalancedShuffle", values), true);
  assert.equal(
    showsSaved(context, "BalancedShuffle", { ...values, section_count: "06" }),
    true,
  );
  assert.equal(
    showsSaved(context, "BalancedShuffle", { ...values, keep_first: "1" }),
    false,
  );
  assert.equal(
    showsSaved(context, "ArtistSpacingShuffle", { min_spacing: "3" }),
    false,
  );
  assert.equal(
    showsSaved(
      { algorithms, shuffle_defaults: mine },
      "ArtistSpacingShuffle",
      { min_spacing: "3" },
    ),
    false,
  );
});
test("lock labels and actions preserve tiers and expiry", async () => {
  const m = await import("../src/pages/workshop/tools/model.ts");
  const now = Date.parse("2026-10-15T12:00:00Z");
  const locks = [
    {
      track_uri: uri(1),
      lock_tier: "standard",
      expires_at: "2026-10-16T12:00:00Z",
    },
    {
      track_uri: uri(2),
      lock_tier: "standard",
      expires_at: "2026-10-14T12:00:00Z",
    },
    { track_uri: uri(3), lock_tier: "super", expires_at: null },
  ];
  assert.match(m.lockLabel(locks[0]), /^Locked until /u);
  assert.equal(m.lockLabel(locks[2]), "Super-locked");
  assert.equal(m.lockAction(undefined), "Lock for 30 days");
  assert.equal(m.lockAction(locks[0]), "Lock permanently");
  assert.equal(m.lockAction(locks[2]), "Unlock");
});
test("external identity parsing preserves exact URL URI and ID instead of guessing names", async () => {
  const { externalIntent } = await import(
    "../src/pages/workshop/tools/model.ts"
  );
  const id = "a".repeat(22);
  assert.deepEqual(externalIntent("  Road songs  "), { query: "Road songs" });
  assert.deepEqual(externalIntent(id), { url: id });
  assert.deepEqual(externalIntent(`spotify:playlist:${id}`), {
    url: `spotify:playlist:${id}`,
  });
  assert.deepEqual(
    externalIntent(`https://open.spotify.com/playlist/${id}?si=example`),
    { url: `https://open.spotify.com/playlist/${id}?si=example` },
  );
  assert.throws(() => externalIntent("   "));
  assert.throws(() => externalIntent("x".repeat(201)));
});
test("snapshot groups use local calendar days, keep service order, nullable dates and signed draft difference", async () => {
  const m = await import("../src/pages/workshop/tools/model.ts");
  const now = new Date(2026, 9, 15, 12),
    today = new Date(2026, 9, 15, 8),
    yesterday = new Date(2026, 9, 14, 23);
  const rows = [
    { id: 3, created_at: today.toISOString() },
    { id: 2, created_at: yesterday.toISOString() },
    { id: 1, created_at: null },
  ];
  assert.deepEqual(
    m
      .groupSnapshots(rows, now.getTime())
      .map((g) => [g.label, g.snapshots.map((s) => s.id)]),
    [
      ["Today", [3]],
      ["Yesterday", [2]],
      ["Older", [1]],
    ],
  );
  assert.equal(m.snapshotType("auto_pre_commit"), "Workshop backup");
  assert.equal(m.snapshotType("manual"), "Manual");
  assert.equal(m.trackDifference(5, 3), "+2 tracks");
  assert.equal(m.trackDifference(3, 3), "Same track count");
  assert.equal(m.trackDifference(1, 3), "−2 tracks");
  assert.equal(m.duration(null), "Duration unavailable");
  assert.equal(m.duration(183000), "3:03");
});
test("naive lock expiry uses server UTC rather than the browser timezone", async () => {
  const { resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const row = { key: "a", uri: "spotify:track:0000000000000000000001" };
  const lock = {
    id: 1,
    spotify_playlist_id: "target",
    track_uri: row.uri,
    position: 0,
    lock_tier: "standard",
    created_at: null,
    expires_at: "2026-01-01T12:00:00",
  };
  assert.deepEqual(
    resolveLocks([row], [row], [lock], new Map(), Date.parse("2026-01-01T13:00:00Z")).held,
    {},
  );
  assert.deepEqual(
    resolveLocks([row], [row], [lock], new Map(), Date.parse("2026-01-01T11:00:00Z")).held,
    { a: true },
  );
});
test("resolveLocks holds the pinned copy only, reports a conflict when it cannot tell", async () => {
  const { resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const rows = [
    { key: "k", uri: "u:k" },
    { key: "o", uri: "u:dup" },
    { key: "n", uri: "u:dup" },
  ];
  const pin = (id, position) => ({
    id, track_uri: "u:dup", position, lock_tier: "super", expires_at: null,
  });
  assert.deepEqual(resolveLocks(rows, rows, [pin(1, 1)]).held, { o: true });
  assert.deepEqual(resolveLocks(rows, rows, [pin(1, 2)]).byKey.n.id, 1);
  const lost = resolveLocks(rows, rows, [pin(1, 0)]);
  assert.deepEqual(lost.held, {});
  assert.deepEqual(Object.keys(lost.conflicts), ["1"]);
  assert.deepEqual(
    resolveLocks(rows, rows, [pin(1, 0)], new Map([[1, "n"]])).held,
    { n: true },
  );
  assert.deepEqual(resolveLocks(rows, rows.slice(0, 2), [pin(1, 2)]).held, {});
  const expired = { ...pin(1, 1), lock_tier: "standard", expires_at: "2000-01-01T00:00:00Z" };
  assert.deepEqual(resolveLocks(rows, rows, [expired]).held, {});
});
test("resolveLocks follows the pinned copy's added_at when Spotify swaps duplicates", async () => {
  const { resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const old = "2026-10-16T00:00:00Z", fresh = "2026-12-11T23:42:00Z";
  // After reload the NEW copy sits at slot 2, where the pin was set.
  const rows = [
    { key: "k", uri: "u:k", added_at: "2026-01-01T00:00:00Z" },
    { key: "n", uri: "u:dup", added_at: fresh },
    { key: "o", uri: "u:dup", added_at: old },
  ];
  const pin = (extra) => ({
    id: 1, track_uri: "u:dup", position: 1, lock_tier: "standard",
    created_at: "2026-12-11T23:30:00Z", expires_at: "2027-01-10T23:30:00Z", ...extra,
  });
  const fp = resolveLocks(rows, rows, [pin({ added_at: old })], new Map([[1, "n"]]));
  assert.deepEqual(fp.held, { o: true });
  assert.deepEqual(fp.conflicts, {});
  // Legacy pin: only the copy added before the pin was made qualifies.
  assert.deepEqual(resolveLocks(rows, rows, [pin({})]).held, { o: true });
  // The cached row and saved slot disagree, so the tie stays unresolved.
  const same = rows.map((r) => (r.uri === "u:dup" ? { ...r, added_at: old } : r));
  const tie = resolveLocks(
    same, same, [pin({ added_at: old, position: 0 })], new Map([[1, "n"]]),
    undefined, undefined, "observed-revision",
  );
  assert.deepEqual(tie.held, {});
  assert.equal(Object.keys(tie.conflicts).length, 1);
  // Its row is gone: nothing held, no conflict, never moved to another copy.
  const gone = resolveLocks(rows, rows.slice(0, 2), [pin({ added_at: old })]);
  assert.deepEqual(gone.held, {});
  assert.deepEqual(gone.conflicts, {});
});
test("a dated pin is unresolved when its only possible copy has no date", async () => {
  const { resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const unknown = { key: "unknown", uri: "u:dup", added_at: null };
  const other = { ...unknown, key: "other", added_at: "2026-02-01T00:00:00Z" };
  const pin = {
    id: 1, track_uri: unknown.uri, position: 0, lock_tier: "super",
    expires_at: null, added_at: "2026-01-01T00:00:00Z",
  };
  for (const rows of [[unknown], [unknown, other]]) {
    const unresolved = resolveLocks(rows, rows, [pin]);
    assert.deepEqual(unresolved.held, {});
    assert.match(unresolved.conflicts[pin.id], /^Workshop cannot tell which copy/);
  }
  const removed = resolveLocks([other], [other], [pin]);
  assert.deepEqual(removed.held, {});
  assert.deepEqual(removed.conflicts, {});
});
test("resolveLocks: the one copy predating a legacy pin beats a reassigned key and the slot", async () => {
  const { resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const rows = [
    { key: "a", uri: "u:dup", added_at: "2026-10-16T00:00:00Z" },
    { key: "b", uri: "u:dup", added_at: "2026-12-11T23:42:00Z" },
  ];
  const pin = {
    id: 1, track_uri: "u:dup", position: 1, lock_tier: "super", expires_at: null,
    created_at: "2026-12-11T23:30:00Z",
  };
  assert.deepEqual(resolveLocks(rows, rows, [pin], new Map([[1, "b"]])).held, { a: true });
  // The predating copy was removed from the draft: hold nothing, never the later one.
  const gone = resolveLocks(rows, rows.slice(1), [pin], new Map([[1, "b"]]));
  assert.deepEqual(gone.held, {});
  assert.deepEqual(gone.conflicts, {});
});
test("a legacy pin uses its saved slot for identical predating dates and refuses an unknown-date sibling", async () => {
  const { resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const old = "2026-10-16T00:00:00Z";
  const first = { key: "a", uri: "u:dup", added_at: old };
  const atSlot = { ...first, key: "b" };
  const pin = {
    id: 1, track_uri: first.uri, position: 1, lock_tier: "super",
    expires_at: null, created_at: "2026-12-11T23:30:00Z",
  };
  const known = new Map([[pin.id, first.key]]);
  for (const legacy of [pin, { ...pin, added_at: null }]) {
    const ties = [first, atSlot];
    const resolved = resolveLocks(ties, ties, [legacy], known);
    assert.equal(resolved.byKey.b.id, pin.id);
    assert.deepEqual(resolved.held, { b: true });
    assert.deepEqual(resolved.conflicts, {});

    const mixed = [first, { ...atSlot, added_at: null }];
    const unresolved = resolveLocks(mixed, mixed, [legacy], known);
    assert.deepEqual(unresolved.held, {});
    assert.match(unresolved.conflicts[pin.id], /cannot tell which copy/);
  }
});
test("removing either same-date copy preserves the pin's baseline identity", async () => {
  const { resolveLocks } = await import("../src/pages/workshop/tools/model.ts");
  const first = { key: "a", uri: "u:dup", added_at: "2026-10-16T00:00:00Z" };
  const pinned = { ...first, key: "b" };
  const readded = { ...first, key: "new" };
  const baseline = [first, pinned];
  const pin = {
    id: 1, track_uri: pinned.uri, position: 1, lock_tier: "super",
    expires_at: null, added_at: pinned.added_at,
  };
  const known = new Map([[pin.id, pinned.key]]);
  const resolve = (working, cached, currentPin = pin, snapshotId = "observed-revision") =>
    resolveLocks(baseline, working, [currentPin], cached, undefined, undefined, snapshotId);
  assert.deepEqual(resolve([pinned], known).held, { b: true });
  assert.deepEqual(resolve(baseline, new Map()).held, {});
  const staleKey = new Map([[pin.id, first.key]]);
  assert.deepEqual(resolve(baseline, staleKey).held, {});
  for (const working of [[first], [first, readded]]) {
    const result = resolve(working, known);
    assert.deepEqual(result.held, {});
    assert.deepEqual(result.conflicts, {});
  }
  const ambiguous = resolve([first], known, { ...pin, position: 5 });
  assert.deepEqual(ambiguous.held, {});
  assert.match(ambiguous.conflicts[pin.id], /cannot tell which copy/);
});
