"""Catalog file check: chapter files against the catalog.

When a series is switched to the catalog, its existing files are linked to
catalog chapters by number alone ("Chapter 12.cbz" -> chapter 12). That is
wrong whenever the file came from a site that numbers differently. This
module looks for real evidence of which catalog chapter a file is, using
only mappings you confirmed:

  download        Mangarr downloaded the file: the release it came from
  file name       the folder's site (Suwayomi saves one folder per site)
                  lists a release with exactly this name
  site numbering  the folder's site lists one release with the file's
                  chapter number (its numbering is the one you confirmed
                  for that site, offset included)
  title           the ComicInfo title is a real title (not just "Chapter
                  12") that releases list for one chapter only

The first kind that gives an answer decides. A bare number is never
evidence. Nothing here touches files or downloads; it only reports.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from .store import CatalogStore

VERIFIED, DISAGREE, PART, COMBINED, NONE = "verified", "disagree", "part", "combined", "none"
WHOLE = ("exact", "offset", "extra")
PARTS = ("split_part", "partial")

_GENERIC = {"chapter", "chap", "ch", "c", "episode", "ep", "e", "vol", "volume", "v", "part", "pt",
            "season", "s", "no", "number", "the", "end", "final", "special", "extra", "bonus"}
_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


def norm(text: str | None) -> str:
    """Comparison key for a name: case, punctuation and leading zeros ignored."""
    out = []
    for tok in _TOKEN.findall((text or "").casefold()):
        if tok.isdigit():
            tok = tok.lstrip("0") or "0"
        out.append(tok)
    return " ".join(out)


def distinctive(key: str) -> bool:
    """A name that says more than a number ("Chapter 12" says nothing)."""
    words = [t for t in key.split() if not t.isdigit() and t not in _GENERIC]
    return sum(len(w) for w in words) >= 4


def name_keys(stem: str) -> list[str]:
    """The file name, and the name without a "Group_" prefix (Suwayomi)."""
    keys = [norm(stem)]
    if "_" in stem:
        keys.append(norm(stem.split("_", 1)[1]))
    return [k for k in dict.fromkeys(keys) if k]


@dataclass
class SeriesIndex:
    """What the catalog knows about one series' releases."""
    # (provider, release id) -> [(label, relation)] from confirmed mappings
    confirmed: dict[tuple[str, str], list[tuple[str, str]]] = field(default_factory=dict)
    names: dict[str, dict[str, set]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(set)))
    numbers: dict[str, dict[float, set]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(set)))
    titles: dict[str, set] = field(default_factory=lambda: defaultdict(set))       # distinctive title -> keys
    chapter_titles: dict[str, set] = field(default_factory=lambda: defaultdict(set))  # -> labels
    labels: dict[str, str] = field(default_factory=dict)  # chapter uuid -> label


def build_index(store: CatalogStore, series_uuid: str) -> SeriesIndex:
    idx = SeriesIndex()
    confirmed: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        for r in conn.execute(
            "SELECT ps.provider_key, r.external_release_id, r.raw_name, r.raw_label, r.title, r.parsed_number"
            " FROM catalog_releases r JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " WHERE ps.series_uuid=?", (series_uuid,)):
            key = (r["provider_key"], str(r["external_release_id"]))
            for text in (r["raw_name"], r["title"]):
                k = norm(text)
                if k:
                    idx.names[key[0]][k].add(key)
            if r["parsed_number"] is not None:
                idx.numbers[key[0]][float(r["parsed_number"])].add(key)
            t = norm(r["title"])
            if t and distinctive(t):
                idx.titles[t].add(key)
        for r in conn.execute(
            "SELECT ps.provider_key, r.external_release_id, c.label, m.relation"
            " FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
            " JOIN catalog_releases r ON r.id=m.release_id"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " WHERE c.series_uuid=? AND m.state='confirmed' AND c.state!='rejected'", (series_uuid,)):
            confirmed[(r["provider_key"], str(r["external_release_id"]))].append((r["label"], r["relation"]))
        for r in conn.execute(
            "SELECT uuid, label, title, state FROM catalog_chapters WHERE series_uuid=?",
            (series_uuid,)):
            idx.labels[r["uuid"]] = r["label"]
            if r["state"] == "rejected":
                continue
            t = norm(r["title"])
            if t and distinctive(t):
                idx.chapter_titles[t].add(r["label"])
    idx.confirmed = dict(confirmed)
    return idx


@dataclass
class FileFacts:
    """What is known about one chapter file, from the operational side."""
    label: str                       # catalog chapter the row is linked to
    stem: str                        # file name without extension
    number: float | None = None      # chapter number parsed from the file name
    download: tuple[str, str] | None = None   # (source, release id) it was downloaded from
    origin: str = ""                 # the site the folder's files came from
    title: str | None = None         # ComicInfo title, when read


@dataclass
class Verdict:
    v: str
    labels: list[str]
    how: str


def _judge(idx: SeriesIndex, keys: set, linked: str, how: str) -> Verdict | None:
    """None when no key has a confirmed mapping, or when the matching
    releases point at different chapters (ambiguous, not a disagreement)."""
    per_key = {frozenset(idx.confirmed[k]) for k in keys if idx.confirmed.get(k)}
    if len(per_key) != 1:
        return None
    mapped = list(next(iter(per_key)))
    whole = {label for label, rel in mapped if rel in WHOLE}
    parts = {label for label, rel in mapped if rel in PARTS}
    combined = {label for label, rel in mapped if rel == "combined"}
    if whole == {linked} and not parts and not combined:
        return Verdict(VERIFIED, [linked], how)
    if combined and not whole:
        return Verdict(COMBINED, sorted(combined), how)
    if parts and not whole:
        return Verdict(PART, sorted(parts), how)
    labels = sorted(whole | parts | combined)
    return Verdict(DISAGREE, labels, how)


def check(idx: SeriesIndex, f: FileFacts) -> Verdict:
    """Which catalog chapter the evidence says this file is."""
    if f.download:
        v = _judge(idx, {f.download}, f.label, "download")
        if v:
            return v
    if f.origin and f.origin in idx.names:
        keys = set().union(*(idx.names[f.origin].get(k, set()) for k in name_keys(f.stem)))
        v = _judge(idx, keys, f.label, "file name") if keys else None
        if v:
            return v
        if f.number is not None:
            keys = idx.numbers[f.origin].get(float(f.number), set())
            v = _judge(idx, set(keys), f.label, "site numbering") if keys else None
            if v:
                return v
    t = norm(f.title)
    if t and distinctive(t):
        v = _judge(idx, set(idx.titles.get(t, set())), f.label, "title")
        if v:
            return v
        labels = idx.chapter_titles.get(t, set())
        if len(labels) == 1:
            (label,) = labels
            return Verdict(VERIFIED if label == f.label else DISAGREE, [label], "title")
    return Verdict(NONE, [], "")


def chapter_labels(store: CatalogStore, series_uuid: str) -> dict[str, str]:
    """Chapter uuid -> label for one series' chapters that aren't rejected."""
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        return {r["uuid"]: r["label"] for r in conn.execute(
            "SELECT uuid, label FROM catalog_chapters WHERE series_uuid=? AND state!='rejected'",
            (series_uuid,))}
