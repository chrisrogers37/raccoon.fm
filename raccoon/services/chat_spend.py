"""Caps on what the raccoon's conversations cost in a month.

A call is booked at the most it can cost before it is sent, and corrected to its real cost afterwards. One whose
answer never came keeps its full amount. So the caps also cover calls still under way, and a restart forgets none.
"""

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from raccoon.models.chat_spend import ChatSpend
from raccoon.models.db import db
from raccoon.services.credential_refresher import bound_lock_wait

_LOCK = 0x43686174


class CapReached(Exception):
    """The call could pass a cap: everybody's for the ``month`` or this ``person``'s."""

    def __init__(self, scope):
        super().__init__(scope)
        self.scope = scope


@dataclass(frozen=True)
class Booking:
    row_id: int
    micros: int


def _lock(storage):
    """Book and correct one after the other, across all processes."""
    bound_lock_wait(storage)
    if storage.get_bind().dialect.name == "postgresql":
        storage.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK})


def book(workspace_id, micros, *, month_cap, person_cap, now=None):
    """Reserve ``micros`` millionths of a dollar for one call, or raise ``CapReached`` and reserve nothing."""
    if type(micros) is not int or micros <= 0:
        raise ValueError("A booking needs a whole positive amount")
    month = (now or datetime.now(timezone.utc)).date().replace(day=1)
    with Session(db.engine) as storage, storage.begin():
        _lock(storage)
        everybody = storage.scalar(select(func.sum(ChatSpend.micros)).where(ChatSpend.month == month)) or 0
        row = storage.scalar(select(ChatSpend).where(
            ChatSpend.month == month, ChatSpend.workspace_id == workspace_id,
        )) or ChatSpend(month=month, workspace_id=workspace_id, micros=0)
        if everybody + micros > month_cap:
            raise CapReached("month")
        if row.micros + micros > person_cap:
            raise CapReached("person")
        row.micros += micros
        storage.add(row)
        storage.flush()
        return Booking(row.id, micros)


def settle(booking, micros):
    """Correct a booked call to what it really cost. Once for each booking."""
    if type(micros) is not int or micros < 0:
        raise ValueError("A cost is a whole amount, or nothing")
    with Session(db.engine) as storage, storage.begin():
        _lock(storage)
        storage.execute(update(ChatSpend).where(ChatSpend.id == booking.row_id).values(
            micros=ChatSpend.micros - booking.micros + micros,
        ))
