"""Is a series ready for the catalog to manage its downloads? (Batch 2.5)

Readiness is worked out from what the catalog knows each time it is asked,
so it can never go stale. The one stored input is the last full collection
of the series (catalog_collection), kept apart from the series link: being
linked never counts as being collected.

States, in plain words:
  not_checked   never fully collected
  insufficient  collected, but no source answered or no chapters are known
  update_needed the last collection was partial, failed or is old
  needs_review  there are open questions (or the series identity is unknown)
  ready         nothing open; ``bulk_ok`` additionally means nothing is held
                for parts, so a bulk switch may include it

Readiness says the catalog understands the series, not that the collection
is complete: a ready series can still be missing most of its chapters.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .acquisition import HELD_EXTRA, HELD_PARTS, build_plan
from .review import attention
from .store import CatalogStore, utcnow

COMPLETE, PARTIAL, FAILED = "complete", "partial", "failed"
STALE_AFTER = timedelta(days=30)
STATES = ("not_checked", "insufficient", "update_needed", "needs_review", "ready")


def record_collection(store: CatalogStore, series_uuid: str, outcome: str,
                      sources_total: int, sources_ok: int, detail: str = "") -> None:
    if outcome not in (COMPLETE, PARTIAL, FAILED):
        raise ValueError(f"unknown collection outcome {outcome!r}")
    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        conn.execute(
            "INSERT INTO catalog_collection (series_uuid, collected_at, outcome, sources_total,"
            " sources_ok, detail) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (series_uuid) DO UPDATE SET"
            " collected_at=excluded.collected_at, outcome=excluded.outcome,"
            " sources_total=excluded.sources_total, sources_ok=excluded.sources_ok,"
            " detail=excluded.detail",
            (series_uuid, utcnow(), outcome, sources_total, sources_ok, detail[:1000]))


def collected_complete(store: CatalogStore) -> set[str]:
    """Series uuids whose last full collection was complete."""
    with store.read() as conn:
        return {r["series_uuid"] for r in conn.execute(
            "SELECT series_uuid FROM catalog_collection WHERE outcome='complete'")}


def _identity(conn, series_uuid: str) -> str:
    row = conn.execute("SELECT identity_state FROM catalog_series WHERE uuid=?", (series_uuid,)).fetchone()
    if row is None:
        return "unknown"
    ids = conn.execute(
        "SELECT verification FROM catalog_external_ids WHERE series_uuid=? AND verification != 'rejected'",
        (series_uuid,)).fetchall()
    if row["identity_state"] == "manual" or any(r["verification"] == "manual" for r in ids):
        return "manual"
    return "matched" if ids else "unknown"


def _stale(collected_at: str, now: datetime) -> bool:
    try:
        when = datetime.fromisoformat(collected_at)
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return now - when > STALE_AFTER


def readiness(store: CatalogStore, series_uuid: str, *, now: datetime | None = None,
              owned: set[str] | None = None) -> dict:
    """``owned``: chapter labels you have (None = unknown): a chapter only one
    source lists is asked about only when you're missing it."""
    now = now or datetime.now(timezone.utc)
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        identity = _identity(conn, series_uuid)
        coll = conn.execute("SELECT * FROM catalog_collection WHERE series_uuid=?", (series_uuid,)).fetchone()
        known = conn.execute(
            "SELECT COUNT(*) FROM catalog_chapters WHERE series_uuid=? AND state != 'rejected'",
            (series_uuid,)).fetchone()[0]
    all_items = attention(store, series_uuid, owned=owned, now=now)
    items = [i for i in all_items if not i.get("deferred") and not i.get("set_aside")]
    put_off = sum(1 for i in all_items if i.get("deferred"))
    set_aside = sum(1 for i in all_items if i.get("set_aside") and not i.get("deferred"))
    kinds: dict[str, int] = {}
    for i in items:
        kinds[i["kind"]] = kinds.get(i["kind"], 0) + 1
    agree = next(({k: i.get(k) for k in ("count", "chapters", "sources")}
                  for i in items if i["kind"] == "agree"), None)
    split = next(({k: i.get(k) for k in ("count", "chapters")}
                  for i in items if i["kind"] == "split"), None)
    whole = next(({k: i.get(k) for k in ("key", "count", "chapters", "sites", "sentence", "answers")}
                  for i in items if i["kind"] == "whole_or_part"), None)
    plan = build_plan(store, series_uuid)
    chapters = list(plan.chapters.values())
    held_parts = sum(1 for c in chapters if c.held == HELD_PARTS)
    held_extras = sum(1 for c in chapters if c.held == HELD_EXTRA)
    downloadable = sum(1 for c in chapters if c.releases)

    reasons: list[str] = []
    collection = None
    if coll is None:
        state = "not_checked"
        reasons.append("Sources haven't been fully checked yet.")
    else:
        collection = {k: coll[k] for k in ("outcome", "collected_at", "sources_total", "sources_ok")}
        if coll["sources_ok"] == 0 or known == 0:
            state = "insufficient"
            reasons.append("No source returned a chapter list." if coll["sources_ok"] == 0
                           else "No chapters are known for this series yet.")
        elif coll["outcome"] != COMPLETE:
            state = "update_needed"
            reasons.append(f"The last check reached {coll['sources_ok']} of {coll['sources_total']} sources.")
        elif _stale(coll["collected_at"], now):
            state = "update_needed"
            reasons.append("Sources were last checked over 30 days ago.")
        else:
            state = "ready"
    if state in ("ready", "update_needed"):
        if items:
            state = "needs_review"
        elif identity == "unknown":
            state = "needs_review"
    if items:
        reasons.append(f"{len(items)} question{'s' if len(items) != 1 else ''} need your decision.")
    if identity == "unknown":
        reasons.append("The series isn't matched to a reference entry yet.")
    if state == "ready" and downloadable == 0:
        state = "needs_review"
        reasons.append("No chapter has a confirmed release to download.")
    if put_off:
        reasons.append(f"{put_off} question{'s' if put_off != 1 else ''} put off for later.")
    if held_parts:
        reasons.append(f"{held_parts} chapter{'s are' if held_parts != 1 else ' is'} only available in parts.")
    return {
        "state": state,
        "bulk_ok": state == "ready" and held_parts == 0,
        "reasons": reasons,
        "identity": identity,
        "collection": collection,
        "questions": len(items),
        "put_off": put_off,
        "set_aside": set_aside,
        "split": split,
        "whole": whole,
        "kinds": kinds,
        "agree": agree,
        "releases_to_review": sum(int(i.get("count", 1)) for i in items),
        "chapters": len(chapters),
        "downloadable": downloadable,
        "held_parts": held_parts,
        "held_extras": held_extras,
    }


def known_labels(store: CatalogStore, series_uuid: str) -> set[str]:
    """Every chapter label any source lists for the series, decided or not
    (waiting for a second source, unplaced, proposed). A wanted chapter that
    isn't in here is one no site lists: only those are leftovers."""
    from .labels import label_from_number

    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        labels = {r["label"] for r in conn.execute(
            "SELECT label FROM catalog_chapters WHERE series_uuid=? AND state != 'rejected'", (series_uuid,))}
        for r in conn.execute(
                "SELECT r.parsed_number FROM catalog_releases r"
                " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
                " WHERE ps.series_uuid=? AND ps.active=1 AND r.listed=1", (series_uuid,)):
            label = label_from_number(r["parsed_number"])
            if label:
                labels.add(label)
    return labels
