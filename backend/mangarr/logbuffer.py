"""Fork: keep recent log records in memory for System → Logs, and write a
rotating log file under the data directory for download."""

from __future__ import annotations

import logging
import logging.handlers
import threading
import traceback
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

MAX_RECORDS = 5000
LOG_FILE_BYTES = 10 * 1024 * 1024
LOG_FILE_COUNT = 5
FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


@dataclass
class Entry:
    id: int
    time: datetime
    level: str
    logger: str
    message: str
    exception: str


class MemoryHandler(logging.Handler):
    def __init__(self, capacity: int = MAX_RECORDS) -> None:
        super().__init__()
        self.records: deque[Entry] = deque(maxlen=capacity)
        self._next_id = 1
        self._lock_ids = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            exc = ""
            if record.exc_info:
                exc = "".join(traceback.format_exception(*record.exc_info))
            with self._lock_ids:
                entry = Entry(
                    self._next_id,
                    datetime.fromtimestamp(record.created, timezone.utc),
                    record.levelname, record.name, message, exc,
                )
                self._next_id += 1
                self.records.append(entry)
        except Exception:  # never let logging break the app
            self.handleError(record)


handler = MemoryHandler()
_installed = False


def log_dir(data_dir: Path) -> Path:
    path = Path(data_dir) / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


class _ExpectedSkips(logging.Filter):
    """The download queue and qBittorrent sync now run for as long as there
    is work, so APScheduler skipping their next 10-second tick is expected,
    not a problem worth a WARNING every few seconds."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "maximum number of running instances reached" not in record.getMessage()


def install(data_dir: Path, level: str) -> None:
    global _installed
    if _installed:
        return
    _installed = True
    logging.getLogger("apscheduler.scheduler").addFilter(_ExpectedSkips())
    # "Running job … / … executed successfully" every few seconds for the
    # queue and qBittorrent checks drowned out everything else in the logs
    logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)
    root = logging.getLogger()
    handler.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        file_handler = logging.handlers.RotatingFileHandler(
            log_dir(data_dir) / "mangarr.log",
            maxBytes=LOG_FILE_BYTES, backupCount=LOG_FILE_COUNT, encoding="utf-8",
        )
        file_handler.setFormatter(logging.Formatter(FORMAT))
        file_handler.setLevel(level)
        root.addHandler(file_handler)
    except OSError as exc:
        logging.getLogger(__name__).warning("could not open the log file: %s", exc)


LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


def _snapshot() -> list[Entry]:
    """Review M-19: worker threads log while the API reads; iterating the live
    deque then raises "deque mutated during iteration". Copy it under the
    writers' lock (a quick C-level copy), then filter the copy."""
    with handler._lock_ids:
        return list(handler.records)


def query(min_level: str = "INFO", text: str = "", limit: int = 500, before_id: int | None = None) -> list[Entry]:
    floor = LEVELS.get(min_level.upper(), 20)
    needle = text.lower()
    out: list[Entry] = []
    for entry in reversed(_snapshot()):
        if before_id is not None and entry.id >= before_id:
            continue
        if LEVELS.get(entry.level, 0) < floor:
            continue
        if needle and needle not in entry.message.lower() and needle not in entry.logger.lower() \
                and needle not in entry.exception.lower():
            continue
        out.append(entry)
        if len(out) >= limit:
            break
    return out


def count_since(since: datetime, needle: str) -> int:
    needle = needle.lower()
    return sum(
        1 for entry in _snapshot()
        if entry.time >= since and (needle in entry.message.lower() or needle in entry.exception.lower())
    )
