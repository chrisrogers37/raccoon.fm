# Production

Production has run this repository since 2026-10-17. It is the only
environment: there is no staging environment, and the previous platform
is gone.

## What runs where

| Piece | Where | Details |
| --- | --- | --- |
| Domain | Namecheap DNS, zone `raccoon.fm` | The apex `A` record (TTL 300) points at Vercel. The zone's MX and SPF `TXT` records are Namecheap's email forwarding; it has no `www` record. |
| Invitation email | Resend, verified sending domain `mail.raccoon.fm` | The Railway worker sends from `"raccoon.fm" <invites@mail.raccoon.fm>` using a domain-scoped sending key. Namecheap hosts the records for this subdomain. |
| Previous domain | DigitalOcean DNS, zone `shuffify.app` | Apex `A` records `216.150.1.1` and `216.150.16.1` (TTL 300) point at Vercel, which redirects the domain, and `shuffify.vercel.app` with it, to `raccoon.fm`. The zone has no MX, TXT or `www` records. |
| Frontend | Vercel project `raccoon.fm` (team `chrisrogers37`), domain `raccoon.fm` | Root `web/`, build `npm run build:vercel`, production branch `main`. Serves the React app and forwards `/api`, `/login`, `/auth/google/callback`, `/spotify/connect`, `/spotify/callback`, `/logout` and `/health` to the URL in `RAILWAY_API_URL`, through a Routing Middleware that passes the [visitor's address](#visitor-address). |
| API | Railway project `raccoon.fm`, environment `production`, service `api` | Public at the service's Railway domain. Each deployment runs `scripts/pre-deploy.sh` (Alembic upgrade) first; a failure blocks it. |
| Worker | Same environment, service `worker` | Private. One replica owns queued Spotify writes and the scheduler. |
| Redis | Same environment, service `redis` | Sessions, short-lived Spotify authorization state, rate-limit counters and Spotify caching. |
| Database | Neon project `raccoon.fm-db`, branch `production`, database `neondb` | The API, its pre-deploy migration and the worker use the branch's pooled endpoint; the worker's `LISTEN` connection, scheduler lock and operation target locks use its direct host, without `-pooler`. The [pre-deploy upgrade](../../scripts/pre-deploy.sh) applies migrations and startup checks the deployed code's Alembic head. |

Railway builds the API and worker from `main` of `chrisrogers37/raccoon.fm`. Both services receive `REDIS_URL` from the Redis service. The API, its pre-deploy migration and the worker each verify that Redis answers a ping and accepts a rate-limit counter write at startup. Failure blocks startup until writable Redis is available.

The `production` environment's required shared variables for
`.railway/railway.ts` are:

- `DATABASE_URL` (the Neon URL above). Every database connection uses
  `sslmode=require`, or `verify-ca` or `verify-full` if the URL says so;
  those two need a root certificate named by `sslrootcert` in the URL.
- `PUBLIC_ORIGIN` (the browser-facing HTTPS origin, `https://raccoon.fm`
  at cutover). Both the API and worker reference it.
- `SECRET_KEY` and `TOKEN_ENCRYPTION_KEY`
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `GOOGLE_REDIRECT_URI`
  (`PUBLIC_ORIGIN` plus `/auth/google/callback`), the Google sign-in client,
  which only the API reads
- `GOOGLE_SIGNUP_SUBJECTS`, the API's list of Google accounts invited to enroll
- `EDGE_ORIGIN_SECRET`, the value the site's edge sends with a
  [visitor's address](#visitor-address), which only the API reads
- `WORKER_CONTROL_TOKEN`

The services reference these shared variables, and the file sets none of them,
so a plan never changes a shared value. Where the services were applied from an
earlier version of the file, which also passed `SPOTIFY_CLIENT_ID`,
`SPOTIFY_CLIENT_SECRET` and `SPOTIFY_REDIRECT_URI` to both, `railway config plan`
proposes removing those three references from `api` and `worker`; the shared
values themselves stay. Update shared settings in the target environment.
Optional mail settings follow the [Railway configuration
guide](../../.railway/README.md#email-transport-and-recipients).

Vercel preview deployments also forward to the production API. They can render
pages. Sign-in returns to the configured `PUBLIC_ORIGIN`, and the API
requires that origin for unsafe browser requests.

<a id="visitor-address"></a>

## Visitor address

The API's anonymous rate limits (sign-in, the Google and Spotify callbacks,
Spotify connect, waitlist intake and invitation claims) and login history use
the client address, and the limits count an IPv6 address by its /64. Large
authenticated Workshop preview uploads go directly to Railway. All other
forwarded paths use a Vercel Routing Middleware that sets `X-Raccoon-Visitor-Authorization`
to the visitor's address and `X-Raccoon-Origin-Authorization` to `EDGE_ORIGIN_SECRET`,
replacing any value the request carried. The API takes `X-Raccoon-Visitor-Authorization` as
the client address only when `X-Raccoon-Origin-Authorization` matches its
`EDGE_ORIGIN_SECRET` (or `EDGE_ORIGIN_SECRET_NEXT`) and the value is one IP
address, and removes both headers from every request. Any other request keeps
the address Railway's edge reports.

- Railway: the shared variable `EDGE_ORIGIN_SECRET`, which `.railway/railway.ts`
  passes to the API only. Production's API doesn't start without it.
- Vercel: the environment variable `EDGE_ORIGIN_SECRET` with the same value,
  Production scope only, added as a Sensitive variable so its value can't be
  read back. If the value is absent or malformed, the middleware drops the
  forwarding headers and the API uses the address Railway reports. Preview
  deployments use this fallback.

Use a cryptographically random value of at least 32 characters from the URL-safe
alphabet of ASCII letters, digits, `-` and `_`. Enter the same value through
the two providers' secret inputs. The edge function manifest names the setting
in `envVarsInUse` and reads its value at runtime. Every API rewrite removes
response headers whose names start with `x-raccoon-` or `x-middleware-`.

To change the value:

1. Set `EDGE_ORIGIN_SECRET_NEXT` to the new value on the `api` service and
   deploy it. Config plans leave that variable alone: it is in the
   project's `variables.ignore` in `.railway/railway.ts`.
2. Set Vercel's `EDGE_ORIGIN_SECRET` to the new value and redeploy the site.
3. Set the shared `EDGE_ORIGIN_SECRET` to the new value, remove
   `EDGE_ORIGIN_SECRET_NEXT` from the `api` service and deploy it.

A mismatch at any step only returns requests to the address Railway reports.

<a id="inviting-a-google-account"></a>

## Owner enrollment and waitlist operations

Keep Google's OAuth audience in Testing for the #120 cutover. The API
admits the original owner by their exact `GOOGLE_SIGNUP_SUBJECTS` entry.
Google's Testing audience permits authorization with the basic
`openid email profile` scopes, so the API gate is required.
[Google audience settings](https://support.google.com/cloud/answer/15549945)

1. The owner can obtain their Google subject through Google's OAuth Playground with its default Google client. Choose **Online** access, authorize the `openid profile` scopes, exchange the code, then send a GET to `https://openidconnect.googleapis.com/v1/userinfo` in step 3. Copy only the `sub` field privately. [Google OAuth Playground](https://developers.google.com/oauthplayground/) · [Google's OpenID Connect guide](https://developers.google.com/identity/openid-connect/openid-connect)
2. Put that exact, case-sensitive subject in the API's `GOOGLE_SIGNUP_SUBJECTS` shared-variable reference and deploy the staged change before the owner's first sign-in. Returning owners sign in by subject even if their entry is removed.
3. Follow the [#123 release gates and operator commands](../plans/120-build/123_pilot-and-release.md) for the standalone waitlist, private pilot and public batches. Leave new owners out of the subject allowlist so they redeem an invitation bound to their verified Google email. Each supplies an independently owned Spotify app.

Visitors join the public waitlist at [raccoon.fm/#waitlist](https://raccoon.fm/#waitlist). An authorized owner can review requests, invite an address directly, or resend an existing invitation on the [waitlist review page](https://raccoon.fm/ops/waitlist). An approved Gmail or Google Workspace user can also sign in directly while their invitation is active. Other recipients open the link in their invitation email. Each new account sets up its own Spotify connection.

Joining the public waitlist records a request. Account creation requires an allowlisted Google subject or an active invitation for the verified address. The worker uses its configured transport for approved invitations, optional owner Activity email, and operator alerts. An operator alert needs its own recipient. [Blocking incident delivery](blocking-incidents.md) · [Owner Activity email](activity-email.md)

## Interactive Spotify reads

Each Spotify account can start **200 interactive resource reads per fixed minute**, shared across routes, sessions, IP addresses and API instances through Redis. One unit covers one upstream origin and path in one signed-in HTTP request. For example, playlist metadata and that playlist’s items cost two units together. A restore review supports up to 100 resources, so even a review that needs metadata and items for every target fits in an empty window.

The first outgoing GET to a path spends its unit immediately before dispatch, even if Spotify returns an error. Pagination, retries, changes to query parameters and repeat observations of that path in the same view use the admitted unit. A different origin or path, including a redirect or the public embed fallback, needs another unit. The next user request starts its own set of resources. At capacity the app refuses the first GET to a new resource before dispatch and returns the view’s JSON 429 with a positive `Retry-After` in seconds. Flask’s automatic HEAD runs the GET view and returns headers only. Cache lookups use the account verified at sign-in. Cache hits, local validation and database reads spend zero units.

The two playlist-list views, `/api/library` and `/api/user-playlists`, also share **10 forced refresh requests per account per minute**. Their `refresh=1` GET or HEAD spends one refresh unit before client construction. Fetching the playlist list then spends one data unit including all its pages. A rejection at the refresh gate spends zero data units. The refresh unit remains spent if the data budget refuses the list. The setup playlist picker’s `refresh=1` uses the data budget alone.

All paths in the table are relative to `/api`. A fresh read can still end locally if validation or ownership checks reject it first.

| Read path | Data source |
| --- | --- |
| GET `/library`, `/user-playlists`, `/routines`, `/playlist/<id>/setup/playlists` | The account’s cached editable playlist list, or paginated `/me/playlists` on a miss or supported refresh. |
| POST `/workshop/search`, `/workshop/load-external-playlist` | Track or playlist searches use the search cache. Loading by URL reads account-scoped playlist metadata and tracks on misses. Restricted playlists can need a metadata fallback from Spotify’s public embed page. |
| GET `/workshop/<id>` | Always reads a fresh edit-permission summary, then uses the metadata, track and navigation-list caches. |
| GET `/workshop/<id>/current-state`, `/workshop/<id>/source-context`, `/playlist/<id>/pair/archive-tracks` | Fresh metadata and item pages for a complete order or linked sources. Archive tracks reads the count and the final page. |
| GET `/playlist/<id>/setup/context`, `/playlist/<id>/routines/context` and POST `/playlist/<id>/setup/impact`, `/playlist/<id>/routines/review` | Fresh target and applicable dependency authorization. Setup impact can also read cached source metadata or the public embed fallback. |
| POST `/playlist/<id>/live-context`, `/playlist/<id>/inspect-live` and GET `/schedules/<id>/run-context`, `/snapshots/<id>/restore-context`, `/operations/<id>/restore-context` | Fresh observations for the user’s review, including each resource and repeat observation used to verify order or metadata. |
| POST `/playlist/<id>/pending-raids/finalize`, `/playlist/<id>/pair/archive`, `/playlist/<id>/pair/finalize-restore` | The `inspect_only` branch observes current state. The enqueue branch captures local intent. |
| Session, activity, settings, operation status, schedule history and latest results, pair and raid status, pending raids, saved snapshots, workshop sessions and locks | Session or database data. Workshop preview-shuffle uses the supplied tracks. |

Interactive checks embedded in setup saves, routine activation or state changes and raid-add-url spend units when they read Spotify. OAuth sign-in and token maintenance are separate from data reads. A route that builds a client can renew an expired token. Worker execution, retries, reconciliation and recovery run outside the authenticated view’s budget.

## Workspace agent access

Every signed-in workspace owner can open **Settings → Agent connections**.
Normal account admission and workspace ownership rules apply. Owners choose
whether to connect an agent. They can revoke individual connections or
disable all agent access for their workspace.

Set `PUBLIC_ORIGIN` to the public HTTPS origin so Claude and Codex can find
the hosted MCP endpoint and sign in through the browser. Every authorized
read connection includes eight tools. Existing clients may need to refresh
their tool lists or start a new session to see new tools.

The agent can check workspace setup, recent activity and run status. It can
also look up an owned playlist and draft one routine or a group of dependent
routines. Try “Draft a shuffle of Friday Mix every Friday at 6 PM New York
time and check that the copy I pinned is still at position 2.”

- `resolve_playlist` matches an owner-supplied exact name or Spotify playlist link.
  If names collide, supply the link without its query string. Only owned playlists qualify.
- `get_playlist_setup` reads the target's configured sources, collection status,
  automatic additions, routine count and active pin count. An optional one-based
  `pin_position` checks the stored occurrence against a fresh Workshop observation.
- `draft_routine` and `draft_routine_graph` validate structured steps and an optional
  target. An explicit `{"action":"shuffle","method":"newest_first"}` orders by
  date added. Omitting the method keeps the existing random shuffle.
- `draft_playlist_setup` compares saved and proposed settings for one owned
  destination. Include sources and limits, an owned collection, automatic
  additions, a pin position and an optional routine or dependency graph.
  Use an explicit link for an external source. A missing source or collection
  can be supplied in a revised request. Collect can run without a collection.
  Add samples up to the requested count from the collection, skipping tracks
  already on the target. A subsequent sort applies to movable tracks across the
  entire target, preserving the slots pinned when sorting begins. Add prepends
  tracks, so a copy at #2 today can shift down before the sort. The draft flags
  this with `pin.add_can_shift_slot`. Future selections and the resulting order
  are unknown until execution.

  To check a named source, propose adding the exact user-supplied search or
  resolved playlist. If it already exists, `already_saved_ordinal` identifies
  its entry in `saved_sources`. Use that entry's `source_ref` for a requested
  limit change. Do not guess by list position. A new source starts at the
  site's default. When `requires_limit_update` is true, the requested count
  needs a follow-up change after creation.

raccoon.fm is playlist management and scheduling software. The user supplies
the agent that translates language into typed requests. raccoon.fm hosts the API,
validates the rules and uses its existing scheduler and operation engine for
saved work. The connector has no language model or prompt store. Spotify
handles the underlying playlist operations. A draft leaves schedules and
playlists unchanged. Playlist and setup references expire after ten minutes.
A pin check describes the current slot only.

### Confirmed changes

On **Settings → Agent connections**, turn on **Allow confirmed changes**
for one trusted connection. Both OAuth and manual connections start read-only.
The owner controls write permission separately in raccoon.fm. Replacing a token or
connecting a new client starts over. A client may need a tool refresh or new chat.

- `preview_reorder` calculates Newest First from a fresh observation. The agent
  can show every position, for example 3, 2, 1 with position 2 pinned. It cannot
  display Spotify track names. Review in Workshop if you need track names.
- `preview_playlist_setup` accepts a settings change or a new routine, including
  a scheduled graph for one owned playlist. Save required settings before
  previewing activation. Include an existing pin with action `keep` to verify
  its slot before scheduling a sort. Edit pins in Workshop. Each downstream
  routine waits for verified success from all its parents in that run.
  When a similar routine exists, ask before using `create_another` to keep
  the existing routine and add a separate one.
- Show the proposal and ask “Apply it?” or “Save this routine?” once. The agent
  calls `apply_preview` with the reference and an affirmative decision only after
  the user says yes. raccoon.fm checks the exact plan, account, grant and current
  state. It trusts the agent to relay the decision. No independent human
  identity check takes place. A reorder receipt means the worker accepted the
  job. Check `get_operation_status` for the verified outcome.
- `cancel_preview` discards a pending change. Previews expire in ten minutes
  or sooner when their authority ends. Changing permissions invalidates them.
  An applied or cancelled preview retains a content-free receipt for 24 hours
  so the same decision can be retried. Already admitted jobs finish through
  the worker, and approved routines remain in raccoon.fm after disconnection.
  Pause or delete them separately.

Apply the database migrations before starting the new processes. During a
rolling deployment, reorder and routine approval wait for a compatible scheduler
leader. Keep the single-worker handoff, where the old worker stops claiming jobs
before releasing leadership. If running additional queue consumers, drain every
old consumer before starting the new API. After the first graph is activated,
keep a graph-aware worker running
to prevent downstream schedules from firing independently.

Review provider terms for each data flow, including lookup and derived facts.
This division of responsibilities alone does not establish provider permission.

Spotify titles, track lists and provider IDs stay on the server. Drafts
without a playlist reference make no Spotify calls. Settings history shows
the tool and outcome without the prompt, destination or proposal. Revoke the
connection in Agent connections to stop further reads, including lookup.

Before deployment, confirm that the agent migrations are applied and
Redis is available for rate limiting. For browser sign-in, check that the
public origin serves `/.well-known/oauth-protected-resource/mcp` and
`/.well-known/oauth-authorization-server`, then approve read-only access in
the selected owner's browser session. Check each client separately. Run
`get_setup_status`, `list_recent_activity` and `get_operation_status` for a
run from that feed. Verify the first successful read in Settings, reopen the
client after the 15-minute access token expires and repeat the reads. Revoke
the grant and confirm that the client loses access. A successful sign-in
alone does not verify the connection. If a client keeps asking for sign-in,
revoke the unused grant and qualify manual access separately.

## Backups

- **Pre-cutover snapshot:** Neon branch `backup-final-before-v2-cutover-2026-10-17`, with no compute. It was taken from `production` on 2026-10-17, after the previous application stopped and before the cutover changed any data. It holds:
  - the pre-cutover schema (`f7a8b9c0d1e2`)
  - the original users and routines, with routines enabled
  - refresh tokens that the current encryption key cannot read
- **Point-in-time history:** Neon's history of `production`, within the project's retention window.
- **Retired Railway PostgreSQL:** a final dump, taken on 2026-10-19 before the database was deleted and
  kept by the owner outside the repository. It restores cleanly into PostgreSQL 18 with the source's
  17 tables and 5 rows.

## Changing the cross-account queue admission rule

When introducing per-playlist write proof (#129, step 1), stop and drain all
older worker replicas before either the upgraded API accepts manual requests or
an upgraded worker admits scheduled fires. Older workers can write during the
gap between another operation's interrupted write and its recovery. Once the
old workers have exited, start the upgraded worker and release the API.

To roll back across this change, stop manual submissions and scheduled fires
first. Keep the upgraded worker draining the queue, with scheduling disabled,
until all active operations have settled, including deferred and recovering
work. Then switch the API and worker back and resume admission.

## Offline release evidence replay

`scripts/release_status.py` is an advisory checker for an operator-supplied
release timeline. It reads local JSON and reports the next evidence check or
human step. The existing production procedures still apply. The checker
contacts no providers and never applies a migration, changes a hold, deploys
an artifact, or promotes an alias.

Use one operator host and keep the ledger in a durable, private location
outside the checkout and application database. Record the environment, release
owner and immutable candidate identity. Keep the candidate's full commit SHA
distinct from the pull request head and the tested merge revision. Identify each
staged and serving artifact by its deployment ID. Set
`previous_web_deployment_id` to the independently confirmed live web deployment
before the release. The checker requires this exact prior ID and
`previous_route_verified` before returning `review_promotion`. A branch name
or a green CI run alone cannot identify what is serving. Store only necessary
identifiers, timestamps and bounded evidence. Keep credentials, connection URLs, user
content and operation payloads out of the ledger.

The operator supplies the policy, observation sources and UTC timestamps. The
checker has no downtime default. Supply evidence for exclusive ownership and an
externally enforced deployment freeze. The local ledger revision check can
detect conflicting ledger updates on the operator host. It cannot fence a
concurrent release or automatic deployment. Dashboard health alone cannot
establish schema compatibility, process exit, scheduler ownership or routing.

- Before crossing a schema boundary, establish that incompatible consumers are
  stopped or fenced. Verify graceful exit and reconcile active operations and
  leases. A pin or an elapsed drain timeout is insufficient evidence. Preserve
  pending work and operation receipts.
- On a failed or partial migration, keep affected traffic and dependent services
  held. Verify that migration execution ended and inspect the committed schema
  against the ordered revisions. Keep incompatible consumers stopped. If the
  candidate service fails after the schema advances, require compatible recovery
  evidence before continuing.
- Record intent before the operator acts and observe its effect afterward. If a
  reply is lost, reconcile the actual effect before considering another attempt.
  A resolved action uses the original ID and kind. Include a `resolution`
  with `outcome`, `verified_by` and an `evidence_id` for the terminal evidence
  checked by the release owner. For promotion, `applied` requires the candidate
  alias. `no_effect` requires positive proof the action ended without effect
  and the verified prior alias is still live. Seeing the prior alias by itself
  leaves the action unresolved. Conflicting terminal reports or a report that
  disagrees with the observed route require reconciliation. Have the release
  owner record a fresh, route-consistent outcome with a new `evidence_id`
  and list the conflicting evidence IDs in `resolution.reconciles`. Include
  the previously accepted receipt if there is one. A cleared action returns
  to advisory checks.
- Before marking the release complete, verify the serving artifacts, routing and
  compatible service state after policy restoration. Keep any unresolved hold
  visible with its owner and review deadline. Use `hold_resolutions` to record
  each verified release of a hold by its exact `id` and `owner`, the matching
  `verified_by` and an `evidence_id`. Omitting a hold, recording a policy
  restoration or passing a review deadline leaves the obligation in place.
  Use references to independently checked evidence. The checker evaluates the
  supplied attestations locally. The operator is responsible for checking their
  source and authority.

`observe`, `status` and `resume` use current UTC by default. Use `--now`
with an explicit time zone for synthetic replay. `observe` rejects timestamps
later than the recording clock. The 300-second window governs whether resolution
evidence was fresh when recorded and whether the latest snapshot is fresh at
read time. Those checks are independent. Stale observations can add adverse facts
and cannot resolve them. `status` and `resume` leave the ledger unchanged.
The JSON reports the candidate, expected schema, planned
deployments, latest supplied observation and its evidence status. A stale or
conflicting observation remains visible for diagnosis. The report also includes
one `next_action`, any retained holds and the ledger revision. `advisory` is
always `true` and `effects` is always empty.

Use the fixture below as the version 1 JSON input example. Each observation is
a full snapshot. Leave a check absent until the operator has evidence for it.
Supply the current ledger revision to `observe` and a later observation time
with a higher sequence for the same source. A different release or environment
is rejected. Candidate, owner or database drift within the same release holds
advancement. Holds and pending actions observed during that drift still require
reconciliation after matching evidence returns. The original target stays intact.
Start a fresh synthetic ledger with the updated fixture. Keep earlier prototype
ledgers as history and reconcile any outstanding work before handoff.

From the repository root, replay the first observation from the synthetic
release fixture in a fresh private temporary directory.

```sh
replay_dir=$(mktemp -d) || exit 1
python3 - "$replay_dir" <<'PYTHON'
import json
from pathlib import Path
import sys

fixture = json.loads(Path("tests/fixtures/releases/390.json").read_text())
replay_dir = Path(sys.argv[1])
(replay_dir / "target.json").write_text(json.dumps(fixture["target"]))
(replay_dir / "first.json").write_text(
    json.dumps(fixture["timeline"][0]["observation"])
)
PYTHON
python3 scripts/release_status.py start "$replay_dir/ledger.json" "$replay_dir/target.json"
python3 scripts/release_status.py observe "$replay_dir/ledger.json" "$replay_dir/first.json" \
  --expect-revision 0 --now 2026-12-15T14:26:00Z
python3 scripts/release_status.py status "$replay_dir/ledger.json" --now 2026-12-15T14:26:00Z
python3 scripts/release_status.py resume "$replay_dir/ledger.json" --now 2026-12-15T14:26:00Z
```

The two reads report the next action as `verify_control` and leave the ledger
revision unchanged. The fixture exercises the checker with invented evidence.

### Check the candidate against the serving inventory

At promotion review or after verifying live routing, compare the latest ledger
snapshot with independently collected, redacted evidence. Use the snapshot time
as `verified_at` for each inventory, database, API, worker, scheduler and web
record after verifying it for that observation. Keep original verification times
with earlier records.

```sh
python3 -m scripts.release_evidence "$ledger" "$evidence"
```

To try [the synthetic evidence file](../../tests/fixtures/releases/390-evidence.json),
continue the replay above from ledger revision 1.

```sh
python3 - "$replay_dir" <<'PYTHON'
import json
from pathlib import Path
import subprocess
import sys

fixture = json.loads(Path("tests/fixtures/releases/390.json").read_text())
replay_dir = Path(sys.argv[1])
observation = replay_dir / "next.json"
for revision, entry in enumerate(fixture["timeline"][1:10], start=1):
    observation.write_text(json.dumps(entry["observation"]))
    subprocess.run([
        sys.executable, "-m", "scripts.release_status", "observe",
        str(replay_dir / "ledger.json"), str(observation),
        "--expect-revision", str(revision), "--now", fixture["now"],
    ], check=True, stdout=subprocess.DEVNULL)
PYTHON
python3 -m scripts.release_evidence "$replay_dir/ledger.json" \
  tests/fixtures/releases/390-evidence.json --now 2026-12-15T14:26:00Z
```

The companion reports `MATCHED` with one retained hold.

Use the full suite's actual checkout and run IDs. The tested merge and selected
candidate must be the same commit, even if another commit has the same tree.
Trace each role through its build ID, digest and deployment. Include the
serving API and worker boots, queue and scheduler evidence and live web route.
Use provider-qualified build IDs. A shared build ID must refer to the same
digest. Record a redacted database identity for the API, worker queue and
scheduler's direct connection. Each must match the inspected database. The
latest successful queue check must come from the currently serving worker boot
and be at most 300 seconds old at evaluation.
Confirm that the connected leader is running the scheduler after it refreshes
registrations for the current generation.
Before promotion the previous web deployment still serves traffic.
Check the staged build separately, including its API origin and asset digest.
After promotion, collect fresh evidence for the live candidate.

`MATCHED` (exit 0) means the supplied records agree. It leaves every hold and
manual decision in place. `HELD` (exit 1) means stop and reconcile the evidence.
If an old service lacks metadata, independently verify its identity, exit and
inability to restart. Keep the hold if any consumer is unaccounted for.
This command cannot authenticate a source or confirm inventory completeness.
It never updates the ledger.

## Rolling back

### Code

- **Frontend:** in Vercel, promote the previous production deployment (Deployments → Instant Rollback, or `vercel rollback`).
- **API and worker:** in Railway, redeploy each service's previous successful deployment, or revert the change on `main`.
  - The API refuses to start unless the schema is exactly at its own Alembic head.
  - A rollback across a migration therefore also needs the matching schema change.
  - Releases before #62 use head `c9d0e1f2a3b4`. Release #62 introduced `d0e1f2a3b4c5`, which drops v1's
    `apscheduler_jobs` table. Release #143 introduced `e1f2a3b4c5d6`, which clears the session ids stored in login
    history. Use the target release's migration chain to determine its head.
  - To roll back to a release before #143, first step the schema back. From a checkout of a later release, with the
    repository's virtualenv active, run it with the API's variables:
    `railway run --service api --environment production -- env FLASK_APP=run.py SCHEDULER_ENABLED=false RACCOON_MIGRATION_STEP=1 flask db downgrade d0e1f2a3b4c5`.
    For a release before #62, downgrade to `c9d0e1f2a3b4` instead. Each of these downgrades changes only the recorded
    revision.

### Recent data changes

Stop the worker first, so no operation runs across the restore: in Railway, open the worker's active deployment and choose Remove. Then restore `production` to an earlier moment, keeping the current state as another branch:

```sh
npx neonctl branches restore production '^self@2026-10-20T12:00:00Z' \
  --project-id <project id of raccoon.fm-db> --preserve-under-name production-before-restore
```

Connections drop briefly and the API reconnects. Then redeploy the API, then the worker. If the restore point
predates a migration, the API's pre-deploy step upgrades the schema again. The worker has no pre-deploy step
and refuses to start on an older schema.

### Back to the pre-cutover snapshot

This discards everything since 2026-10-17.

1. Stop the worker as described above.
2. Restore `production` from the backup branch:
   ```sh
   npx neonctl branches restore production backup-final-before-v2-cutover-2026-10-17 \
     --project-id <project id of raccoon.fm-db> --preserve-under-name production-before-restore
   ```
3. Clear the unreadable tokens and pause routines, as the cutover did. Use the branch's direct connection string:
   ```sh
   psql "$(npx neonctl connection-string production --project-id <project id of raccoon.fm-db> --database-name neondb)" \
     -c "BEGIN; UPDATE users SET encrypted_refresh_token = NULL; UPDATE schedules SET is_enabled = false; COMMIT;"
   ```
4. Redeploy the API. Its pre-deploy step upgrades the schema from `f7a8b9c0d1e2` to `e1f2a3b4c5d6`.
5. Redeploy the worker.
6. Users sign in again with Spotify and re-enable their routines.

### Previous platform

There is no rollback to it:

- the DigitalOcean app was destroyed on 2026-10-18
- its repository is archived as `chrisrogers37/shuffify-v1`

## Retired Railway PostgreSQL

The Railway PostgreSQL these services used before the move to Neon was deleted on
2026-10-19, after the final dump listed under [Backups](#backups). No service used it.
`.railway/railway.ts` no longer declares it, so no plan recreates it.
