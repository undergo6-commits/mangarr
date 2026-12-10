"""The catalog's one entry point for the rest of Mangarr."""

from __future__ import annotations

import logging
from pathlib import Path

from . import mangabaka, observations, queries, readiness, review, verify
from .store import CatalogStore

log = logging.getLogger(__name__)


class Catalog:
    def __init__(self, folder: Path, *, wal: bool = True) -> None:
        self.folder = Path(folder)
        self.store = CatalogStore(self.folder / "catalog.db", wal=wal)
        self.snapshot = mangabaka.SnapshotReader(
            self.folder / mangabaka.SNAPSHOT_NAME, self.folder / mangabaka.INDEX_NAME,
            previous=(self.folder / mangabaka.PREVIOUS_SNAPSHOT, self.folder / mangabaka.PREVIOUS_INDEX))

    async def record_refresh(self, ref: observations.SeriesRef,
                             provider_obs: list[observations.ProviderObs]) -> str:
        return await self.store.run(observations.record, self.store, ref, provider_obs)

    async def matrix(self, series_uuid: str, **kwargs) -> dict | None:
        return await self.store.run(lambda: queries.series_matrix(self.store, series_uuid, **kwargs))

    async def record_refresh_linked(self, ref: observations.SeriesRef,
                                    provider_obs: list[observations.ProviderObs],
                                    linked: list[tuple[str, str]]) -> str:
        return await self.store.run(observations.record, self.store, ref, provider_obs, linked)

    async def patterns(self, series_uuid: str) -> list[dict]:
        return await self.store.run(review.patterns, self.store, series_uuid)

    async def attention(self, series_uuid: str, owned: set[str] | None = None) -> list[dict]:
        return await self.store.run(lambda: review.attention(self.store, series_uuid, owned=owned))

    async def decide_pattern(self, series_uuid: str, key: str, accept: bool,
                             expected_count: int | None = None) -> dict:
        return await self.store.run(review.decide_pattern, self.store, series_uuid, key, accept,
                                    expected_count)

    async def map_release(self, release_id: int, targets: list[dict], reason: str = "") -> dict:
        return await self.store.run(review.map_release, self.store, release_id, targets, reason)

    async def reject_release(self, release_id: int, reason: str = "") -> dict:
        return await self.store.run(review.reject_release, self.store, release_id, reason)

    async def clear_release(self, release_id: int) -> dict:
        return await self.store.run(review.clear_release, self.store, release_id)

    async def shadow_report(self) -> dict:
        return await self.store.run(verify.shadow_report, self.store)

    async def readiness(self, series_uuid: str, owned: set[str] | None = None) -> dict:
        return await self.store.run(lambda: readiness.readiness(self.store, series_uuid, owned=owned))

    async def set_deferred(self, series_uuid: str, key: str, deferred: bool) -> dict:
        return await self.store.run(review.set_deferred, self.store, series_uuid, key, deferred)

    async def record_collection(self, series_uuid: str, outcome: str, sources_total: int,
                                sources_ok: int, detail: str = "") -> None:
        await self.store.run(readiness.record_collection, self.store, series_uuid, outcome,
                             sources_total, sources_ok, detail)

    async def collected_complete(self) -> set[str]:
        return await self.store.run(readiness.collected_complete, self.store)

    async def history(self, series_uuid: str) -> list[dict]:
        return await self.store.run(review.history, self.store, series_uuid)

    async def record_identity(self, ref: observations.SeriesRef, namespace: str, value: str,
                              *, replaced: dict | None = None, action: str = "fix-match") -> str:
        return await self.store.run(lambda: review.record_identity(
            self.store, ref, namespace, value, replaced=replaced, action=action))

    def series_of_release(self, release_id: int) -> str | None:
        with self.store.read() as conn:
            row = conn.execute(
                "SELECT ps.series_uuid FROM catalog_releases r JOIN catalog_provider_series ps"
                " ON ps.id=r.provider_series_id WHERE r.id=?", (release_id,)).fetchone()
            return self.store.resolve_uuid(conn, row["series_uuid"]) if row else None

    async def status(self) -> dict:
        data = await self.store.run(queries.status, self.store)
        data["mangabaka"] = await self.store.run(self._snapshot_status)
        data["mangabaka_import"] = mangabaka.progress()
        return data

    def _snapshot_status(self) -> dict:
        if not self.snapshot.available():
            return {"imported": False, "manual_folder": str(mangabaka.manual_folder(self.folder))}
        try:
            meta = self.snapshot.meta()
        except Exception as exc:  # noqa: BLE001 — a bad file is reported, not raised
            return {"imported": True, "error": str(exc)}
        return {"imported": True, "manual_folder": str(mangabaka.manual_folder(self.folder)), **meta}

    def status_import(self) -> dict:
        return mangabaka.progress()

    async def import_mangabaka(self) -> dict:
        return await mangabaka.download_and_import(self.folder)

    async def import_mangabaka_manual(self) -> dict:
        return await mangabaka.import_manual(self.folder)

    async def inspect_mangabaka(self) -> dict:
        path = self.folder / mangabaka.SNAPSHOT_NAME
        if not path.exists():
            return {"imported": False}
        return await self.store.run(mangabaka.inspect, path)

    async def backup(self, dest: Path) -> None:
        await self.store.run(self.store.backup_to, dest)


_catalog: Catalog | None = None


def get_catalog() -> Catalog:
    """The installation's catalog (created on first use, under data_dir)."""
    global _catalog
    if _catalog is None:
        from ..config import config  # process config only; no operational modules

        _catalog = Catalog(config.data_dir / "catalog", wal=config.sqlite_wal)
    return _catalog


def set_catalog(catalog: Catalog | None) -> None:
    """Tests point the app at a temporary catalog."""
    global _catalog
    _catalog = catalog
