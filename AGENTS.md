# Choosing and reviewing work

For roadmap planning, aim for roughly 70% new capability, 20% usability and
10% reliability. Treat this as a guide across planned work, never a limit on
fixing known harm or running required checks.

Before commissioning a plan or starting a parallel build, name the user or
operator task, what would improve, how to verify it and what stays out of
scope. A retrospective idea remains a candidate until selected. Pass this
scope to planners, implementers and reviewers.

Block a change for a missed acceptance criterion, a reproducible regression,
a failed required check or a credible path to material harm. For example,
show how an edit could affect the wrong playlist, lose work, expose private
data or repeat a write. A credible path is enough before an incident occurs.
For preventive tooling, show a recurring cost or a concrete high-impact risk
and consider a simpler procedure first.

Default to one broad review and one focused recheck of the fixes. Reopen
only for a remaining blocker or a material issue introduced or exposed by
the changes. If blockers persist, narrow the change or escalate the specific
tradeoff. Defer unrelated improvements. Never waive a blocker or the checks
below to meet a review budget.

# Verifying changes

For visual edits, run `npm ci` and `npm run dev -- --mode fixture` in
`web/`. Open the affected screen with its
[recorded data](web/README.md#fixture-mode).
Use local fixtures or the harness for interactive testing. Hosted previews
can reach production.

For changes to sign-in, playlist writes, scheduling, Activity or email, run
the affected journey through the [local harness](documentation/guides/testing-harness.md).
It exercises the API and worker with a disposable PostgreSQL database and fake
providers. Reserve that database for the harness because the tests empty its
application tables.

```sh
scripts/harness.sh setup --quick
scripts/harness.sh e2e -k '<affected test name>' --fail-on-skip
scripts/harness.sh down
```

Choose a test that covers the changed behavior and check that it ran. For a
dedicated suite outside normal discovery, pass its test file explicitly.
If CI gives that suite its own setup, use the same environment for both
`setup` and `e2e`.
Report the test, result and observed effect, such as how many writes fake
Spotify recorded after a worker restart. For browser tests, install Chromium
as described in the harness guide.

The harness runs on Linux. From macOS, use a Linux environment or check the
[Harness job](.github/workflows/ci.yml) at the PR head for the relevant test.
