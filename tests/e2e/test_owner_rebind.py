"""Rebinding a restored definition must never resume its timer."""

import pytest

from tests.e2e.owner_clients import SURFACES
from tests.e2e.test_agent_writes import TARGET
from tests.e2e.test_live_operation_outcomes import _registration
from tests.e2e.test_owner_schedules import activate, selected
from tests.e2e.test_restored_routines import restore_workspace


@pytest.fixture
def alice(fake):
    returning, _ = restore_workspace(fake, TARGET)
    returning.ok("post", "/account/pause", json={"paused": False})
    return returning


@SURFACES
def test_rebind(alice, fake, owner, surface, record_property):
    before = fake.uris(TARGET)
    row, = alice.ok("get", "/routines")["routines"]
    assert not row["schedule"]["target_playlist_id"] and not row["schedule"]["is_enabled"]
    sid = row["schedule_id"]
    if surface == "web":
        rebound, _ = activate(alice, {}, rebind_target=True, schedule_id=sid,
                              expected_revision=row["schedule_revision"])
        assert rebound == sid
    else:
        review = owner("routine edit", **selected(owner, sid), playlist_ref=owner.playlist(TARGET))
        assert review["rebind_target"] and not review["desired_enabled"]
        assert owner.apply(review)["schedule_id"] == sid
    current, = alice.ok("get", "/routines")["routines"]
    assert current["schedule_id"] == sid and current["schedule_revision"] != row["schedule_revision"]
    assert current["schedule"]["target_playlist_id"] == TARGET and not current["schedule"]["is_enabled"]
    assert _registration(sid) is None and fake.uris(TARGET) == before
    record_property("owner.R12", "verified_result")
