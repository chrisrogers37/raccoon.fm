"""Worker-only in-memory scheduling with fenced leadership and exact due identities."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED, JobExecutionEvent
from apscheduler.executors.base import BaseExecutor
from apscheduler.jobstores.base import JobLookupError
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import STATE_RUNNING
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, DisconnectionError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from raccoon.models.db import DeferredScheduleFire, JobExecution, Schedule
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident
from raccoon.services.execution_result_service import SCHEDULE_SKIP_REASONS
from raccoon.services.operations.repository import ACTIVE_STATES, OperationRepository
from raccoon.services.operations.wake import direct_engine
from raccoon.services.routine_graph_runtime import advance_graphs
from raccoon.services.routine_policy import RoutineCronTrigger, check_next_date
from raccoon.services.schedule_fire_outcomes import process_scheduled_fire
from raccoon.services.schedule_utils import schedule_revision
from raccoon.services.scheduled_admission import (
    GRACE_SECONDS,
    AdmissionResult,
    Cadence,
    StarterTrigger,
    build_cadence,
    eligibility_floor,
    recoverable_fire,
    recovery_evidence,
    starter_first_outcomes,
    utc,
)
from raccoon.services.worker_control import valid_ids

logger = logging.getLogger(__name__)
LOCK_ID = 88442211
BUSY_RETRY_SECONDS = 5
GRAPH_INTERVAL_SECONDS = 1
GRAPH_FAILURE_MAX_SECONDS = 30
_HISTORY_EXECUTOR = "history"
_BLOCKING_EVENTS = frozenset({
    "admission_errors", "admission_retries", "history_retries", "leader_retries", "refresh_failures",
})


def now_utc():
    return datetime.now(timezone.utc)


class DurableAdmissionExecutor(BaseExecutor):
    """APScheduler 3.x extension: pass exact run_times to local queue admission."""

    def __init__(self, *, max_workers, clock=now_utc, on_missed=None):
        super().__init__()
        self.on_missed = on_missed
        self.clock = clock
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="schedule-admission")
        self._submission_lock = threading.Lock()
        self._submissions = {}

    def submitted_due(self, job_id, args):
        with self._submission_lock:
            submission = self._submissions.get(job_id)
            return submission[1] if submission is not None and submission[0] == args else None

    def _run_due(self, job, run_times):
        events = []
        times = run_times[-1:] if job.coalesce else run_times
        for run_time in times:
            due = utc(run_time)
            try:
                if job.misfire_grace_time is not None and utc(self.clock()) - due > timedelta(
                    seconds=job.misfire_grace_time
                ):
                    if self.on_missed:
                        self.on_missed(*job.args, scheduled_for=due, history_only=True)
                    events.append(JobExecutionEvent(EVENT_JOB_MISSED, job.id, job._jobstore_alias, due))
                    continue
                result = job.func(*job.args, scheduled_for=due, **job.kwargs)
            except Exception as error:
                logger.warning("Scheduled admission failed (%s)", type(error).__name__)
                events.append(
                    JobExecutionEvent(
                        EVENT_JOB_ERROR,
                        job.id,
                        job._jobstore_alias,
                        due,
                        exception=RuntimeError("Scheduled admission failed"),
                    )
                )
            else:
                events.append(JobExecutionEvent(EVENT_JOB_EXECUTED, job.id, job._jobstore_alias, due, retval=result))
        return events

    def _do_submit_job(self, job, run_times):
        # APScheduler holds its jobstore lock during submission. This index
        # has its own lock and never calls into the scheduler or worker state.
        submission = (tuple(job.args), utc(run_times[-1]))
        with self._submission_lock:
            self._submissions[job.id] = submission
        try:
            self._pool.submit(self._run_submission, job, run_times, submission)
        except BaseException:
            self._forget_submission(job.id, submission)
            raise

    def _forget_submission(self, job_id, submission):
        with self._submission_lock:
            if self._submissions.get(job_id) is submission:
                del self._submissions[job_id]

    def _run_submission(self, job, run_times, submission):
        # Dispatch completion on the pool thread, even when the job is fast.
        # A Future callback registered after completion can run inline.
        try:
            events = self._run_due(job, run_times)
        except BaseException:
            self._forget_submission(job.id, submission)
            self._run_job_error(job.id, RuntimeError("Scheduled admission executor failed"))
        else:
            self._forget_submission(job.id, submission)
            self._run_job_success(job.id, events)

    def shutdown(self, wait=True):
        self._pool.shutdown(wait=wait)


def _trigger_identity(trigger):
    if isinstance(trigger, StarterTrigger):
        return {"timezone": str(trigger.timezone), "hour": trigger.hour, "minute": trigger.minute,
                "weekday": trigger.weekday}
    if not isinstance(trigger, (IntervalTrigger, CronTrigger)):
        return None
    fields = {
        "timezone": str(trigger.timezone),
        "start": str(trigger.start_date),
        "end": str(trigger.end_date),
        "jitter": trigger.jitter,
    }
    if isinstance(trigger, IntervalTrigger):
        return {**fields, "interval": trigger.interval.total_seconds()}
    return {**fields, "fields": [str(field) for field in trigger.fields]}


@dataclass(frozen=True)
class _ScheduleSpec:
    revision: str
    cadence: Cadence
    next_fire: datetime
    active_since: datetime | None
    starter_floor: datetime | None = None
    first_due: datetime | None = None
    first_outcome: str | None = None


class WorkerScheduler:
    """Refresh on explicit events; healthy idle work never scans schedule tables."""

    def __init__(
        self,
        app,
        repository=None,
        *,
        clock=now_utc,
        scheduler_factory=BackgroundScheduler,
        connection_factory=None,
        wake_callback=None,
        event_callback=None,
        admission_callback=process_scheduled_fire,
        leader_check_interval=5,
        retry_initial=0.1,
        retry_max=5,
        connect_timeout=3,
    ):
        self.app = app
        with app.app_context():
            self.repository = repository or OperationRepository()
        self.clock, self._scheduler_factory = clock, scheduler_factory
        self.timezone = str(ZoneInfo(app.config.get("SCHEDULER_TIMEZONE", "UTC")))
        self._wake_callback, self._event_callback, self._admit = wake_callback, event_callback, admission_callback
        self._enabled = app.config.get("SCHEDULER_ENABLED", True)
        self._graph_next, self._graph_failures = 0.0, 0
        self._requires_lock = self.repository.engine.dialect.name == "postgresql" or connection_factory is not None
        self._connect_timeout = connect_timeout
        self._connect, self._engine = connection_factory, None
        if self._requires_lock and connection_factory is None:
            self._engine = direct_engine(self.repository.engine.url, connect_timeout=connect_timeout)
            self._connect = self._engine.raw_connection
        self._retry_initial, self._retry_max = max(0.001, retry_initial), max(0.001, retry_initial, retry_max)
        self._leader_interval = max(0.001, leader_check_interval)
        self._state_lock, self._connection_lock = threading.RLock(), threading.RLock()
        self._applied_changed = threading.Condition(self._state_lock)
        self._stop, self._event, self.ready = threading.Event(), threading.Event(), threading.Event()
        self._thread, self._scheduler, self._connection = None, None, None
        self._admission_executor, self._history_executor = None, None
        self._closed, self._leader = False, False
        self._worker_id, self._generation = uuid4().hex, None
        self._requested, self._applied = 1, 0
        self._installed, self._metrics = {}, {}
        self._retry_blockers = {}

    def __enter__(self):
        return self.start()

    def __exit__(self, *error):
        self.close()

    def start(self):
        with self._state_lock:
            if self._closed:
                raise RuntimeError("A closed scheduler cannot restart")
            if self._enabled and self._thread is None:
                if self.repository.engine.dialect.name == "sqlite":
                    self.repository.local_completion_callback = self.blockers_finished
                self._thread = threading.Thread(target=self._run, name="worker-scheduler", daemon=True)
                self._thread.start()
        return self

    def _emit(self, name, value=None):
        with self._state_lock:
            self._metrics[name] = self._metrics.get(name, 0) + 1
        if name in _BLOCKING_EVENTS:
            self._report_unavailable()
        if self._event_callback:
            try:
                self._event_callback(name, value)
            except Exception as error:
                logger.warning("Scheduler event callback failed (%s)", type(error).__name__)

    def _report_unavailable(self):
        with self.app.app_context():
            report_blocking_incident(BlockingIncident.OPERATION_UNAVAILABLE)

    @property
    def metrics(self):
        with self._state_lock:
            return dict(self._metrics)

    def request_refresh(self):
        """Ask for a refresh, returning its request number for wait_applied."""
        with self._state_lock:
            self._requested += 1
            request = self._requested
        self._event.set()
        return request

    def wait_applied(self, request, timeout):
        """Whether a refresh begun at or after request number ``request`` is applied within ``timeout`` seconds.

        A refresh reads the schedule tables only after it takes its request number, so one begun at or after
        ``request`` saw every commit made before that request.
        """
        with self._applied_changed:
            return self._applied_changed.wait_for(lambda: self._applied >= request, timeout)

    @staticmethod
    def _driver(connection):
        return getattr(connection, "driver_connection", connection)

    @staticmethod
    def _close_connection(connection):
        if connection is not None:
            try:
                if hasattr(connection, "invalidate"):
                    connection.invalidate()
                connection.close()
            except Exception as error:
                logger.warning("Scheduler lock connection close failed (%s)", type(error).__name__)

    def _acquire(self):
        connection = None
        try:
            if self._requires_lock:
                connection = self._connect()
                driver = self._driver(connection)
                driver.autocommit = True
                cursor = driver.cursor()
                try:
                    cursor.execute(f"SELECT pg_try_advisory_lock({LOCK_ID})")
                    if not cursor.fetchone()[0]:
                        self._close_connection(connection)
                        return False
                finally:
                    cursor.close()
            with self._connection_lock:
                self._connection = connection
            with self._state_lock:
                if self._stop.is_set():
                    self._close_connection(connection)
                    self._connection = None
                    return False
                self._leader, self._generation = True, uuid4().hex
                self._requested += 1
            self._emit("leader_acquisitions")
            return True
        except Exception as error:
            self._close_connection(connection)
            logger.warning("Scheduler leadership unavailable (%s)", type(error).__name__)
            self._emit("leader_retries")
            return False

    def _probe(self, generation=None):
        with self._state_lock:
            if self._stop.is_set() or not self._leader or generation is not None and generation != self._generation:
                return False
        try:
            if self._requires_lock:
                with self._connection_lock:
                    if self._connection is None:
                        return False
                    cursor = self._driver(self._connection).cursor()
                    try:
                        cursor.execute("SELECT 1")
                        cursor.fetchone()
                    finally:
                        cursor.close()
            with self._state_lock:
                return (
                    self._leader and not self._stop.is_set() and (generation is None or generation == self._generation)
                )
        except Exception as error:
            logger.warning("Scheduler leadership lost (%s)", type(error).__name__)
            self._lose_leadership()
            self._report_unavailable()
            return False

    def _lose_leadership(self):
        with self._state_lock:
            was_leader = self._leader
            self._leader, self._generation = False, None
            self.ready.clear()
            self._installed = {}
            self._retry_blockers.clear()
            if self._scheduler is not None:
                self._scheduler.pause()
                self._scheduler.remove_all_jobs()
        with self._connection_lock:
            connection, self._connection = self._connection, None
        self._close_connection(connection)
        if was_leader:
            self._emit("leadership_losses")
        self._event.set()

    def _ensure_scheduler(self):
        if self._scheduler is None:
            admission_executor = DurableAdmissionExecutor(
                clock=self.clock, on_missed=self._fire, max_workers=self.app.config["SCHEDULER_THREAD_POOL_SIZE"],
            )
            history_executor = DurableAdmissionExecutor(clock=self.clock, max_workers=1)
            scheduler = self._scheduler_factory(
                timezone=self.timezone,
                jobstores={"default": MemoryJobStore()},
                executors={
                    "default": admission_executor,
                    _HISTORY_EXECUTOR: history_executor,
                },
                job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": GRACE_SECONDS},
            )
            scheduler.start(paused=True)
            scheduler.add_listener(lambda event: self._emit("admission_errors"), EVENT_JOB_ERROR)
            self._admission_executor, self._history_executor = admission_executor, history_executor
            self._scheduler = scheduler

    def _refresh(self):
        with self._state_lock:
            request, generation = self._requested, self._generation
        specs = {}
        with Session(self.repository.engine) as storage:
            eligible = storage.execute(
                select(Schedule, WorkspaceControl.changed_at)
                .outerjoin(WorkspaceControl, WorkspaceControl.workspace_id == Schedule.workspace_id)
                .where(
                    Schedule.is_enabled.is_(True), Schedule.target_playlist_id != "",
                    WorkspaceControl.state.is_(None) | (WorkspaceControl.state == "active"),
                )
            ).all()
            # The approved anchor is the only graph member with its own timer.
            members = dict(storage.execute(
                select(RoutineGraphMember.schedule_id, RoutineGraph.anchor_id)
                .join(RoutineGraph, RoutineGraph.id == RoutineGraphMember.graph_id)
            ).all())
            eligible = [
                (row, changed) for row, changed in eligible
                if members.get(row.id, row.id) == row.id
            ]
            pending = storage.execute(select(
                DeferredScheduleFire.schedule_id, DeferredScheduleFire.cadence, DeferredScheduleFire.scheduled_for,
                DeferredScheduleFire.blocking_operation_id,
            )).all()
            pending_keys = {(schedule_id, due, cadence) for schedule_id, cadence, due, _ in pending}
            schedules = [row for row, _ in eligible]
            fires, activations = recovery_evidence(storage, schedules)
            first_outcomes = starter_first_outcomes(storage, schedules)
            now = utc(self.clock())
            for schedule, active_since in eligible:
                try:
                    cadence = build_cadence(schedule, self.timezone)
                    if isinstance(cadence.trigger, RoutineCronTrigger):
                        # Recovery looks back as far, so a slot that has just passed counts too.
                        check_next_date(cadence.trigger, now - timedelta(seconds=GRACE_SECONDS))
                    activation_at = activations.get(schedule.id)
                    missed = recoverable_fire(
                        schedule, cadence, now, latest=fires.get(schedule.id),
                        activation_at=activation_at, grace_seconds=GRACE_SECONDS, active_since=active_since,
                    )
                    cursor = now + timedelta(microseconds=1)
                    floor, first_due, first_outcome = None, None, None
                    if isinstance(cadence.trigger, StarterTrigger):
                        anchor = utc(schedule.starter_first_due_at)
                        floor = eligibility_floor(schedule, activation_at)
                        if active_since is not None:
                            floor = max(floor, utc(active_since))
                        if anchor >= floor:
                            first_due = anchor
                            if schedule.id in first_outcomes:
                                first_outcome = first_outcomes[schedule.id] or "admitted"
                            elif (schedule.id, anchor, cadence.fingerprint) in pending_keys:
                                first_outcome = "deferred"
                        floor = max(floor, anchor + timedelta(microseconds=1))
                        cursor = max(cursor, floor)
                    next_fire = missed or cadence.trigger.get_next_fire_time(None, cursor)
                    specs[schedule.id] = _ScheduleSpec(
                        schedule_revision(schedule), cadence, next_fire, active_since, floor, first_due, first_outcome,
                    )
                except (ValueError, TypeError, ZoneInfoNotFoundError):
                    self._emit("invalid_schedules")
        if not self._probe(generation):
            return False
        self._ensure_scheduler()
        with self._state_lock:
            if generation != self._generation or self._stop.is_set():
                return False
            install_now = max(now, utc(self.clock()))
            first_jobs = {
                self._first_job_id(schedule_id, generation)
                for schedule_id, spec in specs.items()
                if spec.first_due is not None and spec.first_outcome is None
            }
            expected_ids = first_jobs | {
                self._recurring_job_id(schedule_id, generation, starter=spec.starter_floor is not None)
                for schedule_id, spec in specs.items()
            }
            for job in self._scheduler.get_jobs():
                if job.id.startswith(("schedule_", "starter_")) and job.id not in expected_ids:
                    try:
                        self._scheduler.remove_job(job.id)
                    except JobLookupError:
                        pass  # A submitted date job removes itself.
            installed = {}
            for schedule_id, spec in specs.items():
                cadence = spec.cadence
                starter = isinstance(cadence.trigger, StarterTrigger)
                job_id = self._recurring_job_id(schedule_id, generation, starter=starter)
                job = self._scheduler.get_job(job_id)
                prior = self._installed.get(schedule_id, {})
                args = (schedule_id, cadence.fingerprint, generation)
                trigger_identity = _trigger_identity(cadence.trigger)
                if (
                    job is None
                    or tuple(job.args) != args
                    or job.next_run_time is None
                    or prior.get("active_since") != spec.active_since
                    or (starter and prior.get("installed_revision") != spec.revision)
                    or _trigger_identity(job.trigger) != trigger_identity
                ):
                    self._scheduler.add_job(
                        self._fire, trigger=cadence.trigger, id=job_id, args=args,
                        replace_existing=True, next_run_time=spec.next_fire,
                    )
                first_job_id = self._first_job_id(schedule_id, generation)
                if first_job_id in first_jobs:
                    self._install_first_job(first_job_id, args, spec.first_due, install_now)
                installed[schedule_id] = {
                    "installed_revision": spec.revision,
                    "active_since": spec.active_since,
                    "cadence_fingerprint": cadence.fingerprint,
                    "trigger_identity": trigger_identity,
                    "starter": starter,
                    "starter_floor": spec.starter_floor,
                    "first_due": spec.first_due,
                    "first_outcome": spec.first_outcome,
                }
            for schedule_id, cadence_hash, due, blocker_id in pending:
                spec = specs.get(schedule_id)
                history_only = (
                    spec is not None and due == spec.first_due and cadence_hash == spec.cadence.fingerprint
                    and install_now - due > timedelta(seconds=GRACE_SECONDS)
                )
                self._schedule_retry(
                    schedule_id, cadence_hash, generation, due, now, blocker_id, history_only=history_only,
                )
            self._installed, self._applied = installed, request
            self._applied_changed.notify_all()
            self._scheduler.resume()
            self.ready.set()
        self._emit("refreshes")
        return True

    @staticmethod
    def _first_job_id(schedule_id, generation):
        # The previous leader may still hold an executor slot under its job ID.
        return f"starter_{schedule_id}_{generation}"

    @staticmethod
    def _recurring_job_id(schedule_id, generation, *, starter):
        return f"schedule_{schedule_id}_{generation}" if starter else f"schedule_{schedule_id}"

    def _install_first_job(self, job_id, args, due, install_now):
        job = self._scheduler.get_job(job_id)
        if job is not None and tuple(job.args) == args:
            return
        if (
            self._admission_executor.submitted_due(job_id, args) == due
            or self._history_executor.submitted_due(job_id, args) == due
            or self._scheduler.get_job(self._retry_id(*args, due)) is not None
        ):
            return
        # Preserve the reviewed slot independently of recurring coalescing and
        # cap expired first-slot writes independently of live admission.
        history_only = install_now - due > timedelta(seconds=GRACE_SECONDS)
        self._scheduler.add_job(
            self._fire, "date", id=job_id, args=args, run_date=due, replace_existing=True, next_run_time=due,
            executor=_HISTORY_EXECUTOR if history_only else "default",
            kwargs={"history_only": history_only},
            misfire_grace_time=None if history_only else GRACE_SECONDS,
        )

    def _run(self):
        delay, refresh_retry = self._retry_initial, None
        next_probe = time.monotonic()
        try:
            while not self._stop.is_set():
                self._event.clear()
                if not self._leader:
                    if not self._acquire():
                        self._event.wait(delay)
                        delay = min(self._retry_max, delay * 2)
                        continue
                    delay, refresh_retry = self._retry_initial, None
                    next_probe = time.monotonic() + self._leader_interval
                if self._requires_lock and time.monotonic() >= next_probe:
                    if not self._probe():
                        continue
                    next_probe = time.monotonic() + self._leader_interval
                with self._state_lock:
                    refresh_needed = self._requested > self._applied
                if refresh_needed and (refresh_retry is None or time.monotonic() >= refresh_retry):
                    try:
                        if not self._refresh():
                            continue
                        if refresh_retry is not None:
                            self._report_unavailable()
                        delay, refresh_retry = self._retry_initial, None
                    except Exception as error:
                        logger.warning("Scheduler refresh unavailable (%s)", type(error).__name__)
                        self._emit("refresh_failures")
                        refresh_retry = time.monotonic() + delay
                        delay = min(self._retry_max, delay * 2)
                if self._leader and time.monotonic() >= self._graph_next:
                    self._advance_graphs()
                waits = []
                if self._leader:
                    waits.append(max(0, self._graph_next - time.monotonic()))
                if self._requires_lock:
                    waits.append(max(0, next_probe - time.monotonic()))
                if refresh_retry is not None:
                    waits.append(max(0, refresh_retry - time.monotonic()))
                self._event.wait(min(waits) if waits else None)
        finally:
            self._lose_leadership()
            if self._scheduler is not None:
                self._scheduler.shutdown(wait=True)

    def _advance_graphs(self):
        """Reconcile durable graph runs and wake workers for new jobs; failures back off quietly."""
        with self._state_lock:
            generation = self._generation
        try:
            with self.app.app_context():
                admitted = advance_graphs(self.repository, is_leader=lambda: self._probe(generation))
        except Exception as error:
            self._graph_failures += 1
            self._graph_next = time.monotonic() + min(GRAPH_FAILURE_MAX_SECONDS, 2 ** min(self._graph_failures, 5))
            if self._graph_failures == 1:  # one line per outage, with no row data
                logger.warning("Routine graph reconcile unavailable (%s)", type(error).__name__)
            self._emit("graph_failures")
            return
        self._graph_failures = 0
        self._graph_next = time.monotonic() + GRAPH_INTERVAL_SECONDS
        if admitted and self._wake_callback:
            try:
                self._wake_callback()
            except Exception as error:
                logger.warning("Routine graph queue wake failed (%s)", type(error).__name__)
                self._emit("wake_failures")

    @staticmethod
    def _retry_id(schedule_id, cadence, generation, due):
        return f"retry_{schedule_id}_{cadence}_{generation}_{due.isoformat()}"

    def blockers_finished(self, operation_ids):
        """Expedite just the pending jobs that were waiting for these commits."""
        with self._state_lock:
            if not self._leader or self._stop.is_set():
                return
            if self._graph_failures == 0:  # a finished job may release a graph child
                self._graph_next = 0.0
                self._event.set()
            now = utc(self.clock())
            for job_id, blocker in self._retry_blockers.items():
                if blocker in operation_ids:
                    job = self._scheduler.get_job(job_id)
                    if job is not None and job.next_run_time > now:
                        job.modify(next_run_time=now)

    def _schedule_retry(self, schedule_id, cadence, generation, due, run_at, blocker_id=None, *, history_only=False):
        # An interval survives a wake that coalesces while an earlier attempt is running.
        with self._state_lock:
            if generation != self._generation or self._stop.is_set():
                return False
            job_id = self._retry_id(schedule_id, cadence, generation, due)
            job = self._scheduler.get_job(job_id)
            if job is not None and job.kwargs["history_only"] and not history_only:
                return False
            if history_only:
                self._retry_blockers.pop(job_id, None)
            newly_waiting = (
                not history_only and blocker_id is not None and self._retry_blockers.get(job_id) != blocker_id
            )
            if newly_waiting:
                self._retry_blockers[job_id] = blocker_id
            if job is None:
                self._scheduler.add_job(
                    self._fire, "interval", seconds=BUSY_RETRY_SECONDS, next_run_time=run_at, id=job_id,
                    args=(schedule_id, cadence, generation, due), kwargs={"history_only": history_only},
                    executor=_HISTORY_EXECUTOR if history_only else "default",
                    misfire_grace_time=None,
                )
            elif history_only and not job.kwargs["history_only"]:
                job.modify(executor=_HISTORY_EXECUTOR, kwargs={"history_only": True}, next_run_time=run_at)
            elif job.next_run_time > run_at:
                job.modify(next_run_time=run_at)
            return newly_waiting

    def _wait_for_blocker(self, schedule_id, cadence, generation, due, blocker_id):
        now = utc(self.clock())
        remaining = due + timedelta(seconds=GRACE_SECONDS) - now
        delay = min(timedelta(seconds=BUSY_RETRY_SECONDS), remaining, max(timedelta(milliseconds=50), remaining / 2))
        # At the inclusive boundary the next tick records the expiry.
        run_at = now + (delay if delay > timedelta(0) else timedelta(milliseconds=1))
        newly_waiting = self._schedule_retry(schedule_id, cadence, generation, due, run_at, blocker_id)
        if newly_waiting:
            # A commit hint can precede in-memory registration. Read once after
            # arming the timer, without holding the schedule or execution row locks.
            with Session(self.repository.engine) as storage:
                state = storage.scalar(select(JobExecution.state).where(JobExecution.id == blocker_id))
            if state not in ACTIVE_STATES:
                self.blockers_finished({blocker_id})

    def _fire(self, schedule_id, expected_cadence, generation, retry_due=None, *, scheduled_for=None,
              history_only=False):
        due, delay = utc(retry_due or scheduled_for), self._retry_initial
        retried = False
        while True:
            if not self._probe(generation):
                result = AdmissionResult("skipped", due, code="leadership_lost")
                break
            expired = history_only or utc(self.clock()) - due > timedelta(seconds=GRACE_SECONDS)
            try:
                admit = process_scheduled_fire if expired else self._admit
                with self.app.app_context():
                    result = admit(
                        self.repository, schedule_id, expected_cadence, due, default_timezone=self.timezone,
                        is_leader=lambda: self._probe(generation), revalidate_due=True,
                        clock=self.clock, retry=retry_due is not None and not history_only, history_only=expired,
                    )
            except (DBAPIError, DisconnectionError, PoolTimeoutError) as error:
                if isinstance(error, DBAPIError) and not (
                    isinstance(error, OperationalError) or error.connection_invalidated
                ):
                    raise
                if expired:
                    # Persist the observation when storage recovers. This callback
                    # remains history-only even if the wall clock moves backwards.
                    self._schedule_retry(schedule_id, expected_cadence, generation, due,
                                         utc(self.clock()) + timedelta(seconds=BUSY_RETRY_SECONDS), history_only=True)
                    self._emit("history_retries")
                    return AdmissionResult("retrying", due, code="history_unavailable")
                self._emit("admission_retries")
                retried = True
                self._stop.wait(delay)
                delay = min(self._retry_max, delay * 2)
                continue
            if retried:
                self._report_unavailable()
            break
        if result.state == "deferred":
            try:
                self._wait_for_blocker(schedule_id, expected_cadence, generation, due, result.blocking_operation_id)
            except Exception:
                self.request_refresh()
                raise
            self._emit("deferred_busy", result.to_dict())
            return result
        if retry_due is not None and result.code != "leadership_lost":
            with self._state_lock:
                job_id = self._retry_id(schedule_id, expected_cadence, generation, due)
                if generation == self._generation and self._scheduler.get_job(job_id) is not None:
                    self._scheduler.remove_job(job_id)
                    self._retry_blockers.pop(job_id, None)
        if result.state == "skipped":
            logger.info("Scheduled fire skipped (schedule_id=%s scheduled_for=%s code=%s)",
                        schedule_id, due.isoformat(), result.code)
            if result.code == "misfire":
                self._emit("missed")
        self._emit("admitted" if result.state == "admitted" else "skipped_" + result.code, result.to_dict())
        if result.state == "admitted" and self._wake_callback:
            try:
                self._wake_callback()
            except Exception as error:
                logger.warning("Schedule queue wake failed (%s)", type(error).__name__)
                self._emit("wake_failures")
        with self._state_lock:
            installed = self._installed.get(schedule_id, {})
            first_settled = (
                due == installed.get("first_due")
                and expected_cadence == installed.get("cadence_fingerprint")
                and installed.get("first_outcome") in {None, "deferred"}
                and (
                    result.state == "admitted"
                    or result.code in SCHEDULE_SKIP_REASONS
                    or result.code == "first_already_settled"
                )
            )
        if first_settled or result.code in {
            "cadence_changed", "eligibility_changed", "schedule_missing", "schedule_disabled",
        }:
            self.request_refresh()
        return result

    def _starter_timing(self, job, installed, next_fire, observed):
        first_due, outcome = installed["first_due"], installed["first_outcome"]
        grace_floor = observed - timedelta(seconds=GRACE_SECONDS)
        first_unsettled = first_due is not None and outcome in {None, "deferred"}
        if first_unsettled and first_due > observed:
            return "future", first_due, first_due
        if first_unsettled and first_due >= grace_floor:
            return "due", first_due, None

        if next_fire is not None and next_fire <= observed:
            return "due", next_fire, None
        floor = max(installed["starter_floor"], grace_floor)
        args = tuple(job.args)
        submitted = self._admission_executor.submitted_due(job.id, args)
        if submitted is not None and floor <= submitted <= observed:
            return "due", submitted, None

        # Starter calendars have at most one slot inside grace. Check only its
        # exact retry ID, including retries restored from durable deferrals.
        candidate = job.trigger.get_next_fire_time(None, floor)
        if candidate <= observed:
            retry_job = self._scheduler.get_job(self._retry_id(*args, candidate))
            if (
                retry_job is not None
                and tuple(retry_job.args) == (*args, candidate)
                and not retry_job.kwargs["history_only"]
            ):
                return "due", candidate, None

        if first_unsettled or outcome not in {None, "admitted"}:
            return "missed", first_due, next_fire
        if next_fire is None:
            return "pending", None, None
        return "future", next_fire, next_fire

    def registration_snapshot(self, schedule_ids):
        ids = list(schedule_ids)
        if not valid_ids(ids):
            raise ValueError("Registration reads require bounded positive schedule IDs")
        with self._state_lock:
            running = (
                self._leader
                and self._scheduler is not None
                and self._scheduler.state == STATE_RUNNING
                and self.ready.is_set()
            )
            observed = utc(self.clock())
            rows = {}
            for schedule_id in ids:
                installed = self._installed.get(schedule_id, {})
                job_id = self._recurring_job_id(schedule_id, self._generation, starter=installed.get("starter"))
                job = self._scheduler.get_job(job_id) if running else None
                matching = job is not None and (
                    installed.get("trigger_identity") == _trigger_identity(job.trigger)
                    and tuple(job.args) == (schedule_id, installed.get("cadence_fingerprint"), self._generation)
                )
                next_fire = job.next_run_time if matching else None
                rows[str(schedule_id)] = (
                    None
                    if job is None
                    else {
                        "installed_revision": installed.get("installed_revision") if matching else None,
                        "cadence_fingerprint": installed.get("cadence_fingerprint") if matching else None,
                        "schedule_id": schedule_id,
                        "next_run_at": next_fire.isoformat() if next_fire is not None else None,
                        "effective_timezone": str(getattr(job.trigger, "timezone", self.timezone)),
                    }
                )
                if matching and installed.get("starter"):
                    registration = rows[str(schedule_id)]
                    state, occurrence, next_fire = self._starter_timing(job, installed, next_fire, observed)
                    registration["next_run_at"] = next_fire.isoformat() if next_fire is not None else None
                    registration["starter_timing"] = {
                        "state": state, "scheduled_for": occurrence.isoformat() if occurrence is not None else None,
                    }
            return {
                "version": 1,
                "worker_id": self._worker_id,
                "generation": self._generation,
                "leader": self._leader,
                "scheduler_running": running,
                "agent_command_version": 1,
                "asset_review_version": 1,
                "unarchive_review_version": 1,
                "workshop_review_version": 1,
                "cleanup_review_version": 1,
                "exact_order_version": 1,
                "exact_order_methods_version": 1,
                "observed_at": observed.isoformat(),
                "effective_timezone": self.timezone,
                "registrations": rows,
            }

    def request_stop(self):
        """Invalidate admission immediately; close() separately drains in-flight work."""
        with self._state_lock:
            self._stop.set()
            self._leader = False
            self._generation = None
            self.ready.clear()
        self._event.set()

    def close(self):
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self.request_stop()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()
        if self.repository.local_completion_callback == self.blockers_finished:
            self.repository.local_completion_callback = None
        if self._engine is not None:
            self._engine.dispose()
