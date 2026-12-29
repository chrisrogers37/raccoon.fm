"""
Dashboard service for the counts and run history on Activity and in the
Library's greeting.

This service performs read-only operations only.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from raccoon.enums import ActivityType
from raccoon.models.db import ActivityLog, JobExecution, PlaylistSnapshot, Schedule, db
from raccoon.services.page_context_service import serialize_activity_execution


class DashboardError(Exception):
    """Base exception for dashboard service operations."""

    pass


class DashboardService:
    """
    Service for the counts and run history of one workspace.

    All methods are static and read-only. A read that fails raises:
    zeros and empty lists always mean that there is nothing.
    """

    @staticmethod
    def count_activity_since(workspace_id: int, since: datetime, limit: int = 20) -> int:
        """Count activity that occurred after a timestamp, at most ``limit``, apart from
        the user's own log-ins and log-outs, which are no news to them."""
        newer = (
            select(ActivityLog.id)
            .where(
                ActivityLog.workspace_id == workspace_id,
                ActivityLog.created_at > since,
                ActivityLog.activity_type.notin_((ActivityType.LOGIN, ActivityType.LOGOUT)),
            )
            .limit(limit)
            .subquery()
        )
        return db.session.scalar(select(func.count()).select_from(newer))

    @staticmethod
    def get_quick_stats(workspace_id: int) -> Dict[str, int]:
        """
        Calculate quick stats for the workspace.

        Returns dict with:
            - total_shuffles
            - total_scheduled_runs
            - total_snapshots
            - active_schedule_count
        """
        shuffle_and_snap = (
            db.session.query(
                func.count(ActivityLog.id).filter(
                    ActivityLog.activity_type
                    == "shuffle"
                ).label("shuffles"),
            )
            .filter(ActivityLog.workspace_id == workspace_id)
            .first()
        )
        total_shuffles = (
            shuffle_and_snap.shuffles
            if shuffle_and_snap
            else 0
        )

        total_snapshots = (
            PlaylistSnapshot.query.filter_by(
                workspace_id=workspace_id
            ).count()
        )

        schedule_stats = (
            db.session.query(
                func.count(Schedule.id).label(
                    "total"
                ),
                func.count(Schedule.id).filter(
                    Schedule.is_enabled.is_(True)
                ).label("active"),
            )
            .filter(Schedule.workspace_id == workspace_id)
            .first()
        )

        total_scheduled_runs = (
            db.session.query(
                func.count(JobExecution.id)
            )
            .join(Schedule)
            .filter(Schedule.workspace_id == workspace_id, JobExecution.workspace_id == workspace_id)
            .scalar()
        )

        return {
            "total_shuffles": total_shuffles,
            "total_scheduled_runs": (
                total_scheduled_runs or 0
            ),
            "total_snapshots": total_snapshots,
            "active_schedule_count": (
                schedule_stats.active
                if schedule_stats
                else 0
            ),
        }

    @staticmethod
    def get_owned_execution(workspace_id: int, execution_id: int) -> Optional[Dict[str, Any]]:
        """Read an exact execution even when its routine has been deleted."""
        execution = db.session.scalar(
            select(JobExecution)
            .options(joinedload(JobExecution.schedule))
            .where(JobExecution.id == execution_id, JobExecution.workspace_id == workspace_id)
        )
        return serialize_activity_execution(execution) if execution is not None else None

    @staticmethod
    def get_recent_executions(
        workspace_id: int, limit: int = 5
    ) -> List[Dict[str, Any]]:
        """Get recent job executions across all schedules."""
        executions = (
            db.session.query(JobExecution)
            .join(Schedule)
            .options(
                joinedload(JobExecution.schedule)
            )
            .filter(Schedule.workspace_id == workspace_id, JobExecution.workspace_id == workspace_id)
            .order_by(JobExecution.started_at.desc(), JobExecution.id.desc())
            .limit(limit)
            .all()
        )
        return [serialize_activity_execution(execution) for execution in executions]
