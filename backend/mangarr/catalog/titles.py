"""What a release's title says about its chapter (adapted in spirit from
Tankarr's source_numbering.py, GPLv3; rewritten for Mangarr).

Every result is evidence, never identity: the parser reports what it read
and which rule matched, and reconciliation decides what to do with it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .labels import normalize_label, title_key

_NUM = r"0*(\d+(?:\.\d+)?)"
_PREFIX = r"(?:chapter|chap|ch|episode|ep)"
# "Chapter 45", "Ch. 45", "Ep.45", "Episode 045"
_CHAPTER_RE = re.compile(rf"\b{_PREFIX}\.?\s*{_NUM}\b", re.I)
# "250. Cylrit's Sword", "045 - Title" at the very start
_LEADING_RE = re.compile(rf"^\s*{_NUM}\s*[.:\-–]\s+(?=\S)")
# "Chapter 280 - 237": a bare number right after the first chapter number
_DASH_NUMBER_RE = re.compile(rf"\b{_PREFIX}\.?\s*{_NUM}\s*[-–]\s*{_NUM}\s*$", re.I)
# "(ch. 650)" / "[Ch 650]"
_BRACKET_CH_RE = re.compile(rf"[(\[]\s*{_PREFIX}\.?\s*{_NUM}\s*[)\]]", re.I)
# ranges: "Chapters 10-12", "Ch. 10 ~ 12"
_RANGE_RE = re.compile(rf"\b{_PREFIX}s?\.?\s*{_NUM}\s*(?:-|–|~|to)\s*{_NUM}\b", re.I)
# part markers
_PART_RE = re.compile(r"\b(?:part|pt)\.?\s*(\d{1,2})\b", re.I)
_TRAILING_PAREN_RE = re.compile(r"\((\d{1,2})\)\s*$")
_OF_RE = re.compile(r"[\[(]\s*(\d{1,2})\s*/\s*(\d{1,2})\s*[\])]")
_VOLUME_RE = re.compile(r"\b(?:vol|volume)\.?\s*\d+\b", re.I)
_NOISE = {"", "chapter", "episode", "end", "unknown", "untitled", "final", "finale", "season"}


@dataclass
class ParsedTitle:
    text: str
    number: str | None = None           # first chapter number written in the title
    embedded: list[str] = field(default_factory=list)  # further chapter numbers ("Chapter 3: Chapter 3.1:")
    part: int | None = None             # "Part 1", "Pt. 2", "(1)", "[1/2]"
    part_rule: str = ""
    range_end: str | None = None        # "Chapters 10-12" -> number "10", range_end "12"
    stem: str = ""                      # the name with numbering and part markers removed
    rules: list[str] = field(default_factory=list)


def parse(text: str | None) -> ParsedTitle:
    text = (text or "").strip()
    out = ParsedTitle(text=text)
    if not text:
        return out
    body = _VOLUME_RE.sub(" ", text)

    rng = _RANGE_RE.search(body)
    if rng and float(rng.group(2)) > float(rng.group(1)):
        out.number, out.range_end = normalize_label(rng.group(1)), normalize_label(rng.group(2))
        out.rules.append("range")

    numbers = [normalize_label(m.group(1)) for m in _CHAPTER_RE.finditer(body)]
    numbers = [n for n in numbers if n is not None]
    if out.number is None and numbers:
        out.number = numbers[0]
        out.rules.append("chapter-prefix")
    elif out.number is None:
        lead = _LEADING_RE.match(body)
        if lead:
            out.number = normalize_label(lead.group(1))
            out.rules.append("leading-number")
    for n in numbers[1:]:
        if n != out.number and n not in out.embedded and n != out.range_end:
            out.embedded.append(n)
            out.rules.append("embedded-chapter")
    dash = _DASH_NUMBER_RE.search(body)
    if dash and not out.range_end:
        second = normalize_label(dash.group(2))
        if second and second != out.number and second not in out.embedded:
            out.embedded.append(second)
            out.rules.append("dash-number")
    for match in _BRACKET_CH_RE.finditer(body):
        n = normalize_label(match.group(1))
        if n and n != out.number and n not in out.embedded:
            out.embedded.append(n)
            out.rules.append("bracket-chapter")

    for rule, regex in (("part-word", _PART_RE), ("of-total", _OF_RE), ("trailing-paren", _TRAILING_PAREN_RE)):
        match = regex.search(body)
        if match:
            value = int(match.group(1))
            if 1 <= value <= 20:
                out.part, out.part_rule = value, rule
                out.rules.append(rule)
                break

    stem = _RANGE_RE.sub(" ", body)
    stem = _CHAPTER_RE.sub(" ", stem)
    stem = _BRACKET_CH_RE.sub(" ", stem)
    stem = _LEADING_RE.sub(" ", stem) if out.rules[:1] == ["leading-number"] else stem
    stem = _PART_RE.sub(" ", stem)
    stem = _OF_RE.sub(" ", stem)
    stem = _TRAILING_PAREN_RE.sub(" ", stem)
    key = title_key(stem)
    key = re.sub(r"^\d+(?:\s\d+)?\s", "", key + " ").strip()  # stray leading numbers
    out.stem = "" if key in _NOISE or key.isdigit() or len(key) < 3 else key
    return out
