"""Release mapping policy, separate from chapter inventory and acquisition."""
from dataclasses import dataclass
from decimal import Decimal
from .edition_policy import chapter_key


@dataclass(frozen=True)
class ReleaseMapping:
    state: str
    canonical_numbers: tuple[Decimal, ...] = ()


def assess_release(provider_number, expected_numbers, *, approved_numbers=None):
    """Number agreement is provisional; explicit mappings require review.

    Combined releases are represented but cannot be treated as a single
    canonical chapter by the existing downloader.
    """
    expected = {chapter_key(n) for n in expected_numbers}
    if approved_numbers is not None:
        numbers = tuple(chapter_key(n) for n in approved_numbers)
        if not numbers or len(set(numbers)) != len(numbers) or not set(numbers) <= expected:
            return ReleaseMapping("conflicting")
        return ReleaseMapping("confirmed" if len(numbers) == 1 else "combined", numbers)
    try:
        number = chapter_key(provider_number)
    except ValueError:
        return ReleaseMapping("unmapped")
    if number in expected:
        return ReleaseMapping("provisional", (number,))
    return ReleaseMapping("unmapped")
