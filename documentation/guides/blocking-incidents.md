# Blocking incidents and #123 release evidence

The app observes Flask 5xx responses, including public and anonymous
responses. It also reports known blockers that use another response status,
including Google sign-in and Spotify authorization failures. The operation
worker reports an unconfirmed creation or target outcome, or a terminal
attention state after it dispatched a write.

Call the hook from a request or worker with an app context:

```python
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident

report_blocking_incident(BlockingIncident.SIGN_IN_UNAVAILABLE)
```

The first explicit report takes precedence over the generic 5xx fallback.
Request reports are queued at teardown, after Flask saves the browser session.
Worker and CLI reports run immediately. Use the closest fixed incident code
for a known blocker. Routine validation failures, expected access denials and
ordinary throttling continue through their existing handling. Incident records
and INFO JSON logs contain only fixed codes, delivery state and
database-generated metadata. The email contains a fixed subject and body with
the incident code.

## Queue and delivery

The database serializes checks per code across workspaces and commits the first pending intent in an independent transaction.
Each process uses a one-connection pool on the direct PostgreSQL endpoint for
incident writes. Pool checkout and connection establishment each have a
two-second timeout. Each report has a two-second wall-clock deadline across
checkout, connection, SQL and commit. If an established connection stops
returning data, the reporter shuts down its socket. Its single reporting slot
stays occupied until the driver releases the connection. PostgreSQL starts each
incident connection with two-second statement and lock timeouts, including the
query that checks an idle connection before reuse.
Retries share an alert for 15 minutes from its creation. An unsent pending row
continues to group retries while it waits for a drainer. After a database
error, the app preserves the request or worker outcome and logs
`enqueue_failed` without exception details. A subsequent incident can retry
enqueue. Existing diagnostic and Sentry
logging policies apply independently.

Operator alerts keep their own privacy-safe queue rows and use the same
`EmailMessage` and `get_email_transport()` adapter as waitlist email. Set the
recipient on the worker with `BLOCKING_INCIDENT_OPERATOR_EMAIL`. A production worker validates any configured recipient and provider credentials at startup. An empty recipient leaves incidents pending while the other audiences can use the transport. The worker drains up to five alerts about every 30 seconds. To drain by hand, run `flask drain-incident-alerts --limit 25`. Delivery requires a recipient and transport. The command reports counts
only. A delivery claim is persisted as
`unknown` before contacting the adapter. A confirmed adapter return is
recorded as `sent`. A process crash, provider exception, or failed receipt
write can leave an unknown outcome for operator review. The drain sends only
pending alerts whose codes it recognizes, so an unconfirmed attempt cannot be
automatically replayed and newer codes can wait for a compatible worker.

Alert rows expire 30 days after creation. Enqueue and drain runs
prune expired rows in pages of up to 100. Expired pending alerts are ineligible
for delivery. Operators can reconcile an unknown row using its ID, code and
creation time in `blocking_incident_alerts` and the adapter delivery ID
`blocking-incident-<id>`. Review these rows before they expire.

## Local release checks

Run the incident tests from the checkout with the project interpreter. Put
PostgreSQL's `initdb` and `pg_ctl` on `PATH` so the fixture can start and stop
a disposable cluster. Alternatively, set `SHUFFIFY_TEST_POSTGRES_URL` to an
existing disposable database on loopback, such as
`postgresql+psycopg2://127.0.0.1/shuffify_incident_test`, with a role that
can create schemas. The skip guard makes a missing fixture fail the check.

```sh
python -m pytest -q -rs --fail-on-skip tests/test_blocking_incidents.py
```

Run the related release checks separately.

```sh
python -m pytest -q -rs tests/test_error_handlers.py \
  tests/test_sentry_init.py tests/test_sentry_egress.py \
  tests/services/operations/test_asset_process_recovery.py \
  tests/routes/test_worker_claim_fairness.py tests/routes/test_spotify_read_limit.py
```

The process recovery test kills a worker immediately after a synthetic
Spotify creation and checks that recovery queues an incident without
repeating the POST. The fairness test checks that Bob runs second while
Alice has five queued submissions, with interactive and scheduled Bob
cases. The Spotify load probe exercises the 200-unit account read budget,
next-read refusal, cache behavior and another account's isolation. The
two-app shared-counter case requires local `redis-server` on PATH.

Release evidence still requires a provider and operator recipient decision,
a running worker to drain the queue, a real operator receipt, and live cost
verification.
