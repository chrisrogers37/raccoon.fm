import assert from "node:assert/strict";
import { mkdtemp, mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";
import { securityHeaders } from "../security-headers.ts";
import { buildVercelOutput } from "../scripts/build-vercel-output.mjs";

async function fixture(run) {
  const root = await mkdtemp(join(tmpdir(), "shuffify-static-output-"));
  try {
    await mkdir(join(root, "dist", "assets"), { recursive: true });
    await writeFile(join(root, "dist", "index.html"), "<main>Application</main>");
    await writeFile(join(root, "dist", "terms.html"), "<main>Terms</main>");
    await writeFile(join(root, "dist", "privacy.html"), "<main>Privacy</main>");
    await writeFile(join(root, "dist", "signin.html"), "<main>Sign in</main>");
    await writeFile(join(root, "dist", "assets", "app-example.js"), "export {};");
    await writeFile(join(root, ".env"), "EXAMPLE_SECRET=fake-value");
    await run(root);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
}

function destination(config, pathname) {
  for (const route of config.routes) {
    if (!route.dest) continue;
    const match = new RegExp(`^(?:${route.src})$`).exec(pathname);
    if (match) return route.dest.replace(/\$(\d+)/g, (_, index) => match[Number(index)] ?? "");
  }
}

test("API and root authentication paths route to the build-time origin before the SPA", async () => {
  await fixture(async (root) => {
    const config = await buildVercelOutput({ root, apiUrl: "https://api.example.invalid/" });
    const paths = ["/api", "/api/session", "/api/playlist/example/items", "/login", "/logout", "/health",
      "/auth/google/callback", "/spotify/connect", "/spotify/callback"];
    for (const path of [...paths, ...paths.slice(3).map((path) => `${path}/`)]) {
      assert.equal(destination(config, path), `https://api.example.invalid${path}`);
    }
    assert.equal(destination(config, "/mcp"), "https://api.example.invalid/mcp");
    assert.equal(destination(config, "/mcp/"), "https://api.example.invalid/mcp/");
    assert.equal(destination(config, "/mcp/other"), "/index.html");
    for (const path of ["/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server"])
      assert.equal(destination(config, path), `https://api.example.invalid${path}`);
    for (const path of ["/.well-known/security.txt", "/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server/x"])
      assert.equal(destination(config, path), "/index.html", path);
    assert.equal(destination(config, "/settings/agent-connections/authorize"), "/index.html");
    assert.equal(destination(config, "/library"), "/index.html");
    assert.equal(destination(config, "/workshop/example"), "/index.html");
    assert.equal(destination(config, "/login-help"), "/index.html");
    assert.equal(destination(config, "/callback"), "/index.html");
    assert.equal(destination(config, "/spotify/other"), "/index.html");
    assert.equal(destination(config, "/terms"), "/terms.html");
    assert.equal(destination(config, "/signin"), "/signin.html");
    assert.equal(destination(config, "/signin/"), "/signin.html");
    assert.equal(destination(config, "/privacy/"), "/privacy.html");
    const dynamic = config.routes.filter((route) => route.dest?.startsWith("https://"));
    for (const route of dynamic) {
      assert.deepEqual(route.transforms.filter((t) => t.type === "response.headers"), [
        { type: "response.headers", op: "delete", target: { key: { pre: "x-raccoon-" } } },
        { type: "response.headers", op: "delete", target: { key: { pre: "x-middleware-" } } },
      ]);
      for (const name of ["Cache-Control", "CDN-Cache-Control", "Vercel-CDN-Cache-Control"]) {
        assert.equal(route.headers[name], "no-store");
      }
    }
  });
});

test("visitor-keyed API and authentication routes reach the middleware before the API", async () => {
  await fixture(async (root) => {
    const config = await buildVercelOutput({ root, apiUrl: "https://api.example.invalid" });
    const middleware = config.routes.findIndex((route) => route.middlewarePath);
    assert.deepEqual(Object.keys(config.routes[middleware]).sort(), ["continue", "middlewarePath", "src"]);
    assert.equal(config.routes[middleware].middlewarePath, "visitor");
    assert.equal(config.routes[middleware].continue, true);
    assert.equal(config.routes.filter((route) => route.middlewarePath).length, 1);
    const forwarded = ["/api", "/api/session", "/api/waitlist", "/api/workshop/playlist/commit", "/api/workshop/playlist/preview-shuffle/other",
      "/mcp", "/mcp/", "/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server", "/login", "/logout/", "/health", "/auth/google/callback", "/spotify/connect", "/spotify/callback/"];
    const other = ["/", "/library", "/login-help", "/apiary", "/.well-known/security.txt", "/callback", "/spotify/other", "/mcp/other", "/terms", "/assets/app-example.js", "/visitor"];
    for (const path of [...forwarded, ...other]) {
      const firstRewrite = config.routes.findIndex((route) => route.dest && new RegExp(route.src, "i").test(path));
      const runs = middleware < firstRewrite && new RegExp(config.routes[middleware].src, "i").test(path);
      assert.equal(runs, forwarded.includes(path), path);
      assert.equal(runs, destination(config, path) === `https://api.example.invalid${path}`, path);
    }
  });
});

test("a full Workshop preview rewrites directly and the route removes internal headers in both directions", async () => {
  await fixture(async (root) => {
    const config = await buildVercelOutput({ root, apiUrl: "https://api.example.invalid" });
    const track = JSON.parse(await readFile(new URL("../../tests/fixtures/workshop_preview_track.json", import.meta.url), "utf8"));
    const body = JSON.stringify({ algorithm: "BasicShuffle", tracks: Array(10000).fill(track) });
    assert.ok(Buffer.byteLength(body) > 4.5 * 1024 ** 2 && Buffer.byteLength(body) < 8 * 1024 ** 2);
    const path = "/api/workshop/example-playlist/preview-shuffle";

    // A terminal external rewrite wins before the body-limited Edge function runs.
    const first = config.routes.find((route) =>
      (route.dest || route.middlewarePath) && new RegExp(route.src, "i").test(path));
    assert.equal(first.middlewarePath, undefined);
    assert.ok(!first.continue);
    assert.equal(destination(config, path), "https://api.example.invalid" + path);
    const markers = { "x-raccoon-test": "private", "x-middleware-request-test": "private", "x-public-test": "visible" };
    function transformed(type, headers) {
      const result = new Headers(headers);
      for (const rule of first.transforms.filter((t) => t.type === type)) {
        assert.equal(rule.op, "delete");
        for (const name of [...result.keys()]) if (name.startsWith(rule.target.key.pre)) result.delete(name);
      }
      return result;
    }
    const originRequest = new Request(destination(config, path), {
      method: "POST", body, headers: transformed("request.headers", markers),
    });
    assert.deepEqual([...originRequest.headers.keys()].filter((name) => name.startsWith("x-")), ["x-public-test"]);
    assert.equal((await originRequest.json()).tracks.length, 10000);
    const originResponse = new Response(null, { headers: markers });
    assert.deepEqual(Object.fromEntries(transformed("response.headers", originResponse.headers)), { "x-public-test": "visible" });
  });
});

test("the middleware is one Edge Runtime module that reads the shared value when it runs", async () => {
  await fixture(async (root) => {
    const previous = process.env.EDGE_ORIGIN_SECRET;
    process.env.EDGE_ORIGIN_SECRET = "fixture-value-at-build-5e0d7a";
    try {
      await buildVercelOutput({ root, apiUrl: "https://api.example.invalid" });
      const output = join(root, ".vercel", "output");
      for (const entry of await readdir(output, { recursive: true, withFileTypes: true })) {
        if (entry.isFile()) assert.ok(!(await readFile(join(entry.parentPath, entry.name), "utf8")).includes("fixture-value-at-build-5e0d7a"), entry.name);
      }
      const func = join(output, "functions", "visitor.func");
      assert.deepEqual((await readdir(func)).sort(), [".vc-config.json", "index.js"]);
      assert.deepEqual(JSON.parse(await readFile(join(func, ".vc-config.json"), "utf8")), {
        runtime: "edge", entrypoint: "index.js", envVarsInUse: ["EDGE_ORIGIN_SECRET"],
      });
      assert.doesNotMatch(await readFile(join(func, "index.js"), "utf8"), /^\s*import\b|\brequire\(/m);

      process.env.EDGE_ORIGIN_SECRET = "fixture-value-at-run-long-enough-91c4b2";
      const { default: middleware } = await import(pathToFileURL(join(func, "index.js")).href);
      const response = middleware(new Request("https://site.example.invalid/login", { headers: { "x-real-ip": "203.0.113.42" } }));
      assert.equal(response.headers.get("x-middleware-next"), "1");
      assert.equal(response.headers.get("x-middleware-request-x-raccoon-visitor-authorization"), "203.0.113.42");
      assert.equal(response.headers.get("x-middleware-request-x-raccoon-origin-authorization"), "fixture-value-at-run-long-enough-91c4b2");
    } finally {
      if (previous === undefined) delete process.env.EDGE_ORIGIN_SECRET;
      else process.env.EDGE_ORIGIN_SECRET = previous;
    }
  });
});

test("only built static files are copied and stale output is replaced", async () => {
  await fixture(async (root) => {
    await mkdir(join(root, ".vercel", "output", "static"), { recursive: true });
    await writeFile(join(root, ".vercel", "output", "static", "stale.txt"), "stale");
    const config = await buildVercelOutput({ root, apiUrl: "https://api.example.invalid" });
    assert.equal(config.version, 3);
    assert.equal(await readFile(join(root, ".vercel", "output", "static", "assets", "app-example.js"), "utf8"), "export {};");
    await assert.rejects(readFile(join(root, ".vercel", "output", "static", ".env")));
    await assert.rejects(readFile(join(root, ".vercel", "output", "static", "stale.txt")));
    assert.deepEqual(JSON.parse(await readFile(join(root, ".vercel", "output", "config.json"), "utf8")), config);
    const filesystem = config.routes.findIndex((route) => route.handle === "filesystem");
    const fallback = config.routes.findIndex((route) => route.dest === "/index.html");
    assert.ok(filesystem > 0 && filesystem < fallback);
    assert.ok(config.routes.slice(filesystem + 1, fallback).some((route) => route.status === 404));
  });
});

test("static responses use the strict application security policy", async () => {
  await fixture(async (root) => {
    const config = await buildVercelOutput({ root, apiUrl: "https://api.example.invalid" });
    const headers = config.routes[0].headers;
    assert.deepEqual(headers, securityHeaders);
    const { default: viteConfig } = await import("../vite.config.ts");
    assert.deepEqual(viteConfig({ command: "serve", mode: "production" }).preview.headers, headers);
    assert.equal(headers["X-Content-Type-Options"], "nosniff");
    assert.equal(headers["X-Frame-Options"], "DENY");
    assert.equal(headers["Referrer-Policy"], "strict-origin-when-cross-origin");
    assert.equal(headers["Strict-Transport-Security"], "max-age=31536000; includeSubDomains; preload");
    for (const directive of ["script-src 'self'", "style-src 'self'", "frame-ancestors 'none'", "connect-src 'self' https://*.scdn.co https://*.spotifycdn.com", "form-action 'self' https://accounts.spotify.com https://accounts.google.com"]) {
      assert.ok(headers["Content-Security-Policy"].includes(directive));
    }
    assert.ok(!headers["Content-Security-Policy"].includes("unsafe-inline"));
    const sources = headers["Content-Security-Policy"].split(";").flatMap((directive) => directive.trim().split(/\s+/).slice(1));
    assert.ok(sources.length > 0);
    assert.ok(!sources.some((source) => /^(?:[a-z]+:\/\/)?(?:[^/]*\.)?cdn\.jsdelivr\.net(?:[:/]|$)/.test(source)));
  });
});

for (const apiUrl of [undefined, "", "http://api.example.invalid", "https://alice:fake@api.example.invalid", "https://api.example.invalid/path", "https://api.example.invalid?secret=fake", "https://api.example.invalid/#fragment"]) {
  test(`invalid API origin refuses output: ${String(apiUrl)}`, async () => {
    await fixture(async (root) => {
      await assert.rejects(buildVercelOutput({ root, apiUrl }), /RAILWAY_API_URL/);
      await assert.rejects(readFile(join(root, ".vercel", "output", "config.json")));
    });
  });
}

test("release refuses unresolved contact in any built HTML before replacing output", async () => {
  await fixture(async (root) => {
    await mkdir(join(root, "dist", "extra"), { recursive: true });
    await writeFile(join(root, "dist", "extra", "legal.html"), "<main>Contact CONTACT_ADDRESS</main>");
    await assert.rejects(buildVercelOutput({ root, apiUrl: "https://api.example.invalid" }), /placeholder.*extra\/legal.html/i);
    await assert.rejects(readFile(join(root, ".vercel", "output", "config.json")));
  });
});

test("release refuses fixture code in built assets", async () => {
  await fixture(async (root) => {
    await writeFile(join(root, "dist", "assets", "fixture.js"), 'const token = "fixture-csrf";');
    await assert.rejects(buildVercelOutput({ root, apiUrl: "https://api.example.invalid" }), /fixture.*assets\/fixture.js/i);
  });
});

function resolvePath(config, pathname, files) {
  const headers = {};
  for (const route of config.routes) {
    if (route.handle === "filesystem") {
      if (files.includes(pathname)) return { destination: pathname, status: 200, headers };
      continue;
    }
    const match = new RegExp(route.src).exec(pathname);
    if (!match) continue;
    Object.assign(headers, route.headers);
    if (route.continue) continue;
    return {
      destination: route.dest?.replace(/\$(\d+)/g, (_, index) => match[Number(index)] ?? ""),
      status: route.status ?? 200,
      headers,
    };
  }
}

test("ordered output routing preserves files and public documents while missing assets stay 404", async () => {
  await fixture(async (root) => {
    const config = await buildVercelOutput({ root, apiUrl: "https://api.example.invalid" });
    const files = ["/assets/app-example.js", "/index.html", "/terms.html", "/privacy.html"];
    for (const file of files)
      assert.equal(resolvePath(config, file, files).destination, file);
    for (const path of ["/terms", "/terms/", "/privacy", "/privacy/"])
      assert.equal(resolvePath(config, path, files).destination, `${path.replace(/\/$/, "")}.html`);
    for (const path of ["/assets", "/assets/missing.js", "/fonts/missing.woff2", "/images/missing.svg", "/nested/missing.css", "/missing.ico"]) {
      assert.equal(resolvePath(config, path, files).status, 404, path);
      assert.equal(resolvePath(config, path, files).destination, undefined, path);
    }
    for (const path of ["/", "/library", "/workshop/target", "/settings", "/routines", "/playlist/target/setup", "/apiary", "/login-help"])
      assert.equal(resolvePath(config, path, files).destination, "/index.html", path);
    const api = resolvePath(config, "/api/operations/exact-id", files);
    assert.equal(api.destination, "https://api.example.invalid/api/operations/exact-id");
    assert.equal(api.headers["Cache-Control"], "no-store");
    assert.equal(api.headers["CDN-Cache-Control"], "no-store");
    assert.equal(api.headers["Vercel-CDN-Cache-Control"], "no-store");
    assert.equal(api.headers["Content-Security-Policy"], securityHeaders["Content-Security-Policy"]);
  });
});

test("release refuses inline HTML behavior and incomplete public output", async () => {
  await fixture(async (root) => {
    await writeFile(join(root, "dist", "privacy.html"), '<main style="color:red">Privacy</main>');
    await assert.rejects(buildVercelOutput({ root, apiUrl: "https://api.example.invalid" }), /Inline behavior/);
  });
  await fixture(async (root) => {
    await rm(join(root, "dist", "terms.html"));
    await assert.rejects(buildVercelOutput({ root, apiUrl: "https://api.example.invalid" }), /ENOENT/);
  });
});
