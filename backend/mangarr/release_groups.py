"""Fork: which release (scanlation group or official publisher) each chapter
comes from, for display on the series page.

Some sources host several releases of a series under one entry, each with
its own numbering (one team numbers every piece as a whole chapter, another
keeps the original "3-1, 3-2" parts, listed as 3.1 and 3.2). Mangarr keeps
all of them; this module only labels them so they can be told apart. It is
never used to pick, skip or rename anything, and nothing is written into
files.

A chapter's group is, in order: the group recorded when Mangarr downloaded
its file (Chapter.file_group), else the one group the linked sources list
for that number (Chapter.listed_groups). Several listed groups, or none,
leave it unknown.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

SEP = "\n"


def split_groups(value: str) -> list[str]:
    return [g for g in (value or "").split(SEP) if g.strip()]


def _clean(group: str) -> str:
    return re.sub(r"\s+", " ", group or "").strip()


def apply_listed_groups(existing: Mapping[float, object], fetched: Mapping[str, Iterable],
                        complete: bool) -> int:
    """Record the groups each source lists per chapter number; returns how
    many chapters changed. Sources that don't report groups add nothing."""
    seen: dict[float, set[str]] = {}
    for chapters in fetched.values():
        for sc in chapters:
            group = _clean(getattr(sc, "group", ""))
            if group:
                seen.setdefault(float(sc.number), set()).add(group)
    changed = 0
    for number, chapter in existing.items():
        if getattr(chapter, "excluded", False):
            continue
        new = seen.get(float(number), set())
        if not complete:
            new = new | set(split_groups(chapter.listed_groups))
        value = SEP.join(sorted(new, key=str.casefold))
        if value != (chapter.listed_groups or ""):
            chapter.listed_groups = value
            changed += 1
    return changed


def _key(name: str) -> str:
    return re.sub(r"[\W_]+", "", (name or "").casefold())


def is_official(group: str, official_names: Iterable[str]) -> bool:
    """A group on the user's official list, or one that calls itself official."""
    key = _key(group)
    if not key:
        return False
    if "official" in (group or "").casefold():
        return True
    return any(_key(name) == key for name in official_names if _key(name))
