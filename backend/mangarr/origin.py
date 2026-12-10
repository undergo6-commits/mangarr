"""Fork: the source a root folder's files were downloaded from.

Suwayomi saves into one folder per source ("/media/suwayomi/Asura Scans (EN)"),
so a series folder there was named by that site: it is that site's exact
title for the series. That is better evidence than a name search on
MangaUpdates, so it is used to link the series to that site and to check
its metadata match.

RootFolder.origin_source: "" = automatic (the Suwayomi source whose name is
the folder's name), "-" = none, otherwise a source name.
"""

from __future__ import annotations

import re
from pathlib import Path

NONE = "-"
_YEAR_SUFFIX = re.compile(r"\s*[\(\[]\d{4}[\)\]]\s*$")


def _norm(text: str) -> str:
    return " ".join((text or "").casefold().split())


def suggest(path: str, values: dict[str, str]) -> str:
    """The selected Suwayomi source named like the folder, or ""."""
    from .sources.suwayomi import selected_names

    name = _norm(Path(path).name)
    if not name:
        return ""
    for info in selected_names(values):
        bare = info.label.removesuffix(" · Suwayomi")
        if name in {_norm(info.name), _norm(bare)}:
            return info.mangarr_name
    return ""


def effective(root, values: dict[str, str]) -> str:
    """The source this root folder's files came from, or ""."""
    if root is None:
        return ""
    stored = (getattr(root, "origin_source", "") or "").strip()
    if stored == NONE:
        return ""
    return stored or suggest(root.path, values)


def folder_title(series) -> str:
    """The series folder name as the site titled it (a "(2016)" suffix off)."""
    return _YEAR_SUFFIX.sub("", getattr(series, "folder_name", "") or "").strip()
