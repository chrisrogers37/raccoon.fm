"""Compare only the reviewed playlist with this workspace's last recorded write."""

from dataclasses import dataclass

from .journal import DurableJournal
from .planner import TRACK_ADDED_AT, state_hash


@dataclass(frozen=True)
class RecordedOrder:
    """Private comparison input. Only the three categorical results leave the server."""

    track_uris: tuple[str, ...]
    snapshot_id: str | None
    verified: bool
    prior_snapshots: frozenset[str]
    added_at: tuple[str | None, ...] | None

    def compare(self, snapshot_id, current):
        matches = None
        if current is not None:
            matches = self.track_uris == current.track_uris
            if matches and self.added_at is not None:
                dates = tuple(current.track_added_at)
                if (len(dates) != len(self.added_at) or not all(self.added_at)
                        or not all(isinstance(stamp, str) and stamp for stamp in dates)):
                    matches = None
                else:
                    matches = self.added_at == dates
        return {
            "history": "verified" if self.verified else "acknowledged",
            "version_matches": None if not self.snapshot_id else self.snapshot_id == snapshot_id,
            "order_matches": matches,
        }


def recorded_order(document, playlist_id):
    """An incomplete or rolled-back plan cannot establish the expected order."""
    if not isinstance(document, dict) or document.get("phase") != "forward" or document.get("compensation"):
        return None
    plans = document.get("plans")
    if not isinstance(plans, list) or not all(isinstance(plan, dict) for plan in plans):
        return None
    for index in reversed(range(len(plans))):
        plan = plans[index]
        if plan.get("resource") != playlist_id:
            continue
        return _order_for_plan(document, index)
    return None


def _order_for_plan(document, index):
    plan = document["plans"][index]
    batches, desired = plan.get("batches"), plan.get("desired")
    if plan.get("kind") not in ("add", "remove", "replace", "move") or not isinstance(desired, dict):
        return None
    if not isinstance(batches, list) or not batches or any(
        not isinstance(item, dict) or item.get("state") != "acknowledged" for item in batches
    ):
        return None
    tracks = desired.get("track_uris")
    if not isinstance(tracks, list) or not all(isinstance(uri, str) and uri for uri in tracks):
        return None
    last = batches[-1]
    if last.get("after_hash") != state_hash(desired):
        return None
    stamps = desired.get(TRACK_ADDED_AT)
    if plan["kind"] == "move" or stamps is not None:
        if (not isinstance(stamps, list) or len(stamps) != len(tracks)
                or any(stamp is not None and not isinstance(stamp, str) for stamp in stamps)):
            return None
    snapshot = last.get("snapshot_id")
    return RecordedOrder(
        tuple(tracks), snapshot if isinstance(snapshot, str) else None, _verified(document, index),
        _prior_snapshots(document, plan["resource"], last), None if stamps is None else tuple(stamps),
    )


def _prior_snapshots(document, playlist_id, last):
    """Older revisions can still surface during read lag. No need to replay the track lists."""
    resources = document.get("resources")
    base = resources.get(playlist_id) if isinstance(resources, dict) else None
    snapshots = [base.get("snapshot_id")] if isinstance(base, dict) else []
    for plan in document["plans"]:
        if plan.get("resource") != playlist_id or not isinstance(plan.get("batches"), list):
            continue
        for batch in plan["batches"]:
            if isinstance(batch, dict):
                snapshots.append(batch.get("snapshot_before"))
                if batch is not last:
                    snapshots.append(batch.get("snapshot_id"))
    return frozenset(value for value in snapshots if isinstance(value, str) and value)


def _verified(document, index):
    """An acceptance or a matching proof covers only the plans in that step."""
    boundaries = document.get("boundaries")
    if not isinstance(boundaries, dict):
        return False
    accepted = boundaries.get("accepted")
    if isinstance(accepted, list):
        for step in accepted:
            if (isinstance(step, dict) and step.get("state") == "accepted"
                    and type(step.get("start")) is int and type(step.get("end")) is int
                    and 0 <= step["start"] <= index < step["end"] <= len(document["plans"])):
                return True
    current = boundaries.get("current")
    if not isinstance(current, dict) or type(current.get("start")) is not int or not 0 <= current["start"] <= index:
        return False
    proof = current.get("verified")
    if not isinstance(proof, dict) or proof.get("end") != len(document["plans"]):
        return False
    try:
        return proof.get("proof") == DurableJournal.step_proof(document, current)
    except KeyError:
        return False
