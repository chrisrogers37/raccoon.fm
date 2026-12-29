"""Every Undo receipt can be found again: a pytest plugin, registered by tests/conftest.py.

HistoryStore looks for the receipts of a scope in the operations whose payload names that scope, and opens no other
journal. A kind of operation that wrote a receipt without it would lose the person's Undo without an error. The guard
looks at each operation that a test finishes, whatever its kind, and the test fails at teardown even if the code under
test swallowed the error.
"""

import pytest


def names_its_scope(operation) -> bool:
    """Whether the payload names the scope of the receipt in the journal, if there is one."""
    receipt = operation.journal.get("history") if isinstance(operation.journal, dict) else None
    if receipt is None:
        return True
    binding = operation.payload.get("history") if isinstance(operation.payload, dict) else None
    return isinstance(binding, dict) and binding.get("scope") == receipt["scope"]


@pytest.fixture(autouse=True)
def undo_receipt_guard(monkeypatch):
    """Yields the kinds that forgot the scope, for the guard's own test."""
    from raccoon.services.operations.repository import OperationRepository

    forgot, finish = [], OperationRepository.finish

    def checked(self, *args, **kwargs):
        operation = finish(self, *args, **kwargs)
        if not names_its_scope(operation):
            forgot.append(operation.kind)
        return operation

    monkeypatch.setattr(OperationRepository, "finish", checked)
    yield forgot
    assert forgot == [], f"these operations wrote an Undo receipt that their payload does not name: {forgot}"
