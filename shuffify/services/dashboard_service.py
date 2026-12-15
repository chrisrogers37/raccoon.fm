"""
Dashboard service for aggregating personalized dashboard data.

Combines data from ActivityLogService, SchedulerService, and
database models to provide a single dashboard data payload.
This service performs read-only operations only.
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from shuffify.enums import ActivityType
from shuffify.models.db import JobExecution, Schedule, db
from shuffify.services.page_context_service import serialize_activity_execution

logger = logging.getLogger(__name__)


class DashboardError(Exception):
    """Base exception for dashboard service operations."""

    pass


class DashboardService:
    """
    Service for aggregating personalized dashboard data.

    All methods are static and read-only. Failures in any
    subsection are caught and return empty/default values
    so the dashboard always renders.
    """

    @staticmethod
    def get_dashboard_data(
        workspace_id: int,
        last_login_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Aggregate all dashboard data for a workspace.

        Args:
            workspace_id: The database workspace ID.
            last_login_at: The user's previous login timestamp.
                If None, the user is treated as a first-time
                visitor.

        Returns:
            Dictionary with keys:
                - is_returning_user (bool)
                - recent_activity (list of dicts)
                - activity_since_last_login (list of dicts)
                - activity_since_last_login_count (int)
                - quick_stats (dict with counts)
                - active_schedules (list of dicts)
                - recent_job_executions (list of dicts)
        """
        data = {
            "is_returning_user": last_login_at is not None,
            "recent_activity": [],
            "activity_since_last_login": [],
            "activity_since_last_login_count": 0,
            "quick_stats": DashboardService._empty_stats(),
            "active_schedules": [],
            "recent_job_executions": [],
        }

        data["recent_activity"] = (
            DashboardService._get_recent_activity(
                workspace_id, limit=10
            )
        )

        if last_login_at:
            data["activity_since_last_login"] = (
                DashboardService._get_activity_since(
                    workspace_id, last_login_at, limit=20
                )
            )
            data["activity_since_last_login_count"] = len(
                data["activity_since_last_login"]
            )

        data["quick_stats"] = (
            DashboardService.get_quick_stats(workspace_id)
        )

        data["active_schedules"] = (
            DashboardService._get_active_schedules(workspace_id)
        )

        data["recent_job_executions"] = (
            DashboardService.get_recent_executions(
                workspace_id, limit=5
            )
        )

        return data

    @staticmethod
    def _get_recent_activity(
        workspace_id: int, limit: int = 10
    ) -> List[Dict[str, Any]]:
        """Get the most recent activity log entries."""
        try:
            from shuffify.models.db import ActivityLog

            logs = (
                ActivityLog.query.filter_by(
                    workspace_id=workspace_id
                )
                .order_by(ActivityLog.created_at.desc())
                .limit(limit)
                .all()
            )
            return [log.to_dict() for log in logs]
        except Exception as e:
            logger.warning(
                "Failed to fetch recent activity for "
                "workspace %s: %s",
                workspace_id,
                e,
            )
            return []

    @staticmethod
    def _get_activity_since(
        workspace_id: int,
        since: datetime,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Get activity that occurred after a timestamp, apart from the
        user's own log-ins and log-outs, which are no news to them."""
        try:
            from shuffify.models.db import ActivityLog

            logs = (
                ActivityLog.query.filter(
                    ActivityLog.workspace_id == workspace_id,
                    ActivityLog.created_at > since,
                    ActivityLog.activity_type.notin_(
                        (ActivityType.LOGIN, ActivityType.LOGOUT)
                    ),
                )
                .order_by(ActivityLog.created_at.desc())
                .limit(limit)
                .all()
            )
            return [log.to_dict() for log in logs]
        except Exception as e:
            logger.warning(
                "Failed to fetch activity since "
                "%s for workspace %s: %s",
                since,
                workspace_id,
                e,
            )
            return []

    @staticmethod
    def get_quick_stats(
        workspace_id: int, *, strict=False,
    ) -> Dict[str, int]:
        """
        Calculate quick stats for the workspace.

        Returns dict with:
            - total_shuffles
            - total_scheduled_runs
            - total_snapshots
            - active_schedule_count
        """
        try:
            from shuffify.models.db import (
                ActivityLog,
                PlaylistSnapshot,
            )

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
        except Exception as e:
            if strict:
                raise
            logger.warning(
                "Failed to calculate stats for "
                "workspace %s: %s",
                workspace_id,
                e,
            )
            return DashboardService._empty_stats()

    @staticmethod
    def _get_active_schedules(
        workspace_id: int,
    ) -> List[Dict[str, Any]]:
        """Get all active (enabled) schedules."""
        try:
            schedules = (
                Schedule.query.filter_by(
                    workspace_id=workspace_id, is_enabled=True
                )
                .order_by(Schedule.created_at.desc())
                .all()
            )
            return [s.to_dict() for s in schedules]
        except Exception as e:
            logger.warning(
                "Failed to fetch active schedules for "
                "workspace %s: %s",
                workspace_id,
                e,
            )
            return []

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
        try:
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
        except Exception as e:
            logger.warning(
                "Failed to fetch recent executions for "
                "workspace %s: %s",
                workspace_id,
                e,
            )
            return []

    @staticmethod
    def _empty_stats() -> Dict[str, int]:
        """Return a zeroed-out stats dictionary."""
        return {
            "total_shuffles": 0,
            "total_scheduled_runs": 0,
            "total_snapshots": 0,
            "active_schedule_count": 0,
        }
