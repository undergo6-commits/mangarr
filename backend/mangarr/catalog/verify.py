"""Automatic verification, shadow mode (Batch 4).

Rules that say when a proposed mapping is reliable enough to be confirmed
without asking. In shadow mode they decide nothing: they are measured
against the decisions you made (``backtest``) so they only go live once
they agree with you. Downloads keep using hand-confirmed mappings only
(acquisition requires decided_by='manual') until that is switched on.

Rules (RULE_VERSION 1):
  agree    exact label agreement, listed by at least MIN_SITES different
           sites, not an extra or notice, and nothing unplaced claims the
           same chapter number
  offset   a different-numbering match backed by at least
           MIN_OFFSET_ANCHORS chapters whose titles line up
  next     the next whole chapter on a site whose numbering you already
           confirmed as plain (at least MIN_TRACK chapters, no offset),
           so a new chapter doesn't wait a week for a second site
Agreement alone is weak evidence (sites copy each other), which is why it
is measured before it is trusted.
"""

from __future__ import annotations

import math
from collections import defaultdict

from .reconcile import Proposal, Rel, build_rels, plan
from .store import CatalogStore

RULE_VERSION = 1
MIN_SITES = 2
MIN_OFFSET_ANCHORS = 8
MIN_TRACK = 10
AGREEMENT = ("label-agreement", "number-agreement")


def _whole(label: str | None) -> int | None:
    return int(label) if label and label.isdigit() else None


def verdicts(rels: list[Rel], proposals: dict[int, list[Proposal]], unresolved: dict[int, str],
             track: dict[int, dict] | None = None) -> dict[int, tuple[str, str]]:
    """{release id: (rule, why)} for proposals a rule would confirm.
    ``track``: per provider entry id, {"plain": n confirmed plain chapters,
    "offset": n confirmed offset chapters, "max": highest whole label}."""
    by_id = {r.id: r for r in rels}
    sites: dict[str, set[str]] = defaultdict(set)
    for rid, props in proposals.items():
        if len(props) == 1:
            sites[props[0].label].add(by_id[rid].provider)
    contested = {str(math.floor(by_id[rid].number)) for rid in unresolved
                 if rid in by_id and by_id[rid].number is not None}
    out: dict[int, tuple[str, str]] = {}
    for rid, props in proposals.items():
        if len(props) != 1 or rid not in by_id:
            continue
        p, r = props[0], by_id[rid]
        if r.kind in ("extra", "non_story"):
            continue
        n_sites = len(sites[p.label])
        if p.relation == "exact" and p.method in AGREEMENT:
            if n_sites >= MIN_SITES and p.label not in contested:
                out[rid] = ("agree", f"{n_sites} sites list chapter {p.label}")
            elif n_sites == 1 and track is not None:
                t = track.get(r.ps_id) or {}
                whole = _whole(p.label)
                if (whole is not None and t.get("plain", 0) >= MIN_TRACK and not t.get("offset")
                        and t.get("max") is not None and whole == t["max"] + 1):
                    out[rid] = ("next", f"next chapter after {t['max']} on a site whose numbering you confirmed")
        elif p.relation == "offset":
            anchors = int(p.evidence.get("anchors") or 0)
            if anchors >= MIN_OFFSET_ANCHORS:
                out[rid] = ("offset", f"{anchors} chapter titles line up")
    return out


def _track(conn, series_uuid: str, exclude: set[int] = frozenset()) -> dict[int, dict]:
    """Per provider entry, what you confirmed about its numbering."""
    out: dict[int, dict] = defaultdict(lambda: {"plain": 0, "offset": 0, "max": None})
    for row in conn.execute(
            "SELECT r.id, r.provider_series_id ps, r.raw_label, r.parsed_number, m.relation, c.label"
            " FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
            " JOIN catalog_releases r ON r.id=m.release_id"
            " WHERE c.series_uuid=? AND m.decided_by='manual' AND m.state='confirmed'", (series_uuid,)):
        if row["id"] in exclude:
            continue
        t = out[row["ps"]]
        if row["relation"] == "offset":
            t["offset"] += 1
        elif row["relation"] == "exact":
            t["plain"] += 1
            whole = _whole(row["label"])
            if whole is not None and (t["max"] is None or whole > t["max"]):
                t["max"] = whole
    return dict(out)


def backtest(store: CatalogStore, series_uuid: str) -> dict:
    """Would the rules have confirmed what you decided? Proposals are made
    from scratch (ignoring decisions), then each rule's verdict is compared
    with your decision for that release:
      agrees        the rule confirms the chapter you confirmed
      contradicts   the rule confirms another chapter, or a release you
                    rejected (these must be zero before a rule goes live)
      left_to_you   the rule wouldn't decide; you did
    ``hand`` counts only decisions made one release at a time (or rejected);
    ``bulk`` counts confirmations made by accepting a pattern question.
    The "next" rule is tested on each site's latest confirmed chapter."""
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        rows = conn.execute(
            "SELECT r.*, ps.provider_key FROM catalog_releases r"
            " JOIN catalog_provider_series ps ON ps.id = r.provider_series_id"
            " WHERE ps.series_uuid=? AND ps.active=1 AND r.listed=1", (series_uuid,)).fetchall()
        decided = {}
        for m in conn.execute(
                "SELECT m.release_id, m.state, m.method, c.label FROM catalog_mappings m"
                " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
                " WHERE c.series_uuid=? AND m.decided_by='manual'", (series_uuid,)):
            decided.setdefault(m["release_id"], []).append(m)
        rels = build_rels(rows)
        proposals, unresolved, _ = plan(rels)
        # "next": each site's latest confirmed whole chapter, judged without itself
        latest: dict[int, tuple[int, int]] = {}
        for r in rels:
            ms = decided.get(r.id) or []
            whole = _whole(ms[0]["label"]) if len(ms) == 1 and ms[0]["state"] == "confirmed" else None
            if whole is not None and (r.ps_id not in latest or whole > latest[r.ps_id][0]):
                latest[r.ps_id] = (whole, r.id)
        held_out = {rid for _, rid in latest.values()}
        track = _track(conn, series_uuid, exclude=held_out)
    verdict = verdicts(rels, proposals, unresolved)
    # the held-out latest chapters, as if they were new and only on their site
    nxt: dict[int, tuple[str, str]] = {}
    for _, rid in latest.values():
        props = proposals.get(rid) or []
        if props:
            v = verdicts([r for r in rels if r.id == rid], {rid: props}, {}, track)
            if v.get(rid, ("",))[0] == "next":
                nxt[rid] = v[rid]
    stats: dict = defaultdict(lambda: defaultdict(int))
    examples: list[dict] = []
    by_id = {r.id: r for r in rels}

    def judge(rid: int, ms: list, rule: tuple[str, str] | None) -> None:
        hand = any(m["method"] == "manual" or m["state"] == "rejected" for m in ms)
        bucket = "hand" if hand else "bulk"
        if rule is None:
            stats["left_to_you"][bucket] += 1
            return
        confirmed = {m["label"] for m in ms if m["state"] == "confirmed"}
        proposed = (proposals.get(rid) or [Proposal(label="?")])[0].label
        if confirmed == {proposed}:
            stats[f"agrees:{rule[0]}"][bucket] += 1
        else:
            stats[f"contradicts:{rule[0]}"][bucket] += 1
            if len(examples) < 5:
                examples.append({"release": by_id[rid].text[:60], "site": by_id[rid].provider,
                                 "rule": rule[0], "rule_says": proposed,
                                 "you_said": sorted(confirmed) or "rejected"})

    for rid, ms in decided.items():
        if rid in by_id:
            judge(rid, ms, verdict.get(rid))
            if rid in nxt:
                judge(rid, ms, nxt[rid])
    return {"stats": {k: dict(v) for k, v in stats.items()}, "examples": examples}
