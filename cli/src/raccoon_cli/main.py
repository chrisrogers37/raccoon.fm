"""The standalone raccoon console entry point."""

import re
import sys
import time
from datetime import datetime, timezone

from . import arguments, client, profiles, render
from .client import Problem
from .outcomes import DECISIONS, PENDING, VERIFIED_EFFECTS


def _outcome(data):
    state = data.get("state", data.get("status"))
    if data.get("status") == "accepted" or state in PENDING:
        return 6
    if state == "succeeded" and data.get("effect") in VERIFIED_EFFECTS:
        return 0
    return 7  # A terminal result with no verifiable proof never becomes a successful run.


def _confirm(name, profile, ref, review):
    if (review.get("status") != "preview" or review.get("requires_confirmation") is not True
            or review.get("preview_ref") != ref):
        raise Problem("review_changed", 4, preview_ref=ref)
    try:
        expiry = datetime.fromisoformat(review["expires_at"])
        if expiry <= datetime.now(timezone.utc):
            raise Problem("review_expired", 4, preview_ref=ref)
    except (KeyError, ValueError, TypeError):
        raise Problem("review_changed", 4, preview_ref=ref) from None
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise Problem("confirmation_required", 4, preview_ref=ref)
    print(f"Workspace  {name}   Session  {profile['grant_ref']}", file=sys.stderr)
    print(render.readable(review), file=sys.stderr)
    print("Apply this exact preview? [y/N] ", file=sys.stderr, end="", flush=True)
    if sys.stdin.readline().strip().lower() not in ("y", "yes"):
        raise Problem("confirmation_declined", 4, preview_ref=ref)
    if expiry <= datetime.now(timezone.utc):
        raise Problem("review_expired", 4, preview_ref=ref)


def _wait(operations, name, profile, current, deadline):
    ref = current.get("run_ref")
    if not isinstance(ref, str) or not ref:
        raise Problem("invalid_receipt", 8)
    try:
        while _outcome(current) == 6:
            remaining = deadline - time.monotonic()
            # Leave at least half the 60 requests/minute session budget for discovery and other calls.
            delay = current.get("retry_after_s")
            if type(delay) is not int or delay < 2:
                delay = 2
            if remaining <= delay:
                return current, 6
            time.sleep(delay)
            _, _, token = profiles.select(name, expected=profile)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return current, 6
            current = client.operation(token, operations["operation get"]["path"], {"run_ref": ref},
                                       timeout=min(remaining, 30))
            if current.get("run_ref") != ref:
                raise Problem("invalid_receipt", 8)
    except KeyboardInterrupt:
        raise Problem("wait_interrupted", 130, run_ref=ref) from None
    except Problem as error:
        error.details["run_ref"] = ref
        raise
    return current, _outcome(current)


def _login_notice():
    print("Finish signing in through your browser within 10 minutes. Press Ctrl+C before approval to cancel.",
          file=sys.stderr, flush=True)


def execute(argv):
    operations = arguments.manifest()
    options, body = arguments.parse(argv, operations)
    command = options["command"]
    alias = options.get("workspace")
    if alias is not None and not profiles.ALIAS.fullmatch(alias):
        raise Problem("invalid_workspace_alias", 2)
    if command in arguments.LOCAL:
        return profiles.manage(command, alias, notify=None if options.get("json") else _login_notice), 0
    operation = operations[command]
    path = operation["path"]
    fresh = operation["refresh_before_discovery"] and body.keys().isdisjoint(operation["continuation_fields"])
    name, profile, token = profiles.select(alias, preview=fresh)
    recovered = None
    if command == "preview apply":
        try:
            review = client.operation(token, operations["preview get"]["path"], body)
        except Problem as error:
            error.details["preview_ref"] = body["preview_ref"]
            if error.details["code"] in ("review_expired", "not_found"):
                error.details["next_action"] = "Check Activity for a previous result before starting a new review."
            raise
        if review.get("status") in DECISIONS[command]:
            recovered = review
        else:
            _confirm(name, profile, body["preview_ref"], review)
            body = {**body, "confirmed": True}
    deadline = time.monotonic() + options.get("timeout_s", 60)
    try:
        timeout = {"timeout": min(options.get("timeout_s", 60), 30)} if command == "operation get" else {}
        result = recovered or client.operation(token, path, body, **timeout)
    except KeyboardInterrupt:
        if "run_ref" in body:
            raise Problem("wait_interrupted", 130, run_ref=body["run_ref"]) from None
        if "preview_ref" in body:
            raise Problem("transport_unknown", 8, preview_ref=body["preview_ref"]) from None
        raise
    except Problem as error:
        if "preview_ref" in body:
            error.details["preview_ref"] = body["preview_ref"]
        if "run_ref" in body:
            error.details["run_ref"] = body["run_ref"]
        raise
    if command in DECISIONS and result.get("status") not in DECISIONS[command]:
        raise Problem("invalid_receipt", 8, preview_ref=body["preview_ref"])
    if result.get("status") == "owner_review_required":
        return result, 4  # A private handoff is neither an actionable preview nor an accepted run.
    if result.get("status") == "accepted" and (
        not isinstance(result.get("run_ref"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", result["run_ref"])
    ):
        raise Problem("invalid_receipt", 8, preview_ref=body.get("preview_ref"))
    if command == "operation get" and body["run_ref"] != result.get("run_ref"):
        raise Problem("invalid_receipt", 8, run_ref=body["run_ref"])
    if command == "operation get" or result.get("status") == "accepted":
        if options.get("wait"):
            return _wait(operations, name, profile, result, deadline)
        return result, _outcome(result)
    return result, 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        result, code = execute(argv)
        envelope = {"v": 1, "ok": True, "data": result}
    except Problem as error:
        envelope, code = {"v": 1, "ok": False, "error": error.details}, error.exit_code
    except KeyboardInterrupt:
        envelope, code = {"v": 1, "ok": False, "error": {"code": "interrupted", "retryable": False}}, 130
    except OSError:
        envelope, code = {"v": 1, "ok": False, "error": {"code": "local_io_error", "retryable": False}}, 8
    render.display(envelope, "--json" in argv)
    return code


if __name__ == "__main__":
    sys.exit(main())
