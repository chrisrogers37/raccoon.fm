"""Plain text for people. JSON mode keeps the public envelope unchanged."""

import json


def _text(value):
    if value is None:
        return "unknown"
    if isinstance(value, str):
        return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in value)
    return json.dumps(value, ensure_ascii=True)


def _rows(value):
    if isinstance(value, list):
        yield from (row for row in value if isinstance(row, dict))


def _steps(detail):
    yield f"Execution record  {_text(detail.get('execution_record'))}"
    for number, step in enumerate(_rows(detail.get("steps")), 1):
        yield f"  {number}. {_text(step.get('step'))}  {_text(step.get('status'))}"
        for count in _rows(step.get("counts")):
            yield f"     {_text(count.get('name')).replace('_', ' ')}  {_text(count.get('value'))}"
        for group in ("resources", "bookkeeping"):
            for fact in _rows(step.get(group)):
                value = fact.get("affected_count")
                suffix = "" if value is None else f"  ({_text(value)} affected)"
                yield f"     {_text(fact.get('kind')).replace('_', ' ')}  {_text(fact.get('status'))}{suffix}"


def readable(data):
    lines = []
    for key, value in data.items():
        if key == "items" and isinstance(value, list):
            lines.extend(readable(row) + "\n" for row in value)
            if not value:
                lines.append("No matching entries.")
        elif key == "manual_routine_failures" and value == "activity_only":
            lines.append("Run now failures appear in Activity only.")
        elif key == "scheduled_routine_alerts" and value == "per_type":
            lines.append("Scheduled routine alerts follow your email choices by type.")
        elif key == "types" and "delivery" in data and isinstance(value, list):
            for option in _rows(value):
                label = _text(option.get("label", option.get("value")))
                state = "on" if option.get("enabled") else "off"
                lines.append(f"  {state:3}  {label}  ({_text(option.get('value'))})")
        elif key == "rollback_scope":
            if value == "track_order_only":
                lines.append("Rollback covers the track order only. Spotify may have reset Date Added.")
        elif key == "order_method":
            label = {"move": "Move tracks in place", "no_change": "Already in order",
                     "replace": "Rebuild and reorder in batches"}.get(value, _text(value))
            lines.append(f"Method  {label}")
        elif key == "date_warning":
            if value:
                lines.append(f"Warning  {_text(value)}")
        elif key == "move_count" and value is None:
            continue
        elif key == "move_count" and type(value) is int:
            lines.append(f"Planned range moves  {value}")
        elif key == "takes_minutes":
            if value:
                lines.append("This can take a few minutes.")
        elif key == "effect" and value == "inbox_verified":
            lines.append("Verified in the Inbox. The playlist was unchanged.")
        elif key == "routine_detail":
            if isinstance(value, dict):
                lines.extend(_steps(value))
        elif key == "timing" and isinstance(value, dict):
            when = " ".join(_text(value[k]) for k in ("kind", "weekday", "time", "interval", "expression", "timezone")
                            if value.get(k) is not None)
            lines.append(f"Schedule  {when}")
        elif key == "status" and value == "owner_review_required":
            if data.get("run_ref") and data.get("reason") in (
                "private_metadata", "large_scope", "private_metadata_or_large_scope",
            ):
                lines.append("Review this restore privately in raccoon.fm. No restore was queued.")
            else:
                lines.append("Continue privately in raccoon.fm. This request made no change.")
        elif key == "changes_schedule" and value is False:
            lines.append("One manual run. The saved schedule stays unchanged.")
        elif key == "next_cursor" and value is None:
            continue
        else:
            lines.append(f"{_text(key).replace('_', ' ').capitalize()}  {_text(value)}")
    return "\n".join(lines).rstrip()


def display(envelope, machine):
    if machine:
        print(json.dumps(envelope, ensure_ascii=True, separators=(",", ":"), allow_nan=False))
    elif envelope["ok"]:
        print(readable(envelope["data"]))
    else:
        import sys

        print(readable(envelope["error"]), file=sys.stderr)
