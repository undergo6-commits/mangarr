"""Explicit, bounded identity reconciliation and edition management."""
import asyncio
import time
from uuid import uuid4
from typing import Literal
from pathlib import PurePosixPath, PureWindowsPath
from dataclasses import asdict

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from .. import USER_AGENT, kavita, settings_service
from ..db import get_session
from ..models import Series, KavitaSync, IdentityReview, IdentitySnapshot, CanonicalIdentity, EditionManifest, Chapter, RootFolder, utcnow
from ..identity_reconciliation import MangaBakaClient, MangaBakaError, preview_cached_identity, compare_identity

router = APIRouter(prefix="/identity", tags=["identity"])
_preview_lock = asyncio.Lock()
_bulk_tokens = {}
_review_tokens = {}  # bounded, short-lived evidence; never persisted



def translate_folder(root: str, folder: str, mappings: dict[str, str]) -> str | None:
    """Longest component-aligned parent mapping, never a string-prefix guess."""
    local = PurePosixPath(root)
    relative = PurePosixPath(folder.replace(chr(92), "/"))
    if not local.is_absolute() or relative.is_absolute() or ".." in (*local.parts, *relative.parts):
        return None
    for prefix, target in sorted(mappings.items(), key=lambda p: len(PurePosixPath(p[0]).parts), reverse=True):
        parent = PurePosixPath(prefix)
        if not parent.is_absolute() or not local.is_relative_to(parent) or not target.strip():
            continue
        suffix = local.relative_to(parent) / relative
        return target.replace(chr(92), "/").rstrip("/") + "/" + suffix.as_posix()
    return None


def verify_file_paths(data: dict, folder: str) -> bool:
    """Require actual chapter files, all beneath the expected series folder."""
    expected = PureWindowsPath(folder)
    paths = []
    def walk(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "filePath":
                    paths.append(child)
                elif isinstance(child, (dict, list)):
                    walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    walk(data)
    return bool(paths) and all(
        isinstance(p, str) and ".." not in PureWindowsPath(p).parts
        and PureWindowsPath(p).is_absolute()
        and expected in PureWindowsPath(p).parents
        for p in paths
    )


class PreviewIn(BaseModel):
    after_id: int = Field(default=0, ge=0)
    limit: int = Field(default=5, ge=1, le=10)
    parent_paths: dict[str, str] = Field(default_factory=dict, max_length=20)


@router.post("/preview")
async def preview(body: PreviewIn, session: AsyncSession = Depends(get_session)):
    if _preview_lock.locked():
        raise HTTPException(409, "An identity preview is already running")
    async with _preview_lock:
        settings = await settings_service.get_all(session)
        if not kavita.is_configured(settings):
            raise HTTPException(409, "Kavita is not configured")
        rows = (await session.execute(
            select(Series.id, Series.title, Series.mangaupdates_id,
                   KavitaSync.kavita_series_id, Series.root_folder_id,
                   Series.folder_name, RootFolder.path, KavitaSync.kavita_library_id)
            .outerjoin(RootFolder, RootFolder.id == Series.root_folder_id)
            .outerjoin(KavitaSync, KavitaSync.series_id == Series.id)
            .where(Series.id > body.after_id, Series.deletion_pending == False)
            .order_by(Series.id).limit(body.limit + 1)
        )).all()
        saved = (await session.scalars(select(IdentityReview).where(
            IdentityReview.series_id.in_([row[0] for row in rows])))).all()
        decisions = {}
        for review in saved:
            decisions.setdefault((review.series_id, review.mangaupdates_id,
                                  review.kavita_series_id), {})[review.catalog_id] = review.decision
        await session.close()
        reader = kavita.KavitaClient(settings["kavita_url"], settings["kavita_api_key"])
        items = []
        try:
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as http:
                catalog = MangaBakaClient(http)
                for sid, title, muid, kid, root_id, folder, root_path, library_id in rows[:body.limit]:
                    item = {"series_id": sid, "title": title, "cached_kavita_series_id": kid,
                            "mangaupdates_id": muid, "saved_decisions": decisions.get((sid, muid, kid), {})}
                    try:
                        async with asyncio.timeout(40):
                            discovered_id = kid
                            item["folder_verified"] = False
                            # Only explicit root mappings qualify; no title fallback.
                            mapped = kavita.parse_library_map(settings.get("kavita_library_map", ""))
                            paths = kavita.parse_path_map(settings.get("kavita_path_map", ""))
                            library_id = mapped.get(root_id) or library_id
                            path = None
                            if paths.get(root_id) and folder:
                                path = kavita.kavita_series_folder(settings, root_id, root_path or "", folder, None)
                            elif root_path and folder:
                                path = translate_folder(root_path, folder, body.parent_paths)
                            if library_id and path:
                                found = await reader.find_series_by_folder(library_id, path)
                                if found:
                                    discovered_id = found
                                    # Filter results are candidates, not filesystem proof.
                            item["lookup_path"] = path
                            if not discovered_id and root_path:
                                library_id = await kavita.resolve_library_id(reader, settings, root_id, root_path)
                                if library_id:
                                    discovered_id = await reader.find_series_id(library_id, [title])
                            if discovered_id and path:
                                try:
                                    response = await reader._request("GET", "/api/Series/series-detail",
                                        params={"seriesId": discovered_id})
                                    item["folder_verified"] = verify_file_paths(response.json(), path)
                                except (kavita.KavitaError, ValueError):
                                    item["folder_verified"] = False
                            item["discovered_kavita_series_id"] = discovered_id
                            result = await preview_cached_identity(reader, catalog, discovered_id, muid)
                            item.update(asdict(result))
                            if not discovered_id:
                                item["reason"] = "No Kavita relationship found"
                            elif not muid:
                                item["reason"] = "Missing MangaUpdates ID"
                            elif result.state == "unavailable":
                                item["reason"] = "Kavita match or catalog cross-reference missing"
                            if result.kavita_id and result.catalog_ids:
                                details = {}
                                for candidate in dict.fromkeys((result.kavita_id, *result.catalog_ids)):
                                    if len(details) >= 5:
                                        raise MangaBakaError("Too many candidates")
                                    record = await catalog.resolve(candidate)
                                    details[candidate] = {k: record.get(k) for k in
                                        ("id", "title", "native_title", "authors", "year", "type")}
                                item["details"] = details
                                item.update(asdict(compare_identity(
                                    details[result.kavita_id]["id"],
                                    [details[c]["id"] for c in result.catalog_ids])))

                    except (MangaBakaError, kavita.KavitaError, ValueError, TimeoutError):
                        item.update(state="unavailable", reason="Identity lookup unavailable",
                                    kavita_id=None, catalog_ids=[])
                    discovered = item.get("discovered_kavita_series_id")
                    item["saved_decisions"] = decisions.get((sid, muid, discovered), {})
                    if item["state"] in ("agree", "conflict", "ambiguous") and discovered and (discovered == kid or item.get("folder_verified")):
                        token = uuid4().hex
                        if len(_review_tokens) >= 256:
                            _review_tokens.pop(next(iter(_review_tokens)))
                        _review_tokens[token] = (time.monotonic(), sid, muid, kid,
                            set(item["catalog_ids"]) | {item["kavita_id"]}, discovered, root_id, folder, root_path, item.get("lookup_path"))
                        item["review_token"] = token
                        item["bulk_eligible"] = bool(item.get("folder_verified") and item["state"] == "agree"
                            and len(item["catalog_ids"]) == 1 and not item["saved_decisions"])
                        if item["bulk_eligible"]:
                            _bulk_tokens[token] = item["catalog_ids"][0]
                        for old in list(_bulk_tokens):
                            if old not in _review_tokens:
                                _bulk_tokens.pop(old, None)
                    items.append(item)
        finally:
            await reader.close()
        from sqlalchemy.dialects.sqlite import insert
        for item in items:
            evidence = {k:v for k,v in item.items() if k not in ("review_token", "bulk_eligible", "saved_decisions")}
            stmt = insert(IdentitySnapshot).values(series_id=item["series_id"], evidence=evidence, checked_at=utcnow())
            await session.execute(stmt.on_conflict_do_update(index_elements=["series_id"], set_={"evidence":evidence,"checked_at":utcnow()}))
        await session.commit()
        return {"items": items, "next_after_id": items[-1]["series_id"] if len(rows) > body.limit else None,
                "read_only": False}


class ReviewIn(BaseModel):
    token: str = Field(max_length=64)
    catalog_id: int = Field(gt=0)
    decision: Literal["approved", "rejected"]
    bulk: bool = False
    activate: bool = False


@router.post("/review")
async def review(body: ReviewIn, session: AsyncSession = Depends(get_session)):
    async with _preview_lock:
        evidence = _review_tokens.get(body.token)
        if not evidence or time.monotonic() - evidence[0] > 900:
            raise HTTPException(409, "Preview expired; check the series again")
        _, sid, muid, kid, candidates, *extra = evidence
        discovered = extra[0] if extra else kid
        if body.bulk and (body.decision != "approved" or _bulk_tokens.get(body.token) != body.catalog_id):
            raise HTTPException(409, "Not eligible for bulk approval")
        if body.activate and (body.decision != "approved" or not extra or not extra[4]):
            raise HTTPException(409, "Activation requires a fresh folder-verified approval")
        if body.catalog_id not in candidates:
            raise HTTPException(422, "Candidate was not in the preview")
        current = (await session.execute(
            select(Series.mangaupdates_id, KavitaSync.kavita_series_id)
            .outerjoin(KavitaSync, KavitaSync.series_id == Series.id)
            .where(Series.id == sid, Series.deletion_pending == False)
        )).one_or_none()
        if current is None or tuple(current) != (muid, kid):
            raise HTTPException(409, "Series relationship changed; preview again")
        if extra:
            location = (await session.execute(select(Series.root_folder_id, Series.folder_name, RootFolder.path)
                .outerjoin(RootFolder, RootFolder.id == Series.root_folder_id)
                .where(Series.id == sid))).one_or_none()
            if location is None or tuple(location) != tuple(extra[1:4]):
                raise HTTPException(409, "Series folder changed; preview again")
            if discovered != kid or body.token in _bulk_tokens or body.activate:
                settings = await settings_service.get_all(session)
                await session.rollback()
                reader = kavita.KavitaClient(settings["kavita_url"], settings["kavita_api_key"])
                try:
                    response = await reader._request("GET", "/api/Series/series-detail",
                        params={"seriesId": discovered})
                    if not extra[4] or not verify_file_paths(response.json(), extra[4]):
                        raise HTTPException(409, "Folder verification failed; preview again")
                finally:
                    await reader.close()
                current = (await session.execute(select(Series.mangaupdates_id, KavitaSync.kavita_series_id,
                    Series.root_folder_id, Series.folder_name, RootFolder.path)
                    .outerjoin(KavitaSync, KavitaSync.series_id == Series.id)
                    .outerjoin(RootFolder, RootFolder.id == Series.root_folder_id)
                    .where(Series.id == sid, Series.deletion_pending == False))).one_or_none()
                if current is None or tuple(current) != (muid, kid, *extra[1:4]):
                    raise HTTPException(409, "Series relationship changed; preview again")
        if body.decision == "approved":
            if body.token in _bulk_tokens and getattr(body, "bulk", False):
                existing = await session.scalar(select(IdentityReview.id).where(IdentityReview.series_id == sid))
                if existing is not None:
                    raise HTTPException(409, "Already reviewed; use individual review")
            other = await session.scalar(select(IdentityReview.id).where(
                IdentityReview.series_id == sid, IdentityReview.catalog_id != body.catalog_id,
                IdentityReview.decision == "approved"))
            if other is not None:
                raise HTTPException(409, "Reject the previous approved candidate first")
        from sqlalchemy.dialects.sqlite import insert
        stmt = insert(IdentityReview).values(series_id=sid, catalog_id=body.catalog_id,
            mangaupdates_id=muid, kavita_series_id=discovered, decision=body.decision,
            reviewed_at=utcnow())
        await session.execute(stmt.on_conflict_do_update(
            index_elements=["series_id", "catalog_id"],
            set_={"decision": body.decision, "reviewed_at": utcnow(),
                  "mangaupdates_id": muid, "kavita_series_id": discovered}))
        if body.activate:
            duplicate = await session.scalar(select(CanonicalIdentity.series_id).where(
                CanonicalIdentity.series_id != sid,
                (CanonicalIdentity.catalog_id == body.catalog_id) |
                (CanonicalIdentity.kavita_series_id == discovered)))
            if duplicate is not None:
                raise HTTPException(409, "Identity already assigned to another local series")
            canonical_stmt = insert(CanonicalIdentity).values(series_id=sid,
                catalog_id=body.catalog_id, mangaupdates_id=muid,
                kavita_series_id=discovered, confirmed_at=utcnow())
            await session.execute(canonical_stmt.on_conflict_do_update(
                index_elements=["series_id"], set_={"catalog_id":body.catalog_id,
                "mangaupdates_id":muid, "kavita_series_id":discovered, "confirmed_at":utcnow()}))
        elif body.decision == "rejected":
            await session.execute(delete(CanonicalIdentity).where(
                CanonicalIdentity.series_id == sid, CanonicalIdentity.catalog_id == body.catalog_id))
        await session.commit()
        _review_tokens.pop(body.token, None)
        _bulk_tokens.pop(body.token, None)
        return {"saved": True, "decision": body.decision}


@router.get("/reviews")
async def reviews(after_id: int = 0, session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(IdentityReview)
        .where(IdentityReview.id > after_id).order_by(IdentityReview.id).limit(100))).all()
    return [{"id": r.id, "series_id": r.series_id, "catalog_id": r.catalog_id,
             "decision": r.decision, "mangaupdates_id": r.mangaupdates_id,
             "kavita_series_id": r.kavita_series_id} for r in rows]


@router.get("/history")
async def history(after_id: int = 0, session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(IdentitySnapshot, Series.title)
        .join(Series, Series.id == IdentitySnapshot.series_id)
        .where(IdentitySnapshot.series_id > after_id, Series.deletion_pending == False)
        .order_by(IdentitySnapshot.series_id).limit(100))).all()
    return [{"series_id": row.series_id, "title": title, "checked_at": row.checked_at,
             "evidence": row.evidence} for row, title in rows]


@router.get("/canonical")
async def canonical(after_id: int = 0, session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(CanonicalIdentity)
        .join(Series, Series.id == CanonicalIdentity.series_id)
        .where(CanonicalIdentity.series_id > after_id, Series.deletion_pending == False,
               CanonicalIdentity.mangaupdates_id == Series.mangaupdates_id)
        .order_by(CanonicalIdentity.series_id).limit(100))).all()
    return [{"series_id": r.series_id, "catalog_id": r.catalog_id,
             "mangaupdates_id": r.mangaupdates_id, "kavita_series_id": r.kavita_series_id}
            for r in rows]


class EditionIn(BaseModel):
    edition_key: str = Field(min_length=1, max_length=120)
    volume: int = Field(gt=0, le=10000)
    publisher: str = Field(min_length=1, max_length=200)
    evidence_url: str = Field(min_length=1, max_length=2000)
    expected_chapters: list[str] = Field(min_length=1, max_length=500)
    verified: bool = False


@router.put("/editions/{series_id}")
async def save_edition(series_id: int, body: EditionIn, session: AsyncSession = Depends(get_session)):
    from ..jobs.tasks import series_lock
    async with series_lock(series_id):
        return await _save_edition_locked(series_id, body, session)


async def _save_edition_locked(series_id: int, body: EditionIn, session: AsyncSession):
    from urllib.parse import urlsplit
    from ..edition_policy import chapter_key
    from sqlalchemy.dialects.sqlite import insert
    identity = await session.get(CanonicalIdentity, series_id)
    series = await session.get(Series, series_id)
    if not series or series.deletion_pending or not identity or identity.mangaupdates_id != series.mangaupdates_id:
        raise HTTPException(409, "Confirm current series identity first")
    try:
        numbers = [chapter_key(n) for n in body.expected_chapters]
        url = urlsplit(body.evidence_url)
        if len(set(numbers)) != len(numbers) or url.scheme != "https" or not url.hostname or not body.publisher.strip() or not body.edition_key.strip():
            raise ValueError("Invalid publication evidence")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    values = dict(series_id=series_id, catalog_id=identity.catalog_id,
        edition_key=body.edition_key.strip(), volume=body.volume, language="en",
        publisher=body.publisher.strip(), evidence_url=body.evidence_url,
        expected_chapters=[str(n) for n in numbers],
        state="verified" if body.verified else "provisional",
        reviewed_at=utcnow() if body.verified else None)
    stmt = insert(EditionManifest).values(**values)
    await session.execute(stmt.on_conflict_do_update(
        index_elements=["series_id", "edition_key", "volume"], set_=values))
    await session.commit()
    return {"saved": True, "state": values["state"]}


@router.get("/editions/{series_id}")
async def editions(series_id: int, session: AsyncSession = Depends(get_session)):
    from ..edition_policy import assess_volume
    identity = await session.get(CanonicalIdentity, series_id)
    series = await session.get(Series, series_id)
    if not series or series.deletion_pending:
        raise HTTPException(404, "Series not found")
    manifests = (await session.scalars(select(EditionManifest).where(
        EditionManifest.series_id == series_id).order_by(EditionManifest.edition_key, EditionManifest.volume))).all()
    chapters = (await session.scalars(select(Chapter).where(Chapter.series_id == series_id))).all()
    catalog_id = identity.catalog_id if identity and identity.mangaupdates_id == series.mangaupdates_id else None
    return [{"id": m.id, "edition_key": m.edition_key, "volume": m.volume,
        "publisher": m.publisher, "evidence_url": m.evidence_url,
        "expected_chapters": m.expected_chapters, "state": m.state,
        "inventory": assess_volume(m, catalog_id, chapters)} for m in manifests]


@router.post("/editions/{series_id}/{manifest_id}/compile")
async def compile_volume(series_id: int, manifest_id: int, session: AsyncSession = Depends(get_session)):
    import os
    from types import SimpleNamespace
    from ..jobs.tasks import series_lock
    from ..metadata_issues import manual_archive_lock
    from ..library.edition_compile import compile_edition
    from ..util import run_file_work

    export_root = os.environ.get("MANGARR_EDITION_EXPORT_ROOT")
    if not export_root:
        raise HTTPException(409, "Edition export directory is not configured")
    async with series_lock(series_id), _preview_lock, manual_archive_lock:
        series = await session.get(Series, series_id)
        identity = await session.get(CanonicalIdentity, series_id)
        manifest = await session.get(EditionManifest, manifest_id)
        if not series or series.deletion_pending or not identity or identity.mangaupdates_id != series.mangaupdates_id:
            raise HTTPException(409, "Current confirmed identity required")
        if not manifest or manifest.series_id != series_id:
            raise HTTPException(404, "Edition not found")
        chapters = (await session.scalars(select(Chapter).where(Chapter.series_id == series_id))).all()
        # Reject archives referenced by another series, even if its chapter
        # is excluded or no longer marked downloaded.
        from ..edition_policy import chapter_key
        try:
            expected = {chapter_key(n) for n in manifest.expected_chapters}
            selected = [ch for ch in chapters if ch.downloaded
                        and not ch.excluded and ch.file_path
                        and chapter_key(ch.number) in expected]
        except (ValueError, TypeError) as exc:
            raise HTTPException(409, "Invalid chapter numbering; review edition manifest") from exc
        paths = {ch.file_path for ch in selected}
        if paths:
            selected_ids = {ch.id for ch in selected}
            references = (await session.execute(select(Chapter.id, Chapter.file_path).where(
                Chapter.file_path.in_(paths)))).all()
            if any(ch_id not in selected_ids for ch_id, _ in references):
                raise HTTPException(409, "Archive is referenced by another chapter")
        roots = (await session.scalars(select(RootFolder.path))).all()
        # Detach plain values before releasing the database transaction.
        m = SimpleNamespace(**{k:getattr(manifest,k) for k in (
            "id","series_id","catalog_id","state","language","publisher","evidence_url",
            "reviewed_at","expected_chapters","volume")})
        owned = [SimpleNamespace(**{k:getattr(ch,k) for k in (
            "number","excluded","downloaded","file_path")}) for ch in chapters]
        catalog_id, title = identity.catalog_id, series.title
        await session.rollback()
        try:
            return await run_file_work(
                compile_edition, m, catalog_id, owned, export_root, roots, title)
        except (ValueError, OSError) as exc:
            raise HTTPException(409, "Edition compilation failed; originals retained") from exc


@router.get("/source-review/{series_id}")
async def source_review(series_id: int, session: AsyncSession = Depends(get_session)):
    """Local evidence only: never promote a title match to verified identity."""
    from ..models import SeriesSourceLink
    from ..titles import source_title_key
    series = await session.get(Series, series_id)
    if not series or series.deletion_pending:
        raise HTTPException(404, "Series not found")
    identity = await session.get(CanonicalIdentity, series_id)
    snapshot = await session.get(IdentitySnapshot, series_id)
    record = {}
    if identity and snapshot and identity.mangaupdates_id == series.mangaupdates_id:
        record = (snapshot.evidence.get("details") or {}).get(str(identity.catalog_id), {})
        if record.get("id") != identity.catalog_id:
            record = {}
    titles = {source_title_key(t) for t in (record.get("title"), record.get("native_title"))
              if isinstance(t, str) and t.strip()} - {""}
    links = (await session.scalars(select(SeriesSourceLink).where(
        SeriesSourceLink.series_id == series_id).order_by(SeriesSourceLink.source_name))).all()
    result = []
    for link in links:
        duplicate = await session.scalar(select(SeriesSourceLink.id).where(
            SeriesSourceLink.series_id != series_id,
            SeriesSourceLink.source_name == link.source_name,
            SeriesSourceLink.external_id == link.external_id).limit(1))
        state = ("duplicate" if duplicate is not None else
                 "unverified" if not titles or not link.external_title else
                 "title_agrees" if source_title_key(link.external_title) in titles else
                 "review_required")
        result.append({"source": link.source_name, "external_id": link.external_id,
                       "title": link.external_title, "state": state})
    approvals = (await session.scalars(select(IdentityReview).where(
        IdentityReview.series_id == series_id,
        IdentityReview.decision == "approved",
        IdentityReview.mangaupdates_id == series.mangaupdates_id,
    ))).all()
    current = identity is not None and identity.mangaupdates_id == series.mangaupdates_id
    state = ("confirmed" if current else "stale" if identity is not None else
             "approved_not_active" if approvals else "unconfirmed")
    return {"series_id": series_id, "canonical_titles": sorted(titles), "links": result,
            "identity_state": state,
            "catalog_id": identity.catalog_id if current else None,
            "approved_catalog_ids": [review.catalog_id for review in approvals]}


class ReleaseMappingIn(BaseModel):
    source_name: str = Field(min_length=1, max_length=120)
    source_series_id: str = Field(min_length=1, max_length=500)
    release_id: str = Field(min_length=1, max_length=500)
    provider_number: str = Field(min_length=1, max_length=40)
    canonical_numbers: list[str] = Field(min_length=1, max_length=50)


@router.put("/release-mappings/{series_id}")
async def save_release_mapping(series_id: int, body: ReleaseMappingIn,
                               session: AsyncSession = Depends(get_session)):
    from ..models import ChapterReleaseMapping, SeriesSourceLink
    from ..chapter_mapping import assess_release
    from ..edition_policy import chapter_key
    from ..jobs.tasks import series_lock
    from sqlalchemy.dialects.sqlite import insert
    async with series_lock(series_id), _preview_lock:
        series = await session.get(Series, series_id)
        identity = await session.get(CanonicalIdentity, series_id)
        if not series or series.deletion_pending or not identity or identity.mangaupdates_id != series.mangaupdates_id:
            raise HTTPException(409, "Current confirmed identity required")
        link = await session.scalar(select(SeriesSourceLink).where(
            SeriesSourceLink.series_id == series_id,
            SeriesSourceLink.source_name == body.source_name,
            SeriesSourceLink.external_id == body.source_series_id))
        if not link:
            raise HTTPException(409, "Source relationship has changed")
        expected = (await session.scalars(select(Chapter.number).where(
            Chapter.series_id == series_id, Chapter.excluded == False))).all()
        try:
            provider = chapter_key(body.provider_number)
            mapping = assess_release(provider, expected, approved_numbers=body.canonical_numbers)
        except ValueError as exc:
            raise HTTPException(422, "Invalid chapter number") from exc
        if mapping.state not in {"confirmed", "combined"}:
            raise HTTPException(422, "Mapping conflicts with local chapter inventory")
        values = dict(series_id=series_id, catalog_id=identity.catalog_id,
            source_name=body.source_name, source_series_id=body.source_series_id,
            release_id=body.release_id, provider_number=str(provider),
            canonical_numbers=[str(n) for n in mapping.canonical_numbers],
            state=mapping.state, reviewed_at=utcnow())
        stmt = insert(ChapterReleaseMapping).values(**values)
        await session.execute(stmt.on_conflict_do_update(
            index_elements=["series_id", "source_name", "source_series_id", "release_id"],
            set_=values))
        await session.commit()
        return {"saved": True, "state": mapping.state, "acquisition_enabled": False}


@router.get("/release-mappings/{series_id}")
async def release_mappings(series_id: int, after_id: int = 0,
                           session: AsyncSession = Depends(get_session)):
    from ..models import ChapterReleaseMapping, SeriesSourceLink
    series = await session.get(Series, series_id)
    if not series or series.deletion_pending:
        raise HTTPException(404, "Series not found")
    identity = await session.get(CanonicalIdentity, series_id)
    links = dict((await session.execute(select(SeriesSourceLink.source_name,
        SeriesSourceLink.external_id).where(SeriesSourceLink.series_id == series_id))).all())
    rows = (await session.scalars(select(ChapterReleaseMapping).where(
        ChapterReleaseMapping.series_id == series_id,
        ChapterReleaseMapping.id > after_id).order_by(ChapterReleaseMapping.id).limit(100))).all()
    return [{"id": r.id, "source_name": r.source_name, "source_series_id": r.source_series_id,
        "release_id": r.release_id, "provider_number": r.provider_number,
        "canonical_numbers": r.canonical_numbers, "state": r.state,
        "current": bool(identity and identity.mangaupdates_id == series.mangaupdates_id
                        and identity.catalog_id == r.catalog_id
                        and links.get(r.source_name) == r.source_series_id)}
        for r in rows]


@router.get("/provider-releases/{series_id}")
async def provider_releases(series_id: int, source_name: str, offset: int = 0,
                            session: AsyncSession = Depends(get_session)):
    """Inspect one linked provider on demand; never change inventory."""
    from ..models import SeriesSourceLink
    from ..sources import registry
    from ..chapter_mapping import assess_release
    if offset < 0:
        raise HTTPException(422, "Invalid offset")
    series = await session.get(Series, series_id)
    if not series or series.deletion_pending:
        raise HTTPException(404, "Series not found")
    link = await session.scalar(select(SeriesSourceLink).where(
        SeriesSourceLink.series_id == series_id,
        SeriesSourceLink.source_name == source_name))
    if not link:
        raise HTTPException(404, "Source link not found")
    values = await registry.apply_settings(session)
    source = next((s for s in registry.enabled_direct_sources(values)
                   if s.name == source_name), None)
    if source is None:
        raise HTTPException(409, "Source is disabled")
    external_id = link.external_id
    expected = (await session.scalars(select(Chapter.number).where(
        Chapter.series_id == series_id, Chapter.excluded == False))).all()
    await session.rollback()
    if _preview_lock.locked():
        raise HTTPException(409, "Another identity operation is running")
    async with _preview_lock:
        try:
            releases = await asyncio.wait_for(source.list_chapters(external_id), timeout=30)
        except Exception as exc:
            raise HTTPException(502, "Provider release discovery failed") from exc
    items = []
    for release in releases[offset:offset+100]:
        try:
            mapping = assess_release(release.number, expected)
        except ValueError:
            mapping = None
        items.append({"release_id": release.external_id, "provider_number": str(release.number),
                      "title": release.title, "language": release.language,
                      "group": release.group, "state": mapping.state if mapping else "unmapped",
                      "canonical_numbers": [str(n) for n in mapping.canonical_numbers] if mapping else []})
    return {"source_name": source_name, "source_series_id": external_id,
            "items": items, "next_offset": offset+100 if len(releases)>offset+100 else None}
