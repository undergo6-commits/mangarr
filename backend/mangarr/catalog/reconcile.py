"""Proposals: which chapter each listed release is (algorithm version 2).

Order of evidence, strongest first:
1. A manual decision (never touched here).
2. Numbering offsets: runs of at least MIN_ANCHORS releases whose names
   match another source's at a constant, non-zero number difference (or
   whose own title names a different chapter, "Chapter 280 - 237"). Applied
   only inside the run: nothing is extrapolated.
3. Split chapters: a whole chapter released in parts, recognized from part
   markers ("Part 1", "(1)", "[1/2]", "Chapter 3: Chapter 3.1: ...") or from
   a source numbering parts as W.1, W.2 without W. Each source's releases
   are matched to parts by marker, or by position when its numbering is a
   complete part sequence; anything else stays unresolved. A part never
   stands in for the whole chapter.
4. Ranges ("Chapters 10-12"): one release covering several chapters.
5. Label agreement: the release's own label, or its parsed number. A bare
   number that two of another source's labels share ("1.1" vs "1.10") stays
   unresolved.

Scores here are rules, not probabilities; every mapping keeps its evidence.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from .labels import label_from_number, normalize_label, same_number, sort_key
from .store import utcnow
from .titles import ParsedTitle, parse

# Fork (user, 2026-12-10): the sites this library uses don't split chapters
# into parts; a decimal release (45.5) is its own chapter (a special or side
# story) and "Rift (1)" is a story-arc title. So parts are never proposed;
# a release can still be marked as a part by hand. The split rules stay
# below, switched off, for libraries whose sites do split chapters.
AUTO_SPLIT = False
ALGORITHM_VERSION = 5  # 5: no automatic splits (AUTO_SPLIT); 4: a part marker alone ("Rift (1)") isn't a split; 3: add-ons and "extra pages" don't make an extra; chapter kind by majority
MIN_ANCHORS = 5
MAX_PARTS = 20

_KIND_PATTERNS = [
    ("prologue_epilogue", re.compile(r"\b(prologue|epilogue)\b", re.I)),
    ("non_story", re.compile(r"\b(notice|announcement|hiatus|delay|recap|preview|q\s*&\s*a)\b", re.I)),
    ("extra", re.compile(r"\b(extra|bonus|side\s*stor(y|ies)|special|omake|afterword|spin[- ]?off)\b", re.I)),
]


_ADDON = re.compile(r"\s\+\s.*$")  # "Never Give Up (6) + Afterword and Extra Pages"
_EXTRA_PAGES = re.compile(r"\bextra\s+pages?\b", re.I)


def _kind_text(title: str) -> str:
    """The part of a title that says what the chapter is: something added on
    after " + " (an afterword, bonus pages) doesn't make the chapter an extra."""
    return _EXTRA_PAGES.sub("", _ADDON.sub("", title))


def classify(label: str, titles: list[str]) -> tuple[str, str]:
    """(kind, evidence). A decimal label alone never makes an extra."""
    for kind, pattern in _KIND_PATTERNS:
        for title in titles:
            if title and pattern.search(_kind_text(title)):
                return kind, f"title: {title[:80]}"
    if re.fullmatch(r"\d+", label):
        return "main", "whole chapter number"
    return "unknown", ""


def chapter_kind(label: str, titles: list[str]) -> str:
    """A chapter's kind from every source's title: a special kind needs at
    least half of the titles, so one site's wording can't make a story
    chapter an extra."""
    titled = [t for t in titles if t]
    kinds = [classify(label, [t])[0] for t in titled]
    for kind, _ in _KIND_PATTERNS:
        hits = kinds.count(kind)
        if hits and hits * 2 >= len(kinds):
            return kind
    return classify(label, [])[0]


def release_label(row) -> tuple[str | None, bool]:
    """(label, from_raw). Raw text wins; otherwise the parsed number."""
    raw = normalize_label(row["raw_label"])
    if raw is not None:
        return raw, True
    return label_from_number(row["parsed_number"]), False


@dataclass
class Rel:
    id: int
    ps_id: int
    provider: str
    number: float | None
    label: str | None
    from_raw: bool
    text: str
    parsed: ParsedTitle
    kind: str
    eff: float | None = None
    offset: dict | None = None


@dataclass
class Proposal:
    label: str
    relation: str = "exact"
    part_index: int | None = None
    method: str = "label-agreement"
    evidence: dict = field(default_factory=dict)


# ------------------------------------------------------------------ offsets

def find_offsets(rels: list[Rel]) -> tuple[dict[int, list[dict]], list[str]]:
    """Per provider entry, the offset segments its numbering follows, and
    notes about conflicting runs that were dropped."""
    by_ps: dict[int, list[Rel]] = defaultdict(list)
    for r in rels:
        if r.number is not None:
            by_ps[r.ps_id].append(r)
    if not by_ps:
        return {}, []
    # reference: the entry with the most original labels, then the most releases
    ref = max(by_ps, key=lambda ps: (sum(r.from_raw for r in by_ps[ps]), len(by_ps[ps]), -ps))
    ref_stems = _unique_stems(by_ps[ref])
    segments: dict[int, list[dict]] = {}
    notes: list[str] = []
    for ps, items in by_ps.items():
        runs = []
        if ps != ref:
            own = _unique_stems(items)
            pairs = sorted((own[s].number, ref_stems[s].number) for s in own.keys() & ref_stems.keys())
            runs += [dict(r, method="title-match", reference=by_ps[ref][0].provider)
                     for r in _runs(pairs)]
        anchored = sorted(
            (r.number, float(r.parsed.embedded[0])) for r in items
            if r.parsed.embedded and r.parsed.number is not None
            and _close(float(r.parsed.number), r.number)
            and ("dash-number" in r.parsed.rules or "bracket-chapter" in r.parsed.rules)
        )
        runs += [dict(r, method="title-anchor") for r in _runs(anchored)]
        kept = []
        for run in sorted(runs, key=lambda r: r["start"]):
            clash = [k for k in kept if k["start"] <= run["end"] and run["start"] <= k["end"]]
            if any(k["delta"] != run["delta"] for k in clash):
                notes.append(f"entry {ps}: runs {run['start']}-{run['end']} disagree; no offset used")
                kept = [k for k in kept if k not in clash]
                continue
            if not clash:
                kept.append(run)
        if kept:
            segments[ps] = kept
    return segments, notes


def _close(a: float, b: float) -> bool:
    return abs(a - b) < 1e-9


def _unique_stems(items: list[Rel]) -> dict[str, Rel]:
    seen: dict[str, Rel] = {}
    dup: set[str] = set()
    for r in items:
        stem = r.parsed.stem
        if not stem:
            continue
        if stem in seen and not _close(seen[stem].number, r.number):
            dup.add(stem)
        seen.setdefault(stem, r)
    return {s: r for s, r in seen.items() if s not in dup}


def _runs(pairs: list[tuple[float, float]]) -> list[dict]:
    """Consecutive pairs with one constant, whole, non-zero difference."""
    out, run = [], []
    for own, other in pairs:
        delta = own - other
        if run and _close(run[-1][0] - run[-1][1], delta):
            run.append((own, other))
            continue
        if len(run) >= MIN_ANCHORS:
            out.append(run)
        run = [(own, other)]
    if len(run) >= MIN_ANCHORS:
        out.append(run)
    result = []
    for r in out:
        delta = r[0][0] - r[0][1]
        if _close(delta, 0) or not _close(delta, round(delta)):
            continue
        result.append({"start": r[0][0], "end": r[-1][0], "delta": int(round(delta)), "anchors": len(r)})
    return result


# ------------------------------------------------------------------- splits

def _suffix(label: str) -> int | None:
    """0 for a whole label, k for "W.k", None otherwise."""
    if "." not in label:
        return 0
    frac = label.split(".", 1)[1]
    return int(frac) if frac.isdigit() and len(frac) <= 2 else None


def part_like(labels: list[str]) -> bool:
    """W.1, W.2, ... or W, W.1, ... or W, W.2, ...: a complete part sequence."""
    suffixes = [_suffix(l) for l in labels]
    if len(labels) < 2 or any(s is None for s in suffixes):
        return False
    n = len(suffixes)
    return suffixes in (list(range(1, n + 1)), list(range(0, n)), [0, *range(2, n + 1)])


def _marker_part(rel: Rel, whole: int) -> tuple[int | None, str]:
    if rel.parsed.part:
        return rel.parsed.part, f"title marker ({rel.parsed.part_rule})"
    for emb in rel.parsed.embedded:
        if "." in emb and int(float(emb)) == whole:
            suffix = _suffix(emb)
            if suffix:
                return suffix, f"title says chapter {emb}"
    return None, ""


def split_group(whole: int, rels: list[Rel]) -> tuple[dict[int, Proposal], dict[int, str]] | None:
    """Proposals for one whole-number group if it is a split chapter,
    otherwise None (caller falls back to label agreement)."""
    by_ps: dict[int, list[Rel]] = defaultdict(list)
    for r in sorted(rels, key=lambda r: (r.eff, r.id)):
        by_ps[r.ps_id].append(r)
    # a chapter only comes in parts when some site lists it more than once;
    # "Rift (1)", "Rift (2)" on consecutive chapters is a story arc, not parts
    if not any(len(items) >= 2 for items in by_ps.values()):
        return None
    markers = {r.id: _marker_part(r, whole) for r in rels}
    seq = {ps: [r.label for r in items] for ps, items in by_ps.items()}
    evidence_parts = any(p for p, _ in markers.values())
    evidence_seq = any(part_like(l) and all(_suffix(x) for x in l) for l in seq.values())
    if not (evidence_parts or evidence_seq):
        return None
    parts = max([len(l) for l in seq.values() if part_like(l)] + [p or 0 for p, _ in markers.values()] + [1])
    if parts < 2 or parts > MAX_PARTS:
        return None
    label = str(whole)
    proposals: dict[int, Proposal] = {}
    unresolved: dict[int, str] = {}
    for ps, items in by_ps.items():
        labels = seq[ps]
        assigned: dict[int, tuple[int, str]] = {}
        if all(markers[r.id][0] for r in items):
            assigned = {r.id: (markers[r.id][0], "split-marker") for r in items}
        elif part_like(labels) and len(labels) == parts:
            assigned = {r.id: (i + 1, "split-position") for i, r in enumerate(items)}
            for r in items:  # a marker that contradicts the position wins, and is noted
                m = markers[r.id][0]
                if m and m != assigned[r.id][0]:
                    assigned[r.id] = (m, "split-marker")
        else:
            for r in items:
                m, why = markers[r.id]
                if m:
                    assigned[r.id] = (m, "split-marker")
                elif len(items) == 1:
                    unresolved[r.id] = (f"chapter {label} comes in {parts} parts elsewhere; "
                                        "this could be the whole chapter or only part 1")
                else:
                    unresolved[r.id] = (f"chapter {label} comes in {parts} parts elsewhere; this source's "
                                        f"numbering ({', '.join(labels)}) doesn't say which part this is")
        taken: dict[int, int] = {}
        for rid, (part, method) in assigned.items():
            if part in taken.values():
                unresolved[rid] = f"two releases from this source claim part {part} of chapter {label}"
                continue
            taken[rid] = part
            rel = next(r for r in items if r.id == rid)
            why = markers[rid][1] if method == "split-marker" else (
                f"position {part} of {parts} in this source's numbering ({', '.join(labels)})")
            proposals[rid] = Proposal(label, "split_part", part, method, {
                "chapter": label, "part": part, "parts": parts, "why": why,
                "source_label": rel.label})
    return proposals, unresolved


# ------------------------------------------------------------------ propose

def build_rels(rows) -> list[Rel]:
    rels = []
    for row in rows:
        label, from_raw = release_label(row)
        text = row["raw_name"] or row["title"] or ""
        parsed = parse(text)
        if not parsed.stem and row["title"] and row["title"] != text:
            title_stem = parse(row["title"]).stem
            parsed.stem = title_stem
        kind = classify(label or "", [row["title"] or "", row["raw_name"] or ""])[0]
        rels.append(Rel(row["id"], row["provider_series_id"], row["provider_key"],
                        row["parsed_number"], label, from_raw, text, parsed, kind))
    return rels


def plan(rels: list[Rel]) -> tuple[dict[int, list[Proposal]], dict[int, str], list[str]]:
    """Proposals per release id, unresolved reasons, and notes."""
    proposals: dict[int, list[Proposal]] = {}
    unresolved: dict[int, str] = {}
    segments, notes = find_offsets(rels)

    for r in rels:
        r.eff = r.number
        for seg in segments.get(r.ps_id, []):
            if r.number is not None and seg["start"] <= r.number <= seg["end"]:
                r.eff = r.number - seg["delta"]
                r.offset = seg
                r.label = label_from_number(r.eff)
                break

    raw_labels = {r.label for r in rels if r.label and r.from_raw and r.offset is None}
    # labels each source uses for story chapters: a notice or extra that
    # shares one is numbered over a real chapter, so it isn't placed
    story_labels: dict[int, set[str]] = defaultdict(set)
    for r in rels:
        if r.label and r.kind not in ("extra", "non_story"):
            story_labels[r.ps_id].add(r.label)
    groups: dict[int, list[Rel]] = defaultdict(list)
    for r in rels:
        if r.label is None or r.eff is None:
            unresolved[r.id] = "no chapter number"
            continue
        if r.parsed.range_end and r.parsed.number and _close(float(r.parsed.number), r.eff):
            start, end = int(float(r.parsed.number)), int(float(r.parsed.range_end))
            if 1 <= end - start <= 10 and float(r.parsed.number).is_integer():
                proposals[r.id] = [Proposal(str(n), "combined", None, "combined-range", {
                    "range": f"{start}-{end}", "why": f"title: {r.text[:80]}"}) for n in range(start, end + 1)]
                continue
        if r.kind in ("extra", "non_story"):
            if r.label in story_labels[r.ps_id]:
                what = "a notice" if r.kind == "non_story" else "an extra"
                unresolved[r.id] = (f"looks like {what} ({r.text[:60]}) numbered as chapter {r.label}, "
                                    "which this source also uses for a story chapter")
                continue
            proposals[r.id] = [_agreement(r)]
            continue
        groups[math.floor(r.eff)].append(r)

    for whole, items in groups.items():
        split = split_group(whole, items) if AUTO_SPLIT and (len({r.label for r in items}) > 1 or any(
            r.parsed.part for r in items)) else None
        if split is not None:
            props, unres = split
            for rid, p in props.items():
                proposals[rid] = [p]
            unresolved.update(unres)
            continue
        for r in items:
            if not r.from_raw and r.offset is None:
                twins = sorted(x for x in raw_labels if x != r.label and same_number(x, r.label))
                if twins:
                    unresolved[r.id] = (
                        f"number {r.label} could be {' or '.join([r.label, *twins])}: another source "
                        "writes these as different chapters")
                    continue
            proposals[r.id] = [_agreement(r)]
    return proposals, unresolved, notes


def _agreement(r: Rel) -> Proposal:
    if r.offset is not None:
        seg = r.offset
        return Proposal(r.label, "offset", None,
                        f"offset:{seg['delta']:+d}:{_fmt(seg['start'])}-{_fmt(seg['end'])}", {
                            "delta": seg["delta"], "range": f"{_fmt(seg['start'])}-{_fmt(seg['end'])}",
                            "anchors": seg["anchors"], "rule": seg["method"],
                            "source_number": r.number})
    return Proposal(r.label, "exact", None, "label-agreement" if r.from_raw else "number-agreement", {})


def _fmt(n: float) -> str:
    return label_from_number(n) or str(n)


def propose(conn: sqlite3.Connection, series_uuid: str) -> dict:
    """Rebuild automatic chapter rows and mappings for a series. Manual
    decisions (confirmed or rejected) are never changed."""
    now = utcnow()
    rows = conn.execute(
        "SELECT r.*, ps.provider_key FROM catalog_releases r"
        " JOIN catalog_provider_series ps ON ps.id = r.provider_series_id"
        " WHERE ps.series_uuid=? AND ps.active=1 AND r.listed=1",
        (series_uuid,),
    ).fetchall()
    manual = {r["release_id"] for r in conn.execute(
        "SELECT m.release_id FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
        " WHERE c.series_uuid=? AND m.decided_by='manual'", (series_uuid,))}
    # Patterns (different numbering, parts) are found from every release,
    # decided ones included: they are the anchors that show a site numbers
    # chapters differently. Only undecided releases get proposals. (Planning
    # without the decided ones re-proposed an offset site by plain number once
    # the other sites were confirmed.)
    all_rels = build_rels(rows)
    all_proposals, all_unresolved, notes = plan(all_rels)
    from .verify import record_shadow  # local: verify imports this module

    record_shadow(conn, series_uuid, all_rels, all_proposals, all_unresolved, manual)
    proposals = {rid: p for rid, p in all_proposals.items() if rid not in manual}
    unresolved = {rid: why for rid, why in all_unresolved.items() if rid not in manual}
    rels = [r for r in all_rels if r.id not in manual]

    agreeing: dict[str, set[str]] = defaultdict(set)
    titles: dict[str, list[str]] = defaultdict(list)
    by_id = {r.id: r for r in rels}
    for rid, props in proposals.items():
        for p in props:
            agreeing[p.label].add(by_id[rid].provider)
            titles[p.label].append(by_id[rid].text)

    chapter_uuid: dict[str, str] = {}
    for label in agreeing:
        cid = str(uuid.uuid5(uuid.UUID(series_uuid), f"chapter:{label}"))
        chapter_uuid[label] = cid
        kind = chapter_kind(label, titles[label])
        title = next((t for t in titles[label] if t), "")
        existing = conn.execute("SELECT * FROM catalog_chapters WHERE uuid=?", (cid,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO catalog_chapters (uuid, series_uuid, label, sort_key, title, kind,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, series_uuid, label, sort_key(label), title, kind, now, now))
        elif existing["decided_by"] == "auto" and (existing["kind"], existing["title"]) != (kind, title):
            conn.execute("UPDATE catalog_chapters SET kind=?, title=?, revision=revision+1, updated_at=?"
                         " WHERE uuid=?", (kind, title, now, cid))

    keep: set[tuple[int, str]] = set()
    for rid, props in proposals.items():
        for p in props:
            cid = chapter_uuid[p.label]
            keep.add((rid, cid))
            evidence = json.dumps({**p.evidence, "label": p.label,
                                   "providers_agreeing": sorted(agreeing[p.label])}, sort_keys=True)
            conn.execute(
                "INSERT INTO catalog_mappings (release_id, chapter_uuid, relation, part_index, state,"
                " method, evidence, algorithm_version, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'proposed', ?, ?, ?, ?, ?)"
                " ON CONFLICT (release_id, chapter_uuid) DO UPDATE SET"
                " revision=CASE WHEN evidence != excluded.evidence OR method != excluded.method"
                "   OR relation != excluded.relation OR part_index IS NOT excluded.part_index"
                "   THEN revision+1 ELSE revision END,"
                " updated_at=CASE WHEN evidence != excluded.evidence OR method != excluded.method"
                "   OR relation != excluded.relation OR part_index IS NOT excluded.part_index"
                "   THEN excluded.updated_at ELSE updated_at END,"
                " relation=excluded.relation, part_index=excluded.part_index,"
                " method=excluded.method, evidence=excluded.evidence,"
                " algorithm_version=excluded.algorithm_version"
                " WHERE decided_by='auto'",
                (rid, cid, p.relation, p.part_index, p.method, evidence, ALGORITHM_VERSION, now, now))

    listed = {r.id for r in rels}
    stale = [m["id"] for m in conn.execute(
        "SELECT m.id, m.release_id, m.chapter_uuid FROM catalog_mappings m"
        " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
        " WHERE c.series_uuid=? AND m.decided_by='auto'", (series_uuid,))
        if m["release_id"] in listed and (m["release_id"], m["chapter_uuid"]) not in keep]
    conn.executemany("DELETE FROM catalog_mappings WHERE id=?", [(i,) for i in stale])

    conn.execute(
        "DELETE FROM catalog_unresolved WHERE release_id IN (SELECT r.id FROM catalog_releases r"
        " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id WHERE ps.series_uuid=?)",
        (series_uuid,))
    conn.executemany(
        "INSERT INTO catalog_unresolved (release_id, reason, updated_at) VALUES (?, ?, ?)",
        [(rid, reason, now) for rid, reason in unresolved.items()])
    conn.execute(
        "DELETE FROM catalog_chapters WHERE series_uuid=? AND decided_by='auto' AND state='proposed'"
        " AND NOT EXISTS (SELECT 1 FROM catalog_mappings m WHERE m.chapter_uuid=catalog_chapters.uuid)",
        (series_uuid,))
    _reclassify(conn, series_uuid, now)
    from .verify import apply_auto  # local: verify imports this module

    apply_auto(conn, series_uuid)
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET"
                 " value=excluded.value", (f"notes:{series_uuid}", json.dumps(notes)))
    return {"chapters": len(chapter_uuid), "mapped": len(proposals), "unresolved": len(unresolved)}


def _reclassify(conn: sqlite3.Connection, series_uuid: str, now: str) -> None:
    """Every automatic chapter's kind, from all its sources' titles, including
    releases you confirmed by hand (those aren't re-proposed, so without this
    a chapter whose releases are all confirmed would keep an outdated kind).
    Only the kind changes; chapters you made by hand are untouched."""
    texts: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for row in conn.execute(
            "SELECT c.uuid, c.label, c.kind, r.raw_name, r.title FROM catalog_chapters c"
            " JOIN catalog_mappings m ON m.chapter_uuid=c.uuid"
            " JOIN catalog_releases r ON r.id=m.release_id"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " WHERE c.series_uuid=? AND c.decided_by='auto' AND c.state != 'rejected'"
            " AND m.state != 'rejected' AND ps.active=1 AND r.listed=1", (series_uuid,)):
        texts[(row["uuid"], row["label"], row["kind"])].append(row["raw_name"] or row["title"] or "")
    for (cid, label, old), titles in texts.items():
        kind = chapter_kind(label, titles)
        if kind != old:
            conn.execute("UPDATE catalog_chapters SET kind=?, revision=revision+1, updated_at=? WHERE uuid=?",
                         (kind, now, cid))
