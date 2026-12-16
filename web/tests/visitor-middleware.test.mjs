import assert from "node:assert/strict";
import test from "node:test";
import visitor from "../edge/visitor.ts";

// A fixed test value, never a deployed one, and documentation addresses (RFC 5737).
const value = "fixture-edge-origin-value-8c2f6a1e5b3d7094";
const address = "203.0.113.42";
const claimed = {
  "x-raccoon-visitor-authorization": "198.51.100.9", "x-raccoon-origin-authorization": "chosen-value",
  "x-raccoon-test": "reserved-test", "x-middleware-request-test": "reserved-test",
};

function withValue(setting, run) {
  const previous = process.env.EDGE_ORIGIN_SECRET;
  if (setting === undefined) delete process.env.EDGE_ORIGIN_SECRET;
  else process.env.EDGE_ORIGIN_SECRET = setting;
  try {
    run();
  } finally {
    if (previous === undefined) delete process.env.EDGE_ORIGIN_SECRET;
    else process.env.EDGE_ORIGIN_SECRET = previous;
  }
}

function request(path, headers = {}, ip = address) {
  return new Request(`https://site.example.invalid${path}`, { headers: { ...(ip ? { "x-real-ip": ip } : {}), ...headers } });
}

// The request headers routing continues with: the names the response lists in
// x-middleware-override-headers, each valued by its x-middleware-request- header.
function continuedWith(response) {
  assert.equal(response.headers.get("x-middleware-next"), "1");
  const names = response.headers.get("x-middleware-override-headers");
  assert.notEqual(names, null);
  return Object.fromEntries(names.split(",").map((name) => [name, response.headers.get(`x-middleware-request-${name}`)]));
}

test("a forwarded request continues with the visitor's address and the shared value, and its other headers", () => {
  withValue(value, () => {
    for (const path of [
      "/api",
      "/api/session",
      "/mcp",
      "/mcp/",
      "/.well-known/oauth-protected-resource/mcp",
      "/.well-known/oauth-authorization-server",
      "/login",
      "/logout/",
      "/health",
      "/auth/google/callback",
      "/spotify/connect",
      "/spotify/callback/",
      // The route matches without regard to case, and so does the middleware.
      "/API/session",
      "/Login",
      "/LOGIN/",
      "/HEALTH",
    ]) {
      const headers = continuedWith(visitor(request(path, {
        cookie: "session=example", forwarded: `for=${address}`, "x-forwarded-for": address, "x-vercel-forwarded-for": address,
      })));
      assert.equal(headers["x-raccoon-visitor-authorization"], address, path);
      assert.equal(headers["x-raccoon-origin-authorization"], value, path);
      assert.equal(headers.cookie, "session=example", path);
      for (const name of ["forwarded", "x-forwarded-for", "x-real-ip", "x-vercel-forwarded-for"])
        assert.equal(headers[name], undefined, path);
    }
  });
});

test("a routine review preserves the client's date warning capability through the API proxy", () => {
  withValue(value, () => {
    const headers = continuedWith(visitor(request("/api/schedules/1/run-context", {
      "x-run-review-version": "2", "x-spotify-grant-scope": "b".repeat(64),
    })));
    assert.equal(headers["x-run-review-version"], "2");
    assert.equal(headers["x-spotify-grant-scope"], "b".repeat(64));
  });
});

test("values the request carried in either header are replaced", () => {
  withValue(value, () => {
    const headers = continuedWith(visitor(request("/login", claimed)));
    assert.equal(headers["x-raccoon-visitor-authorization"], address);
    assert.equal(headers["x-raccoon-origin-authorization"], value);
    assert.equal(headers["x-raccoon-test"], undefined);
    assert.equal(headers["x-middleware-request-test"], undefined);
  });
});

test("a missing or malformed credential or missing address forwards no private address headers", () => {
  for (const [setting, ip] of [
    [undefined, address], ["", address], ["short", address],
    [value + "\n", address], ["a".repeat(32) + "\nb", address], [value, null],
  ]) {
    withValue(setting, () => {
      const headers = continuedWith(visitor(request("/api/session", {
        ...claimed, forwarded: `for=${address}`, "x-forwarded-for": address, "x-vercel-forwarded-for": address,
        "x-public-test": "visible",
      }, ip)));
      assert.deepEqual(headers, { "x-public-test": "visible" });
    });
  }
});

test("a path the site does not forward is left alone", () => {
  withValue(value, () => {
    for (const path of ["/", "/library", "/login-help", "/Login-Help", "/apiary", "/APIARY", "/.well-known/security.txt", "/.well-known/oauth-authorization-server/x", "/.well-known/oauth-protected-resource", "/spotify/other", "/visitor"]) {
      const response = visitor(request(path, claimed));
      assert.equal(response.headers.get("x-middleware-next"), "1", path);
      assert.equal(response.headers.get("x-middleware-override-headers"), null, path);
      assert.ok(![...response.headers.keys()].some((name) => name.startsWith("x-middleware-request-")), path);
    }
  });
});
