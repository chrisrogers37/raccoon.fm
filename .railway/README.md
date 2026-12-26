# Service configuration

Install the pinned authoring dependencies with `npm ci --prefix .railway` and check the file with `npm run --prefix .railway typecheck` and `npm test --prefix .railway`. Railway IaC requires CLI 5.42.1 or newer. Link the project and environment (`railway link --project raccoon.fm --environment production`) before running `railway config plan`; inspect the complete proposed change before applying it. [Production](../documentation/guides/production.md) describes what runs where, the backups and how to roll back.

The configuration declares the API, worker and Redis resources. Both application services require the owner-set shared `DATABASE_URL`; the API's pre-deploy migration receives that same variable. In production it is the pooled URL of the Neon project `raccoon.fm-db`, branch `production`: its host ends in `-pooler`. The worker opens its PostgreSQL `LISTEN` connection, its scheduler advisory lock and its operation target locks on the same endpoint's direct host, the pooled host without `-pooler`, because a transaction-mode pooler can hold none of them. There is no SQLite fallback or database autoprovisioning in this Railway layout.

The Railway PostgreSQL that held these services' data before the move to Neon was deleted on 2026-10-19, and the configuration no longer declares it. `railway config plan` still proposes an explicit restart policy for `api` and `worker` (`ON_FAILURE`, 10 retries). Those are Railway's defaults, which Railway reports as unset, so that part of the plan only redeploys both services. On services applied from an earlier version of the configuration, the plan also removes the Spotify app references it no longer passes ([Production](../documentation/guides/production.md) names them). Review the origin and optional mail references described below with the rest of the proposed changes.

Production is the only environment. Verify the project and endpoint from Neon metadata before any migration.

Both services reference the owner-set shared HTTPS `PUBLIC_ORIGIN`. The API uses it for browser requests and OAuth; the private worker uses it to build invitation links. Use `https://raccoon.fm`.

The API alone signs people in with Google, so only it gets `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `GOOGLE_REDIRECT_URI`: the OAuth client of a Google Cloud project, and the redirect URI registered with it, byte for byte.

The API alone takes a visitor's address from the site's edge, so only it gets `EDGE_ORIGIN_SECRET`, the value the site's Vercel Routing Middleware sends with that address. Production's API doesn't start without it. [Visitor address](../documentation/guides/production.md#visitor-address)

The API also receives `GOOGLE_SIGNUP_SUBJECTS` from shared variables. Set it per environment to the comma-separated Google subjects invited to create accounts. A blank value closes allowlist enrollment. The invitation gate can admit approved new accounts separately, and existing accounts can still sign in. Apply the API reference and deploy the staged variable change. [Google invitation setup](../documentation/guides/production.md#inviting-a-google-account)

Both application services declare the same owner-selected GitHub repository and branch. Before running `railway config plan` or `railway config apply`, set `RACCOON_RAILWAY_GITHUB_REPO` to the exact `owner/repository` slug and `RACCOON_RAILWAY_GITHUB_BRANCH` to the exact branch name in the authoring shell; production uses `chrisrogers37/raccoon.fm` and `main`. Both nonsecret inputs are required; missing, partial, or invalid inputs stop configuration evaluation. There is no default branch. These inputs are not container variables or shared credentials.

Use the same source inputs for planning and applying. To retain existing Git connections, use their currently connected repository and branch. Different values intentionally propose a source change; inspect that diff before applying. A separately connected source is not a substitute for declaring it in the managed configuration.

The worker starts one replica and uses its private control listener for health checks. Serving standby workers remain healthy without claiming scheduler leadership; authenticated control reports the actual memory scheduler leader and registrations separately. New Railway environments provide [IPv4 and IPv6 private addresses](https://docs.railway.com/networking/private-networking/how-it-works), so the configured IPv4 listener is reachable there. This configuration does not target older IPv6-only environments. Give only the API a public Railway domain. Vercel forwards browser API and authentication requests to that API.

The configured worker command continues to use the compatibility module while pre-cutover deployments can be rolled back. Set it to `python -m raccoon.worker` when the oldest rollback candidate supports that module. Keep the same service and private listener when changing the entrypoint.

Set these shared variable names in Railway before provisioning the services: `DATABASE_URL`, `PUBLIC_ORIGIN`, `SECRET_KEY`, `TOKEN_ENCRYPTION_KEY`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`, `GOOGLE_SIGNUP_SUBJECTS`, `EDGE_ORIGIN_SECRET`, `WORKER_CONTROL_TOKEN`. Values remain in the platform. The configuration references them, the owner-set database and the Redis variables, and connects the API to the worker's private hostname. Keep both services in the same environment.

The project's `variables.ignore` names the optional service variables the app reads that this file does not set, such as `SENTRY_DSN` and `GIT_SHA`. `railway config plan` leaves those alone and proposes deleting any other service variable the file does not declare, so a variable set by hand on a service needs its name declared or ignored here.

## Email transport and recipients

Public waitlist intake, operator admission, the workspace Activity feed and durable incident reporting run with the deployed application. Each Activity type requires the workspace owner's explicit opt-in. A public waitlist request requires separate operator admission before the applicant can sign up.

The default `RACCOON_RAILWAY_EMAIL_MODE=disabled` runs without sending mail. Set the existing deployment's transport mode in the same authoring shell as the Git source inputs, using the same value for planning and applying.

For Resend, set the mode to `resend` and configure a worker-only sending key scoped to the verified raccoon.fm sending domain. Use the bare sender address in `EMAIL_FROM`.

For SMTP, set the mode to `smtp` for a relay without
authentication or `smtp-auth` for SMTP credentials. Both modes use TLS
from connection setup. Create the following Railway shared variables in
the target environment before evaluating the enabled deployment plan.

| Shared variables | Forwarded to |
| --- | --- |
| `WAITLIST_OPERATOR_EMAIL` | API |
| `EMAIL_FROM` | Worker |
| `RESEND_API_KEY` | Worker in Resend mode |
| `EMAIL_SMTP_HOST`, `EMAIL_SMTP_PORT` | Worker in SMTP modes |
| `EMAIL_SMTP_USERNAME`, `EMAIL_SMTP_PASSWORD` | Worker in `smtp-auth` mode |

Set the same nonsecret `EMAIL_TRANSPORT_BACKEND` on the API and worker. Railway derives it from the selected mail mode (`smtp-auth` uses `smtp` on both services). When upgrading an existing deployment, copy the worker’s backend name to the API before rollout. An absent setting defaults to `disabled`. The API uses the mode to offer Activity mail and queue verification requests. Provider credentials and the sender remain on the worker. The worker owns the transport and looks up each owner's current consent and verified recipient. The waitlist operator and blocking-incident operator use separately configured addresses. Set `BLOCKING_INCIDENT_OPERATOR_EMAIL` on the worker to the authorized recipient or to a reference to its Railway shared variable. Config plans preserve this optional worker setting. An empty operator address pauses mail for that audience. [Activity qualification and delivery](../documentation/guides/activity-email.md)

Use port `465` unless the SMTP relay specifies another implicit TLS port. Keep credential values in Railway shared secrets.
Operators sign into raccoon.fm and open `/ops/waitlist` to review requests, admit a person or resend an invitation. Set `WAITLIST_OPERATOR_SUBJECTS` on the API to the Google subjects of authorized operators.

The raccoon answers questions with a language model that is billed per call. It is off unless the API has all four of these: `OPENAI_API_KEY`, `CHAT_MONTHLY_CAP_USD` (what all conversations together may cost in a calendar month, in dollars), `CHAT_PERSON_CAP_USD` (the same for one person) and `CHAT_SUBJECTS` (the Google subjects of the people who have it). When the API starts, its log says `Conversation: on for` and the number of people, or names the settings that are missing.

Private Telegram approvals use a dedicated raccoon.fm bot. Configure `WAITLIST_TELEGRAM_BOT_TOKEN`, `WAITLIST_TELEGRAM_OPERATOR_ID` (the operator’s numeric private chat/user ID) and `WAITLIST_TELEGRAM_WEBHOOK_SECRET` on the API. After the operator starts the bot, register its HTTPS webhook at `https://raccoon.fm/api/ops/telegram/waitlist` with the same secret and the `callback_query` update type. Existing waitlist entries can always be reviewed in the operator page. Approvals use the same invitation transaction as the CLI. Verify each deployment’s resolved settings without logging secret values.

## Database and deployment

Each API deployment runs its pre-deploy command, which checks and upgrades the database before the new process starts; a failure blocks that deployment. Container startup never migrates. An empty development database first needs an explicit, one-time `flask create-schema` invocation with migration-process settings; upgrading never silently stamps an existing database. With `RACCOON_PREDEPLOY_CREATE_SCHEMA` set on the api to the Neon endpoint id of a new database, read from Neon's metadata and not from `DATABASE_URL`, pre-deploy runs `flask create-schema` first, which refuses a database that isn't on that endpoint, builds one that has no revision and no tables, an empty version table aside, leaves one that has a revision to the upgrade, and refuses one that has any other table and no revision; the variable is set only while a new database is being built.

When deploying the verified Spotify app binding change onto a populated database,
remove the old API's active deployment in Railway and confirm it has stopped
before triggering the candidate deploy. Wait for the new API to report healthy
on the intended SHA. If pre-deploy fails, check its log and the applied
Alembic revision, then fix the failure and retry with the old API still
stopped. The migration releases unverified app IDs under a table lock and
installs a check that rejects new unverified IDs. Taking the old API out of
service also keeps users from reaching its outdated setup flow during the handoff.
