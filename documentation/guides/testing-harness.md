# Local Test Harness

`scripts/harness.sh` runs the real app locally the way production is shaped:
PostgreSQL, Redis, CSRF on, a separate operation worker with an in-memory
APScheduler scheduler, and migrations
applied by `flask db upgrade` before the app starts, then verified at head when
it does. A new database is first built from the models by
`flask create-schema`. Everything it talks to is on this machine.

It exists so changes can be proven end to end, without ever touching a real
Spotify account or production. Spotify is a local fake (see
[The fake Spotify](#the-fake-spotify)), and behaviour tests drive the running
app through its flows against it (see [Behaviour tests](#behaviour-tests)).
A headless-browser pass over every page is one of them (see
[The browser pass](#the-browser-pass)).

## Commands

```bash
scripts/harness.sh setup          # idempotent: everything below, then (re)start and check the app
scripts/harness.sh setup --quick  # same, without lint and tests
scripts/harness.sh e2e            # behaviour tests against the running app (pytest args pass through)
scripts/harness.sh down           # stop the app and services (data is kept)
scripts/harness.sh status         # what is running, and any blocked connections
scripts/harness.sh reset-db       # drop and re-create the database, then setup --quick
```

After changing code or migrations, run `setup --quick` again: it always
restarts the app, so the schema check and the network guard's log cover the
code that is running now.

`setup` does, in order:

1. Creates `.venv/` with Python 3.12 (what CI uses) and installs
   `requirements/dev.txt`. Skipped when the requirements have not changed, or
   when `HARNESS_PYTHON` names an interpreter the caller manages.
2. Generates `SECRET_KEY`, `TOKEN_ENCRYPTION_KEY`, and `WORKER_CONTROL_TOKEN` into
   `.harness/secrets.env`, once per checkout. They are never printed, and
   `.harness/` is gitignored.
3. Starts PostgreSQL on `127.0.0.1:54329` and Redis on `127.0.0.1:63799`, with
   their data under `.harness/`. PostgreSQL uses trust authentication on a
   loopback-only listener: a throwaway database needs no password.
4. Builds a new database from the models with `flask create-schema`, which
   stamps it at the migration head and leaves a database that already has a
   revision as it is, then applies migrations with `flask db upgrade`. Both
   run with `RACCOON_MIGRATION_STEP` set for those processes only.
5. Unless `--quick`: runs `ruff check .` and `scripts/check-migration-chain.py`,
   and runs `scripts.check_owner_contract`, `pytest cli/tests` and
   `pytest tests/ -m "not integration"` under `env -i` with
   the values of CI's backend jobs and `FLASK_SKIP_DOTENV=1`, so other shell exports
   and Flask dotenv auto-loading cannot add settings to them. A test whose
   precondition is missing here (`node` on `PATH`, say) skips and the run still
   passes; CI fails on such a skip (see [Skips fail CI](#skips-fail-ci)).
6. Starts the fake Spotify on `http://127.0.0.1:8900`, the fake Google on
   `http://127.0.0.1:8901`, a fresh Gunicorn
   gthread API on `http://127.0.0.1:8000`, and a separate operation worker,
   stopping this checkout's earlier processes. Worker health/control binds only
   to `127.0.0.1:8001`; `HARNESS_WORKER_CONTROL_PORT` selects another local port.
   API and worker share the private control token and explicit UTC timezone. Both use `127.0.0.1` rather than `localhost`: Spotify refuses
   `localhost` redirect URIs, and so does the fake. It
   then checks:
   - `/health` reports the database healthy;
   - the logged-out pages return 200;
   - a whole sign-in works through the fakes: `/login`, the fake Google's
     account chooser as the seeded person `alice`, `/auth/google/callback`
     checking her ID token, then a JSON session that names her and reports
     no Spotify app; then her workspace saves the harness's Spotify app
     (`PUT /api/workspace/spotify-app`) and connects through it:
     `/spotify/connect`, the fake Spotify's consent page as `alice`,
     `/spotify/callback` exchanging the code, and a session that shows the
     connection;
   - every Spotify app the database holds is one the fake has registered
     (`harness/connection_check.py`);
   - the fake Google refused nothing the app sent;
   - the fake Spotify recorded no call that departs from Spotify's
     documentation;
   - the app logged its schema as verified at Alembic head;
   - worker health confirms readiness and scheduler leadership;
   - the API did not start APScheduler;
   - the network guard blocked nothing.

The API, worker and fake keep running after `setup`. Their logs are
`.harness/app.log`, `.harness/worker.log` and `.harness/fake-spotify.log`.
Shutdown gives the worker up to 30 minutes to drain its current operation.
The worker stops before a database reset. Schedule definitions live in the
database; live registrations remain in worker memory.

### Keep data from an early Workshop pin preview

A local database that ran the occurrence-pin PR before the Activity migrations
landed can report the latest pin revision while missing Activity tables. The
pin revisions kept their IDs as the PR moved onto newer versions of main.

For a preview you want to keep, stop its API and worker, back up the database,
and restore that backup to a separate local database. Point `DATABASE_URL` at
the restored copy. From the checkout that originally applied the pin migration,
record its `down_revision` from `121000000001_track_lock_slot.py`. The preview
bases were `301000000002`, `302000000002`, and `302000000004`. Use the
database's migration log or its original checkout at the time of upgrade to
identify the base. The current PR file records the production base instead.

In the restored database, read `alembic_version.version_num` and inspect
`track_locks`. Revision `121000000001` has `occurrence_added_at`.
Revision `121000000002` has both `occurrence_added_at` and
`occurrence_snapshot_id`. Save the pin IDs and positions for comparison.
Proceed once the recorded revision, columns, and original base agree.
A database upgraded from main's `302000000005` already has the delivery
schema and follows the ordinary `flask db upgrade` path.

Run the following with the current checkout and the restored local copy.
Set `PIN_PREVIEW_BASE` and `PIN_PREVIEW_REVISION` to the values verified above.

```sh
set -eu
: "${DATABASE_URL:?set this to the restored local preview copy}"
: "${PIN_PREVIEW_BASE:?set the verified original base}"
: "${PIN_PREVIEW_REVISION:?set the verified pin revision}"
export FLASK_APP=run:app FLASK_SKIP_DOTENV=1 SCHEDULER_ENABLED=false RACCOON_MIGRATION_STEP=1
flask db stamp "$PIN_PREVIEW_BASE"
flask db upgrade 302000000005
flask db stamp "$PIN_PREVIEW_REVISION"
flask db upgrade
```

The first stamp lets Alembic apply the missing Activity revisions. The second
records the pin migrations whose columns were already present. The final
upgrade adds any remaining pin migrations. If a command fails, retain the
original backup and inspect the failed step before continuing. Verify that
both pin columns exist, the saved IDs and positions match, and
`activity_email_deliveries`, `workspace_feed_events.email_pending`, and
`routine_slot_facts.email_enabled` exist before starting the preview against
the repaired copy.

## Safety

Processes the harness starts (the app, the migration step and the fake
Spotify) cannot reach Spotify or production at all.

- **Clean environment.** Harness processes start from `env -i` plus an
  explicit list of variables, excluding other shell exports such as real
  Spotify credentials, a production `DATABASE_URL`, or a Sentry DSN.
  `FLASK_SKIP_DOTENV=1` prevents Flask's CLI and `app.run()` from loading
  `.env` or `.flaskenv` files in the checkout or its ancestors. `config.py`
  also skips its own `load_dotenv()` when `APP_CONFIG=harness`.
- **`HarnessConfig` refuses unsafe settings** (`config.py`,
  `HarnessConfig.assert_safe`). The app will not start unless:
  - every host libpq would be handed for `DATABASE_URL` is on localhost, and
    `REDIS_URL` is on localhost. The database check reads the connection
    parameters libpq actually receives (SQLAlchemy's connect arguments, joined
    as psycopg2 joins them, parsed by libpq's own parser), not the URL text:
    the parsers disagree in ways that name another host, such as a `#` before
    the query, `?dsn=`, a key with a stray space, or a second host in a list.
    A `service` definition, and the `PGHOSTADDR`/`PGSERVICE` environment
    variables, are refused for the same reason;
  - `SENTRY_DSN` is empty;
  - `SPOTIFY_BASE_URL` points Spotify at this machine;
  - `RACCOON_ALLOW_SCHEMA_DRIFT` is unset.

  The refusal is a `HarnessSafetyError`, not a `ValueError`, because
  `create_app()` logs and continues past a `ValueError` for non-production
  configs.
- **Network guard** (`harness/netguard/sitecustomize.py`). Every Python
  process the harness starts loads it at interpreter start. A socket may open
  only to a Unix socket or to a loopback address on one of the harness's own
  ports. Forward-resolving any hostname other than `localhost` is refused.
  - Loopback alone is not allowed through. Some environments route outbound
    HTTPS through a local proxy on `127.0.0.1`, so that rule would let a
    request to Spotify out.
  - A refusal raises `NetguardViolation`. It is deliberately not an `OSError`,
    so HTTP clients fail at once instead of retrying.
  - Every refusal is appended to `.harness/netguard-violations.log`, and
    `setup` fails if that file is not empty. A later `setup` shows any entries
    left from the previous run and keeps them in
    `netguard-violations.previous.log` before starting a fresh log.
  - A guard that fails to load stops the process instead of letting it run
    unguarded (Python's `site` would otherwise print the error and carry on).
    `setup` also starts a harness process and confirms the guard is active
    before it starts the app.
  - It wraps `connect`, `connect_ex`, `sendto` and `sendmsg` (the last two
    name a destination per call), and forward resolution (`getaddrinfo`,
    `gethostbyname`, `gethostbyname_ex`). Reverse lookups are left alone:
    they connect to nothing, and wrapping them would make
    `socket.getfqdn()` raise something other than `OSError`.
  - The guard covers sockets opened from Python (requests, urllib3,
    redis-py): every path to Spotify. psycopg2's libpq connects from C and is
    covered by `HarnessConfig`'s database check instead.
- **External services are vetted before contact.** With
  `HARNESS_SERVICES=external` the script starts and probes nothing; the first
  connection is the migration step, a harness process, so `HarnessConfig`
  checks both URLs before it. The services must already be up (CI's service
  containers have health checks). The script also unsets every `PG*`
  variable, so its own `psql`/`createdb` calls cannot be redirected.
- **Spotify is pointed at this machine** (`raccoon/spotify/endpoints.py`).
  The harness sets `SPOTIFY_BASE_URL=http://127.0.0.1:8900`. That one setting
  moves the three Spotify hosts the app uses to that origin, with their paths
  unchanged:
  - the Web API (`/v1/...`);
  - OAuth (`/authorize`, `/api/token`, `/api/revoke`);
  - the public pages the playlist scraper reads (`/embed/playlist/...`,
    `/playlist/...`).

  The CSP `form-action` follows it, so the login form can follow the OAuth
  redirect there.

  The fake Spotify listens there. Safeguards around the setting:
  - It is resolved once, at import.
  - It accepts only a loopback origin, because the token endpoint receives
    codes and refresh tokens.
  - Production refuses to start with it set at all
    (`config.validate_required_env_vars`).
  - `HarnessConfig` refuses to start unless the client resolved to a local
    origin.
  - `setup` logs in through the local `/authorize`.
  - With it unset, every URL is byte-for-byte the production one
    (`tests/test_spotify_endpoints.py`).
- **Google is pointed at this machine** (`raccoon/services/google_oidc.py`).
  The harness sets `GOOGLE_BASE_URL=http://127.0.0.1:8901`, which moves both
  Google hosts the app uses, sign-in (`/o/oauth2/v2/auth`) and the token
  endpoint (`/token`), to that origin with their paths unchanged. The fake
  Google listens there, and the harness's React origin adds it to the CSP
  `form-action`, as it does the fake Spotify, so the sign-in form can follow
  the redirect. The setting has the same safeguards as `SPOTIFY_BASE_URL`:
  - It is resolved once, at import, and accepts only a loopback origin.
  - Production refuses to start with it set.
  - `HarnessConfig` refuses to start unless both Google URLs resolved to a
    local origin and the Google client ID and secret are the harness fakes.
  - With it unset, both URLs are Google's own
    (`tests/services/test_google_oidc.py`).

  The harness also sets `PUBLIC_ORIGIN` to its own `http://127.0.0.1` origin,
  which `HarnessConfig` requires, so the session's Spotify redirect URL names
  the harness.
- **The scheduler runs only inside harness processes.** Those processes can
  reach nothing but local services. It is disabled for the migration step.

## The fake Spotify

`harness/fake_spotify/` is a small Flask app standing in for all three Spotify
hosts at one origin. It answers every call raccoon.fm makes:

| Spotify host | Paths |
|---|---|
| `accounts.spotify.com` | `/authorize` (a page to pick a seeded user), `/api/token` |
| `api.spotify.com` | `/v1/me`, `/v1/me/playlists` (GET, POST), `/v1/playlists/{id}` (GET, PUT), `/v1/playlists/{id}/items` (GET, POST, PUT, DELETE), `/v1/tracks/{id}`, `/v1/search` |
| `open.spotify.com` | `/embed/playlist/{id}`, `/playlist/{id}` (the scraper's pages) |

Its rule: **raccoon.fm decides which calls it serves, Spotify's documentation
decides how each behaves.** It was never written from what raccoon.fm expects,
because a fake built that way agrees with the app's mistakes.

- **Shapes.** `scripts/extract-spotify-shapes.py` pulls the structure of
  those operations (query parameters, request bodies and responses: field
  names, types, nullability, required fields, enums and bounds; no
  descriptions or values), their scopes and whether each is deprecated, out
  of Spotify's published OpenAPI schema into
  `harness/fake_spotify/shapes.json`, which is committed. A test fails if
  raccoon.fm calls a deprecated operation.
  - The fake models a Development Mode app, so the fields Spotify removed
    for those apps are left out (`DEV_MODE_REMOVED` in `shapes.py`).
  - Where Spotify is known to differ from its schema, `shapes.py` corrects
    the loaded shapes, each with a comment saying how that is known.
  - Regenerate with `python scripts/extract-spotify-shapes.py`; `--check`
    reports drift. Both need network access to `developer.spotify.com`,
    Spotify's documentation site. Nothing is sent to Spotify's API.
- **Checked on every call.** The fake checks each `/v1` request against the
  documented parameters and body before serving it, and each response
  against the documented shape for its status after.
  - A request that breaks a documented constraint (a missing required field,
    a `limit` out of range, a value outside an enum) gets the `400` Spotify
    would give.
  - Anything undocumented on either side is recorded, logged, and listed at
    `GET /_fake/violations`: a parameter or body field the client sends that
    Spotify does not read, a body that is not JSON, a call to an endpoint
    the fake does not serve (such as one Spotify removed), or a response the
    fake got wrong. Both test suites and `scripts/harness.sh` fail unless
    that list is empty.
- **Behaviour.** It follows the reference, including the parts that catch
  code out:
  - pages default to 20 items (playlists) or 5 (search), with at most 50 or 10;
  - another user's playlist returns metadata only, and its items are a 403;
  - writes take at most 100 URIs;
  - removing a URI removes every occurrence;
  - Change Playlist Details answers `200` with no body;
  - a write needs the modify scope for the playlist's visibility
    (`playlist-modify-public` or `-private`), and a creation the one for the
    new playlist's; without `playlist-read-private`, `/me/playlists` lists
    public playlists only. Missing scopes are a 403. The scope the fake asks
    for must be one the schema lists for that operation;
  - an app's redirect URIs follow Spotify's rule: HTTPS, or HTTP on a
    loopback IP literal, and never `localhost`; registration refuses any
    other;
  - every href and `next` link stays on the fake's own origin, and images are
    `data:` URIs, so nothing a client follows leaves the machine.
- **Apps and OAuth.** The fake starts with no Spotify app. `POST /_fake/apps`
  registers one, as a developer does on Spotify's dashboard: a client ID (32
  lowercase hexadecimal characters), its redirect URIs, and optionally the
  users it lets in; anyone else's Web API calls get Spotify's 403 "User not
  registered in the Developer Dashboard". `DELETE /_fake/apps/{client_id}`
  deletes one, and its client ID then gets `invalid_client`. Registrations
  outlive `/_fake/reset`, and `scripts/harness.sh` registers the harness's
  app when the fake starts.
  - OAuth is the authorization code flow with PKCE, for a public app:
    `/authorize` needs a registered app, one of its redirect URIs and an S256
    `code_challenge`, and the token endpoint takes `client_id` in the form,
    checks `code_verifier` against the challenge, and refuses any
    `Authorization` header, which it also records as a violation.
  - Codes and tokens are tied to the app they were issued to.
  - A refresh answers with no new refresh token, as Spotify's does, unless
    the `rotate_refresh` fault is armed.
- **Profile.** It models a Spotify Development Mode app: the field changes
  for those apps apply, and the endpoints removed for them
  (`POST /users/{id}/playlists`, `GET /tracks`) are not served. Nor is
  `GET /audio-features`, which Spotify withholds from them and raccoon.fm does
  not call. A call to one is recorded as a violation.
- **The real client is held to it.** `tests/test_fake_spotify_client_contract.py`
  runs raccoon.fm's own `SpotifyAuthManager`, `SpotifyAPI` and scraper, unmocked,
  against the fake on a loopback socket, with every Spotify URL raccoon.fm
  builds (listed in `tests/spotify_urls.py`) repointed there. A test fails on
  a retry backoff, because it means the client misread a documented
  response; on anything the fake recorded; and on a lookup of any other
  host or a connection to anywhere but the fake. A test in
  `tests/test_spotify_endpoints.py` scans every raccoon.fm module and class
  for a Spotify URL missing from that list.
- **Seeded state** (`seed.json`). Seven users, `alice` to `grace`, which is
  more than Spotify's five-user cap for Development Mode apps. A generated
  catalogue of 384 tracks. Playlists chosen to exercise code paths:

  | Playlist | Owner | Exercises |
  |---|---|---|
  | Morning Mix | alice | the basic shuffle, 40 tracks |
  | Long Haul | alice | 250 tracks: several pages, three write batches |
  | Morning Mix [Archive] | alice | an empty archive pair |
  | Old Faithful | alice | the legacy `tracks`/`track` response shape |
  | On Repeat | alice | duplicate tracks |
  | Road Trip | bob, collaborative | alice can edit it; carol follows it and cannot |
  | Bob's Finds | bob, public, alice follows | a raid source she cannot edit; the scraper reads its embed page |
  | Late Night, Focus, Sunday, ... | others | public playlists for search and raids |

  IDs are stable 22-character base62 strings derived from names, so a database
  that outlives the fake still points at the same playlists.
- **Tokens** are signed and stateless, so a refresh token the app stored
  before a restart of the fake still works after it.
- **Logging in by hand.** Open `http://127.0.0.1:8000`, log in, and pick a
  user on the fake's consent page. Automated clients add `fake_user=<id>` to
  the authorize URL instead.
- **Inspecting and resetting.** Outside Spotify's API, `/_fake/playlists`,
  `/_fake/playlists/{id}` and `/_fake/users` show the state,
  `/_fake/violations` what it recorded, `/_fake/calls` each Web API call it
  let in with the app its token was issued to, and `POST /_fake/reset`
  restores the seed (keeping the record of violations), forgets the calls and
  clears any armed faults. `POST /_fake/playlists` gives the seeded people more
  playlists until that reset (`Store.add_collection` has the format), and
  `/_fake/playlists?dates` adds when each row was added.
  State is in memory, so restarting the fake also resets it; playlists
  created since are gone.
- **Faults** (`faults.py`). Spotify documents how it answers when it is
  busy, out of quota or failing, or when it refuses the app, the grant or
  the user, but no account can be made to answer that way on demand. A test
  arms one with `POST /_fake/faults`:

  ```json
  {"operation": "POST /playlists/{playlist_id}/items", "kind": "quota",
   "playlist_id": "<id>", "skip": 0, "times": 1}
  ```

  | `kind` | Answer |
  |---|---|
  | `rate_limit` | 429, with `Retry-After: <retry_after>` when given (Spotify "normally" sends it) |
  | `quota` | 429 with `{"error": {"status": 429, "message": "Too many requests", "reason": "QUOTA_EXCEEDED"}}`, Spotify's spent-quota answer |
  | `server_error` | 500, 502 or 503 (`status`, default 503), before the operation runs, so nothing is applied |
  | `slow` | served normally, `delay` seconds late (at most 60), or as soon as it is released. A write is still applied after a client that gave up on it |
  | `user_not_allowed` | 403, "User not registered in the Developer Dashboard", Spotify's answer for an account that isn't on a development-mode app's user list |

  Four more arm the token endpoint, with `"operation": "POST /api/token"`.
  `app_rejected`, `grant_revoked` and `redirect` answer a token request of
  either grant; `rotate_refresh` changes how a refresh is answered and leaves
  a code exchange alone:

  | `kind` | Answer |
  |---|---|
  | `app_rejected` | 400 `{"error": "invalid_client", ...}`: Spotify refusing the app |
  | `grant_revoked` | 400 `{"error": "invalid_grant", ...}`: Spotify refusing the refresh token or the code |
  | `redirect` | a 307 to `/_fake/redirect-target`, which records each request it gets (`GET /_fake/redirected`) |
  | `rotate_refresh` | a refresh answered with a new refresh token; the one presented is refused from then on (until a reset), as Spotify's documentation says a refresh may be |

  Unarmed, the token endpoint answers as Spotify does: a refresh returns no
  new refresh token and the one presented keeps working; a refresh token the
  fake did not issue to that app gets 400 `{"error": "invalid_grant",
  "error_description": "Invalid refresh token"}`, and a `client_id` no
  registered app has gets 400 `{"error": "invalid_client",
  "error_description": "Invalid client"}`.

  `operation` is one of the operations in `shapes.json`, or the token
  endpoint for those four, and `playlist_id`
  narrows a playlist operation to one playlist. The fault lets `skip`
  matching calls through, answers the next `times` of them, then the fake
  serves normally again. A `/v1` fault comes after the request checks, so a
  request Spotify would refuse still gets its 400; a token refusal answers
  before the token request is checked. `GET /_fake/faults` lists
  each fault with how many calls it saw and answered; `DELETE /_fake/faults`
  and `/_fake/reset` clear them. `POST /_fake/faults/release` ends the wait
  of every armed slow fault: held calls are answered at once and its later
  calls are not held (they still count as answered). A test that needs a
  write in flight arms a generous `delay` as a ceiling, acts while the call
  is held, then releases it instead of waiting the delay out; a slow fault
  armed after a release holds again. The published schema's error object
  predates the quota `reason`, so `shapes.py` adds it to the 429's error
  object only.
- **Isolation.** It runs under the network guard, allowed only its own port,
  and starts from an empty environment: it gets none of the app's settings
  or secrets.
- Reordering by `range_start` and `insert_before` moves the original entries
  and preserves each occurrence's date. The fake also verifies a supplied snapshot.
- The fake refuses unsupported requests with 400. These include setting
  `collaborative` on a write, searching for
  types other than tracks and playlists, or several at once; `fields`
  filters with dots or `!` exclusions. Also not modelled yet: faults on the
  authorize and public pages (faults cover `/v1` operations and the token
  endpoint), and how Spotify's real login page looks.

## The fake Google

`harness/fake_google/` stands in for the two Google hosts the app uses for
sign-in, at one origin:

| Google host | Paths |
|---|---|
| `accounts.google.com` | `/o/oauth2/v2/auth` (a page to pick a seeded person) |
| `oauth2.googleapis.com` | `/token` |

It follows Google's OpenID Connect documentation for the authorization-code
flow:
- **Sign-in.** It refuses a request with another client ID, a redirect URI
  that is not registered, a `response_type` other than `code` or a scope
  without `openid`, as Google does, on its own error page. It also refuses
  one without a `state` or a `nonce`: Google accepts one, but the app sends
  both every time. `fake_user=<id>` signs a seeded person in and redirects
  back with a code, the state, the granted scope and `authuser`; without
  it, the page lists the seeded people, and its Cancel link redirects back
  with `error=access_denied` and the state.
- **The token endpoint.** It takes the client ID and secret in the form or
  as HTTP Basic, and a code works once, for the redirect URI it was issued
  to, for ten minutes. The answer carries an access token, `expires_in`,
  `token_type`, the scope and an ID token.
- **The ID token** is an unsigned JWT (`"alg": "none"`, an empty signature
  segment), since the app checks its claims: `iss`
  (`https://accounts.google.com`), `aud` and `azp` (the fake client ID),
  `sub`, `iat`, `exp` and the nonce, plus `email` and `email_verified` for
  the `email` scope and `name` for `profile`.
- **Recorded.** Every request it refuses, and any call to a path it does not
  serve, is logged and listed at `GET /_fake/violations`.
  `scripts/harness.sh` fails unless that list is empty after `setup` and
  after `e2e`. `POST /_fake/reset` forgets the codes not yet exchanged, and
  `GET /_fake/people` lists the seeded people.
- **Seeded people** (`seed.json`). `alice` to `grace` share their ids and
  display names with the fake Spotify's users, so one name signs in with
  Google and connects Spotify. `hana`'s address is not verified, and `kim`
  and `kim-too` share a display name.
- **The app's client is held to it.** `tests/test_fake_google.py` runs the
  app's own authorization URL, code exchange and ID token checks against it.
- **Isolation.** Like the fake Spotify, it runs under the network guard,
  allowed only its own port, with none of the app's settings or secrets.

## Scenarios and behaviour labels

The fake follows Spotify's documentation; it has not been checked against
real Spotify. Two pieces track how far that goes.

**Labels** (`harness/fake_spotify/behaviours.json`). Every behaviour the fake
models is listed with where it comes from and a label: `docs-only` (from
Spotify's references, changelogs and announcements alone) or
`checked-live` (confirmed against real Spotify too, saying how), such as the
public embed page, which the live integration tests read, and `limit=0`
being refused. The fault
answers (rate limit, spent quota, 5xx, and the refused app, grant and user)
are listed too, `docs-only`: Spotify cannot be made to give them on demand.
Each behaviour names the scenario a
live replay checks it with, or says why none can (a scope check needs a
second token; a login is not a Web API call).

**Scenarios** (`harness/scenarios/<id>.json`). A scenario is a behaviour as
Web API calls and the answers Spotify should give, with no real ID in it:
playlists are roles the target binds (`own`, a playlist of the user's the
scenario may write; `foreign`, another user's public playlist, read only)
and tracks are `{track1}`, `{track1.id}`, ... . A step names a call, an
optional query and body, and the expected answer: the status, and as
needed the items' track URIs in order, fields present and equal, fields
absent, list lengths, or no body. `harness/scenarios/__init__.py` documents
the format and runs a scenario against a target; `harness/scenarios/fake.py`
is the target for the fake (in process, as alice, each `own` role a new
private playlist). `tests/test_scenarios.py` replays every scenario against
the fake, fails if the fake recorded anything, and keeps the labels and the
scenarios in step.

Live replay compares these same scenarios with real Spotify through a target
that supplies authentication and playlist bindings. The runner's `validate`
check rejects writes to playlists without an `own` role and calls that create
playlists before making any request. A live target must bind `own` roles only
to explicitly allowlisted test playlists. Mark a behaviour `checked-live` only
when a live replay confirms it; a fake-only replay does not establish Spotify's
response. This repository supplies the fake target; a live target must be
provided separately.

## Behaviour tests

See [playlist worker recovery](playlist-worker-recovery.md) for a four-write
rotation example and the tests for partial progress, retries and restart.

`scripts/harness.sh e2e` runs `tests/e2e/` against the app and fake that
`setup` left running. The tests run as a harness process: an empty
environment, the network guard on, and only the harness's own ports
reachable. A plain `pytest tests/` collects none of them, since only `e2e`
sets the URLs they need. Extra arguments go to pytest
(`scripts/harness.sh e2e -k raid -x`).

Each test signs in through the fakes as a seeded person, as the browser would:
`/login`, the fake Google's account chooser, `/auth/google/callback` (which
must send the browser home, to a session that names that person), then, when
the workspace has no Spotify connection yet, `/spotify/connect`, the fake
Spotify's consent page and `/spotify/callback`, then the CSRF token from the
session in the header the app's JavaScript sends. It then calls the app's own routes and checks Spotify's side
of the outcome in the fake's state (`/_fake/playlists/{id}`), not in what the
app says about itself. The Workshop page edits in the browser and commits the
result, so its tests stage the edit themselves, as the page's JavaScript does,
and go through the app for the rest: search, loading another playlist, and the
commit. Covered:

| Flow | What is checked |
|---|---|
| Login | the app lists exactly the playlists alice can edit (owned or collaborative) |
| Each shuffle algorithm, on 250 tracks | a new order of the same tracks; undo restores the old one |
| Several shuffles, then undo each | each undo walks back one order |
| Shuffling a playlist alice cannot edit | refused with a 403, and the playlist untouched |
| Workshop track operations (remove, move, add a search result) | exactly the staged order; undo restores it |
| Workshop merge from another of her playlists | the merged order, with the source untouched |
| Workshop, another user's playlist | the app answers in restricted mode: its name and a search, no tracks |
| Raid: link a staging playlist, watch Bob's Finds, raid, keep two, dismiss one | the private `[Raids]` playlist, the staged and remaining tracks, a target with the kept ones, and a second raid, for as many as the source has, that takes exactly the tracks not yet seen |
| A scheduled shuffle (hourly cron with its next slot due during the test) | the worker’s in-memory scheduler enqueues a durable routine operation and the worker reorders the playlist (up to two minutes); the test then deletes the schedule through the app |
| A scheduled shuffle run while Spotify rate-limits its first write | the client waits out `Retry-After`, the playlist is reordered, and the run succeeds |
| A scheduled shuffle whose second write batch Spotify refuses for quota | the run fails as `failed_rolled_back` and the playlist is exactly as it was, not cut to the last 100 tracks |

**Every test starts from the seed.** Before and after each one, failed or
not, the fixture empties the app's tables (all but `alembic_version`, so a raid
does not remember the last test's dismissed tracks), waits for the worker to
refresh its routines from the emptied tables (the next test's routines reuse
the last test's ids), clears the app's Spotify cache and rate-limit counters in
Redis, then resets the fake. It does so only
in a process the network guard is loaded into (which `e2e` starts), and only
after `HarnessConfig.assert_safe()`, the check the harness app passes before it
starts. It connects through the very URLs that check read; the database's
reaches libpq exactly as the check parsed it. A test fails if the fake
recorded any call that departs from Spotify's documentation while it ran.
Whether the tests pass or not, `e2e` then checks the network guard's log and
both fakes' records, as `setup` does: it fails if any of them recorded
anything, and otherwise exits with pytest's status.

### Workshop lost-reply check

From the repo root on Linux, use a disposable harness stack with dedicated PostgreSQL and
Redis, the local fake providers, and ports and state reserved for this checkout. Run one
test process at a time against the stack.

```bash
(
  set -eu
  unset HARNESS_PYTHON
  cleanup() {
    local status=$? cleanup_status=0
    scripts/harness.sh down || cleanup_status=$?
    if (( status == 0 )); then
      status=$cleanup_status
    fi
    exit "$status"
  }
  trap cleanup EXIT

  git rev-parse HEAD
  scripts/harness.sh setup --quick
  .venv/bin/python -m playwright install --with-deps --only-shell chromium
  case_id=tests/e2e/test_workshop_source_recovery.py::test_reload_recovers_unsent_archive_step_after_lost_target_reply
  report_dir=$(mktemp -d .harness/lost-reply.XXXXXX)
  printf 'JUnit report will be written to %s/lost-reply.xml\n' "$report_dir"
  scripts/harness.sh e2e "$case_id" --collect-only -q
  scripts/harness.sh e2e "$case_id" --fail-on-skip -o junit_family=xunit1 \
    --junitxml="$report_dir/lost-reply.xml"
)
```

Confirm collection lists the exact node ID. For a passing result, confirm that the same
case executed once without skips, setup or teardown errors, or test failures, and that the
wrapper exited successfully after its network and fake-provider checks. Collection alone
shows selection. A skip, unexecuted case, or missing report or checkpoint leaves execution
evidence incomplete.

Read the `lost_reply_evidence` property in the JUnit report for the checkpoints
recorded before reset. Review makes zero mutations. The
worker completes the save and fake Spotify records one target DELETE, leaving 39 tracks in
order. The browser receives a simulated lost reply, and the first reload makes zero
additional writes. Confirming the outstanding step makes one archive POST with the removed
track present once. The second reload and final check after the worker and fake settle show
zero extra writes. Share the revision, node ID, result and observed counts and state checks.
Keep request bodies, headers and tokens out of the evidence. This focused check complements
the complete [Linux harness job](#harness-job).

### The browser pass

`tests/e2e/test_pages.py` opens every page in headless Chromium (Playwright),
at phone (360x800, the most common Android width), folding-phone cover
screen (280x653, the narrowest in common use) and desktop (1440x900) sizes. It visits the logged-out pages (landing, terms, privacy, a missing
page), then signs in as alice the way a person does: the landing page's
consent box and button, the fake Google's account chooser, then, when her
workspace has no Spotify connection yet, the Connect Spotify button and the
fake Spotify's consent page. As alice it visits the
dashboard, schedules and activity before anything is made (the activity
already lists her log-ins), then makes a shuffle and a schedule and visits the dashboard, the Workshop hub, a
playlist's Workshop, schedules, settings, activity and a missing page. Each
visit must:

- answer 200 (404 for the missing page) at the URL asked for, with no
  redirect, by the server or by a script;
- log no console error and throw no uncaught exception (Chromium reports a
  CSP violation as a console error). The one exception is the line Chromium
  logs for the missing page's own 404;
- have every request it makes succeed. The one exception is a read (`GET`) that
  is cancelled because the page or the browser moves on. A cancelled write
  counts as a failure;
- at both phone widths, not scroll sideways.

Each test collects every problem before failing, so one run reports them all.
A full-page screenshot of every visit goes to `.harness/screenshots/`
(`<page>-<phone|fold|desktop>.png`), and CI keeps them as the `page-screenshots`
artifact.

The browser reaches nothing off this machine:

- its resolver refuses every hostname and every IP address but `127.0.0.1`;
- it uses no proxy, whatever the environment says (`--proxy-server=direct://`),
  sends no non-proxied WebRTC UDP, and pages have no `RTCPeerConnection` at
  all (WebRTC could otherwise reach a TURN server over TCP);
- within `127.0.0.1`, a route handler lets only the app's and the fake's
  requests through and aborts and reports any other; a page's WebSockets are
  reported without being opened, and any that open anyway (a worker's) are
  reported too; service workers are blocked.

No page loads a script from another origin: the React app bundles its
dependencies, SortableJS included. `tests/test_harness_vendor.py`, in the unit
suite, parses the frontend entry and requires every script to come from the
app's own origin.

### Large collections

`tests/e2e/large_collection_gate.py` checks everyday journeys with a collection
the size of a real one. It adds 112 made-up playlists to alice's library, 118 in
all. Thirteen of them have "Late Drive" in the name, and three are called exactly
that. One of those three is 555 songs long, with 185 repeats
(`tests/e2e/large_collection.py`). Pytest does not discover the file, so pass it
by path:

```bash
scripts/harness.sh setup --quick
scripts/harness.sh e2e tests/e2e/large_collection_gate.py --fail-on-skip
scripts/harness.sh down
```

Each journey runs in a desktop window (1440x900) and a phone-sized one (360x800):
find the right playlist and come back to it, edit near the beginning, middle and
end, return from a review to the same place, and save a large edit. A
phone-sized window shows the layout, not how a real phone handles touch or its
keyboard.

The run ends with a report of which journeys ran at which size
(`tests/journey_report.py`). `--journey-report=FILE` also writes it as Markdown.

| Result | Meaning |
|---|---|
| Passed | The listener could do it, and Spotify holds exactly what they reviewed |
| Refused safely | The app declined a change it cannot make safely and wrote nothing |
| Known failure | It still fails exactly as the linked issue describes |
| FAILED: a known failure now passes | The linked issue looks fixed, so remove the check's `known=` mark |
| FAILED: display or navigation | The listener could not see something or lost their place. Spotify is still as they reviewed it |
| FAILED: did not refuse an unsafe change | The app offered a change it cannot make safely. The check stops there and does not run it |
| FAILED: did not save a change it should | The app declined or did not finish a save that should work |
| FAILED: the checks after the journey | Something failed after the journey ended, such as a save still running or a call Spotify does not document. The comparison with Spotify may not have run |
| FAILED: wrong tracks on Spotify | Any playlist differs from what was reviewed, down to which copy of a repeated song moved. This one always wins over the others |
| Not run | Left out, skipped, cut short or failed to start, as the text after it says. Never counted as run |

To add a journey, mark the test with `@journey("what the listener does")`, take
the `listener` fixture and make every change to Spotify through
`listener.confirm`. The fixture compares every playlist on Spotify at the end,
even when the journey failed.

## CI

`.github/workflows/ci.yml` runs on every pull request and on every push to
`main`. Besides the `Frontend and Railway config` job, it has the React app's
browser jobs (`Settings screens` and `Browser suites`), the backend jobs, the
harness job and the large-collection job below.

### Skips fail CI

CI chooses what to run explicitly, with markers and paths in `ci.yml`, and
everything it chooses must run. A test that skips at run time therefore means a
missing precondition (the PostgreSQL binaries, `node`), never a test that does
not apply, so every CI pytest run that executes tests passes `--fail-on-skip`
(`tests/fail_on_skip.py`): the run exits 1 when any test, or any module skipped
at collection, was skipped, and its summary lists each skip with the reason. A
run that already failed keeps its exit status.

Tests that never ran are not skips: the ones `-m`, `-k` or `--ignore` leave out,
and the ones another shard holds. The step that fingerprints the collected
suite runs no tests and takes no flag.

Locally the flag is optional, so a test whose precondition is missing on your
machine skips and the run passes. Add `--fail-on-skip` to see what CI would
reject:

```bash
pytest tests/ -m "not integration" --fail-on-skip
```

### Backend jobs

The backend suite is divided across parallel jobs, so no single job runs all of
its tests one after another:

| Job | What it does |
|---|---|
| `Backend lint and PostgreSQL integration tests` | Once: `ruff check .`, `scripts/check-migration-chain.py` and the PostgreSQL integration tests (`-m integration`) |
| `Backend tests shard 1` ... `Backend tests shard 5` | In parallel, a share of `pytest tests/ -m "not integration"` each |
| `Backend lint & tests` | The final job: needs both of the above, and keeps the name the single backend job had, because docs and tooling refer to it |

`pytest-split` divides the tests by the recorded times in `.test_durations`, at
the repository root (`--splits 5 --group N`). It hands the longest tests out
first, each to the shard with the least time so far
(`--splitting-algorithm least_duration`). Its default, `duration_based_chunks`,
cuts the collection order into contiguous chunks and closes a chunk once it
holds an equal share of the total time, which can leave the last shards empty
when one test outweighs two shares. One does here: the 1000-track case of
`test_every_compound_crash_retains_the_accepted_collect_and_only_rolls_back_drip`
in `tests/services/operations/test_composite_crash_recovery.py` takes more than
a third of all the test time.

Each test lands in exactly one shard as long as every shard collects the same
suite, and each shard proves that:

- It first fingerprints the whole suite it collected: the sha256 of the ordered
  test ids from `pytest --collect-only -qq tests/ -m "not integration"`, checked
  against pytest's own count. `PYTHONHASHSEED` is fixed so every process agrees
  on the order. A test id must therefore not change between runs: a parametrize
  value that embeds something random (a fresh uuid, the time) needs explicit
  `ids=`.
- It refuses to run if the number of shards in the matrix is not `TEST_SPLITS`,
  the value at the top of `ci.yml`. To change the number of shards, change
  `TEST_SPLITS` and the matrix's `group` list together.
- It runs its share with coverage written to its own data file and no minimum
  (it covers only its share), and stores the times of exactly the tests it ran.
- It uploads the fingerprint (`collection-shard-N`), the coverage data
  (`coverage-shard-N`) and the times (`durations-shard-N`) as artifacts, kept
  for seven days. An upload that finds no file fails the shard.

`Backend lint & tests` runs after the lint job and the shards whatever their
result, and fails unless all of them passed and all five fingerprints are
identical. It then combines the shards' coverage, writes the combined report to
the run's summary page, and holds the total to `COV_MIN` (`ci.yml`; raise it as
coverage improves). The minimum applies to the whole suite and rounds to a whole
percent, as `pytest --cov-fail-under` did when one job ran everything. It also
merges the shards' times into the `test-durations` artifact, kept for 30 days;
that step gates nothing.

The shard holding that longest test cannot finish before the test does, so the
other four finish well ahead of it. Splitting the test into separately
collected cases is what would shorten the run further.

To run what one shard ran, run its group against the same `.test_durations`:

```bash
PYTHONHASHSEED=0 pytest tests/ -m "not integration" \
  --splits 5 --group 3 --splitting-algorithm least_duration
```

#### Refreshing `.test_durations`

A test missing from `.test_durations` is given the average time, so stale times
make the shards uneven but never skip a test. Expect the shard with the longest
test to run longest; when the other four drift more than about 25% apart,
refresh the file from the `test-durations` artifact of a run whose
`Backend lint & tests` passed (the latest on `main`, say):

```bash
rm .test_durations                            # gh run download won't overwrite it
gh run download <run-id> -n test-durations   # writes .test_durations
```

Commit it at the repository root. To rebuild it from scratch instead, run the
suite once with
`pytest tests/ -m "not integration" --store-durations --clean-durations`
(`--store-durations` alone merges into the existing file). The CI artifact is
preferable, since it holds times measured on the runners that use them.

### Harness job

The `harness` job runs `scripts/harness.sh setup --quick` against
PostgreSQL 16 and Redis 7 service containers (`HARNESS_SERVICES=external`) on
every pull request. It proves:
- `flask create-schema` builds a new PostgreSQL database from the models,
  and `flask db upgrade` runs on it;
- the app boots on it with the schema gate, Redis sessions and the scheduler
  live;
- a sign-in through the fake Google and a Spotify connect through the fake
  Spotify reach the dashboard, the fake Google refused nothing, and every
  call the app made to the fake Spotify matched Spotify's documentation;
- every behaviour test runs and passes (`scripts/harness.sh e2e --fail-on-skip`,
  so a skip fails the job), the browser pass included, whose screenshots it
  keeps as the `page-screenshots` artifact.

The backend jobs already cover lint and tests, including both fake Spotify
suites, so this job skips them.

### Large-collection job

The `large-collections` job sets up the same stack and runs the
[large-collection journeys](#large-collections). Its report is on the run's
summary page.

## Options

| Variable | Default | Meaning |
|---|---|---|
| `HARNESS_SERVICES` | `local` | `external` uses `DATABASE_URL`/`REDIS_URL` as given (they must be on localhost) |
| `HARNESS_PYTHON` | `.venv/bin/python` | An interpreter that already has the dependencies |
| `HARNESS_APP_PORT` | `8000` | Port the app listens on |
| `HARNESS_FAKE_SPOTIFY_PORT` | `8900` | Origin `SPOTIFY_BASE_URL` points at, where the fake Spotify listens |
| `HARNESS_FAKE_GOOGLE_PORT` | `8901` | Origin `GOOGLE_BASE_URL` points at, where the fake Google listens |

## Requirements

Linux with bash 4.4 or later (the script uses `mapfile`, `setsid` and
`runuser`; macOS's bash 3.2 will not run it). Python 3.12 (falls back to
`python3` with a warning), and PostgreSQL server binaries (`initdb`,
`pg_ctl`) plus `redis-server` for local mode. The browser pass needs
Playwright's headless Chromium: `python -m playwright install --only-shell chromium`, or
`PLAYWRIGHT_BROWSERS_PATH` naming a directory that already has it. `e2e` passes
that, and `XDG_CACHE_HOME`, through to the tests. As root, the script runs
PostgreSQL as the `postgres` user, since PostgreSQL refuses to run as root.

The local PostgreSQL trusts every connection on `127.0.0.1`, so any user on
the machine can reach it as a superuser. That suits a single-user container
or laptop; do not run the harness on a shared host. Its Unix socket is
restricted to the `postgres` user.
