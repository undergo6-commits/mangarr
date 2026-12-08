"""Chapter labels and title keys.

A label is the text a chapter is known by ("45", "45.5", "1.10"). It is not
a float: "1.1" and "1.10" are different labels, and only text keeps them
apart. Providers that only give a parsed number get a label derived from
that number, and the release keeps raw_label = NULL so nobody mistakes the
derived text for what the provider showed.
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation

_LABEL_RE = re.compile(r"^\s*0*(\d+)(?:\.(\d+))?\s*$")


def label_from_number(number: float | None) -> str | None:
    """The plain label for an already-parsed number: 45.0 -> "45",
    45.5 -> "45.5". Uses the shortest repr, so 1.1 -> "1.1" (never "1.10")."""
    if number is None or number != number or number < 0:  # None / NaN / negative
        return None
    if float(number).is_integer():
        return str(int(number))
    text = repr(float(number))
    if "e" in text or "E" in text:
        return None
    return text.rstrip("0").rstrip(".")


def normalize_label(raw: str | None) -> str | None:
    """A provider's own number text, tidied but not reinterpreted:
    "045" -> "45", "1.10" stays "1.10", "12.0" -> "12". Anything that is not
    a plain number (e.g. "Extra", "12a") returns None."""
    if raw is None:
        return None
    match = _LABEL_RE.match(str(raw))
    if not match:
        return None
    whole, frac = match.group(1), match.group(2)
    whole = str(int(whole))
    if frac is None or set(frac) == {"0"}:
        return whole
    return f"{whole}.{frac}"


def sort_key(label: str) -> float:
    """Ordering key for a label. "1.10" sorts after "1.9" (part 10 comes
    after part 9); it is only an order, never an identity."""
    match = _LABEL_RE.match(label)
    if not match:
        return float("inf")
    whole = int(match.group(1))
    frac = match.group(2)
    if not frac:
        return float(whole)
    return whole + _part_fraction(frac)


def _part_fraction(frac: str) -> float:
    """Map a decimal suffix into (0, 1), keeping every suffix distinct and
    reading it as a part number: .1 < .2 < ... < .9 < .10 < .11 < ... < .99
    < .100. Suffixes are bucketed by their written length (1 digit in
    (0, 0.5), 2 digits in (0.5, 0.75), 3 in (0.75, 0.875), ...), so "05"
    and "5" stay apart."""
    digits = len(frac)
    part = int(frac)
    low = 1 - 0.5 ** (digits - 1)
    width = 0.5 ** digits
    return low + width * (part + 1) / (10 ** digits + 1)


def same_number(label_a: str, label_b: str) -> bool:
    """True when two labels read as the same decimal value ("1.1" vs "1.10")."""
    try:
        return Decimal(label_a) == Decimal(label_b)
    except InvalidOperation:
        return False


def title_key(title: str) -> str:
    """Matching key for a series title: case, accents, punctuation and
    spacing ignored. For lookups only; never shown."""
    text = unicodedata.normalize("NFKD", title or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = unicodedata.normalize("NFC", text)  # recompose Hangul and the like
    text = text.casefold().replace("&", " and ")
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()
