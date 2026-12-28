#!/usr/bin/env bash
# Local end-to-end harness for raccoon.fm.
#
# Runs the real app the way production is shaped -- PostgreSQL, Redis, the
# worker scheduler on, a new database built from the models by `flask create-schema`,
# migrations applied by `flask db upgrade` before the app starts and verified at
# head when it does -- with everything on this machine.
#
#   scripts/harness.sh setup [--quick]  idempotent: deps, services, migrations,
#                                       lint + tests, then (re)start the app and
#                                       check it. --quick skips lint and tests.
#   scripts/harness.sh e2e [pytest args] the behaviour tests (tests/e2e) against
#                                       the running app and the fakes
#   scripts/harness.sh down             stop the app and services (data kept)
#   scripts/harness.sh status           show what is running
#   scripts/harness.sh reset-db         drop and re-create the database, then
#                                       setup --quick
#
# Linux, bash 4.4+ (mapfile, setsid, runuser).
#
# Safety:
#   * Harness processes start from an empty environment (env -i) plus an
#     explicit list, excluding other shell exports. FLASK_SKIP_DOTENV=1 also
#     prevents Flask's CLI and app.run() from loading .env or .flaskenv files
#     in this checkout or its parent directories.
#   * They run under APP_CONFIG=harness, whose config refuses to start unless
#     Postgres and Redis are on localhost and the Spotify and Google
#     credentials are the harness fakes (config.py, HarnessConfig.assert_safe).
#   * They load harness/netguard/, which refuses any socket to anything but
#     this machine's harness ports. Every refusal is logged, and this script
#     fails if the log is not empty.
#   * Spotify is the local fake (harness/fake_spotify/), under the network
#     guard too: SPOTIFY_BASE_URL points every Spotify URL in the app at it.
#     It checks every call against Spotify's documentation, and this script
#     fails if it recorded anything undocumented.
#   * Google is the local fake (harness/fake_google/), under the network guard
#     too: GOOGLE_BASE_URL points both Google URLs in the app at it. This
#     script fails if it refused anything the app sent.
#
# Variables:
#   HARNESS_SERVICES=local|external  external: use DATABASE_URL and REDIS_URL
#                                    as given (CI service containers), already
#                                    running. They must still be on localhost;
#                                    HarnessConfig checks before any connection.
#   HARNESS_PYTHON                   interpreter with deps already installed
#                                    (not installed here); default is .venv/,
#                                    created with python3.12 and kept in sync.
#   HARNESS_APP_PORT                 default 8000.
#   HARNESS_API_PORT                 default 8002; proxied by the React test origin.
#   HARNESS_FAKE_SPOTIFY_PORT        default 8900.
#   HARNESS_FAKE_GOOGLE_PORT         default 8901.
#   HARNESS_WORKER_CONTROL_PORT      default 8001; loopback-only worker health/control.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"
# libpq reads PG* variables, and PGHOSTADDR or PGSERVICE can send a connection
# elsewhere whatever host it names. This script's own psql/createdb calls take
# none of them; harness processes start from env -i regardless.
unset "${!PG@}"

STATE="${REPO_ROOT}/.harness"
SERVICES="${HARNESS_SERVICES:-local}"
APP_PORT="${HARNESS_APP_PORT:-8000}"
API_PORT="${HARNESS_API_PORT:-8002}"
# 127.0.0.1, not localhost: Spotify refuses localhost redirect URIs, and the
# fake does too.
APP_URL="http://127.0.0.1:${APP_PORT}"
API_URL="http://127.0.0.1:${API_PORT}"
GOOGLE_REDIRECT_URI="${APP_URL}/auth/google/callback"
SPOTIFY_CALLBACK_URL="${APP_URL}/spotify/callback"
# Where the local fake Spotify listens. Every Spotify host the app talks to
# (API, OAuth, public pages) is pointed here via SPOTIFY_BASE_URL.
FAKE_SPOTIFY_PORT="${HARNESS_FAKE_SPOTIFY_PORT:-8900}"
FAKE_SPOTIFY_URL="http://127.0.0.1:${FAKE_SPOTIFY_PORT}"
# The client ID of the harness's Spotify app, as config.py names it: registered
# with the fake when it starts, and saved by the login check.
HARNESS_FAKE_CLIENT_ID=0123456789abcdef0123456789abcdef
# Where the local fake Google listens: both Google hosts the app talks to
# (sign-in and the token endpoint), via GOOGLE_BASE_URL.
FAKE_GOOGLE_PORT="${HARNESS_FAKE_GOOGLE_PORT:-8901}"
FAKE_GOOGLE_URL="http://127.0.0.1:${FAKE_GOOGLE_PORT}"
WORKER_CONTROL_PORT="${HARNESS_WORKER_CONTROL_PORT:-8001}"
WORKER_CONTROL_URL="http://127.0.0.1:${WORKER_CONTROL_PORT}"
for _port in "${APP_PORT}" "${API_PORT}" "${FAKE_SPOTIFY_PORT}" "${FAKE_GOOGLE_PORT}" "${WORKER_CONTROL_PORT}"; do
  [[ "${_port}" =~ ^[0-9]+$ ]] || { echo "harness: port must be a number, got '${_port}'" >&2; exit 1; }
done
PG_PORT=54329
REDIS_PORT=63799
# Existing local checkouts keep their harness cluster and fixtures. CI passes a fresh database URL.
DB_NAME=shuffify_harness
DB_USER=shuffify
VIOLATIONS="${STATE}/netguard-violations.log"

log() { printf '\033[1mharness:\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31mharness: %s\033[0m\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------
python_bin() {
  if [[ -n "${HARNESS_PYTHON:-}" ]]; then
    command -v "${HARNESS_PYTHON}" || die "HARNESS_PYTHON=${HARNESS_PYTHON} not found"
    return
  fi
  if [[ ! -x .venv/bin/python ]]; then
    local base
    base="$(command -v python3.12 || true)"
    if [[ -z "${base}" ]]; then
      base="$(command -v python3)" || die "python3.12 (or python3 >= 3.12) is required"
      log "python3.12 not found; using $(${base} --version) -- CI runs 3.12"
    fi
    log "creating .venv with $(${base} --version)"
    "${base}" -m venv .venv
  fi
  echo "${REPO_ROOT}/.venv/bin/python"
}

install_deps() {
  local py="$1" stamp="${STATE}/deps.sha" want
  [[ -z "${HARNESS_PYTHON:-}" ]] || return 0  # the caller manages that interpreter
  want="$(cat requirements/*.txt | sha256sum | cut -d' ' -f1):$(${py} --version)"
  if [[ -f "${stamp}" && "$(cat "${stamp}")" == "${want}" ]]; then
    log "dependencies up to date"
    return
  fi
  log "installing requirements/dev.txt"
  "${py}" -m pip install -q --require-hashes -r requirements/dev.txt
  echo "${want}" > "${stamp}"
}

# ---------------------------------------------------------------------------
# Secrets: generated once per checkout, never printed, never committed
# (.harness/ is gitignored).
# ---------------------------------------------------------------------------
ensure_secrets() {
  local py="$1" file="${STATE}/secrets.env"
  if [[ ! -s "${file}" ]]; then
    ( umask 077
      "${py}" - > "${file}" <<'EOF'
import secrets
from cryptography.fernet import Fernet
print(f"SECRET_KEY={secrets.token_hex(32)}")
print(f"TOKEN_ENCRYPTION_KEY={Fernet.generate_key().decode()}")
EOF
    )
  fi
  if ! grep -q '^WORKER_CONTROL_TOKEN=' "${file}"; then
    ( umask 077
      "${py}" -c 'import secrets; print("WORKER_CONTROL_TOKEN=" + secrets.token_urlsafe(32))' >> "${file}"
    )
  fi
}

# ---------------------------------------------------------------------------
# Service URLs
# ---------------------------------------------------------------------------
database_url() {
  if [[ "${SERVICES}" == external ]]; then
    [[ -n "${DATABASE_URL:-}" ]] || die "HARNESS_SERVICES=external needs DATABASE_URL"
    echo "${DATABASE_URL}"
  else
    echo "postgresql://${DB_USER}@127.0.0.1:${PG_PORT}/${DB_NAME}"
  fi
}

redis_url() {
  if [[ "${SERVICES}" == external ]]; then
    [[ -n "${REDIS_URL:-}" ]] || die "HARNESS_SERVICES=external needs REDIS_URL"
    echo "${REDIS_URL}"
  else
    echo "redis://127.0.0.1:${REDIS_PORT}/0"
  fi
}

# The ports harness processes may connect to: Redis, PostgreSQL, the app and
# the fake Spotify. The URL ports are parsed once per run.
allow_ports() {
  local py="$1"
  if [[ -z "${URL_PORTS:-}" ]]; then
    URL_PORTS="$("${py}" -c '
import sys
from urllib.parse import urlsplit
print(",".join(str(urlsplit(u).port or d) for u, d in zip(sys.argv[1:], (6379, 5432))))
' "$(redis_url)" "$(database_url)")"
  fi
  ALLOW_PORTS="${URL_PORTS},${APP_PORT},${API_PORT},${FAKE_SPOTIFY_PORT},${FAKE_GOOGLE_PORT},${WORKER_CONTROL_PORT}"
  if [[ -n "${HARNESS_ACTIVITY_MAIL_PORT:-}" ]]; then
    [[ "${HARNESS_ACTIVITY_MAIL_PORT}" =~ ^[1-9][0-9]{0,4}$ ]] && (( HARNESS_ACTIVITY_MAIL_PORT <= 65535 )) \
      || die "HARNESS_ACTIVITY_MAIL_PORT must be a TCP port"
    ALLOW_PORTS+=",$HARNESS_ACTIVITY_MAIL_PORT"
  fi
}

# ---------------------------------------------------------------------------
# Running a command as a harness process
# ---------------------------------------------------------------------------
# clean_env <python>
# Fills CLEAN_ENV with the start of every harness launch: an empty environment
# with only the basics, and no .env/.flaskenv loading by Flask's CLI or app.run().
clean_env() {
  CLEAN_ENV=(env -i
    PATH="$(dirname "$1"):/usr/local/bin:/usr/bin:/bin"
    HOME="${HOME:-/tmp}" LANG=C.UTF-8 TMPDIR="${TMPDIR:-/tmp}"
    FLASK_SKIP_DOTENV=1)
}

# harness_cmd <python> [VAR=value ...] -- <command...>
# Fills HARNESS_CMD with the command wrapped in the harness environment.
harness_cmd() {
  local py="$1"; shift
  local overrides=() secrets=() mail=()
  while [[ "$1" != "--" ]]; do overrides+=("$1"); shift; done
  shift

  local db redis
  db="$(database_url)"
  redis="$(redis_url)"
  allow_ports "${py}"
  mapfile -t secrets < "${STATE}/secrets.env"
  clean_env "${py}"
  if [[ -n "${HARNESS_ACTIVITY_MAIL_PORT:-}" ]]; then
    mail=(EMAIL_TRANSPORT_BACKEND=smtp
          EMAIL_FROM=activity@example.test EMAIL_SMTP_HOST=127.0.0.1 EMAIL_SMTP_PORT="${HARNESS_ACTIVITY_MAIL_PORT}"
          SSL_CERT_FILE="${STATE}/mail-cert.pem")
  fi

  # No proxy variables: harness processes have no business on the internet,
  # and the network guard would refuse the proxy's port regardless.
  HARNESS_CMD=("${CLEAN_ENV[@]}"
    APP_CONFIG=harness
    FLASK_APP=run.py
    DATABASE_URL="${db}"
    REDIS_URL="${redis}"
    SPOTIFY_BASE_URL="${FAKE_SPOTIFY_URL}"
    GOOGLE_CLIENT_ID=harness-fake-google-client-id
    GOOGLE_CLIENT_SECRET=harness-fake-google-client-secret
    GOOGLE_REDIRECT_URI="${GOOGLE_REDIRECT_URI}"
    GOOGLE_BASE_URL="${FAKE_GOOGLE_URL}"
    PUBLIC_ORIGIN="${APP_URL}"
    SCHEDULER_ENABLED=true
    SCHEDULER_TIMEZONE=UTC
    WORKER_CONTROL_URL="${WORKER_CONTROL_URL}"
    WORKER_CONTROL_HOST=127.0.0.1
    WORKER_CONTROL_PORT="${WORKER_CONTROL_PORT}"
    SENTRY_DSN=
    PYTHONPATH="${REPO_ROOT}/harness/netguard"
    RACCOON_NETGUARD=1
    RACCOON_NETGUARD_ALLOW_PORTS="${ALLOW_PORTS}"
    RACCOON_NETGUARD_LOG="${VIOLATIONS}"
    "${secrets[@]}"
    "${mail[@]}"
    "${overrides[@]}"
    "$@")
}

run_harness() {
  harness_cmd "$@"
  "${HARNESS_CMD[@]}"
}

check_violations() {
  if [[ -s "${VIOLATIONS}" ]]; then
    cat "${VIOLATIONS}" >&2
    die "the network guard blocked the connections above"
  fi
}

# A new run starts a fresh log, but never by silently dropping the old one:
# whatever the previous app recorded is shown and kept alongside.
start_violations_log() {
  if [[ -s "${VIOLATIONS}" ]]; then
    log "the network guard blocked these connections since the last setup:"
    cat "${VIOLATIONS}" >&2
    cat "${VIOLATIONS}" >> "${STATE}/netguard-violations.previous.log"
    log "(kept in .harness/netguard-violations.previous.log)"
  fi
  : > "${VIOLATIONS}"
}

# ---------------------------------------------------------------------------
# PostgreSQL and Redis (local mode)
# ---------------------------------------------------------------------------
pg_bin() {
  local dir
  if command -v pg_ctl >/dev/null && command -v initdb >/dev/null; then
    dirname "$(command -v pg_ctl)"
    return
  fi
  dir="$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1)"
  [[ -n "${dir}" ]] || die "PostgreSQL server binaries (initdb, pg_ctl) not found"
  echo "${dir}"
}

# PostgreSQL refuses to run as root; containers often run as root.
as_pg() {
  if [[ "$(id -u)" == 0 ]]; then
    runuser -u postgres -- "$@"
  else
    "$@"
  fi
}

start_postgres() {
  local bin data="${STATE}/pg/data" run="${STATE}/pg/run"
  bin="$(pg_bin)"
  mkdir -p "${STATE}/pg"
  [[ "$(id -u)" == 0 ]] && chown postgres:postgres "${STATE}/pg"
  if [[ ! -f "${data}/PG_VERSION" ]]; then
    log "initialising PostgreSQL ($("${bin}/postgres" --version))"
    as_pg mkdir -p "${data}" "${run}"
    # A throwaway database on a loopback-only listener needs no password.
    as_pg "${bin}/initdb" -D "${data}" -U "${DB_USER}" --auth=trust -E UTF8 --locale=C >/dev/null
  fi
  if ! as_pg "${bin}/pg_ctl" -D "${data}" status >/dev/null 2>&1; then
    log "starting PostgreSQL on 127.0.0.1:${PG_PORT}"
    # Trust auth on 127.0.0.1 admits any local user; the socket at least is
    # the postgres user's alone. Fine for a single-user container or laptop.
    as_pg "${bin}/pg_ctl" -D "${data}" -l "${STATE}/pg/postgres.log" -w \
      -o "-p ${PG_PORT} -k ${run} -c listen_addresses=127.0.0.1 -c unix_socket_permissions=0700" start >/dev/null
  fi
  if ! "${bin}/psql" -h 127.0.0.1 -p "${PG_PORT}" -U "${DB_USER}" -d postgres -Atqc \
      "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1; then
    log "creating database ${DB_NAME}"
    "${bin}/createdb" -h 127.0.0.1 -p "${PG_PORT}" -U "${DB_USER}" "${DB_NAME}"
  fi
}

stop_postgres() {
  local bin data="${STATE}/pg/data"
  [[ -f "${data}/PG_VERSION" ]] || return 0
  bin="$(pg_bin)"
  if as_pg "${bin}/pg_ctl" -D "${data}" status >/dev/null 2>&1; then
    log "stopping PostgreSQL"
    as_pg "${bin}/pg_ctl" -D "${data}" -m fast -w stop >/dev/null
  fi
}

owns_redis() {
  local pid
  [[ -s "${STATE}/redis/redis.pid" ]] || return 1
  read -r pid < "${STATE}/redis/redis.pid" || return 1
  [[ "${pid}" =~ ^[1-9][0-9]*$ ]] || return 1
  redis-cli -h 127.0.0.1 -p "${REDIS_PORT}" --raw info server | tr -d '\r' | grep -Fx "process_id:${pid}" >/dev/null
}

start_redis() {
  mkdir -p "${STATE}/redis"
  if redis-cli -h 127.0.0.1 -p "${REDIS_PORT}" ping >/dev/null 2>&1; then
    owns_redis || die "Redis port ${REDIS_PORT} is in use outside this checkout"
    return
  fi
  command -v redis-server >/dev/null || die "redis-server not found"
  log "starting Redis on 127.0.0.1:${REDIS_PORT}"
  redis-server --bind 127.0.0.1 --port "${REDIS_PORT}" --save '' --appendonly no \
    --daemonize yes --dir "${STATE}/redis" \
    --pidfile "${STATE}/redis/redis.pid" --logfile "${STATE}/redis/redis.log"
  for _ in $(seq 50); do
    owns_redis 2>/dev/null && return
    sleep 0.1
  done
  die "Redis did not start; see ${STATE}/redis/redis.log"
}

stop_redis() {
  if owns_redis 2>/dev/null; then
    log "stopping Redis"
    if ! redis-cli -h 127.0.0.1 -p "${REDIS_PORT}" shutdown nosave >/dev/null 2>&1 || owns_redis 2>/dev/null; then
      log "failed to stop harness Redis"
      return 1
    fi
  fi
}

start_services() {
  local py="$1"
  if [[ "${SERVICES}" == external ]]; then
    # Nothing to start or probe: the first connection is the migration step,
    # a harness process, so HarnessConfig.assert_safe vets both URLs first.
    log "using external PostgreSQL and Redis"
  else
    start_postgres
    start_redis
  fi
}

# ---------------------------------------------------------------------------
# Migrations and the app
# ---------------------------------------------------------------------------
migrate() {
  local py="$1"
  log "building a new database (flask create-schema), then applying migrations (flask db upgrade)"
  # RACCOON_MIGRATION_STEP exempts these processes from the schema-at-head
  # check they exist to satisfy; the scheduler has no business running here.
  # create-schema leaves a database that already has a revision as it is.
  { harness_cmd "${py}" RACCOON_MIGRATION_STEP=1 SCHEDULER_ENABLED=false -- "${py}" -m flask \
      && "${HARNESS_CMD[@]}" create-schema && "${HARNESS_CMD[@]}" db upgrade; } \
    >"${STATE}/migrate.log" 2>&1 \
    || { tail -40 "${STATE}/migrate.log" >&2; die "migrations failed; see ${STATE}/migrate.log"; }
}

# A background harness process <name>: .harness/<name>.pid and <name>.log.
proc_pid() {  # proc_pid <name>
  local pid
  [[ -f "${STATE}/$1.pid" ]] || return 1
  pid="$(cat "${STATE}/$1.pid")"
  kill -0 "${pid}" 2>/dev/null && echo "${pid}"
}

stop_proc() {  # stop_proc <name>
  local pid attempts=20
  if [[ "$1" == worker ]]; then attempts=7200; fi
  if pid="$(proc_pid "$1")"; then
    log "stopping $1 (pid ${pid})"
    kill "${pid}" 2>/dev/null || true
    for _ in $(seq "${attempts}"); do kill -0 "${pid}" 2>/dev/null || break; sleep 0.25; done
    if kill -0 "${pid}" 2>/dev/null; then kill -9 "${pid}" 2>/dev/null || true; fi
  fi
  rm -f "${STATE}/$1.pid"
}

# 000 for no answer, including one that hangs past the timeout.
url_code() {
  curl --noproxy '*' -s --max-time 5 -o /dev/null -w '%{http_code}' "$1"
}

# launch_proc <name> <url>: run HARNESS_CMD in the background as <name> and
# wait for <url> to answer 200. The wrapper records its own pid and then
# becomes the command via exec.
launch_proc() {
  local name="$1" url="$2"
  [[ "$(url_code "${url}")" == 000 ]] || die "something else is already answering ${url}"
  : > "${STATE}/${name}.log"
  rm -f "${STATE}/${name}.pid"
  setsid nohup bash -c 'echo $$ > "$0"; exec "$@"' "${STATE}/${name}.pid" "${HARNESS_CMD[@]}" \
    >>"${STATE}/${name}.log" 2>&1 < /dev/null &
  for _ in $(seq 60); do
    [[ "$(url_code "${url}")" == 200 ]] && return
    if [[ -f "${STATE}/${name}.pid" ]] && ! proc_pid "${name}" >/dev/null; then
      tail -40 "${STATE}/${name}.log" >&2
      die "${name} exited during startup; see ${STATE}/${name}.log"
    fi
    sleep 0.5
  done
  tail -40 "${STATE}/${name}.log" >&2
  die "${name} did not answer ${url} within 30s"
}

# The guard loads at interpreter start; prove it did in the harness
# environment rather than assume it from the variables.
require_netguard() {
  local py="$1"
  run_harness "${py}" -- "${py}" -c \
    'import socket, sys; sys.exit(0 if getattr(socket, "RACCOON_NETGUARD_ACTIVE", False) else 1)' \
    || die "the network guard is not active in harness processes"
}

# The fake Spotify every Spotify URL in the app points at. It needs none of
# the app's settings or secrets, so it gets none: only the network guard,
# allowing nothing but its own port. It starts with no Spotify app.
start_fake_spotify() {
  local py="$1"
  stop_proc fake-spotify
  log "starting the fake Spotify on ${FAKE_SPOTIFY_URL}"
  clean_env "${py}"
  HARNESS_CMD=("${CLEAN_ENV[@]}"
    PYTHONPATH="${REPO_ROOT}/harness/netguard"
    RACCOON_NETGUARD=1
    RACCOON_NETGUARD_ALLOW_PORTS="${FAKE_SPOTIFY_PORT}"
    RACCOON_NETGUARD_LOG="${VIOLATIONS}"
    "${py}" -m harness.fake_spotify --port "${FAKE_SPOTIFY_PORT}")
  launch_proc fake-spotify "${FAKE_SPOTIFY_URL}/_fake/health"
}

# The harness's Spotify app, registered with the running fake with the one
# redirect URI the app sends, as a developer registers an app on Spotify's
# dashboard.
register_fake_spotify_app() {
  curl --noproxy '*' -fsS -o /dev/null -X POST -H 'Content-Type: application/json' \
    --data "{\"client_id\": \"${HARNESS_FAKE_CLIENT_ID}\", \"redirect_uris\": [\"${SPOTIFY_CALLBACK_URL}\"]}" \
    "${FAKE_SPOTIFY_URL}/_fake/apps" || die "the fake Spotify refused the harness's app"
  log "fake Spotify: the harness's app is registered"
}

# The fake Google both Google URLs in the app point at, for sign-in. It
# accepts the one redirect URI the app sends and, like the fake Spotify, gets
# none of the app's settings or secrets: only the network guard, allowing its
# own port.
start_fake_google() {
  local py="$1"
  stop_proc fake-google
  log "starting the fake Google on ${FAKE_GOOGLE_URL}"
  clean_env "${py}"
  HARNESS_CMD=("${CLEAN_ENV[@]}"
    PYTHONPATH="${REPO_ROOT}/harness/netguard"
    RACCOON_NETGUARD=1
    RACCOON_NETGUARD_ALLOW_PORTS="${FAKE_GOOGLE_PORT}"
    RACCOON_NETGUARD_LOG="${VIOLATIONS}"
    "${py}" -m harness.fake_google --port "${FAKE_GOOGLE_PORT}" --redirect-uri "${GOOGLE_REDIRECT_URI}")
  launch_proc fake-google "${FAKE_GOOGLE_URL}/_fake/health"
}

# The fake records every request or response that departs from Spotify's
# documentation: an undocumented parameter or field the app sent, or a shape
# the fake itself got wrong. Either is a failure of the run.
check_fake_spotify() {
  local recorded
  recorded="$(curl --noproxy '*' -fsS "${FAKE_SPOTIFY_URL}/_fake/violations")" \
    || die "could not read the fake Spotify's violations"
  [[ "${recorded}" == "[]" ]] \
    || die "the fake Spotify recorded calls Spotify does not document: ${recorded}"
  log "fake Spotify: every call matched Spotify's documentation"
}

# The fake Google records every request it refused, as Google would, and any
# call to a path it does not serve. Either is a failure of the run.
check_fake_google() {
  local recorded
  recorded="$(curl --noproxy '*' -fsS "${FAKE_GOOGLE_URL}/_fake/violations")" \
    || die "could not read the fake Google's violations"
  [[ "${recorded}" == "[]" ]] \
    || die "the fake Google refused calls from the app: ${recorded}"
  log "fake Google: it refused nothing the app sent"
}

# Always a fresh process: one left from an earlier run would be checked
# against code, a schema and a violations log it never saw.
start_app() {
  local py="$1"
  stop_proc app
  log "starting the API on ${API_URL}"
  require_netguard "${py}"
  # Match the deployed process split. The API can enqueue a challenge without transport credentials.
  harness_cmd "${py}" EMAIL_FROM= EMAIL_SMTP_PORT= -- \
    "${py}" -m gunicorn --worker-class gthread \
    --workers 1 --threads 8 --timeout 30 --bind "127.0.0.1:${API_PORT}" run:app
  # The schema check runs here for real: MIGRATE_ON_STARTUP is off, so the
  # app refuses to start unless migrate() left the schema at head.
  launch_proc app "${API_URL}/health"
}

build_frontend() {
  local want
  command -v npm >/dev/null || die "Node 24 and npm are required for the React harness"
  [[ "$(node -p 'process.versions.node.split(".")[0]')" == 24 ]] || die "the React harness requires Node 24"
  want="$(sha256sum web/package-lock.json | cut -d' ' -f1)"
  if [[ ! -d web/node_modules || ! -f "${STATE}/frontend-deps.sha" || \
        "$(cat "${STATE}/frontend-deps.sha")" != "${want}" ]]; then
    npm --prefix web ci --no-audit --no-fund
    echo "${want}" > "${STATE}/frontend-deps.sha"
  fi
  log "building the production React app"
  npm --prefix web run build
}

start_frontend() {
  local py="$1"
  stop_proc frontend
  log "starting the React test origin on ${APP_URL}"
  harness_cmd "${py}" -- "${py}" -m tests.frontend_preview --port "${APP_PORT}" --api-url "${API_URL}" \
    --fake-origin "${FAKE_SPOTIFY_URL}" --fake-origin "${FAKE_GOOGLE_URL}"
  launch_proc frontend "${APP_URL}/"
}

start_worker() {
  local py="$1"
  stop_proc worker
  log "starting the operation worker on ${WORKER_CONTROL_URL}"
  harness_cmd "${py}" -- "${py}" -m raccoon.worker
  launch_proc worker "${WORKER_CONTROL_URL}/health"
}

# oauth_round_trip <start path> <fake's authorize URL> <redirect URI>
# One OAuth hop through a fake as the seeded alice: the app's start path, the
# fake's page, then the app's callback, which must send the browser home.
# Cookies go in the caller's ${JAR}, so the state set at the start comes back
# at the callback (the redirect URI's own host).
oauth_round_trip() {
  local start="$1" authorize="$2" redirect_uri="$3" consent callback answer
  consent="$(curl --noproxy '*' -sS -c "${JAR}" -b "${JAR}" -o /dev/null -w '%{redirect_url}' \
    "${APP_URL}${start}")" || die "GET ${start} failed"
  # The hop must go to the local fake, never to Google or Spotify.
  [[ "${consent}" == "${authorize}?"* ]] || die "${start} redirected to ${consent:-nothing}, not ${authorize}"
  callback="$(curl --noproxy '*' -sS -o /dev/null -w '%{redirect_url}' "${consent}&fake_user=alice")" \
    || die "the page at ${authorize} failed"
  [[ "${callback}" == "${redirect_uri}?"* ]] \
    || die "${authorize} sent the browser to ${callback:-nothing}, not ${redirect_uri}"
  answer="$(curl --noproxy '*' -sS -c "${JAR}" -b "${JAR}" -o /dev/null -w '%{http_code} %{redirect_url}' \
    "${callback}")" || die "GET ${redirect_uri} failed"
  [[ "${answer}" == "302 ${APP_URL}/" ]] || die "${redirect_uri} answered '${answer}', not a redirect home"
}

# A whole sign-in: Google through the fake Google, then the JSON session,
# which confirms the person, CSRF and the Spotify callback URL; then the
# harness's Spotify app saved, a Spotify connect through the fake Spotify, and
# the session again, which confirms the connection. Every Spotify app the
# database then holds must be one the fake has registered.
check_login() {
  # oauth_round_trip reads the jar from here.
  local py="$1" session csrf JAR="${STATE}/login-check.cookies"
  rm -f "${JAR}"
  oauth_round_trip "/login?legal_consent=true" "${FAKE_GOOGLE_URL}/o/oauth2/v2/auth" "${GOOGLE_REDIRECT_URI}"
  session="$(curl --noproxy '*' -fsS -b "${JAR}" "${APP_URL}/api/session")" || die "GET /api/session failed"
  csrf="$(printf '%s' "${session}" | "${py}" -c '
import json,sys
value=json.load(sys.stdin)
assert value["signed_in"] is True and value["user"]["display_name"] == "Alice Harness" and value["csrf_token"]
assert value["setup"]["spotify_app"] == "none" and value["setup"]["redirect_url"] == sys.argv[1]
print(value["csrf_token"])
' "${SPOTIFY_CALLBACK_URL}")" || die "the JSON session did not confirm the seeded person, CSRF token and callback URL"
  curl --noproxy '*' -fsS -o /dev/null -b "${JAR}" -X PUT -H 'Content-Type: application/json' \
    -H "X-CSRFToken: ${csrf}" --data "{\"dashboard_url\": \"https://developer.spotify.com/dashboard/${HARNESS_FAKE_CLIENT_ID}\"}" \
    "${APP_URL}/api/workspace/spotify-app" || die "PUT /api/workspace/spotify-app failed"
  oauth_round_trip "/spotify/connect" "${FAKE_SPOTIFY_URL}/authorize" "${SPOTIFY_CALLBACK_URL}"
  session="$(curl --noproxy '*' -fsS -b "${JAR}" "${APP_URL}/api/session")" || die "GET /api/session failed"
  printf '%s' "${session}" | "${py}" -c '
import json,sys
setup=json.load(sys.stdin)["setup"]
assert setup["spotify_connected"] is True and setup["spotify_app"] == "ok"
' || die "the JSON session did not confirm the Spotify connection"
  rm -f "${JAR}"
  run_harness "${py}" -- "${py}" -m harness.connection_check "${FAKE_SPOTIFY_URL}" \
    || die "the Spotify connection check failed (above): every app the database holds must be registered with the fake"
  log "login: Google sign-in, the harness's Spotify app saved and connected through the fakes as alice," \
    "JSON session and CSRF confirmed"
}

check_app() {
  local py="$1" body code page
  body="$(curl --noproxy '*' -fsS "${APP_URL}/health")"
  grep -Eq '"status": ?"healthy"' <<<"${body}" || die "/health is not healthy: ${body}"
  log "/health: healthy (database reachable)"
  for page in / /terms /privacy; do
    code="$(url_code "${APP_URL}${page}")"
    [[ "${code}" == 200 ]] || die "GET ${page} returned ${code}"
  done
  log "logged-out pages: / /terms /privacy all 200"
  check_login "${py}"
  check_fake_google
  check_fake_spotify
  # /health stays healthy if the schema check errors out rather than
  # refusing, so require the app's own confirmation.
  SCHEMA_REVISION="$(sed -n 's/.*Database schema verified at Alembic head (\([^)]*\)).*/\1/p' "${STATE}/app.log" | tail -1)"
  [[ -n "${SCHEMA_REVISION}" ]] || die "the app did not verify its schema at Alembic head; see ${STATE}/app.log"
  log "schema: verified at Alembic head (${SCHEMA_REVISION})"
  [[ "$(url_code "${WORKER_CONTROL_URL}/health")" == 200 ]] \
    || die "the worker scheduler is not ready; see ${STATE}/worker.log"
  if grep -q "APScheduler started" "${STATE}/app.log"; then
    die "the API must not start APScheduler; see ${STATE}/app.log"
  fi
  log "scheduler: ready in the worker (memory job store)"
  # start_app confirmed the guard loads in a harness process before the app
  # started; an empty log now means it refused nothing since.
  check_violations
  log "network guard: active, no blocked connections"
}

# ---------------------------------------------------------------------------
# Checks that mirror CI's backend job
# ---------------------------------------------------------------------------
run_checks() {
  local py="$1"
  log "ruff check ."
  "$(dirname "${py}")/ruff" check .
  log "migration chain integrity"
  "${py}" scripts/check-migration-chain.py
  # CI's backend job values plus disabled Flask dotenv loading. Exported
  # SENTRY_DSN or DATABASE_URL values must not reach the checks below.
  clean_env "${py}"
  CLEAN_ENV+=(APP_CONFIG=testing SECRET_KEY=ci-test-secret-key)
  log "owner command contracts"
  "${CLEAN_ENV[@]}" "${py}" -m scripts.check_owner_contract
  log "pytest cli/tests"
  "${CLEAN_ENV[@]}" "${py}" -m pytest cli/tests -q -p no:cacheprovider
  log "pytest tests/ -m \"not integration\""
  "${CLEAN_ENV[@]}" "${py}" -m pytest tests/ -m "not integration" -q -p no:cacheprovider
}

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
cmd_setup() {
  local quick=0 py
  [[ "${1:-}" == "--quick" ]] && quick=1
  mkdir -p "${STATE}"
  start_violations_log
  py="$(python_bin)"
  install_deps "${py}"
  ensure_secrets "${py}"
  if [[ -n "${HARNESS_ACTIVITY_MAIL_PORT:-}" ]]; then
    "${py}" -c 'from pathlib import Path; import sys; from tests.loopback_mail import create_local_identity; create_local_identity(Path(sys.argv[1]))' "${STATE}"
  fi
  start_services "${py}"
  migrate "${py}"
  build_frontend
  if (( ! quick )); then
    run_checks "${py}"
  fi
  start_fake_spotify "${py}"
  register_fake_spotify_app
  start_fake_google "${py}"
  start_app "${py}"
  start_worker "${py}"
  start_frontend "${py}"
  check_app "${py}"
  log "logs: .harness/app.log, .harness/worker.log, .harness/fake-spotify.log, .harness/fake-google.log;" \
    "stop: scripts/harness.sh down"
  # The one line on stdout.
  echo "harness: ready at ${APP_URL} (schema ${SCHEMA_REVISION} at head, network guard active)"
}

cmd_down() {
  local status=0
  stop_proc frontend
  stop_proc app
  stop_proc worker
  stop_proc fake-spotify
  stop_proc fake-google
  if [[ "${SERVICES}" == local ]]; then
    stop_redis || status=$?
    stop_postgres
  fi
  return "${status}"
}

cmd_status() {
  local bin pid
  if pid="$(proc_pid frontend)"; then echo "frontend:   running (pid ${pid}) ${APP_URL}"; else echo "frontend:   stopped"; fi
  if pid="$(proc_pid app)"; then echo "api:        running (pid ${pid}) ${API_URL}"; else echo "api:        stopped"; fi
  if pid="$(proc_pid worker)"; then echo "worker:     running (pid ${pid})"; else echo "worker:     stopped"; fi
  if pid="$(proc_pid fake-spotify)"; then echo "spotify:    fake, running (pid ${pid}) ${FAKE_SPOTIFY_URL}"; else echo "spotify:    fake, stopped"; fi
  if pid="$(proc_pid fake-google)"; then echo "google:     fake, running (pid ${pid}) ${FAKE_GOOGLE_URL}"; else echo "google:     fake, stopped"; fi
  if [[ "${SERVICES}" == local ]]; then
    bin="$(pg_bin)"
    if [[ -f "${STATE}/pg/data/PG_VERSION" ]] && as_pg "${bin}/pg_ctl" -D "${STATE}/pg/data" status >/dev/null 2>&1; then
      echo "postgres:   running 127.0.0.1:${PG_PORT}/${DB_NAME}"
    else
      echo "postgres:   stopped"
    fi
    if redis-cli -h 127.0.0.1 -p "${REDIS_PORT}" ping >/dev/null 2>&1; then
      echo "redis:      running 127.0.0.1:${REDIS_PORT}"
    else
      echo "redis:      stopped"
    fi
  fi
  if [[ -s "${VIOLATIONS}" ]]; then echo "netguard:   $(wc -l < "${VIOLATIONS}") blocked connection(s), see ${VIOLATIONS}"; else echo "netguard:   no blocked connections"; fi
}

cmd_reset_db() {
  [[ "${SERVICES}" == local ]] || die "reset-db only manages the local database"
  local bin
  stop_proc frontend
  stop_proc app
  stop_proc worker
  start_postgres
  bin="$(pg_bin)"
  log "dropping and re-creating ${DB_NAME}"
  "${bin}/dropdb" -h 127.0.0.1 -p "${PG_PORT}" -U "${DB_USER}" --if-exists "${DB_NAME}"
  "${bin}/createdb" -h 127.0.0.1 -p "${PG_PORT}" -U "${DB_USER}" "${DB_NAME}"
  cmd_setup --quick
}

# The behaviour tests drive the app setup started, over HTTP, as a harness
# process: the same empty environment and network guard as the app. Between
# tests they empty the app's tables, clear its Redis cache and rate limits and
# reset the fake, and they fail on anything the fake records.
cmd_e2e() {
  [[ "$(url_code "${APP_URL}/health")" == 200 ]] \
    || die "the app is not answering ${APP_URL}; run scripts/harness.sh setup first"
  [[ "$(url_code "${FAKE_SPOTIFY_URL}/_fake/health")" == 200 ]] \
    || die "the fake Spotify is not answering ${FAKE_SPOTIFY_URL}; run scripts/harness.sh setup first"
  [[ "$(url_code "${FAKE_GOOGLE_URL}/_fake/health")" == 200 ]] \
    || die "the fake Google is not answering ${FAKE_GOOGLE_URL}; run scripts/harness.sh setup first"
  local py rc=0
  py="$(python_bin)"
  log "behaviour tests against ${APP_URL} and the fakes"
  # The two settings that say where Playwright's browser is, when either is set,
  # and GITHUB_ACTIONS, which the browser launches read (tests/e2e/test_pages.py).
  harness_cmd "${py}" RACCOON_E2E_APP_URL="${APP_URL}" RACCOON_E2E_FAKE_URL="${FAKE_SPOTIFY_URL}" \
    RACCOON_E2E_FAKE_GOOGLE_URL="${FAKE_GOOGLE_URL}" \
    ${PLAYWRIGHT_BROWSERS_PATH:+"PLAYWRIGHT_BROWSERS_PATH=${PLAYWRIGHT_BROWSERS_PATH}"} \
    ${XDG_CACHE_HOME:+"XDG_CACHE_HOME=${XDG_CACHE_HOME}"} \
    ${GITHUB_ACTIONS:+"GITHUB_ACTIONS=${GITHUB_ACTIONS}"} -- \
    "${py}" -m pytest -o testpaths=tests/e2e -p no:cacheprovider "$@"
  # Failed tests or not, show what the network guard blocked and what the
  # fake recorded: either may be why they failed.
  "${HARNESS_CMD[@]}" || rc=$?
  check_violations
  check_fake_google
  check_fake_spotify
  return "${rc}"
}

usage() {  # the header comment, up to `set -euo pipefail`
  sed -n '2,/^set -euo pipefail/{/^#/s/^# \{0,1\}//p}' "$0"
  exit 2
}

case "${1:-}" in
  setup)    shift; cmd_setup "$@" ;;
  e2e)      shift; cmd_e2e "$@" ;;
  down)     cmd_down ;;
  status)   cmd_status ;;
  reset-db) cmd_reset_db ;;
  *) usage ;;
esac
