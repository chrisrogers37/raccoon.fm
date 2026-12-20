# Use raccoon.fm from the web, a terminal or an assistant

These instructions apply to builds with the owner API. Check your server supports these commands before upgrading a client. The [standalone CLI](../../cli/README.md) installs from a checkout. The Flask commands are for operators.

## Choose a workspace and connection

Sign in to the website, or run `raccoon auth login --workspace home` and finish sign-in in your browser. Use `raccoon auth status` to check which workspace and session are active. In Claude Desktop, Claude Code, Codex Desktop or Codex CLI, use the hosted MCP connection for that workspace. The assistant does not need the terminal package.

Connections start with read access. In Settings, select the intended connection and allow confirmed changes. Only enable this for a connection you recognize. Revoking one connection leaves other sessions independent. Removing a local profile does not revoke a grant.

## Run a saved Friday routine once

Use the references returned by your current connection. In the examples below, R identifies the selected routine, V is its revision, P is its preview and U is the accepted run. If more than one routine matches, compare the playlist, timing, time zone and steps. For a graph, inspect which node can start the run.

| Web | Terminal | Hosted tool and arguments |
|---|---|---|
| Routines, choose Friday under Weekday and Shuffle under Operation | `raccoon routine list --weekday fri --job-type shuffle` | `list_routines({"weekday":"fri","job_type":"shuffle"})` |
| Open the saved routine | `raccoon routine get --routine-ref "$R"` | `get_routine({"routine_ref":"R"})` |
| Run now, review the one-time run | `raccoon routine run --routine-ref "$R" --expected-revision "$V"` | `preview_routine_run({"routine_ref":"R","expected_revision":"V"})` |
| Review again while valid | `raccoon preview get --preview-ref "$P"` | `get_preview({"preview_ref":"P"})` |
| Confirm this review | `raccoon preview apply --preview-ref "$P"` | `apply_preview({"preview_ref":"P","confirmed":true})` |
| Follow Activity to the outcome | `raccoon operation get --run-ref "$U" --wait` | `get_run({"run_ref":"U"})` |
| Open run history | `raccoon routine history --routine-ref "$R"` | `list_routine_history({"routine_ref":"R"})` |

Confirm only after checking the exact target, steps, write method and warnings. A preview leaves the saved timer and the playlist alone. A manual run keeps the timer. Decline a pending review with `preview cancel` or `cancel_preview`. Cancellation of a review cannot stop an accepted run.

If confirmation loses its reply, reopen the same preview on the same connection. Check Activity and the receipt before considering any new run. A queued receipt only identifies the admitted work. Look for verification, no change, partial results, rollback or an unresolved outcome. An expired or changed review requires a fresh decision. A pending or uncertain operation needs inspection before any retry.

## Keep or publish a Workshop draft

The website holds the interactive draft in your browser. Use `workshop get`, `draft stage` and `draft get` in a terminal, or `get_workshop`, `stage_draft` and `get_draft` on the connector. These clients use a short-lived private draft. Positions start at one. Keep each returned revision. Save a named session to keep an order without publishing it to Spotify.

Review `workshop commit` or `preview_workshop_commit` before saving the playlist. A dated permutation through 100 tracks uses in-place moves. Larger unique unpinned orders can use replacement, which can reset the Spotify add dates used for sorting. Duplicates and pins need exact evidence. An unsafe move can be refused. Adding or removing tracks is a separate membership change and may also reset dates.

After target verification, open the source tasks in Activity, or use `cleanup list` and `cleanup inspect` (`list_cleanup` and `inspect_cleanup`). Check which copies a return removes. Review and confirm each eligible source task separately. If the observed source changed or a previous attempt is unresolved, inspect the result first. Direct archive return has its own review covering both playlists.

## Privacy and compatibility

Provider consent, account closure or restoration, recipient verification, credentials and permission changes require the signed-in owner. Follow the private link to finish. Opening a handoff makes no account change. After disconnecting or revoking access, check the result on the website. Never send credentials or private links to an assistant.

Existing browser routes remain supported. Existing MCP clients can still use `get_operation_status`. Prefer `get_run` for new clients. Reconnect or refresh the tool list after a change in permissions. Retain existing operation references for pending work. For rollout sequencing and compatibility checks see [Owner operations](../architecture/owner-operations.md).
