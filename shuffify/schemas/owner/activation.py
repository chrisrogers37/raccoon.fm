"""Recover one activation by the reference of its confirmed preview."""

from typing import Literal

from shuffify.schemas.owner.routines import PublicModel, Ref


class ActivationLookup(PublicModel):
    preview_ref: Ref


class ActivationResult(PublicModel):
    status: Literal["accepted_current", "accepted_deleted", "accepted_graph", "accepted", "unresolved"]
    accepted_at: str | None = None
    routine_ref: Ref | None = None
    graph_ref: Ref | None = None


def registrations(operation):
    return (
        operation("routine receipt", "/routines/receipt", "get_activation_receipt", "activation", ActivationLookup,
                  "Look up a confirmed activation from this connection by preview_ref for seven days. "
                  "An unresolved result does not mean the routine was not saved. Never repeat a create to check.",
                  ActivationResult),
    )
