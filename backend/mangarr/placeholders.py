"""Fork: page signatures of a site's "chapter not available" placeholder images.

A short chapter (at most PLACEHOLDER_MAX_PAGES pages) whose pages exactly
match another chapter of the series is a *sighting*. Review M-30: signatures
are kept per source, and only count as a placeholder once the same source
sent them for CONFIRM_CHAPTERS different chapters, so two legitimate short
chapters that share an image (or another site's identical image) don't
turn into a rule. A confirmed placeholder is refused only from that source.

Kept in the settings table under a key that is not a user setting, so the
Settings page neither shows nor overwrites it. System → Sources can forget
them. Nothing here deletes or changes existing archives.
"""

from __future__ import annotations

import json
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from .library.matcher import PageSignature
from .models import Setting

log = logging.getLogger(__name__)

KEY = "placeholder_page_signatures"
MAX_KEPT = 500
CONFIRM_CHAPTERS = 2  # different chapters that came back with these pages
MAX_CHAPTERS_KEPT = 5


def _parse(raw: str) -> list[dict]:
    """Entries {source, pages, chapters}. The first format (a plain list of
    signatures, learned globally) is dropped: it had no source."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return []
    items = data.get("items") if isinstance(data, dict) else None
    out = []
    for item in items if isinstance(items, list) else []:
        try:
            out.append({
                "source": str(item["source"]),
                "pages": tuple((int(crc), int(size)) for crc, size in item["pages"]),
                "chapters": [str(c) for c in item.get("chapters") or []][:MAX_CHAPTERS_KEPT],
            })
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _dump(entries: list[dict]) -> str:
    return json.dumps({"v": 2, "items": [
        {"source": e["source"], "pages": [list(p) for p in e["pages"]], "chapters": e["chapters"]}
        for e in entries[-MAX_KEPT:]
    ]})


async def _entries(session: AsyncSession) -> tuple[Setting | None, list[dict]]:
    row = await session.get(Setting, KEY)
    return row, (_parse(row.value) if row is not None else [])


def _confirmed(entry: dict) -> bool:
    return len(set(entry["chapters"])) >= CONFIRM_CHAPTERS


async def load(session: AsyncSession, source: str) -> frozenset[PageSignature]:
    """Confirmed placeholder signatures for one source."""
    _, entries = await _entries(session)
    return frozenset(e["pages"] for e in entries if e["source"] == source and _confirmed(e))


async def learn(session: AsyncSession, source: str, signature: PageSignature, chapter: str) -> bool:
    """Record that `source` sent these short pages for `chapter` (a series
    and chapter key) as a duplicate of another chapter. True when this
    sighting confirmed them as a placeholder. Commits."""
    row, entries = await _entries(session)
    entry = next((e for e in entries if e["source"] == source and e["pages"] == signature), None)
    if entry is None:
        entry = {"source": source, "pages": signature, "chapters": []}
        entries.append(entry)
    was = _confirmed(entry)
    if chapter not in entry["chapters"]:
        entry["chapters"] = [*entry["chapters"], chapter][-MAX_CHAPTERS_KEPT:]
    value = _dump(entries)
    if row is None:
        session.add(Setting(key=KEY, value=value))
    else:
        row.value = value
    await session.commit()
    return not was and _confirmed(entry)


async def summary(session: AsyncSession) -> dict[str, int]:
    """source → number of confirmed placeholder images."""
    _, entries = await _entries(session)
    out: dict[str, int] = {}
    for e in entries:
        if _confirmed(e):
            out[e["source"]] = out.get(e["source"], 0) + 1
    return out


async def forget(session: AsyncSession, source: str | None = None) -> int:
    """Forget learned placeholders (of one source, or all). Returns how many
    confirmed ones were dropped. Commits."""
    row, entries = await _entries(session)
    if row is None:
        return 0
    keep = [e for e in entries if source is not None and e["source"] != source]
    dropped = sum(1 for e in entries if e not in keep and _confirmed(e))
    row.value = _dump(keep)
    await session.commit()
    return dropped
