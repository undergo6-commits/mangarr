"""Detect and persist actionable metadata problems in library archives."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import stat
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from .comicinfo import (
    ArchiveChanged, ComicInfoError, ComicInfoMetadata, parse_comicinfo_int, read_comicinfo,
)
from .filename import parse_filename
from .library.archive_members import ArchiveVersion, archive_version
from .library.scanner import (
    chapters_under_folders, resolve_folders, resolve_volume_offsets, root_unavailable,
    unavailable_extra_folders,
)
from .models import Chapter, LibraryIssue, Series
from .titles import metadata_titles
from .util import normalize_title


# Manual mappings can share archives across series. Acquire this after the
# series lock and hold it from ownership validation through archive replacement.
manual_archive_lock = asyncio.Lock()

# A series whose chapter rows are being rebuilt keeps claiming its archives,
# so another series never treats a shared archive as its own in the meantime.
# Claims follow the inode, so a rename or root move cannot shed them.
_reserved_owners: dict[int, frozenset[tuple[int, int]]] = {}


def _archive_inodes(paths: list[str]) -> frozenset[tuple[int, int]]:
    inodes = set()
    for path in paths:
        try:
            file_stat = Path(path).stat()
        except OSError:
            continue
        inodes.add((file_stat.st_dev, file_stat.st_ino))
    return frozenset(inodes)


# Ownership snapshots read the claims from worker threads, so the mapping is
# replaced wholesale on the event loop and never mutated in place.
async def reserve_archive_owners(series_id: int, paths: list[str]) -> None:
    global _reserved_owners
    inodes = await asyncio.to_thread(_archive_inodes, [path for path in paths if path])
    _reserved_owners = {**_reserved_owners, series_id: inodes}


def release_archive_owners(series_id: int) -> None:
    global _reserved_owners
    if series_id in _reserved_owners:
        _reserved_owners = {key: value for key, value in _reserved_owners.items() if key != series_id}


@dataclass(frozen=True)
class Candidate:
    chapter_id: int
    kind: str
    file_path: str
    field: str
    current_value: str | None
    suggested_value: str | None
    title: str
    detail: str
    archive_revision: str

    @property
    def revision(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


def _key(series_id: int, file_path: str, field: str) -> str:
    raw = f"{series_id}\0{file_path}\0{field}".encode()
    return hashlib.sha256(raw).hexdigest()


def _numeric(value: str | None) -> float | None:
    try:
        number = float(value) if value is not None else None
        return number if number is not None and math.isfinite(number) else None
    except ValueError:
        return None


def _archive_title_key(title: str) -> str:
    return normalize_title(title) or " ".join(title.casefold().split())


def _archive_title_keys(series: Series) -> set[str]:
    # Mangarr writes the display title even when the user overrides it.
    return {
        key for title in (series.title, *metadata_titles(series))
        if (key := _archive_title_key(title))
    }


class ArchiveIneligible(ComicInfoError):
    """The file cannot be edited as a single chapter."""


class ArchiveOwnership:
    """Index the owners of each physical file, including aliases and hardlinks."""

    def __init__(self, paths: list[tuple[int, str]]):
        by_path = defaultdict(set)
        for chapter_id, raw_path in paths:
            by_path[raw_path].add(chapter_id)
        self.owners = defaultdict(set)
        self.versions: dict[str, ArchiveVersion] = {}
        self.unavailable: dict[str, OSError] = {}
        for raw_path, chapter_ids in by_path.items():
            try:
                file_stat = Path(raw_path).stat()
                version = archive_version(file_stat)
                self.versions[raw_path] = version
                self.owners[version[:2]].update(chapter_ids)
            except FileNotFoundError:
                continue
            except OSError as exc:
                self.unavailable[raw_path] = exc
        # Negative ids never match a chapter, so reserved archives read as shared.
        for series_id, inodes in _reserved_owners.items():
            for key in inodes:
                self.owners[key].add(-series_id)


async def chapter_paths(session: AsyncSession) -> list[tuple[int, str]]:
    rows = await session.execute(select(Chapter.id, Chapter.file_path).where(Chapter.file_path != ""))
    return [(chapter_id, path) for chapter_id, path in rows]


def filter_paths_for(series: Series, paths: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Fork: the chapter paths that can share an archive with this series.

    Building ownership stats every mapped file in the library; over SMB with
    tens of thousands of chapters that took minutes, and a single metadata fix
    did it three times. Another chapter can only own one of this series'
    archives through the same file name (another spelling of the same path,
    an alias) or the same folder, so only those are kept, plus the real
    name of any symlinked file's target. A hardlink with a different name in an
    unrelated folder is the one case this does not see.

    Fork: generic names ("Chapter 001.cbz") appear in thousands of folders, so
    a same-name match elsewhere is kept only when it can be this series' file:
    when the series' archive of that name is a symlink or has other hardlinks,
    or when that folder is one of the series' folders under another spelling.
    Otherwise two different files are two different files, and stat-ing every
    one of them (83,000 over SMB for one series) proves nothing.
    """
    names: set[str] = set()
    dirs: set[str] = set()
    # names of the series' archives that can have another path: symlinks and
    # files with more than one hardlink (the default import mode makes these)
    linked: set[str] = set()
    for chapter in series.chapters:
        if not chapter.file_path:
            continue
        raw = Path(chapter.file_path)
        names.add(raw.name)
        dirs.add(str(raw.parent))
        try:
            file_stat = os.lstat(raw)
        except OSError:
            continue
        if stat.S_ISLNK(file_stat.st_mode):
            linked.add(raw.name)
            try:
                target = Path(os.path.realpath(raw)).name
                names.add(target)
                linked.add(target)
            except OSError:
                pass
        elif file_stat.st_nlink > 1:
            linked.add(raw.name)
    try:
        dirs.update(str(folder) for folder in _archive_folders(series))
    except OSError:
        pass

    dir_ids: set[tuple[int, int]] = set()
    for folder in dirs:
        try:
            folder_stat = os.stat(folder)
        except OSError:
            continue
        dir_ids.add((folder_stat.st_dev, folder_stat.st_ino))
    same_folder: dict[str, bool] = {}

    def series_folder(parent: str) -> bool:
        if parent not in same_folder:
            try:
                folder_stat = os.stat(parent)
                same_folder[parent] = (folder_stat.st_dev, folder_stat.st_ino) in dir_ids
            except OSError:
                same_folder[parent] = True  # can't tell: keep it, as before
        return same_folder[parent]

    kept = []
    for chapter_id, raw in paths:
        path = Path(raw)
        parent = str(path.parent)
        if parent in dirs:
            kept.append((chapter_id, raw))
        elif path.name in names and (path.name in linked or series_folder(parent)):
            kept.append((chapter_id, raw))
    return kept


async def load_archive_ownership(session: AsyncSession) -> ArchiveOwnership:
    return await asyncio.to_thread(ArchiveOwnership, await chapter_paths(session))


async def load_series_archive_ownership(session: AsyncSession, series: Series) -> ArchiveOwnership:
    """Fork: ownership limited to the paths that can share this series' archives."""
    paths = await chapter_paths(session)
    return await asyncio.to_thread(lambda: ArchiveOwnership(filter_paths_for(series, paths)))


def _archive_folders(series: Series) -> list[Path]:
    if series.root_folder is None:
        return []
    root = Path(series.root_folder.path)
    folders = resolve_folders(root, series, [folder.path for folder in series.extra_folders])
    absolute_extras = {Path(folder.path) for folder in series.extra_folders if Path(folder.path).is_absolute()}
    resolved_root = root.resolve()
    return [
        folder for raw in folders
        if (folder := raw.resolve()).is_relative_to(resolved_root) or raw in absolute_extras
    ]


def _inspect_chapter_archive(
    series: Series, chapter: Chapter, folders: list[Path], ownership: ArchiveOwnership
) -> tuple[Path, ComicInfoMetadata]:
    raw = Path(chapter.file_path)
    if chapter.excluded or not chapter.downloaded or raw.suffix.lower() not in {".cbz", ".zip"}:
        raise ArchiveIneligible("Chapter has no editable CBZ or ZIP archive")
    # Resolve the path before opening the ZIP, including when an alias points
    # to a file owned by another chapter or series.
    path = raw.resolve(strict=True)
    if not any(path.is_relative_to(folder) for folder in folders):
        raise ArchiveIneligible("Chapter file is outside the series folders")
    file_stat = path.stat()
    if not stat.S_ISREG(file_stat.st_mode):
        raise ArchiveIneligible("Chapter archive must be a regular file")
    owners = ownership.owners.get((file_stat.st_dev, file_stat.st_ino), set())
    if chapter.id not in owners:
        raise ArchiveChanged("The chapter archive or its mapping changed; scan again")
    if len(owners) != 1:
        raise ArchiveIneligible("This archive has shared or uncertain chapter ownership")

    titles = _archive_title_keys(series)
    for name in {raw.stem, path.stem}:
        coverage = parse_filename(name)
        if (
            coverage.ambiguous or coverage.is_range
            or (coverage.volume is not None and coverage.chapter is None)
            or (series.total_volumes == 1 and _archive_title_key(name) in titles)
        ):
            raise ArchiveIneligible("Whole-volume or multi-chapter archives need volume-level editing")
    info = read_comicinfo(path)
    if info.labels_multiple_chapters or metadata_identifies_volume(chapter, path, info.number, info.volume):
        raise ArchiveIneligible("Whole-volume or multi-chapter archives need volume-level editing")
    return path, info


def inspect_series_archive(
    series: Series, chapter: Chapter, ownership: ArchiveOwnership,
) -> tuple[Path, ComicInfoMetadata]:
    """Fork: inspect one archive against an ownership index the caller built
    once for the series (see load_series_archive_ownership)."""
    return _inspect_chapter_archive(series, chapter, _archive_folders(series), ownership)


def inspect_chapter_archive(
    series: Series, chapter: Chapter, paths: list[tuple[int, str]]
) -> tuple[Path, ComicInfoMetadata]:
    return _inspect_chapter_archive(series, chapter, _archive_folders(series), ArchiveOwnership(paths))


def _archive_filename_numbers(chapter: Chapter, path: Path) -> set[float | None]:
    # Match the library scanner's filename interpretation. If an alias and
    # its target differ, a scan may discover either name first.
    return {
        parse_filename(name).chapter_number
        for name in {Path(chapter.file_path).stem, path.stem}
    }


def filename_conflicts_with_mapping(
    chapter: Chapter, path: Path, tracked_numbers: set[float],
) -> bool:
    """A tracked filename match wins over ComicInfo when the scanner adopts a file."""
    return bool((_archive_filename_numbers(chapter, path) - {chapter.number}) & tracked_numbers)


def preserves_chapter_number_mapping(chapter: Chapter, path: Path, number: str | None) -> bool:
    return _numeric(number) == chapter.number or _archive_filename_numbers(chapter, path) == {chapter.number}


VERIFIED_VOLUME_SOURCES = {"viz", "wikipedia", "manual"}


def metadata_identifies_volume(
    chapter: Chapter, path: Path, number: str | None, volume: str | int | None,
) -> bool:
    volume_number = parse_comicinfo_int(str(volume)) if volume is not None else None
    return (
        volume_number is not None and volume_number >= 0
        and _numeric(number) is None
        and _archive_filename_numbers(chapter, path) == {None}
    )


def _archive_volume_offset(path: Path, folder_offsets: dict[Path, int]) -> int | None:
    # A nested extra can overlap the primary folder or another extra. Without
    # a unique numbering convention, a repair cannot safely pick a volume.
    offsets = {offset for folder, offset in folder_offsets.items() if path.is_relative_to(folder)}
    return offsets.pop() if len(offsets) == 1 else None


def find_candidates(
    series: Series, ownership: ArchiveOwnership, expect_content: bool = True,
    chapters_only: bool = False, only_chapters: set[int] | None = None,
) -> list[Candidate] | None:
    """Return None when an unavailable archive prevents a trustworthy scan.

    `chapters_only` (fork): volumes are turned off, so every Volume tag in a
    chapter archive is unwanted and no volume is ever recommended."""
    if series.root_folder is None:
        return None
    root = Path(series.root_folder.path)
    if root_unavailable(root, expect_content):
        return None
    tracked_numbers = {chapter.number for chapter in series.chapters if not chapter.excluded}
    files: list[tuple[Chapter, Path, ComicInfoMetadata, int | None, bool]] = []
    try:
        extras = [root / folder.path for folder in series.extra_folders]
        if chapters_under_folders(series.chapters, unavailable_extra_folders(extras)):
            return None
        folders = _archive_folders(series)
        offsets = resolve_volume_offsets(root, series)
        folder_offsets = {folder: offsets.get(str(folder), 0) for folder in folders}
        for chapter in series.chapters:
            if chapter.excluded or not chapter.downloaded or not chapter.file_path:
                continue
            if only_chapters is not None and chapter.id not in only_chapters:
                continue  # fork: a per-file recheck (see file_candidates)
            try:
                if chapter.file_path in ownership.unavailable:
                    raise ownership.unavailable[chapter.file_path]
                resolved, info = _inspect_chapter_archive(series, chapter, folders, ownership)
                offset = _archive_volume_offset(resolved, folder_offsets)
                mapping_conflict = filename_conflicts_with_mapping(chapter, resolved, tracked_numbers)
                files.append((chapter, Path(chapter.file_path), info, offset, mapping_conflict))
            except FileNotFoundError:
                # An accessible parent lets us distinguish a deleted archive
                # from a missing mount. A configured extra may be its own mount.
                if not Path(chapter.file_path).parent.is_dir():
                    return None
            except ArchiveChanged:
                return None
            except ComicInfoError as exc:
                if isinstance(exc.__cause__, OSError):
                    return None
    except (OSError, RuntimeError):
        return None

    candidates: list[Candidate] = []
    uncertain_volume_sources = {"", "legacy", "disk-inferred", "comicinfo"}
    # Fork: only volumes from an official source or set by hand are written
    # into archives that have no Volume tag yet
    verified_volume_sources = VERIFIED_VOLUME_SOURCES
    valid_titles = _archive_title_keys(series)

    for chapter, path, info, offset, mapping_conflict in files:
        if not info.exists:
            continue
        number = _numeric(info.number)
        if not mapping_conflict and info.number is not None and (
            number is None or not math.isclose(number, chapter.number, abs_tol=1e-6)
        ):
            chapter_number = float(chapter.number)
            suggested = str(int(chapter_number)) if chapter_number.is_integer() else str(chapter_number)
            candidates.append(Candidate(
                chapter.id, "comicinfo_number_mismatch", str(path), "number",
                info.number, suggested,
                f"ComicInfo chapter number does not match chapter {suggested}",
                "The Mangarr mapping identifies a different chapter. "
                "Readers may sort or label this file incorrectly.",
                info.revision,
            ))

        if info.page_count is not None:
            page_count = parse_comicinfo_int(info.page_count)
            if page_count != info.actual_page_count:
                candidates.append(Candidate(
                    chapter.id, "comicinfo_page_count_mismatch", str(path), "page_count",
                    info.page_count, str(info.actual_page_count),
                    ("ComicInfo page count is not a valid integer" if page_count is None
                     else "ComicInfo page count does not match the archive"),
                    f"ComicInfo declares {info.page_count!r}, but the archive contains "
                    f"{info.actual_page_count} image pages.",
                    info.revision,
                ))

        # A filename naming another tracked chapter disputes whether this
        # archive belongs to the chapter, and therefore to this series. Only
        # archive-intrinsic checks (page count, Volume syntax) still apply.
        if (
            not mapping_conflict and info.series and valid_titles
            and _archive_title_key(info.series) not in valid_titles
        ):
            candidates.append(Candidate(
                chapter.id, "comicinfo_series_mismatch", str(path), "series",
                info.series, series.title,
                "ComicInfo series name does not match this series",
                "Readers can split this archive into a separate series because its embedded "
                "series name is not one of Mangarr's known titles.",
                info.revision,
            ))

        if chapters_only:
            # one rule replaces all the volume checks: remove the tag. A file
            # whose identity is disputed is left alone, as for every volume fix.
            # A file that names no chapter is a whole-volume archive; its
            # Volume tag is what identifies it, so it stays.
            if (
                info.volume is not None and not mapping_conflict
                and not metadata_identifies_volume(chapter, path, info.number, info.volume)
            ):
                candidates.append(Candidate(
                    chapter.id, "comicinfo_volume_unwanted", str(path), "volume",
                    info.volume, None,
                    "ComicInfo has a Volume tag, but volumes are turned off",
                    "This library is managed by chapter only. The recommended change "
                    "removes just the Volume tag so readers stop grouping files by volume.",
                    info.revision,
                ))
        elif info.volume is not None:
            volume = parse_comicinfo_int(info.volume)
            reliable = chapter.volume_source not in uncertain_volume_sources
            expected_volume = None
            if chapter.volume is not None and offset is not None:
                expected_volume = parse_comicinfo_int(str(chapter.volume + offset))
            if volume is None:
                candidates.append(Candidate(
                    chapter.id, "comicinfo_volume_invalid", str(path), "volume",
                    info.volume, None,
                    "ComicInfo volume is not a valid integer",
                    "Readers expect the Volume field to be a 32-bit integer. Removing the bad "
                    "tag keeps the chapter available without inventing a volume.",
                    info.revision,
                ))
            elif mapping_conflict:
                # A valid tag cannot be compared against an uncertain chapter.
                continue
            elif chapter.volume is None and offset == 0:
                candidates.append(Candidate(
                    chapter.id, "comicinfo_volume_unexpected", str(path), "volume",
                    info.volume, None,
                    f"ComicInfo creates Volume {info.volume} for an unassigned chapter",
                    "Mangarr has no volume assignment for this chapter, but the archive tag "
                    "makes readers create one. The recommended change removes only the tag.",
                    info.revision,
                ))
            elif reliable and expected_volume is not None and volume != expected_volume:
                expected = f"Volume {chapter.volume}"
                if offset:
                    expected = f"local {expected} (physical Volume {expected_volume} with the folder offset)"
                candidates.append(Candidate(
                    chapter.id, "comicinfo_volume_mismatch", str(path), "volume",
                    info.volume, str(expected_volume),
                    f"ComicInfo volume disagrees with {chapter.volume_source}",
                    f"The archive says Volume {info.volume}, while {chapter.volume_source} "
                    f"places chapter {chapter.number:g} in {expected}.",
                    info.revision,
                ))

        elif (
            not mapping_conflict
            and chapter.volume is not None and offset is not None
            and chapter.volume_source in verified_volume_sources
            # without its own chapter number, a Volume tag would make Kavita
            # read the file as a whole volume
            and not metadata_identifies_volume(chapter, path, info.number, chapter.volume + offset)
        ):
            expected_volume = parse_comicinfo_int(str(chapter.volume + offset))
            if expected_volume is not None:
                expected = f"Volume {chapter.volume}"
                if offset:
                    expected = f"local {expected} (physical Volume {expected_volume} with the folder offset)"
                candidates.append(Candidate(
                    chapter.id, "comicinfo_volume_missing", str(path), "volume",
                    None, str(expected_volume),
                    f"ComicInfo has no volume; {chapter.volume_source} places it in {expected}",
                    "Kavita groups chapters into volumes (and offers whole-volume downloads) "
                    "from this tag. The recommended change adds it.",
                    info.revision,
                ))

    # A single loose-chapter archive declaring a volume is especially risky:
    # Kavita creates that volume even if every sibling file is untagged. This
    # catches imported one-off bonus chapters without pretending disk-inferred
    # assignments are authoritative enough to validate the bad tag.
    by_volume: dict[int, list[tuple[Chapter, Path, ComicInfoMetadata]]] = {}
    # A sibling whose tags are unknown (skipped as ineligible, shared, or
    # unreadable) or whose identity is disputed may also declare the volume,
    # so no archive in that volume can be shown to be the only tagged file.
    inspected = {chapter.id for chapter, *_ in files}
    uncertain_volumes = {
        chapter.volume for chapter in series.chapters
        if chapter.volume is not None and not chapter.excluded and chapter.downloaded
        and chapter.file_path and chapter.id not in inspected
    }
    for chapter, path, info, offset, mapping_conflict in files:
        # Siblings in differently numbered editions do not establish whether
        # a volume tag is isolated in the archive's physical edition.
        if chapter.volume is None or (offset is not None and offset != 0):
            continue
        if mapping_conflict or offset is None:
            uncertain_volumes.add(chapter.volume)
            continue
        by_volume.setdefault(chapter.volume, []).append((chapter, path, info))
    for volume, peers in by_volume.items():
        if chapters_only or volume in uncertain_volumes:
            continue
        declared = [item for item in peers if item[2].volume is not None]
        if len(peers) < 2 or len(declared) != 1:
            continue
        chapter, path, info = declared[0]
        if (
            parse_comicinfo_int(info.volume) != volume
            or chapter.volume_locked
            or chapter.volume_source not in uncertain_volume_sources
        ):
            continue
        untagged = len(peers) - 1
        candidates.append(Candidate(
            chapter.id, "comicinfo_volume_isolated", str(path), "volume",
            info.volume, None,
            f"Only this archive declares Volume {volume}",
            f"This chapter is the only file among {len(peers)} downloaded chapters assigned "
            f"to Volume {volume} that embeds a Volume tag; {untagged} sibling file"
            f"{'s are' if untagged != 1 else ' is'} untagged. Kavita will create Volume "
            f"{volume} from this file alone. Remove the tag unless that grouping is intentional.",
            info.revision,
        ))

    return candidates


async def current_candidates(
    session: AsyncSession, series: Series, ownership: ArchiveOwnership | None = None,
) -> list[Candidate] | None:
    # A scan can infer new chapter rows immediately before detection; assign
    # their ids so issues link to remediation on the first pass.
    from .jobs.tasks import root_expects_content

    await session.flush()
    unloaded = inspect(series).unloaded & {"chapters", "root_folder", "extra_folders"}
    if unloaded:
        await session.refresh(series, list(unloaded))
    if series.root_folder is None:
        return None
    expect_content = await root_expects_content(session, series)
    if ownership is None:
        ownership = await load_series_archive_ownership(session, series)
    from . import settings_service

    only = settings_service.chapters_only(await settings_service.get_all(session))
    return await asyncio.to_thread(find_candidates, series, ownership, expect_content, only)


async def file_candidates(
    session: AsyncSession, series: Series, file_paths: set[str],
    ownership: ArchiveOwnership | None = None,
) -> list[Candidate] | None:
    """Fork: candidates for just these archives, without checking the rest of
    the series. Only exact when every rule is per file, which is the case with
    Chapters only on; returns None otherwise, or when a path isn't a tracked
    archive, so callers fall back to the whole-series check."""
    from . import settings_service

    if not settings_service.chapters_only(await settings_service.get_all(session)):
        return None
    await session.flush()
    unloaded = inspect(series).unloaded & {"chapters", "root_folder", "extra_folders"}
    if unloaded:
        await session.refresh(series, list(unloaded))
    if series.root_folder is None:
        return None
    from .jobs.tasks import root_expects_content

    expect_content = await root_expects_content(session, series)
    chapter_ids = {chapter.id for chapter in series.chapters if chapter.file_path in file_paths}
    if {chapter.file_path for chapter in series.chapters if chapter.id in chapter_ids} != set(file_paths):
        return None
    if ownership is None:
        # the same series-wide ownership a full check uses, so a shared
        # archive is still seen as shared
        ownership = await load_series_archive_ownership(session, series)
    return await asyncio.to_thread(find_candidates, series, ownership, expect_content, True, chapter_ids)


async def detect_series_issues(
    session: AsyncSession, series: Series, ownership: ArchiveOwnership | None = None,
) -> list[LibraryIssue]:
    """Reconcile under the caller's series lock, held through the commit."""
    candidates = await current_candidates(session, series, ownership)
    if candidates is None:
        return []
    return await reconcile_candidates(session, series.id, candidates)


async def relocate_archive_issues(
    session: AsyncSession, series_id: int, renames: list[tuple[str, str]],
) -> bool:
    """Move warnings with successfully renamed archives in filesystem order."""
    if not renames:
        return False
    issues_by_path: dict[str, list[LibraryIssue]] = defaultdict(list)
    for issue in await session.scalars(select(LibraryIssue).where(LibraryIssue.series_id == series_id)):
        issues_by_path[issue.file_path].append(issue)
    changed = False
    for source, destination in renames:
        source, destination = str(Path(source)), str(Path(destination))
        if source == destination:
            continue
        moving = issues_by_path.pop(source, [])
        stale = issues_by_path.pop(destination, [])
        if stale:
            # The destination was available for the rename, so previous
            # warnings there belong to a different, absent archive.
            for issue in stale:
                await session.delete(issue)
            await session.flush()
        if moving:
            for issue in moving:
                issue.file_path = destination
                issue.key = _key(series_id, destination, issue.field)
            issues_by_path[destination] = moving
            await session.flush()
        changed = changed or bool(moving or stale)
    return changed


async def reconcile_candidates(
    session: AsyncSession, series_id: int, candidates: list[Candidate],
    only_paths: set[str] | None = None,
) -> list[LibraryIssue]:
    """`only_paths` (fork): update just the issues of these archives and leave
    the rest of the series' issues alone."""
    query = select(LibraryIssue).where(LibraryIssue.series_id == series_id)
    if only_paths is not None:
        query = query.where(LibraryIssue.file_path.in_(only_paths))
        candidates = [item for item in candidates if item.file_path in only_paths]
    existing = list((await session.execute(query)).scalars())
    by_key = {issue.key: issue for issue in existing}
    active_keys: set[str] = set()
    now = datetime.now(timezone.utc)
    result: list[LibraryIssue] = []
    for candidate in candidates:
        key = _key(series_id, candidate.file_path, candidate.field)
        active_keys.add(key)
        issue = by_key.get(key)
        if issue is None:
            issue = LibraryIssue(key=key, series_id=series_id, ignored=False)
            session.add(issue)
        elif issue.kind != candidate.kind:
            # A dismissal (including a pending Ignore request) belongs to the
            # previous warning, even when the archive and field are the same.
            issue.ignored = False
            issue.public_id = uuid4().hex
        revision = candidate.revision
        if issue.revision != revision or issue.chapter_id != candidate.chapter_id:
            values = asdict(candidate)
            values.pop("archive_revision")
            for name, value in values.items():
                setattr(issue, name, value)
            issue.revision = revision
            issue.updated_at = now
        result.append(issue)
    for issue in existing:
        if issue.key not in active_keys:
            await session.delete(issue)
    await session.flush()
    return result
