"""Central access to configured sources, honoring settings (enabled flags,
credentials, priority order)."""

from sqlalchemy.ext.asyncio import AsyncSession

from .. import settings_service
from .base import DirectSource, TorrentIndexer
from .routing import SOURCE_PROXY_NAMES, SourceRoute, set_routes
from .asura import source as asura_source
from .toonily import source as toonily_source
from .atsumaru import source as atsumaru_source
from .fanfox import source as fanfox_source
from .mangadex import source as mangadex_source
from .mangafire import source as mangafire_source
from .mangaplus import source as mangaplus_source
from .nyaa import indexer as nyaa_indexer
from .tcbscans import source as tcbscans_source
from .webtoons import source as webtoons_source
from .weebcentral import source as weebcentral_source
from .viz import source as viz_source
from .wikipedia import source as wikipedia_source
from . import suwayomi

DIRECT_SOURCES: dict[str, DirectSource] = {
    mangaplus_source.name: mangaplus_source,
    webtoons_source.name: webtoons_source,
    mangadex_source.name: mangadex_source,
    mangafire_source.name: mangafire_source,
    weebcentral_source.name: weebcentral_source,
    atsumaru_source.name: atsumaru_source,
    tcbscans_source.name: tcbscans_source,
    asura_source.name: asura_source,
    fanfox_source.name: fanfox_source,
    toonily_source.name: toonily_source,
    viz_source.name: viz_source,
    wikipedia_source.name: wikipedia_source,
}
TORRENT_INDEXERS: dict[str, TorrentIndexer] = {
    nyaa_indexer.name: nyaa_indexer,
}
ALL_SOURCE_NAMES = [*DIRECT_SOURCES, *TORRENT_INDEXERS]


async def apply_settings(session: AsyncSession) -> dict[str, str]:
    """Bind a routing snapshot to this task; returns the settings dict."""
    values = await settings_service.get_all(session)
    # Fork: register/unregister the selected Suwayomi sources
    suwayomi.sync(DIRECT_SOURCES, values)
    mangadex_source.configure(
        client_id=values["mangadex_client_id"],
        client_secret=values["mangadex_client_secret"],
        username=values["mangadex_username"],
        password=values["mangadex_password"],
        language=values["mangadex_language"],
    )
    routes = {}
    for name in DIRECT_SOURCES:
        if (
            name in SOURCE_PROXY_NAMES
            and values.get(f"source_{name}_proxy_mode", "inherit") not in {"inherit", "all"}
        ):
            raise ValueError(f"{name} has an invalid source proxy mode")
        all_requests = (
            name in SOURCE_PROXY_NAMES
            and values.get(f"source_{name}_proxy_mode") == "all"
        )
        source_url = values.get(f"source_{name}_proxy_url", "")
        content_enabled = all_requests or (
            name in settings_service.CONTENT_SOURCE_NAMES
            and values.get(f"source_{name}_proxy_enabled") == "true"
        )
        routes[name] = SourceRoute(
            all_requests=all_requests, proxy_url=source_url,
            content_enabled=content_enabled,
            content_url=(source_url if all_requests else values["download_proxy_url"])
            if content_enabled else "",
        )
    set_routes(routes)
    return values


def display_name(name: str) -> str:
    """Fork: a readable source name for logs (Suwayomi sources are suwa-<id>)."""
    src = DIRECT_SOURCES.get(name)
    info = getattr(src, "info", None)
    return info.label if info is not None else name


def enabled_direct_sources(values: dict[str, str]) -> list[DirectSource]:
    order = [s.strip() for s in values["source_priority"].split(",") if s.strip()]
    sources = [
        DIRECT_SOURCES[name]
        for name in order
        if name in DIRECT_SOURCES and values.get(f"source_{name}_enabled") == "true"
    ]
    # include any enabled source missing from the priority string
    for name, src in DIRECT_SOURCES.items():
        if src not in sources and values.get(f"source_{name}_enabled") == "true":
            sources.append(src)
    return sources


def series_direct_sources(values: dict[str, str], series) -> list[DirectSource]:
    """Enabled direct sources in the order grabs try them for one series: its
    own priority override first, then the global order, minus the sources it
    blocks."""
    from ..automation import order_sources

    by_name = {src.name: src for src in enabled_direct_sources(values)}
    names = order_sources(list(by_name), series)
    # Explicit per-series preferences take precedence over the global profile.
    profile = values.get("acquisition_profile", "legacy")
    if profile == "suwayomi_first" and not (series.source_priority or "").strip():
        names.sort(key=lambda name: not name.startswith("suwa-"))
    elif profile == "suwayomi_only":
        names = [name for name in names if name.startswith("suwa-")]
    return [by_name[name] for name in names]


def enabled_torrent_indexers(values: dict[str, str]) -> list[TorrentIndexer]:
    from .torznab import configured_indexers

    return [
        idx
        for name, idx in TORRENT_INDEXERS.items()
        if values.get(f"source_{name}_enabled") == "true"
    ] + configured_indexers(values.get("torznab_indexers", "[]"))
