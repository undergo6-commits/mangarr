"""Fork: which sources may add chapters to a series.

Sources disagree on chapter numbering: one splits long chapters into parts
(154.1, 154.2, 154.3), another numbers episodes instead of chapters. With
every linked source allowed to add numbers, each disagreement becomes a fake
"special" chapter that then gets downloaded. In "main" mode only these add
chapters:

1. MangaUpdates' release list (its numbers are always accepted);
2. the series' "numbering source": the linked source whose list has the
   most whole-numbered chapters (ties go to the higher-priority source), so
   a site that splits chapters into parts or only lists a few free episodes
   never sets the numbering, except decimal chapters whose whole chapter
   that source does not list (154.1 without 154 is a split part, not a
   special);

and every other source can only supply chapters already on the list.
"all" is the original behavior: any linked source may add chapters.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

MODES = ("main", "all", "catalog")
# "all" keeps upstream behavior for existing installs; switch it in
# Settings → Media Management
DEFAULT_MODE = "all"


def effective_mode(series, values: Mapping[str, str]) -> str:
    own = (getattr(series, "chapter_list_mode", "") or "").strip()
    if own in MODES:
        return own
    value = values.get("chapter_list_mode", DEFAULT_MODE)
    return value if value in MODES else DEFAULT_MODE


def is_split_part(number: float, same_source_numbers: set[float]) -> bool:
    """A decimal chapter whose whole chapter the same source doesn't list."""
    whole = float(int(number))
    return number != whole and whole not in same_source_numbers


def creation_filter(
    mode: str,
    lists: Mapping[str, Iterable],
    order: list[str],
    mu_numbers: set[float] | None,
) -> Callable[[str, float], bool] | None:
    """None when any source may add chapters, else allowed(source, number).

    `lists` maps source name to its SourceChapter list (only sources that
    answered), `order` is the series' source order best-first."""
    if mode == "all":
        return None
    if mode == "catalog":
        # Missing catalog evidence must not silently authorize new numbers.
        expected = frozenset(mu_numbers or ())
        return lambda source_name, number: number in expected
    numbers = {name: {float(sc.number) for sc in chapters} for name, chapters in lists.items()}
    top = numbering_source(numbers, order)
    mu = set(mu_numbers or ())

    def allowed(source_name: str, number: float) -> bool:
        if number in mu:
            return True
        if source_name != top:
            return False
        return not is_split_part(number, numbers[source_name])

    return allowed


def numbering_source(numbers: Mapping[str, set[float]], order: list[str]) -> str | None:
    """The source with the most whole-numbered chapters; ties go to the
    earlier source in `order`. Sources outside `order` (blocked) never count."""
    best, best_count = None, 0
    for name in order:
        count = sum(1 for n in numbers.get(name, ()) if n == int(n))
        if count > best_count:
            best, best_count = name, count
    return best


def allowed_numbers(lists: Mapping[str, Iterable], order: list[str],
                    mu_numbers: set[float] | None) -> tuple[str | None, set[float]]:
    """(numbering source, every number "main" mode would put on the list)."""
    numbers = {name: {float(sc.number) for sc in chapters} for name, chapters in lists.items()}
    top = numbering_source(numbers, order)
    out = set(mu_numbers or ())
    if top is not None:
        out |= {n for n in numbers[top] if not is_split_part(n, numbers[top])}
    return top, out
