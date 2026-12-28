"""
Orchestration service for the Smart Raid Panel.

Composes UpstreamSourceService and SchedulerService into unified
raid source and schedule management operations.
"""

from contextlib import ExitStack, contextmanager

from raccoon.enums import JOB_STEPS, JobType, ScheduleType
from raccoon.models.db import Schedule, Workspace, db
from raccoon.schemas.playlist_setup_requests import DRIP_COUNT_RANGE, RAID_COUNT_RANGE
from raccoon.services.playlist_lock import (
    PlaylistBusyError,
    playlist_configuration_lock,
    playlist_lock,
)
from raccoon.services.routine_graph_closing import unchanged
from raccoon.services.routine_graph_following import SETTINGS, approvals_follow, linked_notes
from raccoon.services.routine_graph_registration import linked_graph, linked_schedules, others_after
from raccoon.services.workspace_control import lock_control


class RaidSyncError(Exception):
    """Error in raid sync operations."""
    pass


@contextmanager
def _source_schedule_mutation(target_playlist_id, *, edits_schedule=False):
    """Keep source and schedule changes in one target-serialized transaction.

    A watch that can edit a schedule's source IDs needs execution then
    configuration. Source-only watches use configuration without blocking a
    running Collect. Never acquire execution inside configuration.
    """
    with ExitStack() as locks:
        if edits_schedule and not locks.enter_context(playlist_lock(target_playlist_id, timeout_s=2.0)):
            raise PlaylistBusyError("Playlist is busy; please retry.")
        if not locks.enter_context(playlist_configuration_lock(target_playlist_id, timeout_s=2.0)):
            raise PlaylistBusyError("Playlist is busy; please retry.")
        try:
            yield
        except Exception:
            db.session.rollback()
            raise


class RaidSyncService:
    """Stateless orchestration for raid panel operations."""

    @staticmethod
    def watch_playlist(
        workspace_id,
        target_playlist_id,
        target_playlist_name,
        source_playlist_id,
        source_playlist_name=None,
        source_url=None,
        auto_schedule=True,
        schedule_value="daily",
        schedule_time=None,
        source_type="own",
        workspace=None,
    ):
        """
        One-click watch: register source + optionally
        create/update raid schedule.

        Returns dict with 'source' and 'schedule' keys.
        """
        from raccoon.services.scheduler_service import (
            SchedulerService,
        )
        from raccoon.services.upstream_source_service import (
            UpstreamSourceService,
        )

        if workspace is None:
            workspace = db.session.get(Workspace, workspace_id)
            if not workspace:
                raise RaidSyncError("User not found")

        with _source_schedule_mutation(target_playlist_id, edits_schedule=auto_schedule):
            # 1. Register source (idempotent)
            with approvals_follow(db.session, workspace_id, target_playlist_id):
                source = UpstreamSourceService.add_source(
                    workspace_id=workspace_id,
                    target_playlist_id=target_playlist_id,
                    source_playlist_id=source_playlist_id,
                    source_type=source_type,
                    source_url=source_url,
                    source_name=source_playlist_name,
                    commit=False,
                )

            # 2. Optionally create/update raid schedule
            schedule = None
            schedule_written = False
            if auto_schedule:
                schedule = RaidSyncService._find_raid_schedule(
                    workspace.id, target_playlist_id
                )
                if schedule:
                    # Add source to existing schedule if not present
                    current_ids = schedule.source_playlist_ids or []
                    if source_playlist_id not in current_ids:
                        updated_ids = current_ids + [
                            source_playlist_id
                        ]
                        SchedulerService.update_schedule(
                            schedule.id,
                            workspace.id,
                            source_playlist_ids=updated_ids,
                        )
                        schedule_written = True
                        db.session.refresh(schedule)
                else:
                    sched_type, sched_val = (
                        RaidSyncService._resolve_schedule_params(
                            schedule_value, schedule_time
                        )
                    )
                    schedule = SchedulerService.create_schedule(
                        workspace_id=workspace.id,
                        job_type=JobType.RAID,
                        target_playlist_id=target_playlist_id,
                        target_playlist_name=(
                            target_playlist_name or target_playlist_id
                        ),
                        schedule_type=sched_type,
                        schedule_value=sched_val,
                        advanced_cron=False,  # The watch form offers preset frequencies and an optional clock time.
                        source_playlist_ids=[source_playlist_id],
                    )
                    schedule_written = True
                    # APScheduler registration handled in create_schedule

            if not schedule_written:
                db.session.commit()

            return {
                "source": source.to_dict(),
                "schedule": (
                    schedule.to_dict() if schedule else None
                ),
            }

    @staticmethod
    def unwatch_playlist(
        workspace_id, source_id, target_playlist_id,
        workspace=None,
    ):
        """
        Remove a source.

        The raid schedule is deleted only if this leaves it nothing to
        read. Otherwise its own list loses the source, if it is there.
        """
        from raccoon.services.scheduler_service import (
            SchedulerService,
        )
        from raccoon.services.upstream_source_service import (
            UpstreamSourceService,
        )

        with _source_schedule_mutation(target_playlist_id, edits_schedule=True):
            # Before the source's row, as deleting a routine and every start of a run take it first.
            lock_control(db.session, workspace_id)
            # Get source before deleting (need playlist_id). Scoped to the target
            # playlist as well as the owner: unwatching through a different
            # playlist's route must not reach this source.
            source = UpstreamSourceService.get_source(
                source_id, workspace_id, target_playlist_id
            )
            source_playlist_id = source.source_playlist_id
            sources = UpstreamSourceService.list_sources(
                workspace_id, target_playlist_id
            )
            schedule = RaidSyncService._find_raid_schedule(
                workspace_id, target_playlist_id
            )
            last = RaidSyncService._last_source_routine(schedule, sources)
            graph = linked_graph(db.session, last) if last else None
            # Read before the source goes. Its removal is no change of the routines that stay.
            renew = unchanged(db.session, graph) if graph else ()

            # Delete the upstream source
            with approvals_follow(db.session, workspace_id, target_playlist_id):
                UpstreamSourceService.delete_source(
                    source_id, workspace_id, target_playlist_id, commit=False
                )

            if workspace is None:
                workspace = db.session.get(Workspace, workspace_id)
                if not workspace:
                    db.session.commit()
                    return True

            # Update or delete the raid schedule
            if last:
                # delete_schedule removes the APScheduler job after the DB
                # delete commits.
                SchedulerService.delete_schedule(
                    schedule.id, workspace.id, renew=renew
                )
            elif schedule and source_playlist_id in (schedule.source_playlist_ids or []):
                SchedulerService.update_schedule(
                    schedule.id,
                    workspace.id,
                    source_playlist_ids=[
                        sid for sid in schedule.source_playlist_ids
                        if sid != source_playlist_id
                    ],
                )
            else:
                db.session.commit()

            return True

    @staticmethod
    def get_raid_status(
        workspace_id, target_playlist_id, workspace=None,
    ):
        """
        Get raid panel summary for a target playlist.
        """
        from raccoon.services.raid_link_service import (
            RaidLinkService,
        )
        from raccoon.services.upstream_source_service import (
            UpstreamSourceService,
        )

        max_sources = (
            UpstreamSourceService.MAX_SOURCES_PER_TARGET
        )

        if workspace is None:
            workspace = db.session.get(Workspace, workspace_id)
        if not workspace:
            return {
                "sources": [],
                "schedule": None,
                "last_source_routine": None,
                "linked_routines": None,
                "raid_link": None,
                "drip_schedule": None,
                "source_count": 0,
                "max_sources": max_sources,
                "raid_count_range": list(RAID_COUNT_RANGE),
                "drip_count_range": list(DRIP_COUNT_RANGE),
                "has_schedule": False,
                "is_schedule_enabled": False,
                "last_run_at": None,
                "last_status": None,
            }

        sources = UpstreamSourceService.list_sources(
            workspace_id, target_playlist_id
        )
        schedule = RaidSyncService._find_raid_schedule(
            workspace.id, target_playlist_id
        )
        raid_link = RaidLinkService.get_link_for_playlist(
            workspace.id, target_playlist_id
        )
        drip_schedule = RaidSyncService._find_drip_schedule(
            workspace.id, target_playlist_id
        )
        last_source_routine = RaidSyncService._last_source_routine(
            schedule, sources
        )

        return {
            "sources": [s.to_dict() for s in sources],
            "schedule": (
                schedule.to_dict() if schedule else None
            ),
            # The routine that unwatching the only source also deletes.
            "last_source_routine": (
                {"id": last_source_routine.id, "job_type": last_source_routine.job_type,
                 "others": RaidSyncService._others_without_source(last_source_routine)}
                if last_source_routine else None
            ),
            # What each kind of change here does to linked routines, in words.
            "linked_routines": RaidSyncService._linked_changes(workspace.id, target_playlist_id, sources),
            "raid_link": (
                raid_link.to_dict()
                if raid_link else None
            ),
            "drip_schedule": (
                drip_schedule.to_dict()
                if drip_schedule else None
            ),
            "source_count": len(sources),
            "max_sources": max_sources,
            "raid_count_range": list(RAID_COUNT_RANGE),
            "drip_count_range": list(DRIP_COUNT_RANGE),
            "has_schedule": schedule is not None,
            "is_schedule_enabled": (
                schedule.is_enabled if schedule else False
            ),
            "last_run_at": (
                schedule.last_run_at.isoformat()
                if schedule and schedule.last_run_at
                else None
            ),
            "last_status": (
                schedule.last_status if schedule else None
            ),
        }

    @staticmethod
    def _linked_changes(workspace_id, target_playlist_id, sources):
        notes = linked_notes(db.session, workspace_id, target_playlist_id)
        last = len(sources) == 1
        return notes and {**notes, "unwatch": linked_notes(
            db.session, workspace_id, target_playlist_id, no_source=last)[SETTINGS]}

    @staticmethod
    def _others_without_source(schedule):
        """What becomes of the routines linked with the one that the last source takes along, if there are any."""
        graph = linked_graph(db.session, schedule)
        others = [row for row in linked_schedules(db.session, graph) if row.id != schedule.id] if graph else []
        if not others:
            return None
        if any(JobType.RAID.value in JOB_STEPS[row.job_type] for row in others):
            return "no_source"
        return others_after(db.session, graph, schedule)

    @staticmethod
    def _last_source_routine(schedule, sources):
        """The raid schedule, if the only saved source is all it reads, else None.

        A raid schedule reads every saved source and the playlists on its own list.
        """
        if schedule is None or len(sources) != 1:
            return None
        own = set(schedule.source_playlist_ids or [])
        return schedule if own <= {sources[0].source_playlist_id} else None

    @staticmethod
    def _find_raid_schedule(workspace_id, target_playlist_id):
        """Find the oldest raid schedule for workspace + target playlist."""
        return Schedule.query.filter(
            Schedule.workspace_id == workspace_id,
            Schedule.target_playlist_id == target_playlist_id,
            Schedule.job_type.in_([
                JobType.RAID,
                JobType.RAID_AND_SHUFFLE,
                JobType.RAID_AND_DRIP,
            ]),
        ).order_by(Schedule.id).first()

    @staticmethod
    def _find_drip_schedule(workspace_id, target_playlist_id):
        """Find a drip schedule for workspace + target playlist."""
        return Schedule.query.filter(
            Schedule.workspace_id == workspace_id,
            Schedule.target_playlist_id
            == target_playlist_id,
            Schedule.job_type == JobType.DRIP,
        ).first()

    @staticmethod
    def _resolve_schedule_params(
        schedule_value, schedule_time=None
    ):
        """Convert frequency + optional time into
        schedule_type and schedule_value.

        Returns (schedule_type, schedule_value) tuple.
        """
        from raccoon.services.schedule_utils import (
            TIME_CAPABLE_FREQUENCIES,
            build_cron,
        )

        if (
            schedule_time
            and schedule_value in TIME_CAPABLE_FREQUENCIES
        ):
            cron_expr = build_cron(
                schedule_value, schedule_time
            )
            return ScheduleType.CRON, cron_expr
        return ScheduleType.INTERVAL, schedule_value
