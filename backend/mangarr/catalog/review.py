"""Manual decisions: reviewing proposals in bulk, mapping single releases,
and identity corrections. Every decision is logged, can be revoked, and is
never changed by automation (reconcile.propose skips decided releases)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .labels import label_from_number, normalize_label, sort_key
from .observations import SeriesRef, ensure_series
from .reconcile import propose
from .resets import RESET_PREFIX
from .resets import decide as decide_reset
from .resets import find as find_resets
from .store import CatalogStore, utcnow

RELATIONS = ("exact", "offset", "split_part", "combined", "partial", "extra")
NAMESPACES = ("mangaupdates", "anilist", "mangabaka", "myanimelist", "kitsu", "animeplanet")


WHOLE_PREFIX = "whole|"  # grouped "whole chapter or only part 1?": whole|all (or whole|<ps> per source)
WHOLE_ALL = "all"
# a part whose position is unclear is set aside (not asked) when its chapter is available whole
UNCLEAR_PART = ("doesn't say which part", "claim part")
LONELY_WAIT = timedelta(days=14)  # a chapter only one source lists waits this long for a second source


class ReviewError(ValueError):
    """The decision can't be applied as asked (shown to the user)."""


def _family(method: str) -> str:
    if method.startswith("offset:"):
        return method
    if method.startswith("split"):
        return "split"
    return method


def _log(conn, series_uuid: str, entity_type: str, entity_id, action: str,
         before=None, after=None, reason: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO catalog_decisions (series_uuid, entity_type, entity_id, action, before, after,"
        " decided_by, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, 'user', ?, ?)",
        (series_uuid, entity_type, str(entity_id), action, json.dumps(before or {}, sort_keys=True),
         json.dumps(after or {}, sort_keys=True), reason[:500], utcnow()))
    return cur.lastrowid


# --------------------------------------------------------------- attention

AGREE_KEY = "all|agree"
SPLIT_KEY = "all|split"
_AGREEMENT = ("label-agreement", "number-agreement")
MIN_SOURCES_FOR_LONELY = 3


def _series_rows(conn, series_uuid: str):
    return conn.execute(
        "SELECT m.id, m.method, m.state, m.decided_by, m.relation, m.part_index, c.label,"
        " r.id AS release_id, r.raw_label, r.raw_name, r.title, r.parsed_number, r.first_seen,"
        " ps.id AS ps_id, ps.provider_key, p.display_name"
        " FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
        " JOIN catalog_releases r ON r.id=m.release_id"
        " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
        " JOIN catalog_providers p ON p.key=ps.provider_key"
        " WHERE c.series_uuid=? AND ps.active=1 AND r.listed=1 AND c.state != 'rejected'",
        (series_uuid,)).fetchall()


def _lonely_labels(rows) -> set[str]:
    """Chapters only one source lists, when at least 3 sources answered:
    usually a notice, a duplicate or a site's own filler."""
    answered = {r["ps_id"] for r in rows}
    if len(answered) < MIN_SOURCES_FOR_LONELY:
        return set()
    by_label: dict[str, set[int]] = defaultdict(set)
    for r in rows:
        if r["state"] != "rejected":
            by_label[r["label"]].add(r["ps_id"])
    return {label for label, sources in by_label.items() if len(sources) == 1}


def _short(name: str) -> str:
    return name.removesuffix(" · Suwayomi")


def _text(r) -> str:
    return (r["raw_name"] or r["title"] or r["raw_label"] or "?")[:80]


def _age_over(first_seen: str | None, limit: timedelta, now: datetime) -> bool:
    try:
        when = datetime.fromisoformat(first_seen or "")
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return now - when >= limit


def deferred_keys(conn, series_uuid: str) -> set[str]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (f"deferred:{series_uuid}",)).fetchone()
    return set(json.loads(row["value"])) if row else set()


def set_deferred(store: CatalogStore, series_uuid: str, key: str, deferred: bool) -> dict:
    """"Not sure — decide later": the question stays, marked as put off, and
    stops blocking readiness. Nothing is decided."""
    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        keys = deferred_keys(conn, series_uuid)
        keys = keys | {key} if deferred else keys - {key}
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET"
                     " value=excluded.value", (f"deferred:{series_uuid}", json.dumps(sorted(keys))))
        _log(conn, series_uuid, "question", key, "defer" if deferred else "undefer")
    return {"key": key, "deferred": deferred}


def _whole_label(number) -> str | None:
    return str(int(number)) if number is not None else None


def attention(store: CatalogStore, series_uuid: str, *, owned: set[str] | None = None,
              now: datetime | None = None) -> list[dict]:
    """Everything that needs a decision, as plain sentences with answers.

    kinds: "agree" (sources agree: confirm in one go), "offset", "split",
    "combined" (one source's numbering pattern), "whole_or_part" (one
    source's single copies of chapters others release in parts, grouped),
    "lonely" (only one source lists the chapter), "unplaced" (a release the
    catalog couldn't place), "reset" (a site that restarts its numbering each
    season: number continuously?). Items put off carry ``deferred: True``.

    A chapter only one source lists waits for a second source: it is asked
    about only after LONELY_WAIT, and only if it isn't in ``owned`` (the
    chapter labels you have; None = unknown)."""
    now = now or datetime.now(timezone.utc)
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        deferred = deferred_keys(conn, series_uuid)
        rows = _series_rows(conn, series_uuid)
        unresolved = conn.execute(
            "SELECT u.reason, r.id AS release_id, r.raw_label, r.raw_name, r.title, r.parsed_number,"
            " ps.id AS ps_id, ps.provider_key, p.display_name FROM catalog_unresolved u"
            " JOIN catalog_releases r ON r.id=u.release_id"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " JOIN catalog_providers p ON p.key=ps.provider_key"
            " WHERE ps.series_uuid=? AND ps.active=1 AND r.listed=1"
            " ORDER BY r.parsed_number", (series_uuid,)).fetchall()
        resets = find_resets(conn, series_uuid)
    lonely = _lonely_labels(rows)
    open_rows = [r for r in rows if r["decided_by"] == "auto" and r["state"] == "proposed"]
    items: list[dict] = []

    agree = [r for r in open_rows if r["method"] in _AGREEMENT and r["label"] not in lonely]
    if agree:
        chapters = {r["label"] for r in agree}
        sources = {r["ps_id"] for r in agree}
        items.append({
            "key": AGREE_KEY, "kind": "agree", "count": len(agree),
            "chapters": len(chapters), "sources": len(sources),
            "sentence": (f"{len(sources)} source{'s' if len(sources) != 1 else ''} agree on "
                         f"{len(chapters)} chapter{'s' if len(chapters) != 1 else ''}. "
                         "Confirm them so downloads can use them?"),
        })

    split = [r for r in open_rows if _family(r["method"]) == "split"]
    if split:
        by_chapter: dict[str, set[int]] = defaultdict(set)
        parts: dict[str, int] = defaultdict(int)
        for r in split:
            by_chapter[r["label"]].add(r["ps_id"])
            parts[r["label"]] = max(parts[r["label"]], r["part_index"] or 0)
        chapters = sorted(by_chapter, key=sort_key)
        shown = ", ".join(f"{c} ({parts[c]} parts)" for c in chapters[:6]) + ("…" if len(chapters) > 6 else "")
        ex = sorted(split, key=lambda r: (sort_key(r["label"]), r["part_index"] or 0))[0]
        items.append({
            "key": SPLIT_KEY, "kind": "split", "count": len(split), "chapters": len(chapters),
            "sentence": (f"Some sources release chapter{'s' if len(chapters) != 1 else ''} {shown} in parts. "
                         f"For example, {_short(ex['display_name'] or ex['provider_key'])}'s “{_text(ex)}” is "
                         f"part {ex['part_index']} of chapter {ex['label']}. Match the parts that way?"),
        })

    groups: dict[tuple[int, str], list] = defaultdict(list)
    for r in open_rows:
        family = _family(r["method"])
        if family not in _AGREEMENT and family != "split":
            groups[(r["ps_id"], family)].append(r)
    for (ps_id, family), group in groups.items():
        group.sort(key=lambda r: (sort_key(r["label"]), r["part_index"] or 0))
        name = _short(group[0]["display_name"] or group[0]["provider_key"])
        ex = group[0]
        if family.startswith("offset:"):
            _, delta, rng = family.split(":", 2)
            n = int(delta)
            sentence = (f"{name} numbers chapters {abs(n)} {'higher' if n > 0 else 'lower'} than the "
                        f"other sources (its {rng}). For example, its “{_text(ex)}” is chapter "
                        f"{ex['label']}. Match them that way?")
            kind = "offset"
        else:
            sentence = (f"{name} has releases covering several chapters, like “{_text(ex)}”. "
                        "Match each to the chapters it covers?")
            kind = "combined"
        items.append({"key": f"{ps_id}|{family}", "kind": kind, "count": len(group), "sentence": sentence})

    answered = len({r["ps_id"] for r in rows})
    for r in sorted((r for r in rows if r["label"] in lonely and r["state"] != "rejected"
                     and r["method"] != "manual" and r["decided_by"] == "auto"
                     and _age_over(r["first_seen"], LONELY_WAIT, now)
                     and (owned is None or r["label"] not in owned)), key=lambda r: sort_key(r["label"])):
        name = _short(r["display_name"] or r["provider_key"])
        items.append({
            "key": f"release|{r['release_id']}", "kind": "lonely", "release_id": r["release_id"],
            "label": r["label"],
            "sentence": (f"Only {name} lists chapter {r['label']} (“{_text(r)}”), which you don't have; "
                         f"the other {answered - 1} sources still don't after two weeks. Keep it?"),
        })

    # one question per series: "are the single copies the whole chapters?"
    wholes = [u for u in unresolved
              if "whole chapter or only part 1" in u["reason"] and _whole_label(u["parsed_number"])]
    whole_labels = {_whole_label(u["parsed_number"]) for u in wholes}
    if wholes:
        names = sorted({_short(u["display_name"] or u["provider_key"]) for u in wholes})
        labels = sorted(whole_labels, key=sort_key)
        shown = ", ".join(labels[:8]) + ("…" if len(labels) > 8 else "")
        sites = ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
        items.append({
            "key": f"{WHOLE_PREFIX}{WHOLE_ALL}", "kind": "whole_or_part", "count": len(wholes),
            "chapters": len(labels), "sites": len(names),
            "sentence": (f"{sites} list{'s' if len(names) == 1 else ''} {len(labels)} "
                         f"chapter{'s' if len(labels) != 1 else ''} as a single release each ({shown}), "
                         "while other sites release them in parts. Are the single copies the whole chapters?"),
            "answers": {"accept": "Yes, whole chapters", "reject": "No, only part 1"},
        })
    grouped = {u["release_id"] for u in wholes}
    # chapters available whole: a part whose position is unclear isn't needed for them
    whole_labels |= {r["label"] for r in rows
                     if r["relation"] in ("exact", "offset") and r["state"] != "rejected"}

    for u in unresolved:
        if u["release_id"] in grouped:
            continue
        name = _short(u["display_name"] or u["provider_key"])
        number = u["parsed_number"]
        guess = None
        if number is not None:
            guess = str(int(number)) if "part" in u["reason"] else (label_from_number(number) or None)
        part_hint = "whole chapter or only part 1" in u["reason"]
        sentence = (f"{name} lists “{_text(u)}”, but other sources release chapter {guess} in parts. "
                    "Is this the whole chapter, or only part 1?" if part_hint
                    else f"{name}'s “{_text(u)}” couldn't be placed: {u['reason']}.")
        unclear_part = any(t in u["reason"] for t in UNCLEAR_PART)
        set_aside = unclear_part and guess in whole_labels
        if set_aside:
            sentence = (f"{name}'s “{_text(u)}” is one part of chapter {guess}, but its numbering doesn't say "
                        f"which part. Set aside: chapter {guess} is available whole.")
        items.append({
            "key": f"release|{u['release_id']}", "kind": "unplaced", "release_id": u["release_id"],
            "label": guess, "part_hint": part_hint, "sentence": sentence, "set_aside": set_aside,
        })
    # a site that restarts its numbering each season (asked per site)
    items.extend({k: v for k, v in r.items() if k != "moves"} for r in resets)
    for item in items:
        item["deferred"] = item["key"] in deferred
    return items


def patterns(store: CatalogStore, series_uuid: str) -> list[dict]:
    """Pattern-level items only (kept for the API)."""
    return [i for i in attention(store, series_uuid) if i["kind"] in ("agree", "offset", "split", "combined")]


def decide_whole(store: CatalogStore, series_uuid: str, ps_id: int | None, whole: bool,
                 expected_count: int | None = None) -> dict:
    """Answer the grouped "whole chapter or only part 1?" question, for one
    source or (ps_id None) every source: each such release becomes the
    whole chapter, or its part 1."""
    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        rows = [u for u in conn.execute(
            "SELECT u.reason, r.id AS release_id, r.parsed_number FROM catalog_unresolved u"
            " JOIN catalog_releases r ON r.id=u.release_id"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " WHERE ps.series_uuid=? AND (? IS NULL OR ps.id=?) AND ps.active=1 AND r.listed=1",
            (series_uuid, ps_id, ps_id)).fetchall()
            if "whole chapter or only part 1" in u["reason"] and _whole_label(u["parsed_number"])]
        if not rows:
            raise ReviewError("nothing left to decide for this question (it may have changed)")
        if expected_count is not None and expected_count != len(rows):
            raise ReviewError("the releases changed since you looked; reload and review again")
        now = utcnow()
        relation, part = ("exact", None) if whole else ("split_part", 1)
        for u in rows:
            label = _whole_label(u["parsed_number"])
            cid = str(uuid.uuid5(uuid.UUID(series_uuid), f"chapter:{label}"))
            conn.execute("DELETE FROM catalog_mappings WHERE release_id=?", (u["release_id"],))
            conn.execute(
                "INSERT INTO catalog_chapters (uuid, series_uuid, label, sort_key, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (uuid) DO UPDATE SET"
                " state=CASE WHEN state='rejected' THEN 'confirmed' ELSE state END",
                (cid, series_uuid, label, sort_key(label), now, now))
            conn.execute(
                "INSERT INTO catalog_mappings (release_id, chapter_uuid, relation, part_index, state,"
                " method, evidence, decided_by, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'confirmed', 'manual', ?, 'manual', ?, ?)",
                (u["release_id"], cid, relation, part,
                 json.dumps({"reason": "whole chapter" if whole else "part 1 only"}), now, now))
        key = f"{WHOLE_PREFIX}{WHOLE_ALL if ps_id is None else ps_id}"
        _log(conn, series_uuid, "pattern", key, "accept" if whole else "reject",
             after={"releases": [u["release_id"] for u in rows], "count": len(rows),
                    "as": "whole" if whole else "part 1"})
        propose(conn, series_uuid)
    return {"decided": len(rows), "state": "whole" if whole else "part 1"}


def decide_pattern(store: CatalogStore, series_uuid: str, key: str, accept: bool,
                   expected_count: int | None = None) -> dict:
    if key.startswith(RESET_PREFIX):
        try:
            ps_id = int(key[len(RESET_PREFIX):])
        except ValueError:
            raise ReviewError("unknown question") from None
        return decide_reset(store, series_uuid, ps_id, accept, expected_count)
    if key.startswith(WHOLE_PREFIX):
        rest = key[len(WHOLE_PREFIX):]
        try:
            ps_id = None if rest == WHOLE_ALL else int(rest)
        except ValueError:
            raise ReviewError("unknown question") from None
        return decide_whole(store, series_uuid, ps_id, accept, expected_count)
    if key in (AGREE_KEY, SPLIT_KEY):
        ps_id, family = None, key.split("|", 1)[1]
    else:
        try:
            ps_text, family = key.split("|", 1)
            ps_id = int(ps_text)
        except ValueError:
            raise ReviewError("unknown pattern") from None
    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        all_rows = _series_rows(conn, series_uuid)
        lonely = _lonely_labels(all_rows)
        rows = [r for r in all_rows if r["decided_by"] == "auto" and r["state"] == "proposed" and (
            (family == "agree" and r["method"] in _AGREEMENT and r["label"] not in lonely)
            or (family == "split" and ps_id is None and _family(r["method"]) == "split")
            or (ps_id is not None and r["ps_id"] == ps_id and _family(r["method"]) == family))]
        if not rows:
            raise ReviewError("nothing left to decide for this pattern (it may have changed)")
        if expected_count is not None and expected_count != len(rows):
            raise ReviewError("the proposals changed since you looked; reload and review again")
        state = "confirmed" if accept else "rejected"
        now = utcnow()
        conn.executemany(
            "UPDATE catalog_mappings SET state=?, decided_by='manual', revision=revision+1,"
            " updated_at=? WHERE id=?", [(state, now, r["id"]) for r in rows])
        _log(conn, series_uuid, "pattern", key, "accept" if accept else "reject",
             after={"mappings": [r["id"] for r in rows], "count": len(rows), "family": family})
        propose(conn, series_uuid)
    return {"decided": len(rows), "state": state}


# ----------------------------------------------------------------- releases

def _series_of_release(conn, release_id: int) -> str:
    row = conn.execute(
        "SELECT ps.series_uuid FROM catalog_releases r JOIN catalog_provider_series ps"
        " ON ps.id=r.provider_series_id WHERE r.id=?", (release_id,)).fetchone()
    if row is None:
        raise ReviewError("release not found")
    return row["series_uuid"]


def _mappings_of(conn, release_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT m.id, c.label, m.relation, m.part_index, m.state, m.decided_by FROM catalog_mappings m"
        " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid WHERE m.release_id=?", (release_id,))]


def map_release(store: CatalogStore, release_id: int, targets: list[dict], reason: str = "") -> dict:
    """Say which chapter(s) a release is. ``targets``: [{"label": "3",
    "part": 1 | None, "relation": "split_part"}] (several for a combined
    release). Replaces whatever the release was mapped to."""
    if not targets or len(targets) > 20:
        raise ReviewError("give between 1 and 20 chapters")
    clean = []
    for t in targets:
        label = normalize_label(str(t.get("label", "")).strip())
        if label is None:
            raise ReviewError(f"{t.get('label')!r} is not a chapter number")
        relation = t.get("relation") or ("split_part" if t.get("part") else "exact")
        if relation not in RELATIONS:
            raise ReviewError(f"relation must be one of {', '.join(RELATIONS)}")
        part = t.get("part")
        if part is not None and (not isinstance(part, int) or not 1 <= part <= 20):
            raise ReviewError("part must be a number from 1 to 20")
        if relation == "split_part" and part is None:
            raise ReviewError("a part needs its part number")
        clean.append((label, relation, part))
    if len(clean) > 1 and any(rel != "combined" for _, rel, _ in clean):
        raise ReviewError("several chapters for one release must all be 'combined'")
    with store.write() as conn:
        series_uuid = _series_of_release(conn, release_id)
        before = _mappings_of(conn, release_id)
        conn.execute("DELETE FROM catalog_mappings WHERE release_id=?", (release_id,))
        now = utcnow()
        for label, relation, part in clean:
            cid = str(uuid.uuid5(uuid.UUID(series_uuid), f"chapter:{label}"))
            conn.execute(
                "INSERT INTO catalog_chapters (uuid, series_uuid, label, sort_key, state, decided_by,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, 'confirmed', 'manual', ?, ?)"
                " ON CONFLICT (uuid) DO UPDATE SET state=CASE WHEN state='rejected' THEN 'confirmed'"
                " ELSE state END", (cid, series_uuid, label, sort_key(label), now, now))
            conn.execute(
                "INSERT INTO catalog_mappings (release_id, chapter_uuid, relation, part_index, state,"
                " method, evidence, decided_by, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'confirmed', 'manual', ?, 'manual', ?, ?)",
                (release_id, cid, relation, part, json.dumps({"reason": reason[:200]}), now, now))
        _log(conn, series_uuid, "release", release_id, "map", before={"mappings": before},
             after={"targets": [{"label": l, "relation": r, "part": p} for l, r, p in clean]},
             reason=reason)
        propose(conn, series_uuid)
    return {"release_id": release_id, "mapped": len(clean)}


def reject_release(store: CatalogStore, release_id: int, reason: str = "") -> dict:
    """"This release is not any chapter of this series" (or not one we can
    place): keeps automation from proposing it again."""
    with store.write() as conn:
        series_uuid = _series_of_release(conn, release_id)
        before = _mappings_of(conn, release_id)
        now = utcnow()
        if before:
            conn.execute("UPDATE catalog_mappings SET state='rejected', decided_by='manual',"
                         " revision=revision+1, updated_at=? WHERE release_id=?", (now, release_id))
        else:
            # nothing proposed for it: hold the rejection on a placeholder row
            cid = str(uuid.uuid5(uuid.UUID(series_uuid), "chapter:__rejected__"))
            conn.execute(
                "INSERT OR IGNORE INTO catalog_chapters (uuid, series_uuid, label, sort_key, state,"
                " decided_by, created_at, updated_at) VALUES (?, ?, '__rejected__', 1e18, 'rejected',"
                " 'manual', ?, ?)", (cid, series_uuid, now, now))
            conn.execute(
                "INSERT INTO catalog_mappings (release_id, chapter_uuid, state, method, decided_by,"
                " created_at, updated_at) VALUES (?, ?, 'rejected', 'manual', 'manual', ?, ?)",
                (release_id, cid, now, now))
        _log(conn, series_uuid, "release", release_id, "reject", before={"mappings": before}, reason=reason)
        propose(conn, series_uuid)
    return {"release_id": release_id, "rejected": True}


def clear_release(store: CatalogStore, release_id: int) -> dict:
    """Withdraw your decision for a release: automation proposes again."""
    with store.write() as conn:
        series_uuid = _series_of_release(conn, release_id)
        before = [m for m in _mappings_of(conn, release_id) if m["decided_by"] == "manual"]
        if not before:
            raise ReviewError("this release has no decision of yours")
        conn.execute("DELETE FROM catalog_mappings WHERE release_id=? AND decided_by='manual'", (release_id,))
        now = utcnow()
        conn.execute("UPDATE catalog_decisions SET revoked_at=? WHERE entity_type='release' AND entity_id=?"
                     " AND revoked_at IS NULL", (now, str(release_id)))
        _log(conn, series_uuid, "release", release_id, "clear", before={"mappings": before})
        propose(conn, series_uuid)
    return {"release_id": release_id, "cleared": len(before)}


def history(store: CatalogStore, series_uuid: str, limit: int = 50) -> list[dict]:
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        return [dict(r) for r in conn.execute(
            "SELECT id, entity_type, entity_id, action, before, after, reason, created_at, revoked_at"
            " FROM catalog_decisions WHERE series_uuid=? ORDER BY id DESC LIMIT ?", (series_uuid, limit))]


def rejected_releases(conn: sqlite3.Connection, series_uuid: str) -> list[dict]:
    """Listed releases you rejected (shown so the decision can be undone)."""
    return [dict(r) for r in conn.execute(
        "SELECT DISTINCT r.id AS release_id, r.raw_label, r.raw_name, r.title, r.parsed_number,"
        " r.group_name, ps.provider_key FROM catalog_mappings m"
        " JOIN catalog_releases r ON r.id=m.release_id"
        " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
        " WHERE ps.series_uuid=? AND ps.active=1 AND r.listed=1 AND m.decided_by='manual'"
        " AND m.state='rejected' AND NOT EXISTS (SELECT 1 FROM catalog_mappings x"
        "   WHERE x.release_id=r.id AND x.state != 'rejected')", (series_uuid,))]


# ----------------------------------------------------------------- identity

def record_identity(store: CatalogStore, ref: SeriesRef, namespace: str, value: str,
                    *, replaced: dict[str, object] | None = None, action: str = "fix-match") -> str:
    """A hand-picked or hand-confirmed entry: the ID becomes a manual fact
    for this series, and every ID it replaced (``replaced``: namespace ->
    old value) is recorded as rejected for it. Returns the catalog series
    uuid (for the link)."""
    if namespace not in NAMESPACES:
        raise ReviewError(f"unknown namespace {namespace}")
    value = str(value).strip()
    if not value:
        raise ReviewError("empty ID")
    replaced = {ns: str(v) for ns, v in (replaced or {}).items()
                if v not in (None, "") and ns in NAMESPACES and not (ns == namespace and str(v) == value)}
    with store.write() as conn:
        series_uuid = ensure_series(conn, store, ref)
        now = utcnow()
        upsert = (
            "INSERT INTO catalog_external_ids (series_uuid, namespace, external_id, verification,"
            " evidence, first_seen, last_verified) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (series_uuid, namespace, external_id) DO UPDATE SET"
            " verification=excluded.verification, evidence=excluded.evidence,"
            " last_verified=excluded.last_verified")
        conn.execute(upsert, (series_uuid, namespace, value, "manual", f"user: {action}", now, now))
        for ns, old in replaced.items():
            conn.execute(upsert, (series_uuid, ns, old, "rejected",
                                  f"user: replaced by {namespace} {value}", now, now))
        conn.execute("UPDATE catalog_series SET identity_state='manual', revision=revision+1, updated_at=?"
                     " WHERE uuid=?", (now, series_uuid))
        _log(conn, series_uuid, "series", series_uuid, action, before=replaced, after={namespace: value})
    return series_uuid
