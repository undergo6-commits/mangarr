"""Conservative publication checks; no filesystem mutations."""
from decimal import Decimal, InvalidOperation


def chapter_key(value):
    if isinstance(value, bool):
        raise ValueError("Invalid chapter number")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid chapter number") from None
    if (not number.is_finite() or number < 0 or number > 1000000
            or number.as_tuple().exponent < -8):
        raise ValueError("Invalid chapter number")
    return number


def assess_volume(manifest, catalog_id, chapters):
    """Return readiness and missing chapter keys; never infer publication."""
    if (manifest.state != "verified" or manifest.language != "en"
            or manifest.catalog_id != catalog_id or not manifest.publisher
            or not manifest.evidence_url or not manifest.reviewed_at):
        return {"ready": False, "reason": "Unverified edition", "missing": []}
    try:
        expected = [chapter_key(n) for n in manifest.expected_chapters]
    except (ValueError, TypeError):
        return {"ready": False, "reason": "Invalid manifest", "missing": []}
    if not expected or len(set(expected)) != len(expected):
        return {"ready": False, "reason": "Invalid manifest", "missing": []}
    owned = {}
    path_counts = {}
    for chapter in chapters:
        if chapter.excluded or not chapter.downloaded or not chapter.file_path:
            continue
        path_counts[chapter.file_path] = path_counts.get(chapter.file_path, 0) + 1
        try:
            key = chapter_key(chapter.number)
        except ValueError:
            continue
        owned.setdefault(key, []).append(chapter.file_path)
    missing = [str(n) for n in expected if len(owned.get(n, [])) != 1]
    paths = [owned[n][0] for n in expected if len(owned.get(n, [])) == 1]
    ready = not missing and len(paths) == len(set(paths)) and all(
        p.lower().endswith(".cbz") and path_counts[p] == 1 for p in paths)
    return {"ready": ready, "reason": "Inventory complete" if ready else "Missing or shared chapter archives",
            "missing": missing}
