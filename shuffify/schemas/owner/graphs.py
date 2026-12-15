"""Approved dependency graphs and per-slot outcomes. No commands or provider metadata."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field, model_validator

from shuffify.schemas.owner.routines import Cursor, PublicModel, Ref, Revision


class GraphGet(PublicModel):
    routine_ref: Ref = None
    graph_ref: Ref = None
    model_config = ConfigDict(json_schema_extra={"oneOf": [{"required": ["routine_ref"]}, {"required": ["graph_ref"]}]})

    @model_validator(mode="after")
    def one_selector(self):
        if len(self.model_fields_set) != 1:
            raise ValueError("Choose a saved routine or graph.")
        return self


class Member(PublicModel):
    node_id: int
    depends_on: list[int]
    routine_ref: Ref | None
    actions: list[Literal["collect", "add", "shuffle"]]
    anchor: bool


class Graph(PublicModel):
    graph_ref: Ref
    revision: Revision
    approved_at: str
    members: list[Member]
    blocked_reason: str | None
    manual_scope: Literal["anchor_only"]


class GraphHistory(PublicModel):
    graph_ref: Ref
    limit: Annotated[int, Field(ge=1, le=10)] = 5
    cursor: Cursor = None


class NodeResult(PublicModel):
    node_id: int
    state: Literal["waiting", "admitted", "succeeded", "failed", "blocked", "unknown"]
    reason: str | None
    run_ref: Ref | None


class Slot(PublicModel):
    scheduled_for: str
    state: Literal["running", "succeeded", "blocked", "unknown"]
    nodes: list[NodeResult]


class GraphPage(PublicModel):
    items: list[Slot]
    next_cursor: Cursor | None
