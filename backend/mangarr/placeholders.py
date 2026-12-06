"""Fork: page signatures of sites' "chapter not available" placeholder images.

Learned when a short chapter (at most PLACEHOLDER_MAX_PAGES pages) turns out
to have the same pages as another chapter of the series. Later downloads with
those pages are refused in any series. Kept in the settings table under a key
that is not a user setting, so the Settings page neither shows nor overwrites
it.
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


def _parse(raw: str) -> list[PageSignature]:
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return []
    out: list[PageSignature] = []
    for item in data if isinstance(data, list) else []:
        try:
            out.append(tuple((int(crc), int(size)) for crc, size in item))
        except (TypeError, ValueError):
            continue
    return out


async def load(session: AsyncSession) -> frozenset[PageSignature]:
    row = await session.get(Setting, KEY)
    return frozenset(_parse(row.value)) if row is not None else frozenset()


async def learn(session: AsyncSession, signature: PageSignature) -> bool:
    """Remember a placeholder; True when it was new. Commits."""
    row = await session.get(Setting, KEY)
    known = _parse(row.value) if row is not None else []
    if signature in known:
        return False
    known = [*known, signature][-MAX_KEPT:]
    value = json.dumps([[list(page) for page in sig] for sig in known])
    if row is None:
        session.add(Setting(key=KEY, value=value))
    else:
        row.value = value
    await session.commit()
    return True
