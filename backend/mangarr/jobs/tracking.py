"""Fork: System → Tasks — what each scheduled job last did, plus on-demand
tasks that have no schedule of their own."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable

from apscheduler.events import (
    EVENT_JOB_ERROR,
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MAX_INSTANCES,
    EVENT_JOB_MISSED,
    EVENT_JOB_SUBMITTED,
    JobEvent,
    JobExecutionEvent,
)

log = logging.getLogger(__name__)

# display names; ids are the scheduler's
TASK_NAMES = {
    "monitor": "Check for new chapters",
    "direct_queue": "Process download queue",
    "qbt_sync": "Sync qBittorrent",
    "import_lists": "Sync import lists",
    "series_deletions": "Finish series deletions",
    "maintenance": "Database backup & cleanup",
    "suwayomi_updates": "Check Suwayomi extension updates",
    "library_scan": "Scan library folders",
    "issue_scan": "Scan metadata issues",
    "chapter_cleanup": "Find chapters from other sources' numbering",
    "chapter_repair": "Find missing whole chapters named by files on disk",
    "library_rename": "Preview renames for the whole library",
    "identity_check": "Check series identities (MangaBaka, Kavita)",
    "request_stats": "Log web request counts per site",
    "check_recent_week": "Check for new chapters: series released in the last week",
    "check_recent_month": "Check for new chapters: series released in the last month",
    "check_recent_year": "Check for new chapters: series released in the last year",
}


@dataclass
class TaskRun:
    running: bool = False
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration: float | None = None
    error: str = ""
    _started: float = field(default=0.0, repr=False)
    # fork: recent run times in seconds, newest last (System → Performance)
    history: list[float] = field(default_factory=list)

    def finished(self) -> None:
        self.running = False
        self.finished_at = datetime.now(timezone.utc)
        self.duration = time.monotonic() - self._started if self._started else None
        if self.duration is not None:
            self.history = [*self.history[-(HISTORY - 1):], round(self.duration, 2)]


HISTORY = 20


runs: dict[str, TaskRun] = {}


def _run(job_id: str) -> TaskRun:
    return runs.setdefault(job_id, TaskRun())


def on_event(event: JobEvent) -> None:
    run = _run(event.job_id)
    if event.code == EVENT_JOB_SUBMITTED:
        run.running = True
        run.started_at = datetime.now(timezone.utc)
        run._started = time.monotonic()
    elif event.code in (EVENT_JOB_EXECUTED, EVENT_JOB_ERROR):
        run.finished()
        exc = getattr(event, "exception", None) if isinstance(event, JobExecutionEvent) else None
        run.error = f"{type(exc).__name__}: {exc}" if exc else ""


EVENT_MASK = (
    EVENT_JOB_SUBMITTED | EVENT_JOB_EXECUTED | EVENT_JOB_ERROR
    | EVENT_JOB_MAX_INSTANCES | EVENT_JOB_MISSED
)

# on-demand tasks (not on the scheduler): id -> coroutine factory
_manual: dict[str, Callable[[], Awaitable[None]]] = {}
_manual_tasks: dict[str, asyncio.Task] = {}


def register_manual(task_id: str, factory: Callable[[], Awaitable[None]]) -> None:
    _manual[task_id] = factory


def manual_ids() -> list[str]:
    return list(_manual)


def start_manual(task_id: str) -> bool:
    """Start an on-demand task; False if it is already running."""
    current = _manual_tasks.get(task_id)
    if current is not None and not current.done():
        return False
    run = _run(task_id)
    run.running = True
    run.started_at = datetime.now(timezone.utc)
    run._started = time.monotonic()
    run.error = ""

    async def wrapper() -> None:
        from ..request_stats import purpose

        purpose.set(task_id)  # fork: its web requests count under the task (request_stats)
        try:
            await _manual[task_id]()
        except Exception as exc:
            log.exception("task %s failed", task_id)
            run.error = f"{type(exc).__name__}: {exc}"
        finally:
            run.finished()

    _manual_tasks[task_id] = asyncio.create_task(wrapper(), name=f"task-{task_id}")
    return True
