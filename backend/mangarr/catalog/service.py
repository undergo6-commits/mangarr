"""The catalog's one entry point for the rest of Mangarr."""

from __future__ import annotations

import logging
from pathlib import Path

from . import mangabaka, observations, queries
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
