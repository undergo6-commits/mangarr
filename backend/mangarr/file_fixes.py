"""Fork (catalog step 6.2): fix files that don't match.

The catalog file check (catalog_bridge.check_series_files) records, per
chapter file, which catalog chapter the evidence says it is. A file whose
evidence names one other chapter ("Don't match") is fixed here, as the user
decided on 2026-12-10:

- it is linked to the chapter the evidence names and renamed to that
  chapter's name, in its own folder (the scanner reads chapter numbers from
  file names, so the name has to say the right number too);
- when that chapter already keeps a file, or another file is also that
  chapter, the extra file is moved to a "_set aside" folder next to it.
  Nothing is ever deleted, and the scanner ignores that folder;
- the chapter the file was wrongly linked to becomes missing, and normal
  monitoring downloads it (on a managed series only from confirmed releases);
- nothing changes until Apply. Each applied series writes a journal under
  <data_dir>/file-fixes/ and a history entry, and can be undone.

Files whose evidence says "part of a chapter", "two chapters together" or
names several chapters stay flagged and are never touched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

MOVE, SET_ASIDE, SKIP = "move", "set_aside", "skip"
# stronger evidence wins when several files claim one chapter
_HOW_RANK = {"download": 0, "file name": 1, "site numbering": 2, "title": 3}
FIXED = "fixed"  # file_check "how" prefix for files this module relinked


@dataclass
class FixItem:
    action: str              # move | set_aside | skip
    file: str                # the file's current path
    from_id: int             # the chapter row it is linked to now
    from_number: float
    label: str               # the catalog chapter the evidence names
    how: str = ""            # the evidence (see catalog/filecheck.py)
    to_id: int | None = None
    to_number: float | None = None
    new_path: str = ""
    reason: str = ""
    status: str = ""         # after apply: done | error

    @property
    def name(self) -> str:
        return Path(self.file).name

    def out(self) -> dict:
        data = asdict(self)
        data["name"] = self.name
        data["new_name"] = Path(self.new_path).name if self.new_path else ""
        return data


def journal_dir() -> Path:
    from .catalog.service import get_catalog

    return get_catalog().folder.parent / "file-fixes"


# ---------------------------------------------------------------- planning

def plan(series, labels: dict[str, str], templates: tuple[str, str]) -> list[FixItem]:
    """What fixing this series' "Don't match" files would do. Blocking: it
    looks at the disk. ``labels``: catalog chapter uuid -> label."""
    from .catalog_bridge import file_flag
    from .library.matcher import SET_ASIDE_DIR
    from .library.naming import chapter_filename

    chapters = list(series.chapters)
    by_path: dict[str, list] = defaultdict(list)
    for c in chapters:
        if c.downloaded and c.file_path:
            by_path[c.file_path].append(c)
    rows_by_label: dict[str, list] = defaultdict(list)
    for c in chapters:
        label = labels.get(c.canonical_uuid or "")
        if label is not None:
            rows_by_label[label].append(c)

    items: list[FixItem] = []
    movers: list[tuple[object, object, FixItem]] = []
    for c in sorted(chapters, key=lambda c: c.number):
        if c.excluded:
            continue
        flag = file_flag(c)
        if not flag or flag.get("v") != "disagree":
            continue
        found = flag.get("labels") or []
        item = FixItem(SKIP, c.file_path, c.id, c.number, ", ".join(found), flag.get("how", ""))
        items.append(item)
        if len(found) != 1:
            item.reason = "the evidence names more than one chapter"
            continue
        if len(by_path[c.file_path]) > 1:
            item.reason = "the file is linked to several chapters"
            continue
        if not Path(c.file_path).exists():
            item.reason = "the file isn't on disk"
            continue
        targets = [t for t in rows_by_label.get(found[0], []) if t.id != c.id]
        kept = [t for t in targets if not t.excluded]
        if not targets:
            item.reason = f"chapter {found[0]} isn't in the chapter list"
            continue
        if not kept:
            item.reason = f"chapter {found[0]} is excluded"
            continue
        if len(kept) > 1:
            item.reason = f"more than one row is chapter {found[0]}"
            continue
        target = kept[0]
        item.to_id, item.to_number = target.id, target.number
        movers.append((c, target, item))

    leaving = {c.id for c, _, _ in movers}
    claims: dict[int, list[tuple[object, object, FixItem]]] = defaultdict(list)
    for entry in movers:
        claims[entry[1].id].append(entry)
    moving_away = {item.file for _, _, item in movers}
    for claimants in claims.values():
        target = claimants[0][1]
        occupied = bool(target.downloaded and target.file_path and target.id not in leaving
                        and Path(target.file_path).exists())
        claimants.sort(key=lambda e: (_HOW_RANK.get(e[2].how, 9), e[0].number))
        for n, (c, _, item) in enumerate(claimants):
            src = Path(item.file)
            if occupied or n > 0:
                item.action = SET_ASIDE
                item.reason = (f"chapter {item.label} already has a file" if occupied
                               else f"another file is also chapter {item.label}")
                item.new_path = str(_free(src.parent / SET_ASIDE_DIR / src.name))
                continue
            ext = "" if src.is_dir() else src.suffix.lower()
            name = chapter_filename(templates[0], templates[1], series.title,
                                    target.number, target.volume, target.title, ext=ext)
            dst = src.parent / name
            if dst != src and _exists(dst) and str(dst) not in moving_away and not _same(src, dst):
                item.reason = f"a file named {name} is already there"
                continue
            item.action, item.new_path = MOVE, str(dst)
    items.sort(key=lambda i: i.from_number)
    return items


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _same(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False


def _free(path: Path) -> Path:
    """``path``, or "name (2)" etc. when something is already there."""
    if not _exists(path):
        return path
    n = 2
    while True:
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        if not _exists(candidate):
            return candidate
        n += 1


# ---------------------------------------------------------------- disk

def move_files(items: list[FixItem]) -> None:
    """Carry out the moves of a plan; sets each item's status. Renames go
    through a temporary name first, so files can trade names (a series
    whose files are all one number off) without overwriting each other.
    Never overwrites and never deletes."""
    temps: list[tuple[FixItem, Path]] = []
    for item in items:
        if item.action == SKIP:
            continue
        src, dst = Path(item.file), Path(item.new_path)
        try:
            if not _exists(src):
                raise OSError("the file is gone")
            if item.action == SET_ASIDE:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst = _free(dst)
                item.new_path = str(dst)
                shutil.move(str(src), str(dst))
                item.status = "done"
            else:
                tmp = src.with_name(f".mangarr-fix-{uuid.uuid4().hex[:8]}-{src.name}")
                shutil.move(str(src), str(tmp))
                temps.append((item, tmp))
        except OSError as exc:
            item.status, item.reason = "error", str(exc)
    for item, tmp in temps:
        dst = Path(item.new_path)
        try:
            if _exists(dst):
                raise OSError(f"{dst.name} appeared meanwhile")
            shutil.move(str(tmp), str(dst))
            item.status = "done"
        except OSError as exc:
            item.status, item.reason = "error", str(exc)
            try:
                shutil.move(str(tmp), item.file)  # put it back where it was
            except OSError:
                log.error("file fix: %s left at %s", item.file, tmp)
                item.reason += f" (left at {tmp.name})"


# ---------------------------------------------------------------- rows

_ROW_FIELDS = ("downloaded", "file_path", "file_source", "file_group", "pdf_mapping", "file_check")


def _row_state(c) -> dict:
    return {f: getattr(c, f) for f in _ROW_FIELDS}


def _restore(c, state: dict) -> None:
    c.file_path = state["file_path"]  # first: the validator clears provenance
    for f in _ROW_FIELDS:
        setattr(c, f, state[f])


def relink(chapters: dict[int, object], items: list[FixItem]) -> None:
    """Point the rows at the moved files (after move_files)."""
    done = [i for i in items if i.status == "done"]
    origin = {i.from_id: (chapters[i.from_id].file_source, chapters[i.from_id].file_group) for i in done}
    for item in done:
        c = chapters[item.from_id]
        if c.file_path == item.file:
            c.file_path = ""
            c.downloaded = False
            c.file_check = ""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for item in done:
        if item.action != MOVE:
            continue
        t = chapters[item.to_id]
        t.file_path = item.new_path
        t.downloaded = True
        # same file: where it came from still holds
        t.file_source, t.file_group = origin[item.from_id]
        t.file_check = json.dumps({"v": "verified", "labels": [item.label], "how": f"{FIXED}: {item.how}",
                                   "path": item.new_path, "at": now})


def _summary(items: list[FixItem]) -> str:
    def num(x):
        return f"{x:g}"

    moved = [i for i in items if i.status == "done" and i.action == MOVE]
    aside = [i for i in items if i.status == "done" and i.action == SET_ASIDE]
    parts = []
    if moved:
        parts.append(f"relinked and renamed {len(moved)} file(s): "
                     + ", ".join(f"{num(i.from_number)} → {i.label}" for i in moved))
    if aside:
        parts.append(f"set aside {len(aside)}: " + ", ".join(f"{i.name} (chapter {i.label})" for i in aside))
    return "; ".join(parts)


# ---------------------------------------------------------------- app side

async def _load(session, series_id: int):
    from .jobs.tasks import _load_series

    return await _load_series(session, series_id)


async def _labels(series) -> dict[str, str]:
    from .catalog.filecheck import chapter_labels
    from .catalog.service import get_catalog

    if not series.catalog_uuid:
        return {}
    return await asyncio.to_thread(chapter_labels, get_catalog().store, series.catalog_uuid)


async def _plan_loaded(session, series) -> list[FixItem]:
    from . import settings_service
    from .library.naming import templates_for

    values = await settings_service.get_all(session)
    labels = await _labels(series)
    return await asyncio.to_thread(plan, series, labels, templates_for(series, values))


async def preview_series(series_id: int) -> dict:
    from .db import session_scope
    from .jobs.tasks import library_root_unavailable

    async with session_scope() as session:
        series = await _load(session, series_id)
        if series is None:
            raise ValueError("no such series")
        reason = await library_root_unavailable(session, series)
        items = [] if reason else await _plan_loaded(session, series)
    return _series_out(series, items, reason)


def _series_out(series, items: list[FixItem], reason: str = "") -> dict:
    return {"series_id": series.id, "series": series.title, "unavailable": reason,
            "move": sum(1 for i in items if i.action == MOVE),
            "set_aside": sum(1 for i in items if i.action == SET_ASIDE),
            "skip": sum(1 for i in items if i.action == SKIP),
            "items": [i.out() for i in items]}


async def flagged_series() -> list[int]:
    """Series with at least one file whose evidence names another chapter."""
    from sqlalchemy import select

    from .db import session_scope
    from .models import Chapter, Series

    async with session_scope() as session:
        rows = (await session.execute(
            select(Chapter.series_id).join(Series, Series.id == Chapter.series_id)
            .where(Chapter.downloaded.is_(True), Chapter.file_check.like('%"disagree"%'),
                   Series.catalog_uuid.is_not(None), Series.deletion_pending.is_(False))
            .distinct())).all()
    return [r[0] for r in rows]


async def preview_all() -> dict:
    out = []
    for series_id in await flagged_series():
        try:
            entry = await preview_series(series_id)
        except ValueError:
            continue
        if entry["items"]:
            out.append(entry)
    out.sort(key=lambda e: e["series"].casefold())
    return {"series": out,
            "move": sum(e["move"] for e in out), "set_aside": sum(e["set_aside"] for e in out),
            "skip": sum(e["skip"] for e in out)}


async def apply_series(series_id: int) -> dict:
    """Plan again and fix one series' files. Returns the journal entry."""
    from . import kavita_sync, settings_service
    from .db import session_scope
    from .jobs.tasks import library_root_unavailable, series_lock
    from .metadata_issues import manual_archive_lock, relocate_archive_issues
    from .models import HistoryEvent

    async with series_lock(series_id), manual_archive_lock, session_scope() as session:
        series = await _load(session, series_id)
        if series is None:
            raise ValueError("no such series")
        reason = await library_root_unavailable(session, series)
        if reason:
            raise ValueError(f"the library folder isn't available: {reason}")
        items = await _plan_loaded(session, series)
        acting = [i for i in items if i.action != SKIP]
        if not acting:
            return {"id": None, "series_id": series_id, "series": series.title, "done": 0, "errors": 0}
        chapters = {c.id: c for c in series.chapters}
        touched = {i.from_id for i in acting} | {i.to_id for i in acting if i.to_id is not None}
        before = {cid: _row_state(chapters[cid]) for cid in touched}
        await asyncio.to_thread(move_files, acting)
        relink(chapters, acting)
        moved = [(i.file, i.new_path) for i in acting if i.status == "done"]
        await relocate_archive_issues(session, series_id, moved)
        entry = {
            "id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6],
            "series_id": series_id, "series": series.title,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "items": [asdict(i) for i in acting],
            "before": {str(k): v for k, v in before.items()},
            "after": {str(cid): _row_state(chapters[cid]) for cid in touched},
            "undone": False,
        }
        done = sum(1 for i in acting if i.status == "done")
        errors = sum(1 for i in acting if i.status == "error")
        if done:
            summary = _summary(acting)
            session.add(HistoryEvent(series_id=series_id, event="catalog_file_fix",
                                     detail=f"Fix files that don't match: {summary}"[:1000]))
            await asyncio.to_thread(_write_journal, entry)
        await session.commit()
        values = await settings_service.get_all(session)
    if done:
        kavita_sync.notify(values, series_id, "renamed")
        log.info("file fix: %s: %s", series.title, _summary(acting))
    return {"id": entry["id"] if done else None, "series_id": series_id, "series": series.title,
            "done": done, "errors": errors,
            "problems": [{"name": i.name, "reason": i.reason} for i in acting if i.status == "error"]}


def _write_journal(entry: dict) -> None:
    folder = journal_dir()
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".{entry['id']}.json"
    tmp.write_text(json.dumps(entry, indent=1), encoding="utf-8")
    tmp.replace(folder / f"{entry['id']}.json")


def _read_journal(fix_id: str) -> dict:
    if not fix_id or "/" in fix_id or "\\" in fix_id or fix_id.startswith("."):
        raise ValueError("no such fix")
    path = journal_dir() / f"{fix_id}.json"
    if not path.exists():
        raise ValueError("no such fix")
    return json.loads(path.read_text(encoding="utf-8"))


def recent(limit: int = 50) -> list[dict]:
    folder = journal_dir()
    if not folder.exists():
        return []
    out = []
    for path in sorted(folder.glob("[!.]*.json"), reverse=True)[:limit]:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = [FixItem(**i) for i in entry.get("items", [])]
        out.append({"id": entry["id"], "series_id": entry["series_id"], "series": entry["series"],
                    "at": entry["at"], "undone": entry.get("undone", False),
                    "summary": _summary(items)})
    return out


async def undo(fix_id: str) -> dict:
    """Put the files back and restore the rows a fix changed, where nothing
    else has changed them since."""
    from .db import session_scope
    from .jobs.tasks import series_lock
    from .metadata_issues import manual_archive_lock, relocate_archive_issues
    from .models import HistoryEvent

    entry = await asyncio.to_thread(_read_journal, fix_id)
    if entry.get("undone"):
        raise ValueError("this fix was already undone")
    series_id = entry["series_id"]
    problems: list[str] = []
    async with series_lock(series_id), manual_archive_lock, session_scope() as session:
        series = await _load(session, series_id)
        if series is None:
            raise ValueError("the series is gone")
        items = [FixItem(**i) for i in entry["items"]]
        back = [FixItem(i.action, i.new_path, i.from_id, i.from_number, i.label, new_path=i.file)
                for i in items if i.status == "done"]
        for b in back:
            b.action = MOVE  # a straight move back to the old name
            if _exists(Path(b.new_path)):
                b.action, b.status = SKIP, "error"
                b.reason = f"{Path(b.new_path).name} is in the way"
        await asyncio.to_thread(move_files, back)
        problems += [f"{b.name}: {b.reason}" for b in back if b.status == "error"]
        returned = {b.new_path for b in back if b.status == "done"}
        fixed_files = {i.file for i in items if i.status == "done"}
        chapters = {c.id: c for c in series.chapters}
        restored = 0
        for key, state in entry["before"].items():
            c = chapters.get(int(key))
            after = entry["after"].get(key, {})
            if c is None:
                continue
            if c.file_path != after.get("file_path") or (
                    state["file_path"] in fixed_files and state["file_path"] not in returned):
                problems.append(f"chapter {c.number:g} changed since; left as it is")
                continue
            _restore(c, state)
            restored += 1
        await relocate_archive_issues(session, series_id, [(b.file, b.new_path) for b in back
                                                           if b.status == "done"])
        session.add(HistoryEvent(series_id=series_id, event="catalog_file_fix_undone",
                                 detail=f"Undid the file fix of {entry['at']}"
                                        + (f"; {len(problems)} problem(s)" if problems else "")))
        entry["undone"] = True
        await asyncio.to_thread(_write_journal, entry)
        await session.commit()
    return {"restored": restored, "problems": problems}
