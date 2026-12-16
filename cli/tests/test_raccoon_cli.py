import io
import json
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from raccoon_cli import arguments, client, main, profiles
from raccoon_cli.client import Problem

REF = "A" * 32
REVISION = "f" * 64
PREVIEW = "B" * 32
RUN = "C" * 32
PROFILE = {"workspace_ref": "W" * 32, "grant_ref": "G" * 22}
REVIEW = {
    "status": "preview", "action": "routine.run", "routine_ref": REF, "preview_ref": PREVIEW,
    "timing": {"kind": "weekly", "weekday": "fri", "time": "18:00", "timezone": "America/New_York"},
    "pinned_positions": [2], "changes_schedule": False, "requires_confirmation": True,
}
ACCEPTED = {"status": "accepted", "action": "routine.run", "run_ref": RUN}
APPLY = ["preview", "apply", "--preview-ref", PREVIEW]
STATUS = ["operation", "get", "--run-ref", RUN]


@pytest.fixture
def send(monkeypatch):
    # Collection can precede this test by a full server and worker suite.
    expiry = datetime.now(timezone.utc) + timedelta(minutes=9)
    monkeypatch.setitem(REVIEW, "expires_at", expiry.isoformat())
    monkeypatch.setattr(profiles, "select", Mock(return_value=("home", PROFILE, "fake-access-token")))
    mock = Mock()
    monkeypatch.setattr(client, "operation", mock)
    return mock


def terminal(monkeypatch, answer):
    stdin = io.StringIO(answer)
    stdin.isatty = lambda: True
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)


def invoke(capsys, args, code):
    assert main.main([*args, "--json"]) == code
    captured = capsys.readouterr()
    assert captured.out.count("\n") == 1
    reply = json.loads(captured.out)
    assert reply["v"] == 1
    assert "fake-access-token" not in captured.out + captured.err
    return reply, captured.err


def test_generated_flags_omit_defaults_and_keep_explicit_false(send, capsys):
    send.return_value = {"items": []}
    invoke(capsys, ["--workspace", "home", "routine", "list", "--weekday", "fri", "--no-color"], 0)
    assert send.call_args.args[1:] == ("/routines/list", {"weekday": "fri"})
    invoke(capsys, ["routine", "get", "--schedule-id", "2"], 0)
    assert send.call_args.args[2] == {"schedule_id": 2}
    trigger = {"kind": "weekly", "time": "18:00", "weekday": "fri", "timezone": "America/New_York"}
    steps = [{"action": "sort", "method": "newest_first"}]
    invoke(capsys, ["routine", "draft", "--trigger", json.dumps(trigger), "--steps", json.dumps(steps)], 0)
    assert send.call_args.args[2] == {"trigger": trigger, "steps": steps}
    send.return_value = REVIEW
    invoke(capsys, ["playlist", "configure", "--playlist-ref", REF, "--routine",
                    json.dumps({"trigger": trigger, "steps": steps}), "--create-another", "false"], 0)
    assert send.call_args.args[2] == {"playlist_ref": REF, "routine": {"trigger": trigger, "steps": steps},
                                      "create_another": False}


@pytest.mark.parametrize("args", [
    [*APPLY, "--yes"], [*APPLY, "--confirm"], [*APPLY, "--confirmed", "true"], [*APPLY, "--force"],
    ["routine", "list", "--limit", "0"], ["routine", "list", "--limit", "51"],
    ["routine", "list", "--limit", "1.0"], ["routine", "list", "--limit", "true"],
    ["routine", "get", "--schedule-id", "2", "--routine-ref", REF], ["routine", "get"],
    ["routine", "list", "--weekday", "friday"], ["routine", "list", "--weekday", "fri", "--weekday", "sat"],
    ["--workspace", "work", "routine", "list", "--workspace", "home"],
    ["routine", "run", "--routine-ref", REF], [*STATUS, "--timeout-s", "2"],
    [*STATUS, "--wait", "--timeout-s", "0"], ["workspace", "use"], ["routine", "run", "--token", "secret"],
    ["playlist", "configure", "--playlist-ref", REF, "--create-another", "0"],
    ["playlist", "configure", "--playlist-ref", REF, "--changes", '{"bad":true}'],
    ["playlist", "configure", "--playlist-ref", REF, "--pin", '{"action":"keep","action":"pin"}'],
])
def test_bad_input_is_never_submitted_or_echoed(send, capsys, args):
    reply, stderr = invoke(capsys, args, 2)
    assert not reply["ok"] and "secret" not in str(reply) + stderr
    send.assert_not_called()


@pytest.mark.parametrize("command,flags", [
    ("routine list", ["--unknown", "secret"]),
    ("routine get", ["--schedule-id", "2", "--routine-ref", REF]),
    ("operation get", ["--run-ref", RUN, "--timeout-s", "10"]),
    ("preview apply", ["--preview-ref", PREVIEW, "--yes"]),
    ("workspace use", []),
])
def test_bad_flags_point_to_the_selected_command_help(send, capsys, command, flags):
    reply, stderr = invoke(capsys, [*command.split(), *flags], 2)
    assert reply["error"] == {
        "code": "invalid_invocation", "retryable": False, "next_action": f"raccoon {command} --help",
    }
    assert not stderr
    send.assert_not_called()


def test_run_is_a_preview_and_prints_the_whole_review(send, capsys):
    send.return_value = REVIEW
    assert main.main(["routine", "run", "--routine-ref", REF, "--expected-revision", REVISION]) == 0
    send.assert_called_once_with("fake-access-token", "/routines/run/preview",
                                 {"routine_ref": REF, "expected_revision": REVISION})
    out = capsys.readouterr().out
    assert "fri 18:00 America/New_York" in out and PREVIEW in out and "Pinned positions  [2]" in out
    assert "schedule stays unchanged" in out


@pytest.mark.parametrize("answer", ["", "\n", "n\n", "yes please\n"])
def test_negative_decision_never_applies(send, monkeypatch, capsys, answer):
    terminal(monkeypatch, answer)
    send.return_value = REVIEW
    reply, _ = invoke(capsys, APPLY, 4)
    assert reply["error"]["code"] == "confirmation_declined"
    assert send.call_count == 1


def test_no_piped_confirmation(send, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    send.return_value = REVIEW
    reply, stderr = invoke(capsys, APPLY, 4)
    assert reply["error"]["code"] == "confirmation_required"
    assert reply["error"]["preview_ref"] == PREVIEW and not stderr
    send.assert_called_once_with("fake-access-token", "/previews/get", {"preview_ref": PREVIEW})


@pytest.mark.parametrize("change", [
    {"preview_ref": REF}, {"requires_confirmation": False}, {"status": "cancelled"},
    {"expires_at": "2020-01-01T00:00:00Z"},
])
def test_reject_invalid_review(send, monkeypatch, capsys, change):
    terminal(monkeypatch, "y\n")
    send.return_value = {**REVIEW, **change}
    invoke(capsys, APPLY, 4)
    assert send.call_count == 1


def test_confirm_exactly_once_then_poll_until_proof(send, monkeypatch, capsys):
    terminal(monkeypatch, "y\n")
    sleep = Mock()
    monkeypatch.setattr(main.time, "sleep", sleep)
    done = {"run_ref": RUN, "state": "succeeded", "effect": "unchanged_verified"}
    send.side_effect = [REVIEW, ACCEPTED, {"run_ref": RUN, "state": "running", "retry_after_s": 3}, done]
    reply, stderr = invoke(capsys, [*APPLY, "--wait"], 0)
    assert reply["data"] == done
    assert all(word in stderr for word in ["home", PROFILE["grant_ref"], PREVIEW, "[y/N]"])
    assert [call.args[1:] for call in send.call_args_list] == [
        ("/previews/get", {"preview_ref": PREVIEW}),
        ("/previews/apply", {"preview_ref": PREVIEW, "confirmed": True}),
        ("/operations/get", {"run_ref": RUN}), ("/operations/get", {"run_ref": RUN}),
    ]
    assert [call.args[0] for call in sleep.call_args_list] == [2, 3]


def test_lost_reply_recover_via_preview_with_no_second_submit(send, monkeypatch, capsys):
    terminal(monkeypatch, "y\n")
    send.side_effect = [REVIEW, Problem("transport_unknown", 8), ACCEPTED]
    reply, _ = invoke(capsys, APPLY, 8)
    assert reply["error"]["preview_ref"] == PREVIEW
    reply, _ = invoke(capsys, APPLY, 6)
    assert reply["data"] == ACCEPTED
    assert [call.args[1] for call in send.call_args_list].count("/previews/apply") == 1


@pytest.mark.parametrize("state,effect,code", [
    ("queued", "unknown", 6), ("compensating", "unknown", 6), ("succeeded", "target_verified", 0),
    ("succeeded", "inbox_verified", 0), ("needs_attention", "inbox_verified", 7),
    ("succeeded", "unchanged_verified", 0), ("succeeded", "unknown", 7), ("succeeded", "partial_known", 7),
    ("rolled_back", "baseline_verified", 7), ("needs_attention", "target_verified", 7),
    ("failed", "none_verified", 7), ("future_state", "target_verified", 7),
])
def test_status_sensitive_exit(send, capsys, state, effect, code):
    send.return_value = {"run_ref": RUN, "state": state, "effect": effect}
    reply, _ = invoke(capsys, STATUS, code)
    assert reply["data"]["state"] == state


def test_timeout_and_interrupt_keep_run_ref(send, monkeypatch, capsys):
    send.return_value = {"run_ref": RUN, "state": "queued", "retry_after_s": 10}
    reply, _ = invoke(capsys, [*STATUS, "--wait", "--timeout-s", "1"], 6)
    assert reply["data"]["run_ref"] == RUN
    monkeypatch.setattr(main.time, "sleep", Mock(side_effect=KeyboardInterrupt))
    reply, _ = invoke(capsys, [*STATUS, "--wait"], 130)
    assert reply["error"]["run_ref"] == RUN
    assert send.call_count == 2


def test_manifest_flags_have_no_reserved_collisions():
    reserved = {"workspace", "json", "no_color", "command", "wait", "timeout_s", "help"}
    for command, spec in arguments.manifest().items():
        properties = spec["input"]["properties"]
        assert not properties.keys() & reserved
        assert ("confirmed" in properties) is (command == "preview apply")


def test_interrupt_initial_request_keeps_recovery_reference(send, monkeypatch, capsys):
    terminal(monkeypatch, "y\n")
    send.side_effect = [KeyboardInterrupt, REVIEW, KeyboardInterrupt]
    reply, _ = invoke(capsys, [*STATUS, "--wait", "--timeout-s", "3"], 130)
    assert reply["error"]["run_ref"] == RUN and send.call_args.kwargs["timeout"] == 3
    reply, _ = invoke(capsys, APPLY, 8)
    assert reply["error"]["preview_ref"] == PREVIEW


def test_reject_incomplete_acceptance(send, monkeypatch, capsys):
    terminal(monkeypatch, "y\n")
    send.side_effect = [REVIEW, {"status": "accepted"}]
    reply, _ = invoke(capsys, APPLY, 8)
    assert reply["error"]["preview_ref"] == PREVIEW


@pytest.mark.parametrize("command,flags,expected", [
    (["settings", "update"], ["--auto-snapshot-enabled", "false"], {"auto_snapshot_enabled": False}),
    (["settings", "update"], ["--default-algorithm", "null"], {"default_algorithm": None}),
    (["email", "update"], ["--type", "schedule_run", "--enabled", "false"], {"type": "schedule_run", "enabled": False}),
    (["library", "update"], ["--playlist-ref", REF, "--hidden", "false"], {"playlist_ref": REF, "hidden": False}),
])
def test_settings_presence_and_explicit_false(send, capsys, command, flags, expected):
    send.return_value = REVIEW
    invoke(capsys, [*command, "--expected-revision", REVISION, *flags], 0)
    assert send.call_args.args[2] == {**expected, "expected_revision": REVISION}


@pytest.mark.parametrize("command,field", [
    (["preview", "get"], "preview_ref"), (["preview", "apply"], "preview_ref"),
    (["routine", "get"], "routine_ref"), (["operation", "get"], "run_ref"),
    (["playlist", "get"], "playlist_ref"), (["library", "list"], "cursor"),
])
@pytest.mark.parametrize("prefix", ["-", "--"])
def test_dash_prefixed_references_are_values(command, field, prefix):
    ref = prefix + "A" * (32 - len(prefix))
    option = "--" + field.replace("_", "-")
    for flags in ([option, ref], [f"{option}={ref}"]):
        _, body = arguments.parse([*command, *flags], arguments.manifest())
        assert body == {field: ref}


def test_rotation_happens_before_selection_and_never_invalidates_a_pending_reference(capsys, send):
    send.return_value = {"items": []}
    invoke(capsys, ["library", "list"], 0)
    assert profiles.select.call_args.kwargs["preview"]
    invoke(capsys, ["library", "list", "--cursor", REF], 0)
    assert not profiles.select.call_args.kwargs["preview"]
    send.return_value = REVIEW
    invoke(capsys, ["pin", "update", "--action", "pin", "--position", "2",
                    "--playlist-ref", REF, "--expected-revision", REVISION], 0)
    assert not profiles.select.call_args.kwargs["preview"]
    assert send.call_args.args[2]["position"] == 2


def test_routine_creation_and_edit_keep_json_null_false_and_omission_distinct(send, capsys):
    send.return_value = REVIEW
    timing = {"kind": "weekly", "weekday": "fri", "time": "18:00", "timezone": "America/New_York"}
    create = ["routine", "create", "--playlist-ref", REF, "--job-type", "shuffle", "--timing", json.dumps(timing),
              "--algorithm-name", "BasicShuffle", "--starter-policy-version", "1", "--create-another", "false"]
    invoke(capsys, create, 0)
    assert send.call_args.args[1:] == ("/routines/create/preview", {
        "playlist_ref": REF, "job_type": "shuffle", "timing": timing, "algorithm_name": "BasicShuffle",
        "starter_policy_version": 1, "create_another": False,
    })
    edit = ["routine", "edit", "--routine-ref", REF, "--expected-revision", REVISION]
    base = {"routine_ref": REF, "expected_revision": REVISION}
    invoke(capsys, [*edit, "--timing", json.dumps(timing)], 0)
    assert send.call_args.args[1:] == ("/routines/edit/preview", {**base, "timing": timing})
    invoke(capsys, [*edit, "--job-type", "raid", "--algorithm-name", "null",
                    "--algorithm-params", "{}", "--desired-enabled", "false"], 0)
    assert send.call_args.args[2] == {
        **base, "job_type": "raid", "algorithm_name": None, "algorithm_params": {}, "desired_enabled": False,
    }
    for flags in (["--algorithm-name", "Null"], ["--timing", "[]"], ["--desired-enabled", "False"],
                  ["--timing", '{"kind":"weekly","kind":"daily"}'], ["--algorithm-params", '{"x":NaN}']):
        invoke(capsys, [*edit, *flags], 2)
    assert send.call_count == 3


@pytest.mark.parametrize("command,field,path", [
    ("snapshot delete", "snapshot_ref", "/snapshots/delete/preview"),
    ("snapshot restore", "snapshot_ref", "/snapshots/restore/preview"),
    ("playlist undo", "playlist_ref", "/playlists/undo/preview"),
    ("pin clear", "playlist_ref", "/pins/clear/preview"),
])
def test_saved_targets_remain_in_the_same_credential_generation(send, capsys, command, field, path):
    ref = "-" + REF
    send.return_value = REVIEW
    invoke(capsys, [*command.split(), "--" + field.replace("_", "-"), ref, "--expected-revision", REVISION], 0)
    assert not profiles.select.call_args.kwargs["preview"]
    assert send.call_args.args[1:] == (path, {field: ref, "expected_revision": REVISION})


def test_graph_lookup_and_history_selectors(send, capsys):
    send.return_value = {"items": []}
    invoke(capsys, ["graph", "get", "--routine-ref", REF], 0)
    assert send.call_args.args[1:] == ("/graphs/get", {"routine_ref": REF})
    invoke(capsys, ["graph", "get", "--routine-ref", REF, "--graph-ref", REF], 2)
    invoke(capsys, ["graph", "history", "--graph-ref", REF, "--limit", "1", "--cursor", REF], 0)
    assert send.call_args.args[1:] == ("/graphs/history", {"graph_ref": REF, "limit": 1, "cursor": REF})
    assert send.call_count == 2


def test_new_operations_keep_references_json_types_and_review_endpoints(send, capsys):
    send.return_value = REVIEW
    cases = {
        "workspace pause": ("/workspace/pause/preview", {"paused": False, "expected_revision": REVISION}),
        "hold keep": ("/holds/keep/preview", {"playlist_ref": REF, "expected_revision": REVISION}),
        "operation restore": ("/operations/restore/preview", {"run_ref": REF}),
        "playlist visibility": ("/playlists/visibility/preview", {"playlist_ref": REF, "public": False}),
        "playlist shuffle": ("/playlists/shuffle/preview", {
            "playlist_ref": REF, "algorithm_name": "BasicShuffle", "algorithm_params": {"keep_first": 0},
        }),
        "setup save": ("/setup/save/preview", {
            "playlist_ref": REF, "expected_revision": REVISION,
            "changes": [{"op": "set_drip", "drip_enabled": False, "drip_count": 2}],
            "section_digests": dict.fromkeys(("archive", "collection", "routines", "sources"), REVISION),
        }),
    }
    for command, (path, request) in cases.items():
        args = command.split()
        for key, value in request.items():
            args.extend(["--" + key.replace("_", "-"), value if isinstance(value, str) else json.dumps(value)])
        invoke(capsys, args, 0)
        assert send.call_args.args[1:] == (path, request)


def test_starter_offers_are_discovered_and_visited_under_one_credential(send, capsys):
    send.return_value = {"status": "eligible"}
    invoke(capsys, ["starter", "get", "--surface", "library"], 0)
    assert profiles.select.call_args.kwargs["preview"]
    visit = "-" + "v" * 53
    invoke(capsys, ["starter", "visit", "--visit-ref", visit, "--surface", "library"], 0)
    assert not profiles.select.call_args.kwargs["preview"]
    assert send.call_args.args[1:] == ("/starter/visit", {"visit_ref": visit, "surface": "library"})


def test_private_restore_handoff_keeps_the_run_and_never_reports_execution(send, capsys):
    result = {"status": "owner_review_required", "run_ref": RUN,
              "web_url": f"https://raccoon.fm/activity/runs/{RUN}", "reason": "private_metadata_or_large_scope"}
    send.return_value = result
    args = ["operation", "restore", "--run-ref", RUN]
    reply, stderr = invoke(capsys, args, 4)
    assert reply["data"] == result and not stderr
    assert main.main(args) == 4
    human = capsys.readouterr().out
    assert "Review this restore privately" in human and "No restore was queued" in human
    assert result["web_url"] in human
    assert [call.args[1] for call in send.call_args_list] == ["/operations/restore/preview"] * 2


def test_one_minute_polling_leaves_room_for_discovery_and_confirmation(send, capsys, monkeypatch):
    elapsed = 0

    def advance(delay):
        nonlocal elapsed
        elapsed += delay

    monkeypatch.setattr(main.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(main.time, "sleep", advance)
    send.return_value = {"run_ref": RUN, "state": "running", "retry_after_s": 1}
    reply, _ = invoke(capsys, [*STATUS, "--wait", "--timeout-s", "60"], 6)
    assert reply["data"]["run_ref"] == RUN and 0 < elapsed <= 60
    assert send.call_count <= 30


def test_status_shows_step_outcomes_without_inventing_counts(send, capsys):
    send.return_value = {
        "run_ref": RUN, "state": "succeeded", "effect": "target_verified",
        "routine_detail": {"execution_record": "complete", "steps": [{
            "step": "shuffle", "status": "complete", "counts": [{"name": "tracks_reordered", "value": 2}],
            "resources": [{"kind": "target", "status": "complete", "affected_count": 2}],
            "bookkeeping": [{"kind": "execution_record", "status": "complete", "affected_count": None}],
        }]},
    }
    assert main.main(STATUS) == 0
    text = capsys.readouterr().out
    assert "1. shuffle  complete" in text and "tracks reordered  2" in text
    assert "target  complete  (2 affected)" in text and "execution record  complete" in text
    assert "unknown affected" not in text
    assert invoke(capsys, STATUS, 0)[0]["data"] == send.return_value


def test_draft_edits_file_only_changes_presentation(tmp_path):
    from raccoon_cli.arguments import Problem, manifest, parse

    operations = manifest()
    path = tmp_path / "edits.json"
    changes = '[{"op":"move","position":3,"to":1}]'
    path.write_text(changes)
    args = ["draft", "stage", "--playlist-ref", "X" * 80, "--expected-revision", "a" * 64]
    inline = parse([*args, "--edits", changes], operations)[1]
    assert parse([*args, "--edits-file", str(path)], operations)[1] == inline
    for text in ("[]", '[{"op":"remove","op":"move"}]', " " * 8193):
        path.write_text(text)
        extra = ["--edits", changes] if text == "[]" else []
        with pytest.raises(Problem):
            parse([*args, "--edits-file", str(path), *extra], operations)


@pytest.mark.parametrize("command,flag", [
    (["workshop", "commit"], "--draft-ref"),
    (["cleanup", "retry"], "--task-ref"),
    (["session", "delete"], "--session-ref"),
])
def test_generation_bound_preview_keeps_the_current_valid_grant(send, capsys, monkeypatch, command, flag):
    select = Mock(return_value=("home", PROFILE, "local-test"))
    monkeypatch.setattr(profiles, "select", select)
    send.return_value = REVIEW
    invoke(capsys, [*command, flag, REF, "--expected-revision", REVISION], 0)
    select.assert_called_once_with(None, preview=False)


def test_stage_preflights_complete_compact_body_before_profile_access(send, capsys, tmp_path):
    # The file alone fits. The complete body needs room for the reference, revision and field names.
    prefix = ["draft", "stage", "--playlist-ref", "P" * 78, "--expected-revision", REVISION]
    edit = {"op": "add", "catalog": {"query": "a song selection", "limit": 2},
            "occurrence_refs": ["q" * 32, "r" * 32]}
    path = tmp_path / "edits.json"
    path.write_text(json.dumps([edit] * 50, separators=(",", ":")))
    send.return_value = {"track_count": 100}
    invoke(capsys, [*prefix, "--edits-file", str(path)], 0)
    body = send.call_args.args[2]
    assert len(json.dumps(body).encode()) == 8298
    assert len(path.read_bytes()) == 7601

    edit["catalog"]["query"] += "é" * 4
    extra = json.dumps([edit] * 50, ensure_ascii=False, separators=(",", ":"))
    assert len(extra.encode()) < 8192
    path.write_text(extra)
    for flag, value in [("--edits-file", str(path)), ("--edits", extra)]:
        reply, _ = invoke(capsys, [*prefix, flag, value], 2)
        assert reply["error"]["code"] == "invalid_input"
        assert "8192" in reply["error"]["next_action"]
    path.write_bytes(b" " * 24575 + b"[]")
    reply, _ = invoke(capsys, [*prefix, "--edits-file", str(path)], 2)
    assert reply["error"]["code"] == "invalid_input"
    assert "24576" in reply["error"]["next_action"]
    assert send.call_count == profiles.select.call_count == 1


def test_non_ascii_owner_requests_send_compact_utf8(monkeypatch):
    factory = Mock()
    response = factory.return_value.getresponse.return_value
    response.read.return_value = b"{}"
    response.headers.get_content_type.return_value = "application/json"
    monkeypatch.setattr(client.http.client, "HTTPSConnection", factory)
    client.post("/test", {"title": "🎧 café", "limit": 1}, token="local-test")
    assert factory.return_value.request.call_args.args[2] == '{"title":"🎧 café","limit":1}'.encode()


def test_saved_routine_can_refresh_until_review_is_issued(send, capsys):
    send.return_value = REVIEW
    invoke(capsys, ["routine", "run", "--routine-ref", REF, "--expected-revision", REVISION], 0)
    assert profiles.select.call_args.kwargs["preview"]
    send.return_value = ACCEPTED
    invoke(capsys, APPLY, 6)
    assert not profiles.select.call_args.kwargs["preview"]


def test_acceptance_cannot_override_pending_and_wait_fetches_separate_proof(send, capsys, monkeypatch):
    done = {"run_ref": RUN, "state": "succeeded", "effect": "target_verified"}
    pending = {**ACCEPTED, **done}
    monkeypatch.setattr(main.time, "sleep", Mock())
    send.side_effect = [pending, pending, done]
    invoke(capsys, APPLY, 6)
    invoke(capsys, [*APPLY, "--wait"], 0)
    assert send.call_args.args[1] == "/operations/get"


@pytest.mark.parametrize("receipt", [{"status": "cancelled"}, {**ACCEPTED, "run_ref": "bad"}])
def test_confirm_refuses_wrong_receipt(send, capsys, monkeypatch, receipt):
    terminal(monkeypatch, "yes\n")
    send.side_effect = [REVIEW, receipt]
    invoke(capsys, APPLY, 8)


def test_cancel_cannot_claim_saved_or_accepted_result(send, capsys):
    send.return_value = {"status": "applied"}
    invoke(capsys, ["preview", "cancel", "--preview-ref", PREVIEW], 8)


def test_expired_review_preserves_recovery_context(send, capsys):
    send.side_effect = Problem("review_expired", 4)
    reply, _ = invoke(capsys, APPLY, 4)
    assert reply["error"]["preview_ref"] == PREVIEW
    assert "Activity" in reply["error"]["next_action"]
