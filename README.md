# raccoon.fm

Keep your Spotify playlists fresh. raccoon.fm automatically reorders tracks and
collects songs from playlists you trust, on a schedule you choose.

**Try it:** [**raccoon.fm**](https://raccoon.fm)

## Project Overview

Build a playlist around your own taste, then give it a routine. Reorder it each
morning, collect songs from a few favorite curators each week, or schedule small
batches of collected tracks to join the mix.

You choose the source playlists. Collecting keeps new finds separate from your
target playlist so you can review them in the Playlist Workshop. To add songs
automatically, link a collection playlist and turn on **Enable adding collected
tracks** in Playlist setup. Then create an **Add collected tracks** or **Collect
and add** routine. You choose how many tracks to add per run.

## Use your own agent

raccoon.fm hosts the MCP endpoint at `/mcp`. You bring Claude or Codex. Your agent
interprets your request and sends structured choices to raccoon.fm. raccoon.fm checks
those choices against the site's playlist rules. raccoon.fm validates dependencies
and manages schedules, execution, verification and recovery for saved work.
The Spotify adapter handles the underlying playlist reads and writes.
A dependent routine waits for every upstream routine to succeed in the same run.

Open **Settings → Agent connections** to connect your agent. In this example,
replace the playlist names with your own.

> Draft three dependent routines for Morning Mix every Friday at 6 pm New York time.
> Collect from My Finds into Collection One, enable automatic additions,
> then add up to four tracks. Sort the movable tracks newest first
> and check whether my existing pin is at position 2 right now.

The setup draft shows what would change, checks the pin and flags missing
choices. Adding tracks at the front can shift that copy down before sorting.
Your agent can ask for missing details and revise the draft. Connections
start read-only. Turn on **Allow confirmed changes** for a trusted connection
to save settings, activate a routine or reorder an owned playlist newest first.
Review each preview and say yes to apply it. The agent reports your decision
to raccoon.fm. You can turn writes off again without stopping saved routines.
See [agent access and tool availability](documentation/guides/production.md#workspace-agent-access)
for setup, privacy and release limits.

## Key Features

- **Scheduled reordering:** Run a shuffle on a recurring schedule to change the saved track order in Spotify.
- **Songs from playlists you trust:** Save source playlists and schedule collection runs. raccoon.fm filters out tracks already in your target playlist, pending collection, linked collection playlist or linked archive.
- **Automatic additions:** Use a linked collection playlist to add collected tracks in batches, with a track count and schedule you control.
- **Playlist Workshop:** Find and move songs, preview shuffles, save alternate orders and compare a draft with Spotify. Review changes shows which copies you’re moving or removing before you save.
- **Seven shuffle algorithms:**
    - **Basic Shuffle:** A standard, random reordering.
    - **Balanced Shuffle:** Distribute tracks from all parts of the playlist evenly using round-robin selection.
    - **Percentage Shuffle:** Shuffle a chosen percentage at the front or back, keeping the remaining tracks in order.
    - **Stratified Shuffle:** Divide the playlist into sections, shuffle each section independently.
    - **Artist Spacing Shuffle:** Space tracks by the same artist apart.
    - **Album Sequence Shuffle:** Keep album tracks together but shuffle albums.
    - **Newest First Shuffle:** Reorder by date added, newest first, with adjustable jitter.
- **Spotify sign-in:** Connect through Spotify's OAuth flow.

## Getting Started

1. [Open raccoon.fm](https://raccoon.fm) and connect your Spotify account.
2. Choose a playlist you own. Pick a shuffle algorithm, add source playlists, or set up both.
3. Create a routine, choose its timing and review the settings before enabling it. Use the Playlist Workshop when you want to make changes by hand.

## Tech Stack

- **Backend:** Flask 3.1.x (Python 3.12+)
- **Frontend:** React, TypeScript, Vite and Tailwind CSS with shared design tokens
- **API:** Spotify Web API (direct HTTP client)
- **Database:** SQLAlchemy + PostgreSQL/SQLite
- **Scheduler:** APScheduler for background jobs
- **Server:** Gunicorn (production), Flask dev server (local)
- **Caching:** Redis for sessions and API response caching
- **Validation:** Pydantic v2 for request validation
- **Security:** Fernet encryption, environment validation, health checks
- **Containerization:** Docker with health checks

## Project Structure

The project follows a standard Flask application structure, with a focus on modularity and separation of concerns.

```
raccoon.fm/
├── config.py                 # Application configuration (loads from .env)
├── requirements/             # Python dependencies (prod.in, dev.in) and their hashed locks
├── run.py                    # Application entry point
├── documentation/            # Project documentation
├── raccoon/
│   ├── __init__.py           # API app factory (Redis, DB, security headers)
│   ├── routes/               # Feature-based route modules
│   ├── services/             # Service modules (business logic layer)
│   ├── schemas/              # Pydantic validation schemas
│   ├── models/               # Data models + SQLAlchemy DB models
│   ├── spotify/              # Modular Spotify client (auth, api, cache)
│   ├── shuffle_algorithms/   # Shuffle algorithms and their registry
│   └── static/               # Shared fonts and branding
├── web/                      # React application, contracts and frontend checks
├── assets/                   # Canonical design and legal sources
├── tests/                    # Test suite
└── Dockerfile                # Defines the application container
```

## Visual design sources

The Dusk design system styles the whole React application, public pages included.
Authoritative tokens and recipes live in `assets/design/`; the frontend generates
its theme from those inputs. See the
[design system](documentation/design/dusk/DESIGN.md).

Flask serves the JSON API, OAuth endpoints and health checks. Product pages are
rendered by `web/`; there are no server-rendered application templates. Run
`npm ci`, `npm test` and `npm run build` from `web/` for the frontend.

When an HTTPS frontend proxies the API through a different backend hostname,
set `PUBLIC_ORIGIN` on the API to the browser-facing HTTPS origin. Production
uses `https://raccoon.fm`. Include a port only when it is nonstandard; do
not include credentials, a path, query or fragment. Invalid values prevent app
startup. This pins unsafe requests to the configured origin after proxy
reconstruction while keeping Flask-WTF token and strict referrer checks enabled.
It never authorizes an origin from client-supplied forwarded headers. Read
requests and their redirects retain their normal host behavior. The production
split API refuses to start without `PUBLIC_ORIGIN`; development, the harness,
and the private worker do not require it.

Legal copy is canonical in `assets/legal/`. The frontend prerenders that copy
for `/terms` and `/privacy`, and `tests/test_legal_copy_pin.py` fails when the
copy changes without its pinned hash being updated.

For an implicit SQLite configuration, existing default database files stay in
use. Fresh local instances use `raccoon_dev.db`. Set `DATABASE_URL` to select a
specific database.

The frontend build escapes the `CONTACT_ADDRESS` environment value into that
copy and otherwise uses the owner address, `christophertrogers37@gmail.com`. An
unresolved `CONTACT_ADDRESS` marker fails generation and the release build. Use
the same contact value for `npm run public:generate` and `npm run public:check`.

## License

This project is licensed under the MIT License - see the `LICENSE` file for details.

## Split runtime

The API runs Gunicorn with one gthread worker, eight threads, a 30-second timeout, and application preload disabled. Its command is `gunicorn --config gunicorn.conf.py run:app`. The background service owns queued Spotify writes and the in-memory scheduler. Start one worker replica. API and worker each expose `/health` on their own listener. Worker health reports whether the command processor is serving; scheduler leadership and registration are reported separately by authenticated private control. A healthy standby can take the scheduler lock when the leader drains. Detailed worker control requires the shared bearer credential and stays on the private network.

Run `SCHEDULER_ENABLED=false RACCOON_MIGRATION_STEP=1 flask db upgrade` as a separate pre-deploy step. `scripts/pre-deploy.sh` provides that command. Starting the image only executes the selected service command. An empty development database requires an explicit one-time `flask create-schema` bootstrap before upgrading; never stamp a populated database to bypass migration checks. With `RACCOON_PREDEPLOY_CREATE_SCHEMA` set on the api to the Neon endpoint id of a new database, read from Neon's metadata and not from `DATABASE_URL`, pre-deploy runs `flask create-schema` first, which refuses a database that isn't on that endpoint, builds one that has no revision and no tables, an empty version table aside, leaves one that has a revision to the upgrade, and refuses one that has any other table and no revision; the variable is set only while a new database is being built.

Use the worker startup command from the [managed Railway configuration](.railway/README.md). Keep its compatibility entrypoint until the oldest rollback deployment supports `python -m raccoon.worker`.

| Service | Required environment variable names |
| --- | --- |
| API and worker | `APP_CONFIG`, `DATABASE_URL` (required owner-set Neon URL; production's is the pooled host), `REDIS_URL`, `SECRET_KEY`, `TOKEN_ENCRYPTION_KEY`, `WORKER_CONTROL_TOKEN`, `SCHEDULER_ENABLED`, `SCHEDULER_TIMEZONE` |
| API pre-deploy migration | Inherits the API environment, including the same `DATABASE_URL` and a writable Redis at `REDIS_URL`. |
| API | `PORT`, `RACCOON_PROCESS_ROLE`, `WORKER_CONTROL_URL`, `PUBLIC_ORIGIN` (required owner-set browser-facing origin), `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` (Google sign-in), `EDGE_ORIGIN_SECRET` ([visitor address](documentation/guides/production.md#visitor-address)) |
| Worker | `PORT`, `RACCOON_PROCESS_ROLE`, `WORKER_CONTROL_HOST`, `WORKER_CONTROL_PORT` |
| Frontend build | `RAILWAY_API_URL`; optional `CONTACT_ADDRESS` override |
| Frontend middleware (Production) | `EDGE_ORIGIN_SECRET`, the same value as the API's |

New accounts need an allowlisted Google subject or an active operator invitation for their verified address. Joining the public waitlist records a request. Returning owners can sign in with an empty subject allowlist. [Google invitation setup](documentation/guides/production.md#inviting-a-google-account)

Keep the OAuth callback on the public frontend origin. API rewrites preserve the same-origin session and CSRF flow. Public legal content receives its contact address at build time. Store credentials in the hosting platforms and keep environment files out of Git and build artifacts.

Railway does not provision the application database. Production uses the Neon
project `raccoon.fm-db`, branch `production`, through the shared `DATABASE_URL`,
the branch's pooled host; the worker reaches the direct host, without
`-pooler`, for `LISTEN`, its scheduler lock and its operation target locks.
Every API deployment upgrades
the database in the pre-deploy step. Staging's database is a separate Neon
project, not a branch of `raccoon.fm-db` (a backup branch is not staging), and
staging must never use production. Check the Neon project and endpoint in the
owner console before setting `DATABASE_URL`.
[Production](documentation/guides/production.md) describes what runs where, the
backups and how to roll back. See [.railway/README.md](.railway/README.md) for
the Railway setup steps.

For local development, the [local test harness](documentation/guides/testing-harness.md) runs the API, the operation worker, PostgreSQL, Redis and a fake Spotify on one machine; it runs on Linux only. To run the API alone, copy `.env.example` to `.env`, set the Google credentials and `PUBLIC_ORIGIN` and run `python run.py`: it uses `DevConfig`, listens on port 8000 (`FLASK_PORT` overrides it), stores data in SQLite unless `DATABASE_URL` is set, and treats Redis as optional (sessions fall back to the filesystem when `REDIS_URL` is unreachable). The API serves no pages, so to use the app, start it with `FLASK_HOST=127.0.0.1 FLASK_PORT=5000 python run.py` (on macOS, AirPlay Receiver holds port 5000 on every interface) and run `npm run dev` in `web/` (Node 24, after `npm ci`), which proxies `/api`, `/login`, `/auth/google/callback`, `/spotify/connect`, `/spotify/callback`, `/logout` and `/health` to it. Open `http://127.0.0.1:5173`, not `localhost`, and send Google's sign-in and Spotify's connect back through the dev server: set `GOOGLE_REDIRECT_URI=http://127.0.0.1:5173/auth/google/callback` and add it to the Google OAuth client, and set `PUBLIC_ORIGIN=http://127.0.0.1:5173` and add `http://127.0.0.1:5173/spotify/callback` to the redirect URIs of the Spotify app your workspace saves. `npm run dev -- --mode fixture` serves recorded fixtures without an API.

The Vercel project root is `web/`. Its build command generates `.vercel/output/config.json` from `RAILWAY_API_URL` and copies only the built static files. Dynamic API/authentication/health routes precede static files and the SPA fallback, and use `no-store` headers. The API URL must be an HTTPS origin with no credentials or path. Set the API origin and any desired public-contact override in the platform, then build normally; generated output stays outside Git. See [web/README.md](web/README.md) for local routing, security-header and accessibility checks.
