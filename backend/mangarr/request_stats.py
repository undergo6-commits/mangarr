"""Fork (performance PERF-06, measure first): counts every outgoing HTTP
request, per site and per reason, so the source work can be judged on real
numbers before anything about it is changed.

Measurement only: a request is never delayed, changed or refused here, and a
failure in the counting is swallowed. Only the host name is kept (never the
path or query, which can carry API keys); repeated URLs are recognised by a
hash.

What is counted, per site and reason ("monitor", "downloads", "manual" for
anything a page or button started, ...):
- requests, and how many were the same URL asked again within the hour
  (what caching or sharing could save),
- rate-limit answers (429/503), other error answers, network failures,
- time until the answer started, and the largest.

A summary goes to the log once an hour; GET /api/v1/system/requests shows
the current hour and everything since start.
"""

from __future__ import annotations

import contextvars
import hashlib
import logging
import time
from collections import defaultdict

log = logging.getLogger(__name__)

purpose: contextvars.ContextVar[str] = contextvars.ContextVar("request_purpose", default="other")

_MAX_URLS = 50_000  # repeated-URL memory per window; beyond it repeats aren't counted

_installed = False


def _blank() -> dict:
    return {"requests": 0, "repeated": 0, "rate_limited": 0, "errors": 0, "failed": 0,
            "seconds": 0.0, "slowest": 0.0}


class _Window:
    def __init__(self) -> None:
        self.started = time.time()
        self.rows: dict[tuple[str, str], dict] = defaultdict(_blank)
        self.seen: set[bytes] = set()

    def add(self, host: str, why: str, url_key: bytes | None, seconds: float,
            status: int | None) -> None:
        row = self.rows[(host, why)]
        row["requests"] += 1
        if url_key is not None:
            if url_key in self.seen:
                row["repeated"] += 1
            elif len(self.seen) < _MAX_URLS:
                self.seen.add(url_key)
        row["seconds"] += seconds
        row["slowest"] = max(row["slowest"], seconds)
        if status is None:
            row["failed"] += 1
        elif status in (429, 503):
            row["rate_limited"] += 1
        elif status >= 400:
            row["errors"] += 1


_hour = _Window()
_total = _Window()


def record(host: str, url_key: bytes | None, seconds: float, status: int | None) -> None:
    try:
        why = purpose.get()
        _hour.add(host, why, url_key, seconds, status)
        _total.add(host, why, None, seconds, status)  # repeats only make sense per hour
    except Exception:  # noqa: BLE001 - counting must never break a request
        pass


def _key(request) -> bytes | None:
    try:
        digest = hashlib.blake2b(f"{request.method} {request.url}".encode(), digest_size=12)
        # POST APIs (Suwayomi's GraphQL, MangaUpdates search) send different
        # questions to the same address: the body is part of what's asked
        try:
            digest.update(request.content)
        except Exception:  # noqa: BLE001 - streamed body: address only
            pass
        return digest.digest()
    except Exception:  # noqa: BLE001
        return None


def install() -> None:
    """Wrap httpx.AsyncClient.send once; every client in the app goes through it."""
    global _installed
    if _installed:
        return
    import httpx

    original = httpx.AsyncClient.send

    async def send(self, request, *args, **kwargs):
        started = time.monotonic()
        try:
            response = await original(self, request, *args, **kwargs)
        except Exception:
            record(request.url.host or "?", _key(request), time.monotonic() - started, None)
            raise
        record(request.url.host or "?", _key(request), time.monotonic() - started,
               response.status_code)
        return response

    send.__wrapped__ = original  # type: ignore[attr-defined]
    httpx.AsyncClient.send = send  # type: ignore[method-assign]
    _installed = True


def labelled(why: str, func):
    """A scheduled job whose requests count under ``why`` (plain functions
    make no requests here and are left as they are)."""
    import functools
    import inspect

    if not inspect.iscoroutinefunction(func):
        return func

    @functools.wraps(func)
    async def run(*args, **kwargs):
        token = purpose.set(why)
        try:
            return await func(*args, **kwargs)
        finally:
            purpose.reset(token)

    return run


async def label_page_requests(request, call_next):
    """HTTP middleware: requests a page or button causes count as "manual"
    (background work they start inherits it)."""
    token = purpose.set("manual")
    try:
        return await call_next(request)
    finally:
        purpose.reset(token)


# ------------------------------------------------------------------ reports

def _summary(window: _Window) -> dict:
    sites: dict[str, dict] = defaultdict(lambda: {**_blank(), "by_reason": {}})
    reasons: dict[str, int] = defaultdict(int)
    for (host, why), row in window.rows.items():
        site = sites[host]
        for name in ("requests", "repeated", "rate_limited", "errors", "failed", "seconds"):
            site[name] += row[name]
        site["slowest"] = max(site["slowest"], row["slowest"])
        site["by_reason"][why] = row["requests"]
        reasons[why] += row["requests"]
    out = []
    for host, site in sorted(sites.items(), key=lambda kv: -kv[1]["requests"]):
        n = site["requests"]
        out.append({"site": host, **{k: v for k, v in site.items() if k not in ("seconds", "slowest")},
                    "avg_ms": round(1000 * site["seconds"] / n) if n else 0,
                    "slowest_ms": round(1000 * site["slowest"])})
    return {"since": window.started, "minutes": round((time.time() - window.started) / 60, 1),
            "requests": sum(reasons.values()), "by_reason": dict(sorted(reasons.items())),
            "sites": out}


_last_hour: dict | None = None


def snapshot() -> dict:
    return {"this_hour": _summary(_hour), "last_hour": _last_hour, "since_start": _summary(_total)}


def log_and_reset_hour() -> dict:
    """Scheduled hourly: one summary line plus one line per busy site."""
    global _hour, _last_hour
    summary = _summary(_hour)
    _hour = _Window()
    _last_hour = summary
    if not summary["requests"]:
        return summary
    reasons = ", ".join(f"{k} {v}" for k, v in summary["by_reason"].items())
    log.info("Source requests, last %.0f min: %d to %d sites (%s)", summary["minutes"],
             summary["requests"], len(summary["sites"]), reasons)
    for site in summary["sites"][:15]:
        log.info("  %s: %d requests (%d repeated URL), avg %d ms, slowest %d ms, "
                 "%d rate-limited, %d error answers, %d failed", site["site"], site["requests"],
                 site["repeated"], site["avg_ms"], site["slowest_ms"], site["rate_limited"],
                 site["errors"], site["failed"])
    return summary


def reset() -> None:
    """Tests."""
    global _hour, _total, _last_hour
    _hour, _total, _last_hour = _Window(), _Window(), None
