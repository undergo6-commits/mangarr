"""Fork: spot series that are probably matched to the wrong metadata entry.

Import matches a folder to MangaUpdates/AniList by name, and manhwa often
share names with unrelated series ("Past Life Regressor" is both a cancelled
29-chapter series and an alias of Reincarnator). Signs of a wrong match:

- you have chapters far beyond the entry's chapter count;
- most linked sites call the series something the entry doesn't know;
- the folder name isn't one of the entry's names.

A series confirmed with "Match is right" (or matched with Fix Match) is left
alone until it is matched to another entry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .titles import metadata_titles, plausible_title_match, source_title_key

# sources that never name the series the way readers do
NOT_TITLES = frozenset({"wikipedia", "viz"})
_YEAR_SUFFIX = re.compile(r"\s*[\(\[]\d{4}[\)\]]\s*$")


def match_key(series) -> str:
    if series.mangaupdates_id:
        return f"mangaupdates:{series.mangaupdates_id}"
    if series.anilist_id:
        return f"anilist:{series.anilist_id}"
    return ""


def user_confirmed(series) -> bool:
    """The user picked or confirmed this series' entry. A hand-picked AniList
    entry stays confirmed even though the refresh that follows may add a
    MangaUpdates ID found by title, which changes match_key but not the entry
    the user chose."""
    confirmed = getattr(series, "match_confirmed", "") or ""
    if not confirmed:
        return False
    if confirmed == match_key(series):
        return True
    anilist = getattr(series, "anilist_id", None)
    return bool(anilist) and confirmed == f"anilist:{anilist}"


def _known(series) -> tuple[set[str], list[str]]:
    from .catalog_identity import detail_of

    titles = [*metadata_titles(series), series.title or ""]
    # MangaBaka's names for the same entry (identity check), e.g. Korean and
    # fan-translation titles MangaUpdates doesn't list
    titles += list((detail_of(series).get("catalog") or {}).get("titles") or [])
    titles += [line for line in (getattr(series, "search_title", "") or "").splitlines()]
    titles = [t for t in titles if t.strip()]
    return {k for t in titles if (k := source_title_key(t))}, titles


def folder_leaf(folder: str) -> str:
    """The folder's own name; folder_name can be a full path when the folder
    sits outside the series' root folder."""
    parts = [p for p in re.split(r"[\\/]", folder or "") if p]
    return parts[-1] if parts else ""


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def entry_chapters(series) -> float | None:
    """The entry's chapter count: the higher of the count saved at import and
    MangaBaka's current count for the same entry, since the saved one goes
    stale for ongoing series."""
    from .catalog_identity import detail_of

    saved = _number(getattr(series, "total_chapters", None))
    catalog = detail_of(series).get("catalog") or {}
    mu = getattr(series, "mangaupdates_id", None)
    al = getattr(series, "anilist_id", None)
    same_entry = (
        (mu and catalog.get("mangaupdates_id") == mu)
        or (not mu and al and catalog.get("anilist_id") == al)
    )
    current = _number(catalog.get("total_chapters")) if same_entry else None
    counts = [n for n in (saved, current) if n]
    return max(counts) if counts else None


def _matches(name: str, keys: set[str], titles: list[str]) -> bool:
    name = _YEAR_SUFFIX.sub("", name or "").strip()
    if not name:
        return True
    key = source_title_key(name)
    if not key or key in keys:
        return True
    return any(plausible_title_match(name, t) for t in titles)


@dataclass
class Suspect:
    series_id: int
    title: str
    cover_url: str
    provider: str
    provider_id: str
    folder: str
    highest_owned: float | None
    entry_chapters: int | None
    reasons: list[str] = field(default_factory=list)
    # Kavita's different match, offered as a one-click fix (identity check)
    kavita_match: dict | None = None


# an entry listing this few chapters is a one-shot or a stub, so the names
# agreeing says little about whether it is the series in the folder
SMALL_ENTRY = 5


def check(
    series, highest_owned: float | None, links: list[tuple[str, str]],
    origin_name: str = "", origin_label: str = "", origin_missing: bool = False,
    include_identity: bool = True,
) -> list[str]:
    """Reasons this series may be matched to the wrong entry (empty if none).
    `links` are (source_name, title on that site); `origin_name` is the source
    its folder's files came from (see origin.py), `origin_missing` that it
    was searched by the folder name and doesn't have the series."""
    return check_with_notes(series, highest_owned, links, origin_name, origin_label,
                            origin_missing, include_identity)[0]


def check_with_notes(
    series, highest_owned: float | None, links: list[tuple[str, str]],
    origin_name: str = "", origin_label: str = "", origin_missing: bool = False,
    include_identity: bool = True,
) -> tuple[list[str], list[str]]:
    """(reasons, notes). More chapters than the entry lists is only a note when
    the names agree (the folder or the site the files came from is one of the
    entry's names, and no linked site disagrees) and the entry isn't tiny:
    entry counts are often stale or count something else, such as volumes."""
    if not match_key(series):
        return [], []
    identity: list[str] = identity_reasons(series) if include_identity else []
    keys, titles = _known(series)
    total = entry_chapters(series)
    overshoot = ""
    if total and highest_owned and highest_owned > total + max(10, total * 0.25):
        overshoot = f"You have chapter {highest_owned:g}, but this entry lists only {total:g} chapters"
    names: list[str] = []
    named = [(name, title) for name, title in links if name not in NOT_TITLES and title]
    other = [title for _, title in named if not _matches(title, keys, titles)]
    if len(named) >= 2 and len(other) * 2 > len(named):
        shown = ", ".join(sorted({f"“{t}”" for t in other})[:3])
        names.append(
            f"{len(other)} of {len(named)} linked sites call it {shown}, names this entry doesn't list"
        )
    folder = folder_leaf(getattr(series, "folder_name", "") or "")
    origin_title = next((title for name, title in links if name == origin_name), None)
    if origin_name and origin_title is None and origin_missing:
        names.append(f"{origin_label}, where your files came from, no longer lists “{folder}”")
    if origin_title and not _matches(origin_title, keys, titles):
        names.append(
            f"{origin_label}, where your files came from, calls it “{origin_title}”, "
            "a name this entry doesn't list"
        )
    elif folder and not _matches(folder, keys, titles):
        names.append(f"Your folder “{folder}” is not one of this entry's names")
    notes: list[str] = []
    if overshoot and not names and total > SMALL_ENTRY and (
        (origin_title and _matches(origin_title, keys, titles))
        or (folder and _matches(folder, keys, titles))
    ):
        notes.append(f"Names match; {overshoot[0].lower()}{overshoot[1:]}")
        overshoot = ""
    return [*identity, *([overshoot] if overshoot else []), *names], notes


def suspect_of(series, highest_owned, links, origin_name: str = "",
               origin_label: str = "", origin_missing: bool = False) -> Suspect | None:
    key = match_key(series)
    if not key or user_confirmed(series):
        return None
    if is_identity_confirmed(series):
        return None
    reasons = check(series, highest_owned, links, origin_name, origin_label, origin_missing)
    if not reasons:
        return None
    provider, _, provider_id = key.partition(":")
    return Suspect(
        series_id=series.id, title=series.title, cover_url=series.cover_url or "",
        provider=provider, provider_id=provider_id, folder=series.folder_name or "",
        highest_owned=highest_owned, entry_chapters=series.total_chapters, reasons=reasons,
        kavita_match=kavita_candidate(series),
    )


async def find_suspects(session) -> list[Suspect]:
    from sqlalchemy import func, select

    from .models import Chapter, Series, SeriesSourceLink

    highest = dict((await session.execute(
        select(Chapter.series_id, func.max(Chapter.number))
        .where(Chapter.downloaded == True, Chapter.excluded == False)  # noqa: E712
        .group_by(Chapter.series_id)
    )).all())
    links: dict[int, list[tuple[str, str]]] = {}
    for sid, name, title in (await session.execute(
        select(SeriesSourceLink.series_id, SeriesSourceLink.source_name,
               SeriesSourceLink.external_title)
    )).all():
        links.setdefault(sid, []).append((name, title))
    series_rows = (await session.scalars(
        select(Series).where(Series.deletion_pending.is_(False))
    )).all()
    origins = await origin_lookup(session)
    out = []
    for series in series_rows:
        name, label = origins.get(series.root_folder_id, ("", ""))
        suspect = suspect_of(series, highest.get(series.id), links.get(series.id, []),
                             name, label, origin_missing(series.id))
        if suspect:
            out.append(suspect)
    return sorted(out, key=lambda s: (-len(s.reasons), s.title.lower()))


def origin_missing(series_id: int) -> bool:
    from .jobs.tasks import ORIGIN_MISSING

    return series_id in ORIGIN_MISSING


def origin_label(name: str) -> str:
    from .sources import registry

    return registry.display_name(name).removesuffix(" · Suwayomi")


async def origin_lookup(session) -> dict[int, tuple[str, str]]:
    """root folder id → (source its files came from, label); only enabled
    sources, since a source that's off can't be checked."""
    from sqlalchemy import select

    from . import origin, settings_service
    from .models import RootFolder
    from .sources import registry

    values = await settings_service.get_all(session)
    enabled = {src.name for src in registry.enabled_direct_sources(values)}
    out = {}
    for root in (await session.scalars(select(RootFolder))).all():
        name = origin.effective(root, values)
        if name and name in enabled:
            out[root.id] = (name, origin_label(name))
    return out


def is_identity_confirmed(series) -> bool:
    """The automatic identity check confirmed the current entry."""
    from .catalog_identity import CONFIRMED

    return (getattr(series, "identity_state", "") == CONFIRMED
            and getattr(series, "identity_key", "") == match_key(series))


def identity_reasons(series) -> list[str]:
    """Reasons from the automatic identity check (catalog_identity.py), for
    the entry it was checked against."""
    from .catalog_identity import CONFLICT, REVIEW, detail_of

    state = getattr(series, "identity_state", "") or ""
    if state not in (CONFLICT, REVIEW) or getattr(series, "identity_key", "") != match_key(series):
        return []
    detail = detail_of(series)
    if state == REVIEW:
        return [detail.get("reason") or "MangaBaka lists more than one record for this entry"]
    record = ((detail.get("kavita") or {}).get("record")) or {}
    name = record.get("title") or "another series"
    mu = record.get("mangaupdates_id")
    return [f"Kavita matched this folder to “{name}”"
            + (f" (MangaUpdates {mu})" if mu else "") + ", not this entry"]


def kavita_candidate(series) -> dict | None:
    """Kavita's different match, as something Fix Match can switch to."""
    from .catalog_identity import CONFLICT, detail_of

    if getattr(series, "identity_state", "") != CONFLICT:
        return None
    record = ((detail_of(series).get("kavita") or {}).get("record")) or {}
    if not record.get("mangaupdates_id") and not record.get("anilist_id"):
        return None
    return {"title": record.get("title") or "", "year": record.get("year"),
            "total_chapters": record.get("total_chapters"),
            "mangaupdates_id": record.get("mangaupdates_id"),
            "anilist_id": record.get("anilist_id")}
