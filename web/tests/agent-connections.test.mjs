import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createApiClient } from "../src/api/client.ts";
import { ApiRequestError, NetworkError, isOutcomeUnknown } from "../src/api/errors.ts";
import {
  claudeCodeCommand, claudeConnectorSetup, codexCommand, createGrant, decide, describeHistory, describeRun,
  endpointUrl, grantStatus, oauthCallback, oauthClients, parseGrant, parseHistory, readConsent, readCliSessions, parseConsent,
  parseOverview, refPrefix, readHistory, readOverview, readRun, revokeGrant, rotateGrant, setAccess, setWriteAccess, validRunRef,
} from "../src/pages/agent/model.ts";

const REF = "AAAAAAAAAAAAAAAAAAAAAA";
const RUN = "A".repeat(32);
const TOKEN = "sfa1_" + "B".repeat(43);
const grant = (extra = {}) => ({
  ref: REF, label: "Laptop", scope: "workspace:read", token_class: "manual", state: "active",
  created_at: "2026-12-04T10:00:00", expires_at: "2027-01-03T10:00:00", last_used_at: null, ended_at: null,
  end_reason: null, ...extra,
});
const overview = (extra = {}) => ({
  enabled: true, scopes: ["workspace:read"],
  limits: { max_active_grants: 5, default_lifetime_days: 30, max_lifetime_days: 90, history_retention_days: 90 },
  grants: [grant()], ...extra,
});
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
function harness(handler) {
  const calls = [];
  const api = createApiClient({
    getCsrfToken: () => "csrf-1",
    transport: async (path, init) => { calls.push({ path, init }); return handler(path, init, calls.length); },
  });
  return { api, calls };
}

test("owner reads are GETs on the documented paths, uncached, with the cursor as a query value", async () => {
  const { api, calls } = harness((path) => json(path.includes("history") ? { items: [], next_cursor: null } : overview()));
  assert.equal((await readOverview(api)).grants[0].label, "Laptop");
  await readHistory(api, "42");
  assert.deepEqual(calls.map((c) => [c.init.method, c.path]), [
    ["GET", "/api/agent-connections"], ["GET", "/api/agent-connections/history?limit=25&before=42"],
  ]);
  assert.ok(calls.every((c) => c.init.cache === "no-store"));
});

test("mutations carry the CSRF header and JSON body, and the token is only in the response", async () => {
  const { api, calls } = harness((path) => json({ success: true, message: "ok", grant: grant(), token: TOKEN }, path.endsWith("grants") ? 201 : 200));
  const issued = await createGrant(api, "Laptop", 7);
  assert.equal(issued.token, TOKEN);
  await rotateGrant(api, REF, 30);
  for (const call of calls) {
    assert.equal(call.init.method, "POST");
    assert.equal(call.init.headers.get("X-CSRFToken"), "csrf-1");
    assert.equal(call.init.cache, "no-store");
    assert.ok(!call.path.includes(TOKEN) && !String(call.init.body).includes(TOKEN));
  }
  assert.equal(calls[0].path, "/api/agent-connections/grants");
  assert.deepEqual(JSON.parse(calls[0].init.body), { label: "Laptop", expires_in_days: 7 });
  assert.equal(calls[1].path, `/api/agent-connections/grants/${REF}/rotate`);
});

test("a malformed token, grant or reference is a protocol failure, not a displayed secret", async () => {
  const { api } = harness(() => json({ success: true, grant: grant(), token: "not-a-token" }, 201));
  await assert.rejects(createGrant(api, "x", 7), /incomplete/);
  assert.throws(() => parseGrant(grant({ scope: "reorder:confirm" })));
  assert.throws(() => parseGrant(grant({ ref: "../x" })));
  assert.throws(() => parseOverview(overview({ scopes: ["reorder:confirm"] })));
  assert.throws(() => parseHistory({ items: [{ kind: "call", grant_ref: null, occurred_at: "2026-12-04T10:00:00", tool: null, result_class: null, duration_ms: null, run_ref: "bad/ref" }], next_cursor: null }));
  await assert.rejects(rotateGrant(api, "../x", 7), TypeError);
  await assert.rejects(revokeGrant(api, "a/b"), TypeError);
});

test("a lost mutation response is reported as an unknown outcome; a refusal is not", async () => {
  const lost = harness(() => { throw new TypeError("network"); });
  const error = await createGrant(lost.api, "x", 7).catch((e) => e);
  assert.ok(error instanceof NetworkError);
  assert.equal(isOutcomeUnknown(error), true);
  const refused = harness(() => json({ success: false, error_code: "bad_request", message: "Check the name and lifetime.", category: "error" }, 400));
  const refusal = await createGrant(refused.api, "", 7).catch((e) => e);
  assert.ok(refusal instanceof ApiRequestError);
  assert.equal(isOutcomeUnknown(refusal), false);
  const unconfirmed = harness(() => json({ success: false, error_code: "x", message: "The change could not be confirmed.", category: "error" }, 503));
  assert.equal(isOutcomeUnknown(await setAccess(unconfirmed.api, true).catch((e) => e)), true);
});

test("a 404 from a default-off installation surfaces as a 404 and enable confirms its state", async () => {
  const off = harness(() => json({ success: false, error_code: "not_found", message: "Not found.", category: "error" }, 404));
  const error = await readOverview(off.api).catch((e) => e);
  assert.equal(error.status, 404);
  const on = harness(() => json({ success: true, message: "on", enabled: true }));
  assert.equal(await setAccess(on.api, true), true);
  await assert.rejects(setAccess(harness(() => json({ success: true, enabled: false })).api, true), /incomplete/);
});

test("revocation confirmation must identify the requested grant and confirm it ended", async () => {
  const receipt = (row) => harness(() => json({ success: true, message: "Connection revoked.", grant: row })).api;
  assert.equal((await revokeGrant(receipt(grant({ state: "revoked" })), REF)).state, "revoked");
  await assert.rejects(revokeGrant(receipt(grant()), REF), /incomplete/);
  await assert.rejects(revokeGrant(receipt(grant({ ref: "B".repeat(22), state: "revoked" })), REF), /incomplete/);
});

test("confirmed changes defaults off and requires a receipt for the exact active connection", async () => {
  assert.equal(parseGrant(grant()).write_enabled, false);
  assert.equal(parseGrant(grant({ write_enabled: true })).write_enabled, true);
  assert.throws(() => parseGrant(grant({ write_enabled: "true" })), /incomplete/);
  const { api, calls } = harness((_path, init) => json({
    success: true, grant: grant(JSON.parse(init.body)),
  }));
  assert.equal((await setWriteAccess(api, REF, true)).write_enabled, true);
  assert.equal((await setWriteAccess(api, REF, false)).write_enabled, false);
  assert.equal(calls.length, 2);
  for (const [index, call] of calls.entries()) {
    assert.equal(call.path, `/api/agent-connections/grants/${REF}/write-access`);
    assert.equal(call.init.method, "POST");
    assert.equal(call.init.headers.get("X-CSRFToken"), "csrf-1");
    assert.equal(call.init.cache, "no-store");
    assert.deepEqual(JSON.parse(call.init.body), { write_enabled: index === 0 });
  }
  await assert.rejects(setWriteAccess(api, "../x", true), TypeError);
  const receipt = (row) => harness(() => json({ success: true, grant: row })).api;
  await assert.rejects(setWriteAccess(receipt(grant()), REF, false), /incomplete/);
  await assert.rejects(setWriteAccess(receipt(grant({ write_enabled: false })), REF, true), /incomplete/);
  await assert.rejects(setWriteAccess(receipt(grant({ write_enabled: true, ref: "B".repeat(22) })), REF, true), /incomplete/);
  await assert.rejects(setWriteAccess(receipt(grant({ write_enabled: true, state: "revoked" })), REF, true), /incomplete/);
});

test("the endpoint must be a clean public URL and instructions never contain a token", () => {
  assert.equal(endpointUrl("https://raccoon.example.test/mcp"), "https://raccoon.example.test/mcp");
  assert.equal(endpointUrl("http://127.0.0.1:5000/mcp"), "http://127.0.0.1:5000/mcp");
  for (const bad of [null, "", "http://raccoon.example.test/mcp", "https://u:p@raccoon.example.test/mcp",
    "https://raccoon.example.test/mcp?token=x", "https://raccoon.example.test/mcp#x", "https://raccoon.example.test/other", "javascript:alert(1)"])
    assert.equal(endpointUrl(bad), null, String(bad));
  const command = claudeCodeCommand("https://raccoon.example.test/mcp");
  assert.match(command, /--transport http/);
  assert.match(command, /\$\{RACCOON_AGENT_TOKEN\}/);
  assert.ok(!command.includes("sfa1_"));
  const codex = codexCommand("https://raccoon.example.test/mcp");
  assert.equal(codex, "codex mcp add raccoon --url https://raccoon.example.test/mcp --bearer-token-env-var RACCOON_AGENT_TOKEN");
  assert.ok(!codex.includes("sfa1_") && !codex.includes("Bearer"));
});

test("history wording is fixed and carries no free text", () => {
  const item = { kind: "call", grant_ref: REF, occurred_at: "2026-12-04T10:00:00", tool: "get_operation_status", result_class: "not_found", duration_ms: 4, run_ref: null };
  assert.equal(describeHistory(item), "Read run status: Not found");
  assert.equal(describeHistory({ ...item, tool: "draft_routine", result_class: "ok" }), "Draft routine: Succeeded");
  assert.equal(describeHistory({ ...item, tool: "draft_playlist_setup", result_class: "ok" }), "Draft playlist setup: Succeeded");
  assert.equal(describeHistory({ ...item, tool: "apply_preview", result_class: "ok" }),
    "Confirmation received. Check Activity for the outcome.");
  assert.equal(describeHistory({ ...item, tool: "apply_preview", result_class: "review_expired" }), "Apply confirmed preview: Preview expired");
  assert.equal(describeHistory({ ...item, tool: "draft_routine_graph", result_class: "ok" }), "Draft routine graph: Succeeded");
  assert.equal(describeHistory({ ...item, tool: "resolve_playlist", result_class: "ok" }), "Look up playlist: Succeeded");
  assert.equal(describeHistory({ ...item, tool: "get_playlist_setup", result_class: "not_found" }), "Check playlist setup: Not found");
  assert.equal(describeHistory({ ...item, tool: "<script>", result_class: "x" }), "Unknown tool: Unknown result");
  assert.equal(describeHistory({ ...item, kind: "grant_rotated" }), "Token replaced");
});

test("run detail: references are checked before a request and the server's verified effect decides what is shown", async () => {
  assert.equal(validRunRef(RUN), true);
  assert.equal(validRunRef(REF), false);  // a 22-character grant reference is not a run reference
  assert.equal(validRunRef("../../x"), false);
  const calls = [];
  const serve = (state, effect, run_ref = RUN, resolution = "open", action = "review_restore") => createApiClient({ transport: async (path) => {
    calls.push(path);
    return json({ success: true, message: "ok", run_ref, operation: reduced(state), effect,
      attention_resolution: resolution, next_action: action });
  } });
  await assert.rejects(readRun(serve("succeeded", "unknown"), "../../api/x"), TypeError);
  assert.equal(calls.length, 0);
  const { operation, effect, nextAction } = await readRun(serve("needs_attention", "unknown"), RUN);
  assert.equal(nextAction, "review_restore");
  assert.deepEqual(calls, [`/api/activity/runs/${RUN}`]);
  assert.equal(effect, "unknown");
  const view = describeRun(operation, true, effect);
  assert.equal(view.uncertain, true);
  assert.match(view.notes.join(" "), /could not be verified/);
  assert.match(view.notes.join(" "), /Spotify is disconnected/);
  assert.match(describeRun(operation, true, effect, "none", true).notes.join(" "), /Your Spotify connection is broken/);
  // The state alone never implies the playlist is as expected.
  const done = { ...operation, state: "succeeded", result: null };
  assert.equal(describeRun(done, false, "target_verified").uncertain, false);
  assert.equal(describeRun(done, false, "unknown").uncertain, true);
  assert.match(describeRun(done, false, "unknown").notes.join(" "), /could not be verified/);
  assert.equal(describeRun(done, false, "partial_known").uncertain, true);
  for (const [verified, sentence] of [
    ["unchanged_verified", "Nothing was changed."],
    ["inbox_verified", "New songs were added to the Inbox. No playlist was changed."],
  ]) {
    const run = await readRun(serve("succeeded", verified, RUN, "none", "none"), RUN);
    assert.deepEqual(describeRun(run.operation, false, run.effect), { title: "Completed", uncertain: false, notes: [sentence] });
  }
  const back = { ...operation, state: "rolled_back", result: { target_status: "partial" } };
  assert.equal(describeRun(back, false, "baseline_verified").uncertain, false);  // settled proof outranks the original partial
  assert.match(describeRun(back, false, "baseline_verified").notes.join(" "), /original order/);
  assert.equal(describeRun(back, false, "partial_known").uncertain, true);
  assert.match(describeRun(back, false, "partial_known").notes.join(" "), /rolled back, but some steps were kept/);
  assert.equal(describeRun({ ...back, state: "compensating" }, false, "unknown").uncertain, true);
  const hist = describeRun(operation, false, "target_verified");  // needs_attention, order verified, history unconfirmed
  assert.equal(hist.title, "Needs your attention");
  assert.equal(hist.uncertain, false);
  assert.match(hist.notes.join(" "), /verified the playlist change but couldn't confirm its saved history/);
  assert.doesNotMatch(hist.notes.join(" "), /could not be verified|unconfirmed/);
  const baseHist = describeRun({ ...operation, result: { target_status: "partial" } }, false, "baseline_verified");
  assert.equal(baseHist.title, "Needs your attention");  // rolled back to the original order; only history is unconfirmed
  assert.equal(baseHist.uncertain, false);
  assert.match(baseHist.notes.join(" "), /back at its original order, but raccoon\.fm couldn't confirm its saved history/);
  assert.doesNotMatch(baseHist.notes.join(" "), /could not be verified|verified the playlist change/);
  assert.equal(describeRun(operation, false, "partial_known").uncertain, true);  // retained steps stay uncertain
  for (const state of ["queued", "running"]) {
    const live = describeRun({ ...operation, state }, false, "unknown");
    assert.equal(live.uncertain, false);
    assert.match(live.notes.join(" "), /still in progress/);
    assert.doesNotMatch(live.notes.join(" "), /could not be verified/);
  }
  assert.equal(describeRun(operation, false, "partial_known").uncertain, true);
  await assert.rejects(readRun(serve("succeeded", "unknown", "B".repeat(32)), RUN), /incomplete/);
  await assert.rejects(readRun(serve("succeeded", "perfect"), RUN), /incomplete/);
  for (const [resolution, title] of [["restored", "Restoration verified"], ["accepted_current_order", "Current order accepted"]]) {
    const run = await readRun(serve("needs_attention", "unknown", RUN, resolution, "none"), RUN);
    const resolved = describeRun(run.operation, false, run.effect, run.resolution);
    assert.equal(resolved.uncertain, false);
    assert.equal(resolved.title, title);
    assert.equal(run.nextAction, "none");
  }
  await assert.rejects(readRun(serve("needs_attention", "unknown", RUN, "open", "retry"), RUN), /incomplete/);
  await assert.rejects(readRun(serve("succeeded", undefined), RUN), /incomplete/);
});

function reduced(state) {
  return {
    id: 7, kind: "reorder", state, targets: [], started_at: "2026-12-04T10:00:00", completed_at: null, progress: {},
    recovery: { available: false, action: null, reason: null },
    result: state === "needs_attention" ? { success: false, category: "error", error_code: "needs_attention", retryable: false, target_status: "unknown", message: "Outcome unknown." } : null,
  };
}

test("session accepts an older server without endpoint metadata and rejects a malformed URL field", async () => {
  const signedIn = JSON.parse(await readFile(new URL("../fixtures/valid/session-signed-in.json", import.meta.url), "utf8"));
  const read = (body) => createApiClient({ transport: async () => json(body) }).getSession();
  assert.equal((await read(signedIn)).features, undefined);
  const session = await read({ ...signedIn, features: { mcp_url: "https://raccoon.example.test/mcp" } });
  assert.equal(session.features.mcp_url, "https://raccoon.example.test/mcp");
  await assert.rejects(read({ ...signedIn, features: { mcp_url: false } }), /incomplete/);
});

test("the settings link, route and run page follow the documented rules", async () => {
  const settings = await readFile(new URL("../src/app/settings-routes.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(settings, /features\?\.agent_connections/);
  assert.match(settings, /path: "\/settings\/agent-connections"/);
  assert.match(settings, /Agent connections<\/Link>/);
  const activity = await readFile(new URL("../src/app/activity-routes.tsx", import.meta.url), "utf8");
  assert.match(activity, /\/activity\/runs\/:runRef/);
  for (const file of ["AgentConnectionsPage.tsx", "AgentConsentPage.tsx", "AgentSetup.tsx", "RunPage.tsx", "model.ts"]) {
    const source = await readFile(new URL(`../src/pages/agent/${file}`, import.meta.url), "utf8");
    assert.doesNotMatch(source, /localStorage|sessionStorage|indexedDB|console\.|document\.cookie|navigate\([^)]*token/i, file);
  }
});

const URL_ = "https://raccoon.example.test/mcp";
test("terminal setup preserves both browser sign-in commands without including a secret", () => {
  assert.equal(oauthClients.claude.add(URL_),
    `claude mcp add --transport http --scope user --client-id https://claude.ai/oauth/claude-code-client-metadata raccoon-web ${URL_}`);
  assert.equal(oauthClients.claude.login, "claude mcp login raccoon-web");
  assert.equal(oauthClients.codex.add(URL_), `codex mcp add raccoon-web --url ${URL_}`);
  assert.equal(oauthClients.codex.login, "codex mcp login raccoon-web");
  // The manual-token entry keeps its own name, so the two never collide.
  assert.match(codexCommand(URL_), /^codex mcp add raccoon --url /);
  assert.equal(refPrefix(grant()), "AAAAAA");
});

test("Claude custom connector setup only sends the fixed public raccoon.fm endpoint", () => {
  assert.deepEqual(claudeConnectorSetup("https://raccoon.fm/mcp"), {
    href: "https://claude.ai/customize/connectors?modal=add-custom-connector&connectorName=raccoon.fm&connectorUrl=https%3A%2F%2Fraccoon.fm%2Fmcp",
    endpoint: "https://raccoon.fm/mcp",
  });
  for (const other of [
    URL_, "http://127.0.0.1:5000/mcp", "http://localhost:5000/mcp", "https://192.168.0.1/mcp",
    "https://private.raccoon.fm/mcp", "https://raccoon.fm.example.test/mcp", "https://raccoon.fm:8443/mcp",
    "https://name@raccoon.fm/mcp", "https://raccoon.fm/mcp?private=x", "https://raccoon.fm/mcp#private",
  ]) assert.equal(claudeConnectorSetup(other), null, other);
});

test("an older payload still parses, and a connection shows connected only after its first verified read", () => {
  assert.equal(parseOverview(overview()).oauth_enabled, false);
  assert.equal(parseOverview(overview({ oauth_enabled: true })).oauth_enabled, true);
  const waiting = parseGrant(grant({ token_class: "oauth" }));
  assert.equal(waiting.verified_read_at, null);
  assert.equal(grantStatus(waiting), "Waiting for first read");
  assert.equal(grantStatus(parseGrant(grant({ token_class: "oauth", verified_read_at: "2026-12-04T11:00:00", last_used_at: "2026-12-05T11:00:00" }))), "Connected");
  assert.equal(grantStatus(parseGrant(grant({ token_class: "oauth", verified_read_at: "2026-12-04T11:00:00", state: "revoked" }))), "Revoked");
  assert.equal(grantStatus(parseGrant(grant({ token_class: "oauth", state: "expired" }))), "Expired");
  assert.equal(grantStatus(parseGrant(grant({ token_class: "oauth", verified_read_at: "2026-12-04T11:00:00" })), false), "Unavailable");
  assert.equal(grantStatus(parseGrant(grant({ token_class: "oauth", state: "revoked" })), false), "Revoked");
  assert.equal(grantStatus(parseGrant(grant({ last_used_at: "2026-12-04T11:00:00" })), false), "Waiting for first read");
  assert.equal(grantStatus(parseGrant(grant({ verified_read_at: "2026-12-04T11:00:00" })), false), "Connected");
  assert.throws(() => parseGrant(grant({ token_class: "other" })));
});

test("consent is read and decided with the documented paths, and only known callbacks are followed", async () => {
  const callback = "http://localhost:53682/callback?code=abc&state=xyz";
  const { api, calls } = harness((path) => path.includes("consent")
    ? json({ client_name: "Claude Code", scope: "workspace:read", expires_at: "2026-12-04T10:10:00+00:00", replaceable: [{ ref: REF, label: "Claude Code (connected Dec 4)" }] })
    : json({ redirect_url: callback }));
  const consent = await readConsent(api, REF);
  assert.equal(consent.client_name, "Claude Code");
  assert.equal(calls[0].path, `/api/agent-oauth/consent?request=${REF}`);
  assert.equal(await decide(api, REF, true, null), callback);
  assert.deepEqual(JSON.parse(calls[1].init.body), { request: REF, allow: true });
  assert.equal(calls[1].init.headers.get("X-CSRFToken"), "csrf-1");
  await decide(api, REF, true, REF);
  assert.deepEqual(JSON.parse(calls[2].init.body), { request: REF, allow: true, replace_ref: REF });
  await assert.rejects(readConsent(api, "../x"), TypeError);
  await assert.rejects(decide(api, REF, true, "bad"), TypeError);
  for (const bad of [
    "https://localhost:53682/callback", "http://localhost/callback", "http://localhost:53682/other",
    "http://localhost:53682/callback/AAAAAAAAAAAA", "http://127.0.0.1:41000/callback/short",
    "http://127.1:41000/callback", "http://example.com:53682/callback", "http://u:p@localhost:53682/callback",
    "http://localhost:99999/callback", "http://localhost:53682/callback#x",
    "http://claude.ai/api/mcp/auth_callback", "https://claude.ai:443/api/mcp/auth_callback",
    "https://claude.ai/api/mcp/auth_callback/", "https://claude.ai/api/mcp/other/../auth_callback",
    "https://claude.ai/api/mcp/auth_callback?code=x#y", "https://claude.ai@evil.example/api/mcp/auth_callback",
    "https://claude.ai.evil.example/api/mcp/auth_callback", "https://u:p@claude.ai/api/mcp/auth_callback",
    "javascript:alert(1)", "", null,
  ])
    assert.equal(oauthCallback(bad), null, String(bad));
  const hostile = harness(() => json({ redirect_url: "https://evil.example/callback" }));
  await assert.rejects(decide(hostile.api, REF, false, null), /incomplete/);
});

test("both authorization and decline preserve the Claude and loopback callback parameters", async () => {
  for (const target of [
    "https://claude.ai/api/mcp/auth_callback",
    "http://localhost:53682/callback",
    "http://127.0.0.1:53682/callback",
    "http://127.0.0.1:41000/callback/AAAAAAAAAAAA",
  ]) {
    for (const allow of [true, false]) {
      const redirect = `${target}?${allow ? "code=abc" : "error=access_denied"}&state=encoded%2Bstate`;
      const { api, calls } = harness(() => json({ redirect_url: redirect }));
      assert.equal(await decide(api, REF, allow, null), redirect);
      assert.deepEqual(JSON.parse(calls[0].init.body), { request: REF, allow });
    }
  }
});

test("the session list accepts active OAuth grants only and CLI consent has no replacement picker", async () => {
  const session = grant({ token_class: "oauth" });
  const read = async grants => {
    const { api } = harness((path, init) => {
      assert.equal(path, "/api/cli-sessions");
      assert.equal(init.cache, "no-store");
      return json({ success: true, grants });
    });
    return readCliSessions(api, new AbortController().signal);
  };
  assert.deepEqual(await read([session]), [parseGrant(session)]);
  assert.equal((await read([{ ...session, label: "Raccoon CLI" }]))[0].label, "raccoon.fm CLI");
  for (const list of [[session, session], [grant()], [{ ...session, state: "revoked" }], [{ ...session, state: "expired" }]]) {
    await assert.rejects(read(list), /CLI sessions/);
  }
  for (const client_name of ["Raccoon CLI", "raccoon.fm CLI"]) {
    const consent = { client_name, scope: session.scope, expires_at: session.expires_at };
    assert.equal(parseConsent({ ...consent, replaceable: [] }).client_name, "raccoon.fm CLI");
    assert.throws(() => parseConsent({ ...consent, replaceable: [{ ref: session.ref, label: session.label }] }), /CLI consent/);
  }
});
