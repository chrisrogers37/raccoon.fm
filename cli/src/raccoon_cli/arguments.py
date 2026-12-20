"""Bindings for the generated owner schemas. Omitted flags stay absent on the wire."""

import argparse
import json
import re
from importlib.resources import files

from .client import Problem, encode_arguments

LOCAL = {
    "auth login": "Sign in through your browser for read access to a workspace.",
    "auth status": "Show this session's permissions, expiry and Settings link.",
    "auth logout": "Revoke this CLI session and clear local access.",
    "auth forget": "Remove local access only. The CLI session may remain active.",
    "workspace list": "List local workspace aliases.",
    "workspace use": "Save --workspace as the default.",
}


def manifest():
    return json.loads(files("raccoon_cli").joinpath("operations.json").read_text(encoding="utf-8"))


class Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, argument_default=argparse.SUPPRESS, **kwargs)

    def error(self, message):
        # argparse can echo the entire input, including an incorrectly supplied credential.
        raise Problem("invalid_invocation", 2, next_action=f"{self.prog} --help")


def _integer(text):
    if not re.fullmatch(r"-?(0|[1-9][0-9]*)", text):
        raise ValueError
    return int(text)


def _object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _type(schema):
    if "type" in schema:
        return schema["type"]
    kinds = {entry.get("type") for entry in schema.get("oneOf", []) + schema.get("anyOf", [])}
    return next(iter(kinds)) if len(kinds) == 1 else None


def _choices(schema):
    if "enum" in schema:
        return schema["enum"]
    choices = []
    for branch in schema.get("anyOf", []):
        if "enum" in branch:
            choices.extend(branch["enum"])
        elif "const" in branch:
            choices.append(branch["const"])
        elif branch.get("type") == "null":
            choices.append(None)
        else:
            return None
    return choices or None


def _value(schema, text):
    kind = _type(schema)
    if text == "null" and any(branch.get("type") == "null" for branch in schema.get("anyOf", [])):
        return None
    if kind == "boolean":
        if text not in ("true", "false"):
            raise ValueError
        return text == "true"
    if kind == "integer":
        value = _integer(text)
        if (value < schema.get("minimum", value) or value > schema.get("maximum", value)
                or value <= schema.get("exclusiveMinimum", value - 1)
                or value >= schema.get("exclusiveMaximum", value + 1)):
            raise ValueError
        return value
    if kind in ("object", "array", "number") or "$ref" in schema:
        try:
            value = json.loads(text, object_pairs_hook=_object)
            json.dumps(value, allow_nan=False)
        except RecursionError:
            raise ValueError from None
        if kind in ("object", "array") and not isinstance(value, dict if kind == "object" else list):
            raise ValueError
        if kind == "number" and type(value) not in (float, int):
            raise ValueError
        return value
    if len(text) < schema.get("minLength", 0) or len(text) > schema.get("maxLength", len(text)):
        raise ValueError
    if "pattern" in schema and not re.fullmatch(schema["pattern"], text):
        raise ValueError
    return text


def _json_file(schema, path, limit):
    try:
        with open(path, "rb") as source:
            data = source.read(limit + 1)
    except OSError:
        raise ValueError from None
    if len(data) > limit:
        raise Problem("invalid_input", 2, next_action=f"Reduce the edits file to {limit} bytes or fewer.")
    return _value(schema, data.decode("utf-8"))


def _opaque_values(argv, operations):
    """Attach dash-prefixed opaque values so argparse cannot read them as new flags."""
    flags = {"--" + key.replace("_", "-") for spec in operations.values()
             for key in spec["input"].get("properties", {}) if key.endswith("_ref") or key == "cursor"}
    result = []
    for arg in argv:
        if result and result[-1] in flags and re.fullmatch(r"-[A-Za-z0-9_-]{20,}", arg):
            result[-1] += "=" + arg
        else:
            result.append(arg)
    return result


def parse(argv, operations):
    seen = set()

    class Once(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            if self.dest in seen:
                parser.error("duplicate flag")
            seen.add(self.dest)
            setattr(namespace, self.dest, values)

    def common(parser):
        parser.add_argument("--workspace", action=Once, help="Local workspace alias")
        parser.add_argument("--json", action="store_true", help="Print one JSON result")
        parser.add_argument("--no-color", action="store_true", help="Use plain text")

    parser = Parser(prog="raccoon", description="Work with your hosted raccoon.fm workspace.")
    common(parser)
    subcommands = {"": parser.add_subparsers(required=True)}
    for command in [*LOCAL, *operations]:
        prefix = ""
        words = command.split()
        spec = operations.get(command, {})
        description = LOCAL.get(command) or spec.get("description")
        if spec.get("path", "").endswith("/preview"):
            description = "Preview only. " + (description or "Review the result before using raccoon preview apply.")
        elif command == "preview apply":
            description = "Reload an exact preview, then confirm interactively in your terminal."
        for i, word in enumerate(words):
            path = f"{prefix} {word}".strip()
            if path not in subcommands:
                help_text = description if i == len(words) - 1 else None
                summary = help_text.replace("%", "%%") if help_text else None
                sub = subcommands[prefix].add_parser(word, help=summary, description=help_text)
                common(sub)
                if i < len(words) - 1:
                    subcommands[path] = sub.add_subparsers(required=True)
            prefix = path
        sub.set_defaults(command=command, _command_parser=sub)
        if command in ("preview apply", "operation get"):
            sub.add_argument("--wait", action="store_true", help="Wait for this run's verified outcome")
            sub.add_argument("--timeout-s", type=_integer, action=Once, help="Wait deadline in seconds (default 60)")
        schema = spec.get("input", {})
        for field, prop in schema.get("properties", {}).items():
            if field == "confirmed":
                continue
            help_text = prop.get("description", "")
            if _type(prop) in ("object", "array"):
                help_text = f"JSON {_type(prop)}. {help_text}"
            elif _type(prop) == "boolean":
                help_text = f"true or false. {help_text}"
            if prop.get("default") is not None:
                help_text += f" Server default {json.dumps(prop['default'])}."
            choices = _choices(prop)
            metavar = None
            if choices and None in choices:
                metavar = "{" + ",".join("null" if c is None else c or '""' for c in choices) + "}"
            required = field in schema.get("required", [])
            flags = sub
            if field == "edits":
                flags = sub.add_mutually_exclusive_group(required=required)
                # Allow formatting in a local file. The full compact request is checked below.
                budget = spec["max_input_bytes"]
                # UTF-16 escape pairs may occupy 12 ASCII bytes for four UTF-8 bytes.
                file_limit = 3 * budget
                flags.add_argument(
                    "--edits-file", dest=field, action=Once, metavar="PATH",
                    type=lambda path, rule=prop, limit=file_limit: _json_file(rule, path, limit),
                    help=f"Read ordered edits from a UTF-8 JSON file up to {file_limit} bytes. "
                         f"The complete compact request must fit in {budget} bytes.",
                )
                required = False
            flags.add_argument(
                "--" + field.replace("_", "-"), dest=field, action=Once, choices=choices, metavar=metavar,
                required=required, type=lambda text, rule=prop: _value(rule, text),
                help=help_text.replace("%", "%%"),
            )
    # argparse reports leftover flags on the root parser. Reject them on the
    # selected command so the help hint shows the flags the user can supply.
    namespace, extra = parser.parse_known_args(_opaque_values(argv, operations))
    options = vars(namespace)
    selected = options.pop("_command_parser")
    if extra:
        selected.error("unrecognized arguments")
    if options["command"] == "workspace use" and "workspace" not in options:
        selected.error("workspace required")
    if "timeout_s" in options and (not options.get("wait") or not 0 < options["timeout_s"] <= 2**31 - 1):
        selected.error("invalid wait deadline")
    spec = operations.get(options["command"], {})
    schema = spec.get("input", {})
    arguments = {k: options[k] for k in schema.get("properties", {}) if k in options}
    branches = schema.get("oneOf", [])
    if branches and all(set(branch) == {"required"} for branch in branches):
        if sum(set(branch["required"]) <= arguments.keys() for branch in branches) != 1:
            selected.error("select exactly one")
    if spec:
        # Confirmation is added only after an interactive review. Reserve its bytes up front.
        payload = {**arguments, "confirmed": True} if options["command"] == "preview apply" else arguments
        limit = spec["max_input_bytes"]
        if len(encode_arguments(payload)) > limit:
            raise Problem("invalid_input", 2, next_action=f"Reduce the request to {limit} UTF-8 bytes or fewer.")
    return options, arguments
