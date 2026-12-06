"""Read-only identity reconciliation primitives (ARCH-01/02).

No database writes or automatic identity reassignment. Callers must verify
the cached Kavita relationship before treating agreement as approval evidence.
"""
from dataclasses import dataclass
import asyncio
import time

import httpx


def mangaupdates_code(value: int) -> str:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("Expected a positive MangaUpdates numeric ID")
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    result = ""
    while value:
        value, digit = divmod(value, 36)
        result = chars[digit] + result
    return result


def positive_id(value):
    return value if type(value) is int and value > 0 else None


@dataclass(frozen=True)
class IdentityComparison:
    state: str
    kavita_id: int | None
    catalog_ids: tuple[int, ...]
    reason: str


def compare_identity(kavita_id, catalog_ids) -> IdentityComparison:
    kid = positive_id(kavita_id)
    ids = tuple(sorted({v for v in catalog_ids if positive_id(v)}))
    if not kid or not ids:
        state, reason = "unavailable", "Missing identity evidence"
    elif len(ids) > 1:
        state, reason = "ambiguous", "Multiple catalog identities"
    elif ids == (kid,):
        state, reason = "agree", "External identifiers agree; approval required"
    else:
        state, reason = "conflict", "External identifiers disagree"
    return IdentityComparison(state, kid, ids, reason)


class MangaBakaError(RuntimeError):
    pass


class MangaBakaClient:
    """Bounded, per-instance read-only client. Stop on rate limiting.

    Cache successful lookups for this preview only. No persistent catalog copy.
    """
    def __init__(self, client: httpx.AsyncClient, interval: float = 1.0):
        self.client = client
        self.interval = max(1.0, interval)
        self._lock = asyncio.Lock()
        self._next = 0.0
        self._cache = {}
        self._limited = False

    async def _get(self, path):
        async with self._lock:
            if path in self._cache:
                return self._cache[path]
            if self._limited:
                raise MangaBakaError("Rate limited; retry in a later preview")
            await asyncio.sleep(max(0, self._next - time.monotonic()))
            try:
                response = await self.client.get(
                    "https://api.mangabaka.org" + path, timeout=20,
                    follow_redirects=False,
                )
                if response.status_code == 429:
                    self._limited = True
                    raise MangaBakaError("Rate limited; stop preview")
                response.raise_for_status()
                data = response.json()["data"]
                if not isinstance(data, dict):
                    raise ValueError("Invalid data")
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                raise MangaBakaError("Catalog lookup unavailable") from None
            finally:
                self._next = time.monotonic() + self.interval
            if len(self._cache) >= 256:
                self._cache.pop(next(iter(self._cache)))
            self._cache[path] = data
            return data

    async def lookup_mangaupdates(self, numeric_id: int) -> tuple[int, ...]:
        data = await self._get("/v1/source/manga-updates/" + mangaupdates_code(numeric_id))
        rows = data.get("series")
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not positive_id(row.get("id"))
            for row in rows
        ):
            raise MangaBakaError("Invalid catalog identity response")
        return tuple(sorted({row["id"] for row in rows}))

    async def series(self, series_id: int) -> dict:
        if not positive_id(series_id):
            raise ValueError("Invalid MangaBaka ID")
        data = await self._get(f"/v1/series/{series_id}")
        if data.get("id") != series_id:
            raise MangaBakaError("Catalog identity changed; review required")
        return data

    async def resolve(self, series_id: int) -> dict:
        """Follow explicit catalog merges only; never infer from titles."""
        seen = set()
        for _ in range(5):
            if series_id in seen:
                raise MangaBakaError("Catalog merge cycle")
            seen.add(series_id)
            data = await self.series(series_id)
            if data.get("state") == "active":
                return data
            if data.get("state") != "merged" or not positive_id(data.get("merged_with")):
                raise MangaBakaError("Catalog record inactive or unknown")
            series_id = data["merged_with"]
        raise MangaBakaError("Catalog merge chain too long")


async def preview_cached_identity(kavita, catalog, kavita_series_id, mangaupdates_id):
    """Preview one cached relationship using existing Kavita client.

    Agreement is evidence only, not proof of correct local files or edition.
    """
    if not positive_id(kavita_series_id) or not positive_id(mangaupdates_id):
        return compare_identity(None, ())
    response = await kavita._request(
        "GET", "/api/Series/match-info",
        params={"seriesId": kavita_series_id},
    )
    data = response.json()
    if not isinstance(data, dict) or data.get("hasMatch") is not True:
        return compare_identity(None, ())
    kid = positive_id(data.get("mangaBakaId"))
    if not kid:
        return compare_identity(None, ())
    return compare_identity(kid, await catalog.lookup_mangaupdates(mangaupdates_id))
