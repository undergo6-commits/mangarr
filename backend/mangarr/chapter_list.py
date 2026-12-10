"""Fork: when a whole chapter missing from a series' list may be added.

Sources number chapters differently. One lists a long chapter as 10.1 and
10.2 with no plain 10, another lists the whole chapter 10. Decimals are kept
as their own chapters (they are often extras: a note from the author or the
site), and a decimal alone never creates its whole chapter, because for some
series 10.1 really is the first part and no chapter 10 exists.

A whole chapter is added only on real evidence:

- a file on disk explicitly names it ("Ch. 0010", "Chapter 10"), inside the
  span of chapters the series already has (a stray number in a title or a
  site that numbers by episode can't stretch the list);
- a linked source lists it while the series has only its decimals (see
  ``fills_whole_gap``); the chapter refresh lets that source add it even in
  "main" chapter-list mode.
"""

from __future__ import annotations

import math
from collections.abc import Iterable


def is_whole(number: float) -> bool:
    return float(number).is_integer()


def fills_whole_gap(number: float, known: Iterable[float]) -> bool:
    """True for a whole chapter the series lacks while it has decimals of it
    (10 when only 10.1 / 10.2 are tracked)."""
    if not is_whole(number) or number < 1:
        return False
    known = set(known)
    if number in known:
        return False
    return any(math.floor(n) == number and not is_whole(n) for n in known)


def active_span(numbers: Iterable[float]) -> tuple[float, float] | None:
    values = [n for n in numbers if n > 0]
    if not values:
        return None
    return min(values), max(values)


def disk_whole_number(item, known: set[float], span: tuple[float, float] | None,
                      *, unbounded: bool = False) -> float | None:
    """The whole chapter a media file proves, when it should be added.

    Only a single, explicitly labeled chapter ("Ch." / "Chapter", with or
    without a volume in the name) that is not a range or a folder of images,
    inside the series' span. Fork: ``unbounded`` (a series with no source
    linked yet, so no chapter list to give a span) takes any such chapter."""
    if (span is None and not unbounded) or item.is_dir:
        return None
    number = item.chapter_number
    coverage = item.coverage
    if number is None or not is_whole(number) or number < 1:
        return None
    if coverage is None or not coverage.explicit_chapter or coverage.ambiguous or coverage.is_range:
        return None
    number = float(number)
    if number in known or (span is not None and not unbounded and not (span[0] <= number <= span[1])):
        return None
    return number
