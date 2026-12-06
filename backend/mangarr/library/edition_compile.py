"""Compile verified editions into a separate export directory.

No chapter records or original archives are modified. Caller must hold the
series/archive locks and supply an administrator-configured export root
outside every scanned library.
"""
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from ..edition_policy import assess_volume, chapter_key
from .volume_merge import merge_chapter_archives
from .archive_members import archive_version


def compile_edition(manifest, catalog_id, chapters, export_root, library_roots, series_title):
    chapters = list(chapters)
    readiness = assess_volume(manifest, catalog_id, chapters)
    if not readiness["ready"]:
        raise ValueError(readiness["reason"])
    root = Path(export_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Export root must be an existing directory")
    for library in library_roots:
        library = Path(library).resolve()
        if root == library or root.is_relative_to(library) or library.is_relative_to(root):
            raise ValueError("Export root overlaps a scanned library")
    expected = {chapter_key(n) for n in manifest.expected_chapters}
    inputs = [(c.number, Path(c.file_path).resolve(strict=True)) for c in chapters
              if not c.excluded and c.downloaded and c.file_path
              and chapter_key(c.number) in expected]
    if len({p for _, p in inputs}) != len(inputs):
        raise ValueError("Shared input archive")
    versions = {p: archive_version(p) for _, p in inputs}
    if any(v is None for v in versions.values()):
        raise ValueError("Input archive unavailable")
    dest = root / f"series-{manifest.series_id}-edition-{manifest.id}-volume-{manifest.volume}.cbz"
    with TemporaryDirectory(prefix=".edition-", dir=root) as temporary:
        staged = Path(temporary) / "volume.cbz"
        pages = merge_chapter_archives(inputs, staged, series_title, manifest.volume)
        if any(archive_version(p) != v for p, v in versions.items()):
            raise ValueError("Input archive changed during compilation")
        # Atomic no-clobber publication; unsupported filesystems fail safely.
        os.link(staged, dest)
    return {"path": str(dest), "pages": pages}
