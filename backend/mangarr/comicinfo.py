"""Safe, bounded ComicInfo.xml inspection and in-place archive editing."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import sys
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from .filename import parse_filename
from .library.archive_members import (
    MAX_COMICINFO_BYTES, archive_files, archive_pages, archive_version, find_comicinfo_member,
)
from .library.zip_limits import (
    BoundedZipReader, COPY_CHUNK_BYTES, MAX_EXPANDED_BYTES, MAX_MEMBER_BYTES,
    MAX_ZIP_DIRECTORY_BYTES, MAX_ZIP_ENTRIES, SAFE_ZIP_COMPRESSION,
)


class ComicInfoError(RuntimeError):
    pass


class ArchiveChanged(ComicInfoError):
    pass


@dataclass(frozen=True)
class ComicInfoMetadata:
    exists: bool
    series: str | None
    number: str | None
    volume: str | None
    title: str | None
    page_count: str | None
    actual_page_count: int
    revision: str
    labels_multiple_chapters: bool


_TAGS = {
    "series": "Series",
    "number": "Number",
    "volume": "Volume",
    "title": "Title",
    "page_count": "PageCount",
}
# ComicInfo 2.0 defines an ordered sequence. Index all standard fields so
# sparse documents can accept missing tags without moving existing metadata.
_TAG_ORDER = {
    tag: index
    for index, tag in enumerate((
        "Title", "Series", "Number", "Count", "Volume", "AlternateSeries",
        "AlternateNumber", "AlternateCount", "Summary", "Notes", "Year",
        "Month", "Day", "Writer", "Penciller", "Inker", "Colorist", "Letterer",
        "CoverArtist", "Editor", "Publisher", "Imprint", "Genre", "Web",
        "PageCount", "LanguageISO", "Format", "BlackAndWhite", "Manga",
        "Characters", "Teams", "Locations", "ScanInformation", "StoryArc",
        "SeriesGroup", "AgeRating", "Pages", "CommunityRating",
        "MainCharacterOrTeam", "Review",
    ))
}
_NUMBER_SPAN = re.compile(r"\d+(?:\.\d+)?(?:\s*[-–—,&/]\s*\d+(?:\.\d+)?)+")
_XML_WHITESPACE = " \t\r\n"
_XML_INTEGER = re.compile(r"[+-]?[0-9]+")
COMICINFO_INT_MAX = 2**31 - 1
_POSIX_ACCESS_ACL = "system.posix_acl_access"
_ARCHIVE_ERRORS = (
    OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile,
    zlib.error, ElementTree.ParseError,
)


def _archive_reader(path: Path, *, check_suffix: bool = True) -> BoundedZipReader:
    if check_suffix and path.suffix.lower() not in {".cbz", ".zip"}:
        raise ComicInfoError("ComicInfo editing is supported for CBZ and ZIP files")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    raw = os.fdopen(fd, "rb", buffering=0)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raw.close()
        raise ComicInfoError("Chapter archive must be a regular file")
    return BoundedZipReader(raw, MAX_ZIP_DIRECTORY_BYTES)


def _revision(file_stat: os.stat_result) -> str:
    return hashlib.sha256(repr(archive_version(file_stat)).encode()).hexdigest()


def _copy_posix_access_acl(source_fd: int, target_fd: int) -> None:
    if sys.platform != "linux":
        return
    try:
        acl = os.getxattr(source_fd, _POSIX_ACCESS_ACL)
    except OSError as exc:
        if exc.errno == errno.EOPNOTSUPP:
            return
        if exc.errno != errno.ENODATA:
            raise
        # The temporary file can inherit a default ACL even when the
        # original archive has none.
        try:
            os.removexattr(target_fd, _POSIX_ACCESS_ACL)
        except OSError as remove_exc:
            if remove_exc.errno != errno.ENODATA:
                raise
    else:
        os.setxattr(target_fd, _POSIX_ACCESS_ACL, acl)


def _members(archive: zipfile.ZipFile) -> tuple[zipfile.ZipInfo | None, list[PurePosixPath]]:
    entries = archive.infolist()
    if len(entries) > MAX_ZIP_ENTRIES:
        raise ComicInfoError("Archive exceeds the ZIP entry count limit")
    names = set()
    for info in entries:
        if info.filename in names:
            raise ComicInfoError("Archive contains duplicate ZIP member names")
        names.add(info.filename)
        if info.compress_type not in SAFE_ZIP_COMPRESSION or info.flag_bits & 1:
            raise ComicInfoError("Archive uses unsupported ZIP compression or encryption")
        if info.file_size > MAX_MEMBER_BYTES:
            raise ComicInfoError("Archive exceeds the expanded member size limit")
        if info.is_dir() and info.file_size:
            raise ComicInfoError("Archive directory contains unexpected data")
    if sum(info.file_size for info in entries) > MAX_EXPANDED_BYTES:
        raise ComicInfoError("Archive exceeds the total expanded size limit")
    files = list(archive_files(entries))
    return find_comicinfo_member(files), [path for _, path in archive_pages(files)]


def _read_root(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> ElementTree.Element:
    if member.file_size > MAX_COMICINFO_BYTES:
        raise ComicInfoError("ComicInfo.xml is too large")
    with archive.open(member) as stream:
        data = stream.read(MAX_COMICINFO_BYTES + 1)
    if len(data) > MAX_COMICINFO_BYTES or len(data) != member.file_size:
        raise ComicInfoError("ComicInfo.xml has an invalid size")
    try:
        root = ElementTree.fromstring(data)
    except LookupError as exc:
        raise ComicInfoError(f"Cannot read ComicInfo.xml: {exc}") from exc
    if root.tag != "ComicInfo":
        raise ComicInfoError("ComicInfo.xml has an unexpected root element")
    return root


def _chapter_labels_span(pages: list[PurePosixPath]) -> bool:
    labels = set()
    for page in pages:
        for part in (*page.parts[:-1], page.stem):
            coverage = parse_filename(part)
            if coverage.explicit_chapter:
                if coverage.ambiguous or coverage.is_range:
                    return True
                labels.add(coverage.chapter_number)
                if len(labels) > 1:
                    return True
    return False


def number_spans_chapters(number: str | None) -> bool:
    return bool(_NUMBER_SPAN.fullmatch(number or ""))


def parse_comicinfo_int(value: str | None) -> int | None:
    """Parse an XML Schema xs:int, allowing signed and zero-padded integers."""
    value = (value or "").strip(_XML_WHITESPACE)
    if not _XML_INTEGER.fullmatch(value):
        return None
    digits = value.lstrip("+-").lstrip("0")
    if len(digits) > 10:
        return None
    number = int(digits or "0")
    if value.startswith("-"):
        number = -number
    return number if -COMICINFO_INT_MAX - 1 <= number <= COMICINFO_INT_MAX else None


def _metadata(
    root: ElementTree.Element | None, pages: list[PurePosixPath], revision: str
) -> ComicInfoMetadata:
    def text(tag: str, *, integer: bool = False) -> str | None:
        if root is None:
            return None
        value = root.findtext(tag) or None
        if value is None:
            return None
        if integer:
            return value.strip(_XML_WHITESPACE)
        return " ".join(value.split()) or None

    return ComicInfoMetadata(
        root is not None, text("Series"), text("Number"), text("Volume", integer=True),
        text("Title"), text("PageCount", integer=True), len(pages), revision,
        number_spans_chapters(text("Number")) or _chapter_labels_span(pages),
    )


def _require_revision(path: Path, expected: str) -> None:
    current = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(current.st_mode) or _revision(current) != expected:
        raise ArchiveChanged("The chapter archive changed; reopen it and review the metadata")


# Fork: ComicInfo read cache. Applying one metadata fix re-checks every
# archive in the series (twice), which over SMB meant reopening hundreds of
# CBZ files per click. Keyed by path and archive version (device, inode,
# size, mtime), so any change to a file is a miss; entries are immutable.
_READ_CACHE: dict[tuple[str, tuple], ComicInfoMetadata] = {}
_READ_CACHE_MAX = 50_000


def forget_cached(path: Path) -> None:
    """Drop cached reads of one archive (fork: after an in-place edit the
    share can report the old size and mtime for a moment)."""
    key_path = str(path)
    for key in [key for key in _READ_CACHE if key[0] == key_path]:
        _READ_CACHE.pop(key, None)


def read_comicinfo(path: Path) -> ComicInfoMetadata:
    try:
        current = os.stat(path, follow_symlinks=False)
    except OSError:
        current = None
    key = None
    if current is not None and stat.S_ISREG(current.st_mode):
        key = (str(path), archive_version(current))
        cached = _READ_CACHE.get(key)
        if cached is not None:
            return cached
    info = _read_comicinfo_uncached(path)
    if key is not None and info.revision == _revision(current):
        if len(_READ_CACHE) >= _READ_CACHE_MAX:
            _READ_CACHE.pop(next(iter(_READ_CACHE)))
        _READ_CACHE[key] = info
    return info


def _read_comicinfo_uncached(path: Path) -> ComicInfoMetadata:
    try:
        with _archive_reader(path) as handle, zipfile.ZipFile(handle) as archive:
            revision = _revision(os.fstat(handle.fileno()))
            member, pages = _members(archive)
            root = _read_root(archive, member) if member is not None else None
            _require_revision(path, revision)
        return _metadata(root, pages, revision)
    except ComicInfoError:
        raise
    except _ARCHIVE_ERRORS as exc:
        raise ComicInfoError(f"Cannot read ComicInfo.xml: {exc}") from exc


def _update_field(root: ElementTree.Element, tag: str, raw: str | int | None) -> None:
    value = " ".join(str(raw).split()) if raw is not None else ""
    matches = root.findall(tag)
    if matches or not value:
        if matches and value:
            matches[0].text = value
            matches = matches[1:]
        for duplicate in matches:
            root.remove(duplicate)
        return

    element = ElementTree.Element(tag)
    element.text = value
    rank = _TAG_ORDER[tag]
    for index, child in enumerate(root):
        if _TAG_ORDER.get(child.tag, -1) > rank:
            root.insert(index, element)
            return
    root.append(element)


# Fork: edit ComicInfo in place (see _patch_in_place). Tests of the full-copy
# fallback turn this off.
PATCH_IN_PLACE = True


class _CannotPatch(Exception):
    """The archive can't be edited in place; use the full copy instead."""


# Anything at or after this many bytes of directory (plus the largest ZIP
# comment) is copied instead of patched, so the saved tail stays small.
_PATCH_TAIL_MAX = MAX_ZIP_DIRECTORY_BYTES + 65_557


def journal_dir() -> Path:
    from .config import config

    return config.data_dir / "comicinfo-journal"


def _write_journal(path: Path, start: int, size: int, tail: bytes) -> Path:
    """Save the bytes an in-place patch overwrites, on local storage, so a
    crash mid-write can be undone at the next start."""
    folder = journal_dir()
    folder.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(str(path).encode()).hexdigest()
    entry = folder / f"{name}.journal"
    header = f"{start} {size} {len(str(path).encode())}\n".encode()
    temp = folder / f"{name}.tmp"
    with open(temp, "wb") as handle:
        handle.write(header + str(path).encode() + tail)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, entry)
    return entry


def _restore_tail(fd: int, start: int, size: int, tail: bytes) -> None:
    os.pwrite(fd, tail, start)
    os.ftruncate(fd, size)
    os.fsync(fd)


def _archive_is_readable(path: Path) -> bool:
    try:
        with _archive_reader(path, check_suffix=False) as handle, zipfile.ZipFile(handle) as archive:
            _members(archive)
        return True
    except (ComicInfoError, *_ARCHIVE_ERRORS):
        return False


def recover_journals() -> int:
    """Undo in-place ComicInfo patches that were interrupted (crash or power
    loss). An archive that still opens kept the finished patch; one that
    doesn't gets its original directory back. Returns how many were undone."""
    folder = journal_dir()
    if not folder.is_dir():
        return 0
    undone = 0
    for entry in folder.glob("*.journal"):
        try:
            data = entry.read_bytes()
            header, _, rest = data.partition(b"\n")
            start, size, path_len = (int(part) for part in header.split())
            path = Path(rest[:path_len].decode())
            tail = rest[path_len:]
            if path.is_file() and not _archive_is_readable(path):
                fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
                try:
                    _restore_tail(fd, start, size, tail)
                finally:
                    os.close(fd)
                undone += 1
        except (OSError, ValueError):
            continue  # leave it for a later start or for a person to inspect
        entry.unlink(missing_ok=True)
    return undone


def _patch_in_place(path: Path, member_name: str | None, payload: bytes, revision: str) -> str:
    """Replace (or add) ComicInfo.xml by appending it and a new ZIP directory
    in place of the old directory. The old entry's few bytes stay as unused
    space. Returns the archive's new revision.

    The overwritten tail is journaled first and written back if anything
    fails, so the archive is never left unreadable."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError as exc:
        raise _CannotPatch from exc
    with os.fdopen(fd, "r+b", buffering=0) as handle:
        current = os.fstat(fd)
        if not stat.S_ISREG(current.st_mode):
            raise _CannotPatch
        if _revision(current) != revision:
            raise ArchiveChanged("The chapter archive changed; reopen it and review the metadata")
        # the name must still lead to the file this handle has open
        _require_revision(path, revision)
        size = current.st_size
        try:
            with zipfile.ZipFile(handle) as probe:
                start = probe.start_dir
                if len(probe.infolist()) + (member_name is None) > 65_535 or size > 0xFFFF_FFFF:
                    raise _CannotPatch  # ZIP64 archives are copied instead
        except zipfile.BadZipFile as exc:
            raise _CannotPatch from exc
        if not 0 <= start <= size or size - start > _PATCH_TAIL_MAX:
            raise _CannotPatch
        tail = os.pread(fd, size - start, start)
        entry = _write_journal(path, start, size, tail)
        try:
            handle.seek(0)
            with zipfile.ZipFile(handle, "a") as target:
                old = target.NameToInfo.pop(member_name, None) if member_name else None
                if old is not None:
                    target.filelist.remove(old)
                info = zipfile.ZipInfo(member_name or "ComicInfo.xml", date_time=_now_date_time())
                if old is not None:
                    info.external_attr = old.external_attr
                info.compress_type = zipfile.ZIP_DEFLATED
                target.writestr(info, payload)
            handle.flush()
            os.fsync(fd)
            # read it back with the same strict reader every other path uses
            with _archive_reader(path, check_suffix=False) as check, zipfile.ZipFile(check) as archive:
                written, _ = _members(archive)
                if written is None or _read_root(archive, written) is None:
                    raise ComicInfoError("Patched archive has no ComicInfo.xml")
                if archive.read(written) != payload:
                    raise ComicInfoError("Patched ComicInfo.xml does not match")
        except BaseException:
            _restore_tail(fd, start, size, tail)
            entry.unlink(missing_ok=True)
            raise
        entry.unlink(missing_ok=True)
        return _revision(os.fstat(fd))


def _now_date_time() -> tuple[int, int, int, int, int, int]:
    import time

    return time.localtime()[:6]


def update_comicinfo(
    path: Path, updates: dict[str, str | int | None], *, expected_revision: str | None = None
) -> ComicInfoMetadata:
    """Atomically update selected fields and retain the member's original path."""
    unknown = set(updates) - set(_TAGS)
    if unknown:
        raise ComicInfoError(f"Unsupported ComicInfo field: {sorted(unknown)[0]}")
    try:
        with _archive_reader(path) as original, zipfile.ZipFile(original) as source:
            source_fd = original.fileno()
            source_stat = os.fstat(source_fd)
            revision = _revision(source_stat)
            if expected_revision is not None and revision != expected_revision:
                raise ArchiveChanged("The chapter archive changed; reopen it and review the metadata")
            member, pages = _members(source)
            root = _read_root(source, member) if member is not None else ElementTree.Element("ComicInfo")
            for field, raw in updates.items():
                _update_field(root, _TAGS[field], raw)

            payload = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
            if len(payload) > min(MAX_COMICINFO_BYTES, MAX_MEMBER_BYTES):
                raise ComicInfoError("Updated ComicInfo.xml is too large")
            validated = ElementTree.fromstring(payload)
            expanded = sum(info.file_size for info in source.infolist() if info is not member)
            if expanded + len(payload) > MAX_EXPANDED_BYTES:
                raise ComicInfoError("Updated archive exceeds the total expanded size limit")
            if member is None and len(source.infolist()) == MAX_ZIP_ENTRIES:
                raise ComicInfoError("Updated archive exceeds the ZIP entry count limit")

            # Fork: write only the new ComicInfo entry and directory at the end
            # of the archive instead of copying every page (KB instead of the
            # whole file over a network share). Falls back to the full copy
            # below when the archive can't be patched safely.
            try:
                if not PATCH_IN_PLACE:
                    raise _CannotPatch
                new_revision = _patch_in_place(
                    path, member.filename if member is not None else None, payload, revision,
                )
            except _CannotPatch:
                pass
            else:
                forget_cached(path)
                return _metadata(validated, pages, new_revision)

            with tempfile.NamedTemporaryFile(
                dir=path.parent, prefix=".mangarr-comicinfo-", suffix=".tmp", delete=False
            ) as handle:
                temp_path = Path(handle.name)
            try:
                with zipfile.ZipFile(temp_path, "w") as target:
                    target.comment = source.comment
                    for info in source.infolist():
                        if info is member:
                            target.writestr(info, payload)
                        elif info.is_dir():
                            target.writestr(info, b"")
                        else:
                            with source.open(info) as incoming, target.open(info, "w") as outgoing:
                                remaining = info.file_size
                                while chunk := incoming.read(COPY_CHUNK_BYTES):
                                    remaining -= len(chunk)
                                    if remaining < 0:
                                        raise ComicInfoError("ZIP member exceeds its declared size")
                                    outgoing.write(chunk)
                                if remaining:
                                    raise ComicInfoError("ZIP member is shorter than its declared size")
                    if member is None:
                        target.writestr("ComicInfo.xml", payload, compress_type=zipfile.ZIP_DEFLATED)
                # Adding a metadata entry can push a ZIP directory past the
                # reader's limit even when its expanded content still fits.
                with _archive_reader(temp_path, check_suffix=False) as completed, zipfile.ZipFile(completed):
                    fd = completed.fileno()
                    temp_stat = os.fstat(fd)
                    if (temp_stat.st_uid, temp_stat.st_gid) != (source_stat.st_uid, source_stat.st_gid):
                        os.fchown(fd, source_stat.st_uid, source_stat.st_gid)
                    # chown can clear mode bits, so restore the mode afterward.
                    os.fchmod(fd, stat.S_IMODE(source_stat.st_mode))
                    _copy_posix_access_acl(source_fd, fd)
                # Renaming changes the inode, so a second writer holding the old
                # revision can never replace this result after its copy finishes.
                result = _metadata(validated, pages, _revision(temp_path.stat()))
                if os.fstat(source_fd).st_ctime_ns != source_stat.st_ctime_ns:
                    raise ArchiveChanged("The chapter archive changed; reopen it and review the metadata")
                _require_revision(path, revision)
                os.replace(temp_path, path)
                return result
            finally:
                temp_path.unlink(missing_ok=True)
    except ComicInfoError:
        raise
    except _ARCHIVE_ERRORS as exc:
        raise ComicInfoError(f"Cannot update ComicInfo.xml: {exc}") from exc
