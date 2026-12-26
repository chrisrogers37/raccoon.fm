import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { createRailwayContext } from "railway/iac";
import definition from "../railway.ts";

const repoInput = "RACCOON_RAILWAY_GITHUB_REPO";
const branchInput = "RACCOON_RAILWAY_GITHUB_BRANCH";
const emailModeInput = "RACCOON_RAILWAY_EMAIL_MODE";
const emailModes = ["disabled", "smtp", "smtp-auth", "resend"];
const legacyInputs = ["SHUFFIFY_RAILWAY_GITHUB_REPO", "SHUFFIFY_RAILWAY_GITHUB_BRANCH", "SHUFFIFY_RAILWAY_EMAIL_MODE"];
const authoringInputs = [repoInput, branchInput, emailModeInput, ...legacyInputs];
const mailSettings = ["EMAIL_FROM", "EMAIL_SMTP_HOST", "EMAIL_SMTP_PORT"];
const mailCredentials = ["EMAIL_SMTP_USERNAME", "EMAIL_SMTP_PASSWORD"];
const sourceInputs = {
  [repoInput]: "example-owner/example-repo",
  [branchInput]: "release/reviewed-source",
};

function authoringEnvironment(inputs) {
  const env = { ...process.env };
  for (const name of authoringInputs) delete env[name];
  for (const [name, value] of Object.entries(inputs)) {
    if (value !== undefined) env[name] = value;
  }
  return env;
}

async function evaluate(inputs = sourceInputs, context = createRailwayContext({ environment: "verification" })) {
  const previous = Object.fromEntries(authoringInputs.map((name) => [name, process.env[name]]));
  for (const name of authoringInputs) {
    if (inputs[name] === undefined) delete process.env[name];
    else process.env[name] = inputs[name];
  }
  try {
    return await definition(context);
  } finally {
    for (const name of authoringInputs) {
      if (previous[name] === undefined) delete process.env[name];
      else process.env[name] = previous[name];
    }
  }
}

function nativeEvaluation(inputs) {
  const url = new URL("../railway.ts", import.meta.url).href;
  return spawnSync(process.execPath, [
    "--experimental-strip-types", "--disable-warning=ExperimentalWarning",
    "--input-type=module", "-e",
    `const {default: configuration} = await import(${JSON.stringify(url)}); process.stdout.write(JSON.stringify(await configuration({})));`,
  ], { encoding: "utf8", env: authoringEnvironment(inputs) });
}

// The CLI's variables.ignore matching: an optional "service/" prefix limits a pattern to one service, and the rest
// matches the whole key, case-sensitively, with `*` standing for any run of characters.
function ignores(pattern, serviceName, key) {
  const slash = pattern.indexOf("/");
  if (slash >= 0 && pattern.slice(0, slash) !== serviceName) return false;
  const glob = pattern.slice(slash + 1);
  const source = glob.split("*").map((part) => part.replace(/[\\^$.|?+()[\]{}]/g, "\\$&")).join(".*");
  return new RegExp(`^${source}$`).test(key);
}

const plan = await evaluate();
const resources = new Map(
  plan.resources.map((resource) => [resource.name, resource]),
);
const api = resources.get("api");
const worker = resources.get("worker");

test("the API starts only the bounded Gunicorn service and upgrades in a distinct pre-deploy process", () => {
  assert.equal(
    api.deploy.startCommand,
    "gunicorn --config gunicorn.conf.py run:app",
  );
  assert.deepEqual(api.deploy.preDeployCommand, ["sh scripts/pre-deploy.sh"]);
  assert.equal(api.deploy.numReplicas, 1);
  assert.equal(api.deploy.healthcheckPath, "/health");
  assert.equal(api.variables.PORT.value, "8000");
  assert.equal(api.variables.RACCOON_PROCESS_ROLE.value, "api");
  assert.equal(api.variables.SHUFFIFY_PROCESS_ROLE.value, "api");
  assert.equal(api.variables.RACCOON_MIGRATION_STEP, undefined);
});

test("one private worker starts the real command processor and receives time to drain", () => {
  assert.equal(worker.deploy.startCommand, "python -m shuffify.worker");
  assert.equal(worker.variables.RACCOON_PROCESS_ROLE.value, "worker");
  assert.equal(worker.variables.SHUFFIFY_PROCESS_ROLE.value, "worker");
  assert.equal(worker.deploy.numReplicas, 1);
  assert.equal(worker.deploy.drainingSeconds, 1800);
  assert.equal(worker.deploy.healthcheckPath, "/health");
  assert.equal(
    worker.variables.PORT.value,
    worker.variables.WORKER_CONTROL_PORT.value,
  );
  assert.equal(worker.variables.WORKER_CONTROL_HOST.value, "0.0.0.0");
  assert.equal(worker.networking?.serviceDomains, undefined);
});

test("both processes share durable infrastructure and reference credentials without putting values in the graph", () => {
  for (const service of [api, worker]) {
    assert.deepEqual(service.variables.DATABASE_URL, {
      type: "sharedReference",
      name: "DATABASE_URL",
    });
    assert.equal(
      service.variables.REDIS_URL.resource,
      resources.get("redis").address,
    );
    assert.equal(service.variables.APP_CONFIG.value, "production");
    for (const name of [
      "SECRET_KEY",
      "TOKEN_ENCRYPTION_KEY",
      "WORKER_CONTROL_TOKEN",
    ]) {
      assert.deepEqual(service.variables[name], {
        type: "sharedReference",
        name,
      });
    }
  }
  assert.equal(
    api.variables.WORKER_CONTROL_URL.value,
    "http://${{worker.RAILWAY_PRIVATE_DOMAIN}}:5001",
  );
  assert.equal(resources.get("redis").engine, "redis");
});

test("the project declares only the cache and the two services, so no plan recreates the retired Railway PostgreSQL", () => {
  assert.deepEqual(plan.resources.map((resource) => resource.name).sort(), ["api", "redis", "worker"]);
});

test("config plans leave alone the optional variables the app reads and the file does not set", () => {
  const { managed, ignore } = plan.variables ?? {};
  assert.notEqual(managed, false);
  assert.ok(Array.isArray(ignore), "the project declares variables.ignore");
  for (const service of [api, worker]) {
    for (const name of [
      "EDGE_ORIGIN_SECRET_NEXT",
      "GIT_SHA",
      "SCHEDULER_THREAD_POOL_SIZE",
      "SENTRY_DSN",
      "SENTRY_ENVIRONMENT",
      "SENTRY_PROFILES_SAMPLE_RATE",
      "SENTRY_TRACES_SAMPLE_RATE",
      "SESSION_COOKIE_NAME",
      "SOURCE_RESOLVER_TIMEOUT",
      "WORKER_CONTROL_TIMEOUT",
    ]) {
      assert.equal(service.variables[name], undefined);
      assert.ok(ignore.some((pattern) => ignores(pattern, service.name, name)), `${service.name}.${name}`);
    }
  }
});

test("config plans leave alone the raccoon's settings on the API", () => {
  for (const name of ["OPENAI_API_KEY", "CHAT_MONTHLY_CAP_USD", "CHAT_PERSON_CAP_USD", "CHAT_SUBJECTS"]) {
    assert.equal(api.variables[name], undefined);
    assert.ok(plan.variables.ignore.some((pattern) => ignores(pattern, "api", name)), name);
    assert.equal(plan.variables.ignore.some((pattern) => ignores(pattern, "worker", name)), false, name);
  }
});

test("in every email mode, no ignore pattern matches a variable the file declares, which the CLI refuses", async () => {
  for (const mode of emailModes) {
    const graph = await evaluate({ ...sourceInputs, [emailModeInput]: mode });
    const declared = graph.resources.flatMap((resource) =>
      Object.keys(resource.variables ?? {}).map((key) => [resource.name, key]));
    assert.ok(declared.length > 0);
    for (const pattern of graph.variables?.ignore ?? []) {
      for (const [serviceName, key] of declared) {
        assert.equal(ignores(pattern, serviceName, key), false, `${mode}: "${pattern}" matches ${serviceName}.${key}`);
      }
    }
  }
});

test("the optional blocking-incident address belongs only to the worker in every mail mode", async () => {
  const name = "BLOCKING_INCIDENT_OPERATOR_EMAIL";
  for (const mode of emailModes) {
    const graph = await evaluate({ ...sourceInputs, [emailModeInput]: mode });
    assert.ok(graph.variables.ignore.some(pattern => ignores(pattern, "worker", name)));
    assert.equal(graph.variables.ignore.some(pattern => ignores(pattern, "api", name)), false);
    for (const service of graph.resources) assert.equal(service.variables?.[name], undefined);
  }
});

test("the API and the worker's invitation sender get the same public origin", () => {
  for (const service of [api, worker]) {
    assert.deepEqual(service.variables.PUBLIC_ORIGIN, {
      type: "sharedReference",
      name: "PUBLIC_ORIGIN",
    });
  }
});

test("the default graph keeps worker mail disabled without provider credentials or recipients", () => {
  for (const service of [api, worker]) {
    for (const name of [...mailSettings, ...mailCredentials, "WAITLIST_OPERATOR_EMAIL", "BLOCKING_INCIDENT_OPERATOR_EMAIL"]) {
      assert.equal(service.variables[name], undefined);
    }
  }
  assert.equal(worker.variables.EMAIL_TRANSPORT_BACKEND.value, "disabled");
  assert.equal(api.variables.EMAIL_TRANSPORT_BACKEND.value, "disabled");
});

test("configured mail uses references in just the processes that consume them", () => {
  for (const mode of ["smtp", "smtp-auth"]) {
    const child = nativeEvaluation({
      ...sourceInputs,
      [emailModeInput]: mode,
      EMAIL_SMTP_PASSWORD: "synthetic-password-from-authoring-shell",
    });
    assert.equal(child.status, 0, child.stderr);
    assert.equal(child.stdout.includes("synthetic-password-from-authoring-shell"), false);
    const services = new Map(JSON.parse(child.stdout).resources.map(service => [service.name, service.variables]));
    const apiVariables = services.get("api");
    const workerVariables = services.get("worker");
    for (const variables of [apiVariables, workerVariables]) {
      assert.equal(variables[emailModeInput], undefined);
    }
    assert.deepEqual(apiVariables.WAITLIST_OPERATOR_EMAIL, { type: "sharedReference", name: "WAITLIST_OPERATOR_EMAIL" });
    assert.equal(workerVariables.WAITLIST_OPERATOR_EMAIL, undefined);
    for (const name of mailSettings) {
      assert.deepEqual(workerVariables[name], { type: "sharedReference", name });
      assert.equal(apiVariables[name], undefined);
    }
    for (const name of mailCredentials) {
      assert.deepEqual(workerVariables[name], mode === "smtp-auth" ? { type: "sharedReference", name } : undefined);
      assert.equal(apiVariables[name], undefined);
    }
    assert.equal(workerVariables.EMAIL_TRANSPORT_BACKEND.value, "smtp");
    assert.equal(apiVariables.EMAIL_TRANSPORT_BACKEND.value, "smtp");
  }
});

test("invalid mail authoring mode emits no deployment graph", () => {
  const child = nativeEvaluation({ ...sourceInputs, [emailModeInput]: "true" });
  assert.notEqual(child.status, 0);
  assert.equal(child.stdout, "");
  assert.match(child.stderr, /RACCOON_RAILWAY_EMAIL_MODE/);
});

test("only the API, which signs people in, gets the Google sign-in settings", () => {
  for (const name of ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI", "GOOGLE_SIGNUP_SUBJECTS"]) {
    assert.deepEqual(api.variables[name], { type: "sharedReference", name });
    assert.equal(worker.variables[name], undefined);
  }
});

test("only the API, which takes the visitor's address from the site's edge, gets the shared edge value", () => {
  assert.deepEqual(api.variables.EDGE_ORIGIN_SECRET, { type: "sharedReference", name: "EDGE_ORIGIN_SECRET" });
  assert.equal(worker.variables.EDGE_ORIGIN_SECRET, undefined);
  for (const service of [api, worker]) assert.equal(service.variables.EDGE_ORIGIN_SECRET_NEXT, undefined);
});


test("both services declare the exact owner-supplied repository and branch without leaking authoring inputs into containers", () => {
  const expected = { type: "github", repo: sourceInputs[repoInput], branch: sourceInputs[branchInput] };
  for (const service of [api, worker]) {
    assert.equal(service.kind, "github");
    assert.deepEqual(service.source, expected);
    assert.equal(service.variables[repoInput], undefined);
    assert.equal(service.variables[branchInput], undefined);
  }
});

test("both source inputs are required together and no empty or partial pair yields a plan", async () => {
  for (const inputs of [
    {}, { [repoInput]: sourceInputs[repoInput] }, { [branchInput]: sourceInputs[branchInput] },
    { ...sourceInputs, [repoInput]: "" }, { ...sourceInputs, [branchInput]: "" },
  ]) {
    await assert.rejects(evaluate(inputs), /RACCOON_RAILWAY_GITHUB_(?:REPO|BRANCH)/);
  }
});

test("the renamed repo works with both generations of authoring variables", async () => {
  const repo = "chrisrogers37/raccoon.fm";
  const sources = { [repoInput]: repo, [branchInput]: "main", [emailModeInput]: "resend" };
  const legacySources = {
    SHUFFIFY_RAILWAY_GITHUB_REPO: repo,
    SHUFFIFY_RAILWAY_GITHUB_BRANCH: "main",
    SHUFFIFY_RAILWAY_EMAIL_MODE: "resend",
  };
  const canonical = await evaluate(sources);
  const previous = await evaluate(legacySources);
  assert.deepEqual(previous, canonical);
  assert.equal(canonical.name, "raccoon.fm");
  assert.equal(canonical.resources.find(resource => resource.name === "api").source.repo, repo);
});

test("malformed repository inputs refuse evaluation rather than becoming another source", async () => {
  for (const repo of [
    "https://github.com/example-owner/example-repo", "https://dummy-token@github.com/example-owner/example-repo",
    "example-owner", "example-owner/", "/example-repo", "example-owner/example-repo/extra",
    " example-owner/example-repo", "example-owner/example-repo\n", "example owner/example-repo",
    "bad_owner/example-repo", "-owner/example-repo", "owner-/example-repo", "owner--name/example-repo",
    `${"a".repeat(40)}/example-repo`, `example-owner/${"a".repeat(101)}`, "example-owner/.", "example-owner/..",
  ]) {
    await assert.rejects(evaluate({ ...sourceInputs, [repoInput]: repo }), (error) => {
      assert.match(error.message, /RACCOON_RAILWAY_GITHUB_REPO/);
      assert.ok(!error.message.includes("dummy-token"));
      return true;
    });
  }
});

test("invalid Git branch syntax refuses evaluation without falling back to main", async () => {
  for (const branch of [
    " main", "main ", "feature name", "feature\nname", "feature\u007fname", "HEAD", "-main", "/main", "main/",
    "feature//topic", ".main", "feature/.hidden", "feature..topic", "feature@{topic", "main.",
    "main.lock", "feature.lock/topic", "feature~topic", "feature^topic", "feature:topic",
    "feature?topic", "feature*topic", "feature[topic", "feature\\topic",
  ]) {
    await assert.rejects(evaluate({ ...sourceInputs, [branchInput]: branch }), /RACCOON_RAILWAY_GITHUB_BRANCH/);
  }
});

test("legitimate slash-containing and Unicode Git branch names survive exact SDK evaluation", async () => {
  for (const branch of ["@", "feature/ui", "release/v2.1", "feature/-nested", "topic/@name", "feature/naïve", "foo./bar", "foo.LOCK/bar"]) {
    const graph = await evaluate({ ...sourceInputs, [branchInput]: branch });
    for (const service of graph.resources.filter(resource => ["api", "worker"].includes(resource.name))) {
      assert.deepEqual(service.source, { type: "github", repo: sourceInputs[repoInput], branch });
    }
  }
});

test("native CLI empty-context evaluation preserves the full authored graph and exact source", () => {
  const child = nativeEvaluation(sourceInputs);
  assert.equal(child.status, 0, child.stderr);
  assert.deepEqual(JSON.parse(child.stdout), JSON.parse(JSON.stringify(plan)));
});

test("native CLI evaluation emits no graph when owner source inputs are missing or partial", () => {
  for (const inputs of [{}, { [repoInput]: sourceInputs[repoInput] }, { [branchInput]: sourceInputs[branchInput] }]) {
    const child = nativeEvaluation(inputs);
    assert.notEqual(child.status, 0);
    assert.equal(child.stdout, "");
    assert.match(child.stderr, /RACCOON_RAILWAY_GITHUB_(?:REPO|BRANCH)/);
  }
});

test("an injected shared-reference context is preserved", async () => {
  const original = createRailwayContext({environment: "verification"});
  const names = ["DATABASE_URL", "PUBLIC_ORIGIN", "SECRET_KEY", "TOKEN_ENCRYPTION_KEY", "WORKER_CONTROL_TOKEN"];
  const shared = Object.fromEntries(names.map(name => [name, {
    type: "sharedReference", name: `provided_${name}`,
  }]));
  const apiOnly = ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI", "GOOGLE_SIGNUP_SUBJECTS", "EDGE_ORIGIN_SECRET"];
  for (const name of apiOnly) shared[name] = { type: "sharedReference", name: `provided_${name}` };
  const injected = await evaluate(sourceInputs, {...original, shared});
  for (const service of injected.resources.filter(resource => ["api", "worker"].includes(resource.name))) {
    for (const name of names) assert.equal(service.variables[name], shared[name]);
  }
  const injectedApi = injected.resources.find(resource => resource.name === "api");
  for (const name of apiOnly) assert.equal(injectedApi.variables[name], shared[name]);
});

test("Resend credentials are referenced only by the mail worker", async () => {
  const graph = await evaluate({ ...sourceInputs, [emailModeInput]: "resend" });
  const vars = Object.fromEntries(graph.resources.map(r => [r.name, r.variables]));
  assert.equal(vars.worker.EMAIL_TRANSPORT_BACKEND.value, "resend");
  assert.equal(vars.api.EMAIL_TRANSPORT_BACKEND.value, "resend");
  assert.deepEqual(vars.worker.RESEND_API_KEY, { type: "sharedReference", name: "RESEND_API_KEY" });
  assert.equal(vars.api.RESEND_API_KEY, undefined);
  assert.equal(vars.worker.EMAIL_SMTP_HOST, undefined);
});
