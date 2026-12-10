"""Build GitHub wiki pages from docs/.

docs/ is the source; the wiki is a generated copy. Run by
.github/workflows/wiki.yml on pushes to main.

Usage: python scripts/docs_to_wiki.py <output-dir>
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

REPO_URL = "https://github.com/undergo6-commits/mangarr"
ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

# Order shown on Home and in the sidebar.
ORDER = [
    "features", "installation", "configuration", "sources",
    "library-management", "catalog", "integrations", "torrent-integration",
    "advanced", "troubleshooting", "development", "upstream-roadmap",
]

LINK = re.compile(r"(\]\()([^)\s]+)(\))")


def title_of(path: Path) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return path.stem.replace("-", " ").title()


def page_name(title: str) -> str:
    return re.sub(r"[^\w\- ]", "", title).strip().replace(" ", "-")


def build(out: Path) -> list[str]:
    files = {p.stem: p for p in DOCS.glob("*.md")}
    stems = [s for s in ORDER if s in files] + sorted(set(files) - set(ORDER))
    titles = {s: title_of(files[s]) for s in stems}
    pages = {s: page_name(titles[s]) for s in stems}

    def fix(match: re.Match) -> str:
        target = match.group(2)
        if target.startswith(("http://", "https://", "mailto:", "#")):
            return match.group(0)
        path, _, anchor = target.partition("#")
        anchor = f"#{anchor}" if anchor else ""
        resolved = (DOCS / path).resolve()
        if resolved.parent == DOCS.resolve() and resolved.stem in pages:
            new = pages[resolved.stem] + anchor
        else:
            rel = os.path.relpath(resolved, ROOT).replace(os.sep, "/")
            kind = "tree" if resolved.is_dir() else "blob"
            new = f"{REPO_URL}/{kind}/main/{rel}{anchor}"
        return f"{match.group(1)}{new}{match.group(3)}"

    note = (f"> Generated from [`docs/`]({REPO_URL}/tree/main/docs). "
            "Edit the files there; changes made here are overwritten.\n\n")
    out.mkdir(parents=True, exist_ok=True)
    for s in stems:
        text = files[s].read_text(encoding="utf-8")
        lines = text.splitlines()
        if lines and lines[0].startswith("# "):  # the wiki shows the title
            text = "\n".join(lines[1:]).lstrip("\n") + "\n"
        (out / f"{pages[s]}.md").write_text(note + LINK.sub(fix, text), encoding="utf-8")

    items = "\n".join(f"- [{titles[s]}]({pages[s]})" for s in stems)
    (out / "Home.md").write_text(
        "**Mangarr** — Sonarr/Radarr-style automation for manga, manhwa and manhua.\n\n"
        f"{items}\n- [Changelog]({REPO_URL}/blob/main/CHANGELOG.md)\n\n"
        f"Back to the [repository]({REPO_URL}).\n",
        encoding="utf-8",
    )
    (out / "_Sidebar.md").write_text(f"**[Home](Home)**\n\n{items}\n", encoding="utf-8")
    return [pages[s] for s in stems]


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print("\n".join(build(Path(sys.argv[1]))))
