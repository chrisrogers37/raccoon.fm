"""Read a settled execution's local array table. All production writes still use ordinary JSON."""

from sqlalchemy import JSON, TypeDecorator, type_coerce
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import with_expression

# The explicit marker distinguishes storage v2 from unrelated/unknown worker journal versions.
ARRAY_TABLE = "__raccoon_journal_arrays__"
ARRAY_REF = "__raccoon_journal_array__"
_MAX_ARRAYS = 256
_MAX_ITEMS = 10_000  # One supported playlist per vector.
_MAX_REFS = 4096
_MAX_EXPANDED_ITEMS = 1_000_000
_MAX_EXPANDED_CHARS = 32 * 1024 * 1024
_MAX_DEPTH = 48


class JournalStorageError(SQLAlchemyError):
    """Avoid logging the document, reference, playlist or any other owner data."""

    def __init__(self):
        super().__init__("Unsupported or damaged execution journal storage.")


def _vector(vector):
    # Only immutable scalar items can be shared. A vector cannot contain a reference or a cycle.
    if not isinstance(vector, list) or not 1 <= len(vector) <= _MAX_ITEMS:
        raise JournalStorageError()
    if all(type(index) is int and 0 <= index < _MAX_ITEMS for index in vector):
        return 0, ("sources",)
    if not all(item is None or isinstance(item, str) for item in vector):
        raise JournalStorageError()
    fields = ("track_added_at",) if None in vector else ("track_uris", "track_added_at")
    return sum(len(item) for item in vector if item is not None), fields


def _leaf(path):
    """Only known vector sites can point into the table. Never substitute a parent or a SQL projection."""
    match path:
        case ("resources" | "compensation_resources", str(), "baseline", field) | (
            "plans" | "compensation", int(), "baseline" | "desired", field
        ) | ("boundaries", "accepted", int(), "baselines", str(), "baseline", field) | (
            "boundaries", "accepted", int(), "result", "before" | "after", str(), field
        ) | ("runtime", "steps", str(), field):
            if field in ("track_uris", "track_added_at"):
                return field
        case ("plans" | "compensation", int(), "intent", "track_uris"):
            return "track_uris"
        case ("plans", int(), "intent", "sources") | ("boundaries", "accepted", int(), "result", "lock_sources"):
            return "sources"
    raise JournalStorageError()


def read_journal(value):
    """Decode only the namespaced format. A worker always receives its original v1 structure."""
    if not isinstance(value, dict) or ARRAY_TABLE not in value:
        return value
    table = value[ARRAY_TABLE]
    runtime = value.get("runtime")
    marker = runtime.get("terminal_finalization") if isinstance(runtime, dict) else None
    if (type(value.get("version")) is not int or value["version"] != 2
            or not isinstance(table, list) or not 1 <= len(table) <= _MAX_ARRAYS
            or not isinstance(marker, dict) or marker.get("done") is not True
            or marker.get("state") not in ("succeeded", "rolled_back", "failed")):
        raise JournalStorageError()
    vectors = [_vector(vector) for vector in table]
    uses = [0] * len(table)
    references = items = characters = 0

    def expand(node, path):
        nonlocal references, items, characters
        if len(path) > _MAX_DEPTH:
            raise JournalStorageError()
        if isinstance(node, list):
            return [expand(item, (*path, i)) for i, item in enumerate(node)]
        if not isinstance(node, dict):
            return node
        if ARRAY_TABLE in node:
            raise JournalStorageError()
        if ARRAY_REF not in node:
            return {key: expand(item, (*path, key)) for key, item in node.items()}
        # SQL reads result, history, prepared, local steps and restoration without a full document.
        # Only explicitly private sections may use references, never those fields or their parents.
        index = node[ARRAY_REF]
        if len(node) != 1 or type(index) is not int or not 0 <= index < len(table):
            raise JournalStorageError()
        size, fields = vectors[index]
        if _leaf(path) not in fields:
            raise JournalStorageError()
        references += 1
        items += len(table[index])
        characters += size
        if references > _MAX_REFS or items > _MAX_EXPANDED_ITEMS or characters > _MAX_EXPANDED_CHARS:
            raise JournalStorageError()
        uses[index] += 1
        return table[index].copy()

    document = expand({key: item for key, item in value.items() if key != ARRAY_TABLE}, ())
    if min(uses) < 2:  # No unused or single-use entries in a table of repeated arrays.
        raise JournalStorageError()
    document["version"] = 1
    return document


class _DocumentReader(TypeDecorator):
    impl = JSON
    cache_ok = True

    def process_result_value(self, value, dialect):
        return read_journal(value)


class _JournalJSON(JSON):
    class comparator_factory(JSON.Comparator):
        def __getitem__(self, key):
            # A selected subdocument is ordinary JSON, even if it happens to resemble an envelope.
            return type_coerce(self.expr, JSON())[key]


# Keep the database column JSON on both supported backends. No bind processor or storage migration.
journal_json = _JournalJSON().with_variant(_DocumentReader(), "sqlite", "postgresql")


class _RetentionReader(_DocumentReader):
    cache_ok = True

    def process_result_value(self, value, dialect):
        try:
            return read_journal(value)
        except JournalStorageError:
            # A truthy non-document protects legacy and durable rows. Never bind this sentinel to storage.
            return _UNREADABLE


_UNREADABLE = object()


def retention_reader(column):
    """Let bounded maintenance count an unreadable document as protected and continue the page."""
    return with_expression(column, type_coerce(column, _RetentionReader()))
