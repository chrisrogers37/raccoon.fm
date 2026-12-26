import { createRailwayContext, defineRailway, github, project, redis, service } from "railway/iac";

function authoringEnvironment() {
  return (globalThis as typeof globalThis & {
    process: { env: Record<string, string | undefined> };
  }).process.env;
}

function configuredGitSource() {
  const env = authoringEnvironment();
  const repo = env.RACCOON_RAILWAY_GITHUB_REPO ?? env.SHUFFIFY_RAILWAY_GITHUB_REPO;
  const branch = env.RACCOON_RAILWAY_GITHUB_BRANCH ?? env.SHUFFIFY_RAILWAY_GITHUB_BRANCH;
  if (!repo || !branch) {
    throw new Error("Set both RACCOON_RAILWAY_GITHUB_REPO and RACCOON_RAILWAY_GITHUB_BRANCH before evaluating Railway configuration.");
  }
  const [owner, repository, ...extra] = repo.split("/");
  if (
    extra.length || !owner || owner.length > 39 ||
    !/^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$/.test(owner) ||
    !repository || repository.length > 100 ||
    !/^[A-Za-z0-9._-]+$/.test(repository) || [".", ".."].includes(repository)
  ) {
    throw new Error("RACCOON_RAILWAY_GITHUB_REPO must be a GitHub owner/repository slug, without a URL or credentials.");
  }
  if (
    branch === "HEAD" || branch.startsWith("-") || branch.startsWith("/") ||
    branch.endsWith("/") || branch.endsWith(".") || branch.includes("//") ||
    branch.includes("..") || branch.includes("@{") ||
    /[\u0000-\u0020\u007f~^:?*\[\\]/u.test(branch) ||
    branch.split("/").some(part => part.startsWith(".") || part.endsWith(".lock"))
  ) {
    throw new Error("RACCOON_RAILWAY_GITHUB_BRANCH must be a valid Git branch name.");
  }
  return github(repo, { branch });
}

// Service variables the app reads that this file does not set. Config plans and applies leave variables matching these
// patterns alone; any other service variable this file does not declare is planned for deletion. `*` matches any run
// of characters, and the CLI refuses a pattern that matches a declared key, in any email mode.
const ignoredVariables = [
  "EDGE_ORIGIN_SECRET_NEXT",
  "GIT_SHA",
  "SCHEDULER_THREAD_POOL_SIZE",
  "SENTRY_*",
  "SESSION_COOKIE_NAME",
  "SOURCE_RESOLVER_TIMEOUT",
  "WORKER_CONTROL_TIMEOUT",
  "api/CHAT_*",
  "api/OPENAI_API_KEY",
  "api/WAITLIST_OPERATOR_SUBJECTS",
  "api/WAITLIST_TELEGRAM_*",
  "worker/BLOCKING_INCIDENT_OPERATOR_EMAIL",
];

export default defineRailway((rawContext) => {
  const source = configuredGitSource();
  const env = authoringEnvironment();
  const emailMode = env.RACCOON_RAILWAY_EMAIL_MODE ?? env.SHUFFIFY_RAILWAY_EMAIL_MODE ?? "disabled";
  if (emailMode !== "disabled" && emailMode !== "smtp" && emailMode !== "smtp-auth" && emailMode !== "resend") {
    throw new Error("RACCOON_RAILWAY_EMAIL_MODE must be disabled, resend, smtp, or smtp-auth.");
  }
  const emailEnabled = emailMode !== "disabled";
  // Native CLI evaluation supplies {}; preserve complete SDK-injected contexts.
  const ctx = rawContext.shared ? rawContext : createRailwayContext(rawContext);
  const cache = redis("redis");
  const shared = {
    APP_CONFIG: "production",
    EMAIL_TRANSPORT_BACKEND: emailMode === "smtp-auth" ? "smtp" : emailMode,
    DATABASE_URL: ctx.shared.DATABASE_URL,
    PUBLIC_ORIGIN: ctx.shared.PUBLIC_ORIGIN,
    REDIS_URL: cache.env.REDIS_URL,
    SECRET_KEY: ctx.shared.SECRET_KEY,
    TOKEN_ENCRYPTION_KEY: ctx.shared.TOKEN_ENCRYPTION_KEY,
    WORKER_CONTROL_TOKEN: ctx.shared.WORKER_CONTROL_TOKEN,
    SCHEDULER_ENABLED: "true",
    SCHEDULER_TIMEZONE: "UTC",
  };
  const worker = service("worker", {
    source,
    build: { builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    // The renamed source also serves this command while pre-cutover images remain rollback candidates.
    start: "python -m shuffify.worker",
    replicas: 1,
    healthcheck: "/health",
    healthcheckTimeout: 120,
    deploy: {
      restartPolicyType: "ON_FAILURE",
      restartPolicyMaxRetries: 10,
      drainingSeconds: 1800,
    },
    env: {
      ...shared,
      ...(emailEnabled ? { EMAIL_FROM: ctx.shared.EMAIL_FROM } : {}),
      ...(emailMode === "resend" ? { RESEND_API_KEY: ctx.shared.RESEND_API_KEY } : {}),
      ...(emailMode === "smtp" || emailMode === "smtp-auth" ? {
        EMAIL_SMTP_HOST: ctx.shared.EMAIL_SMTP_HOST,
        EMAIL_SMTP_PORT: ctx.shared.EMAIL_SMTP_PORT,
      } : {}),
      ...(emailMode === "smtp-auth" ? {
        EMAIL_SMTP_USERNAME: ctx.shared.EMAIL_SMTP_USERNAME,
        EMAIL_SMTP_PASSWORD: ctx.shared.EMAIL_SMTP_PASSWORD,
      } : {}),
      RACCOON_PROCESS_ROLE: "worker",
      // Older images still need this when rolling back a deployment.
      SHUFFIFY_PROCESS_ROLE: "worker",
      PORT: "5001",
      WORKER_CONTROL_HOST: "0.0.0.0",
      WORKER_CONTROL_PORT: "5001",
    },
  });
  const api = service("api", {
    source,
    build: { builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    start: "gunicorn --config gunicorn.conf.py run:app",
    preDeploy: "sh scripts/pre-deploy.sh",
    replicas: 1,
    healthcheck: "/health",
    healthcheckTimeout: 120,
    deploy: {
      preDeployTimeoutSeconds: 300,
      restartPolicyType: "ON_FAILURE",
      restartPolicyMaxRetries: 10,
    },
    env: {
      ...shared,
      ...(emailEnabled ? { WAITLIST_OPERATOR_EMAIL: ctx.shared.WAITLIST_OPERATOR_EMAIL } : {}),
      GOOGLE_CLIENT_ID: ctx.shared.GOOGLE_CLIENT_ID,
      GOOGLE_CLIENT_SECRET: ctx.shared.GOOGLE_CLIENT_SECRET,
      GOOGLE_REDIRECT_URI: ctx.shared.GOOGLE_REDIRECT_URI,
      GOOGLE_SIGNUP_SUBJECTS: ctx.shared.GOOGLE_SIGNUP_SUBJECTS,
      EDGE_ORIGIN_SECRET: ctx.shared.EDGE_ORIGIN_SECRET,
      RACCOON_PROCESS_ROLE: "api",
      // Older images still need this when rolling back a deployment.
      SHUFFIFY_PROCESS_ROLE: "api",
      PORT: "8000",
      WORKER_CONTROL_URL: "http://${{worker.RAILWAY_PRIVATE_DOMAIN}}:5001",
    },
  });
  // The SDK's ProjectDefinition does not declare the CLI's `variables` policy, so it reaches project() through a variable.
  const definition = { resources: [cache, worker, api], variables: { ignore: ignoredVariables } };
  return project("raccoon.fm", definition);
});
