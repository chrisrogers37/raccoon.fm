"""A Collect that could not read every source names those sources in the run's details. The run stays what it was."""

from copy import deepcopy

import pytest

from raccoon.models.db import UpstreamSource, db
from raccoon.services.execution_result_service import serialize_execution_detail
from raccoon.services.operations.commands.routine_facts import proves_playlist_write
from raccoon.services.routine_graph_runtime import _verified
from raccoon.services.source_resolver.base import ResolveResult
from tests.mutable_spotify import uri
from tests.services.operations.test_routine_commands import routine as routine


def run(routine, monkeypatch, kind, *unread, found=()):
    """Run a routine whose resolver cannot read the sources whose playlist or search is in ``unread``."""
    def resolve(self, source, api=None):
        if (source.source_playlist_id or source.search_query) in unread:
            return ResolveResult(list(found), "fixture", False, partial=bool(found), error_message="private detail")
        return ResolveResult([uri(6)], "fixture", True)

    monkeypatch.setattr("raccoon.services.operations.executors.raid.SourceResolver.resolve", resolve)
    row, _ = routine.enqueue(kind)
    return routine.run(row)


def steps_of(done):
    detail = serialize_execution_detail(done.result_json)
    assert detail["detail_status"] == "available"
    return detail["steps"]


@pytest.mark.parametrize("found", [(), (uri(5),)], ids=["nothing read", "partly read"])
@pytest.mark.parametrize("kind", ["raid", "raid_and_shuffle", "raid_and_drip"])
def test_a_collect_names_the_source_it_could_not_read(routine, monkeypatch, kind, found):
    done = run(routine, monkeypatch, kind, "source", found=found)
    collect, *later = steps_of(done)
    assert (collect["step"], collect["status"], collect["unread_sources"]) == ("raid", "partial", ["Source"])
    # What a run with an unread source is stays as it was: failed, and its later steps do not start.
    assert (done.state, done.journal["result"]["error_code"]) == ("failed", "source_resolution_failed")
    assert all(step["status"] == "not_started" and "unread_sources" not in step for step in later)
    assert "private detail" not in str([done.journal, done.result_json])


def test_only_unread_sources_are_named_as_the_workshop_names_them(routine, monkeypatch):
    source = {"workspace_id": routine.workspace.id, "target_playlist_id": "target"}
    db.session.add_all([
        UpstreamSource(**source, source_type="external", source_playlist_id="unnamed"),
        UpstreamSource(**source, source_type="search_query", search_query="ambient"),
        UpstreamSource(**source, source_type="search_query", search_query="rock", source_name="Rock finds"),
    ])
    db.session.commit()
    done = run(routine, monkeypatch, "raid", "unnamed", "ambient", "rock")
    assert steps_of(done)[0]["unread_sources"] == ["unnamed", "ambient", "Rock finds"]


def test_the_names_of_unread_sources_decide_nothing_about_a_run(routine, monkeypatch):
    done = run(routine, monkeypatch, "raid_and_shuffle")
    assert done.state == "succeeded" and all("unread_sources" not in step for step in steps_of(done))
    # Even on a proven run the field would change neither the proof nor what linked routines wait for.
    result, stored = deepcopy(done.journal["result"]), deepcopy(done.result_json)
    for detail in (result["result_detail"], stored):
        detail["steps"][0]["unread_sources"] = ["Source"]
    assert serialize_execution_detail(stored)["steps"][0]["unread_sources"] == ["Source"]
    assert proves_playlist_write(done.id, result, done.journal)
    done.result_json = stored
    assert _verified(done)
