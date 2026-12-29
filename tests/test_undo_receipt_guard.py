"""The guard that every Undo receipt can be found again (tests/undo_receipt_guard.py)."""

import pytest

from raccoon.models.db import db
from raccoon.services.operations.repository import OperationRepository
from tests.workspaces import make_workspace

RECEIPT = {"history": {"scope": "a" * 32}}


@pytest.mark.parametrize(("payload", "journal", "forgot"), [
    (RECEIPT, RECEIPT, []),
    ({}, {"progress": {}}, []),
    ({}, RECEIPT, ["new_kind"]),
    ({"history": {"scope": "b" * 32}}, RECEIPT, ["new_kind"]),
], ids=["named", "no receipt", "forgotten", "another scope"])
def test_an_operation_must_name_the_scope_of_its_receipt(db_app, undo_receipt_guard, payload, journal, forgot):
    with db_app.app_context():
        workspace = make_workspace()
        db.session.commit()
        repository = OperationRepository()
        operation = repository.enqueue(kind="new_kind", workspace_id=workspace.id, targets=["target"], payload=payload)
        lease = repository.claim(operation_id=operation.id)
        repository.checkpoint(lease, {"version": 1, **journal})
        repository.finish(lease, "succeeded")
    assert undo_receipt_guard == forgot
    undo_receipt_guard.clear()
