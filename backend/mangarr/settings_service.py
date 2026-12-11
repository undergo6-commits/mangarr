"""Runtime-editable settings stored in the Settings table."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Setting
from .sources.routing import SOURCE_PROXY_NAMES, validate_proxy_url

CONTENT_SOURCE_NAMES = (
    "mangaplus",
    "webtoons",
    "mangadex",
    "mangafire",
    "weebcentral",
    "atsumaru",
    "fanfox",
    "tcbscans",
    "asura",
    "toonily",
)

DEFAULTS: dict[str, str] = {
    # Media management
    "preferred_title_language": "provider",
    "naming_template": "{series} - Ch. {chapter:04.1f}",
    "naming_template_no_volume": "{series} - Ch. {chapter:04.1f}",
    # Fork: "chapters only" — volumes are ignored everywhere: no volume in file
    # names or ComicInfo, no source volume data, no volume mapping review, and
    # the Issues page offers to strip Volume tags from existing archives.
    "chapters_only": "false",
    # Fork: Mangarr Catalog (catalog/). Off = nothing is recorded. On = chapter
    # refreshes record each source's list in catalog.db and the series page
    # can compare sources. Batch 1 never changes chapters, files or downloads.
    "catalog_enabled": "false",
    # Fork: catalog-managed series download confirmed extras (bonus chapters,
    # omakes, specials) only when this is on; until then they are held
    "catalog_extras": "false",
    # Fork (step 5): "sites agree" and "next chapter on a trusted site" confirm
    # on their own; off returns every automatic confirmation to a proposal
    "catalog_auto_confirm": "false",
    # Fork: group names shown as "Official" on the series page (one per line)
    "official_groups": "\n".join([
        "MANGA UP!", "MANGA Plus", "VIZ Media", "VIZ", "Yen Press", "Seven Seas",
        "Kodansha", "K MANGA", "Comikey", "J-Novel Club", "Square Enix", "Azuki",
        "INKR", "Mangamo", "Ize Press", "Tappytoon", "Lezhin", "Manta", "Tapas",
        "WEBTOON", "Pocket Comics", "Coolmic", "Shonen Jump", "Yen On", "Denpa",
        "Kaiten Books", "One Peace Books", "Ghost Ship", "TOKYOPOP", "Dark Horse",
    ]),
    # Fork: refuse a download whose pages are byte-for-byte identical to
    # another chapter already in the series (a source listing one chapter
    # under several numbers). Off = every download is kept.
    "reject_duplicate_chapters": "true",
    # Optional lossy optimization of new direct-download pages only.
    "image_optimization_enabled": "false",
    "image_optimization_format": "webp",
    "image_optimization_quality": "85",
    "image_optimization_max_width": "0",
    # Source priority: comma-separated source names, first = preferred.
    # Official sources first, then fast scanlation sources (tcbscans) ahead
    # of archive sources so new chapters are grabbed as soon as they appear.
    "source_priority": "mangaplus,webtoons,tcbscans,mangadex,mangafire,weebcentral,atsumaru,asura,fanfox,toonily,viz,wikipedia,nyaa",
    # MangaDex credentials (personal API client)
    "mangadex_client_id": "",
    "mangadex_client_secret": "",
    "mangadex_username": "",
    "mangadex_password": "",
    "mangadex_language": "en",
    "torznab_indexers": "[]",
    "torrent_query_templates": "{series}",
    "torrent_monitor_enabled": "false",
    # qBittorrent
    "qbittorrent_url": "http://localhost:8080",
    "qbittorrent_username": "admin",
    "qbittorrent_password": "",
    "qbittorrent_category": "mangarr",
    "qbittorrent_enabled": "false",
    # Automatic add-time torrent selection inspects .torrent metadata first,
    # then chooses one seeded release with the most missing-chapter coverage.
    "torrent_auto_max_size_gib": "30",
    "torrent_auto_min_seeders": "1",
    # Downloads root shared by mangarr and qBittorrent. The category is
    # appended unless the path already ends with it (backward compatibility
    # for installations that stored the final category directory here).
    # Empty = qBittorrent's default save path.
    "downloads_dir": "",
    # Torrent import: "hardlink" keeps seeding without using double the
    # space (needs downloads + library on one filesystem); "copy" is the
    # safe cross-filesystem fallback.
    "import_mode": "hardlink",
    # Sources on/off
    "source_mangadex_enabled": "true",
    "source_mangafire_enabled": "true",
    "source_weebcentral_enabled": "true",
    "source_atsumaru_enabled": "true",
    "source_fanfox_enabled": "false",
    # Official WEBTOON Originals; only currently-free episodes are listed
    "source_webtoons_enabled": "true",
    "source_tcbscans_enabled": "true",
    "source_asura_enabled": "true",
    # Opt-in: Toonily includes mature content.
    "source_toonily_enabled": "false",
    # MangaPlus needs a residential IP (bans datacenters); off until the user
    # confirms it reaches the API from their host
    "source_mangaplus_enabled": "false",
    "source_nyaa_enabled": "false",
    # Wikipedia serves no chapters — it only contributes chapter→volume maps
    "source_wikipedia_enabled": "true",
    # Official metadata-only source for VIZ-licensed properties.
    "source_viz_enabled": "true",
    # Optional HTTP(S) proxy used only for chapter page/image bytes. Source
    # discovery, metadata, authentication, and page manifests stay direct.
    "download_proxy_url": "",
    **{f"source_{name}_proxy_enabled": "false" for name in CONTENT_SOURCE_NAMES},
    # Explicit opt-in for broader routing. "inherit" preserves the existing
    # content-only controls; "all" uses this source's URL for every request,
    # including signing, discovery, metadata, manifests, and image bytes.
    **{f"source_{name}_proxy_mode": "inherit" for name in SOURCE_PROXY_NAMES},
    **{f"source_{name}_proxy_url": "" for name in SOURCE_PROXY_NAMES},
    # Jobs
    "monitor_interval_minutes": "60",
    # Finished series whose monitored chapters are all on disk: "keep"
    # checking every pass, "slow" down to once per finished_series_check_days,
    # or "unmonitor" them
    "finished_series_mode": "slow",
    "finished_series_check_days": "7",
    # how often enabled import lists are synced
    "import_list_sync_hours": "6",
    # Fork: which sources may add chapters ("main" = MangaUpdates + the top
    # source, "all" = every linked source); see chapter_authority
    "chapter_list_mode": "all",
    # Fork: when a download fails because of its source, queue the chapter
    # from the next linked source right away (duplicate pages always did)
    "auto_source_fallback": "false",
    # Fork: how many sources may download at once (one chapter per source)
    "direct_parallel_downloads": "1",
    # Fork: database maintenance
    "backup_enabled": "true",
    "backup_interval_hours": "24",
    "backup_retention": "7",
    # history events older than this many days are deleted daily; 0 = keep all
    "history_retention_days": "0",
    # Fork: Suwayomi bridge. suwayomi_sources is a JSON list of the Suwayomi
    # sources used as Mangarr sources: [{"id": "123", "name": "...", "lang": "en"}]
    "suwayomi_enabled": "false",
    "suwayomi_url": "",
    # Fork: address the browser opens for the sidebar "Suwayomi" link; blank =
    # suwayomi_url, with a docker/localhost host swapped for Mangarr's own host
    "suwayomi_web_url": "",
    "suwayomi_sources": "[]",
    # Library
    "library_scan_on_add": "true",  # adopt existing on-disk files on add/refresh
    # Outbound webhook fired when chapters are imported (e.g. NextPanel's
    # /api/v1/webhooks/mangarr endpoint). Secret is sent as X-Webhook-Secret.
    "webhook_enabled": "false",
    "webhook_url": "",
    "webhook_secret": "",
    # Kavita: ask the reader to scan after imports so new chapters appear
    # without waiting for its own scheduled scan.
    "kavita_enabled": "false",
    "kavita_url": "",
    "kavita_api_key": "",
    # "series" scans just the affected series when Kavita already knows it
    # (falling back to its library otherwise); "library" always scans whole.
    "kavita_scan_mode": "series",
    # JSON {"<root_folder_id>": <kavita library id>}; empty = match by path
    "kavita_library_map": "",
    # Fork: JSON {"<root_folder_id>": "<Kavita's path to that folder>"}; empty
    # = take it from the matched Kavita library's folder
    "kavita_path_map": "",
}

SECRET_KEYS = {
    "mangadex_client_secret", "mangadex_password", "qbittorrent_password",
    "webhook_secret", "kavita_api_key", "download_proxy_url",
    *{f"source_{name}_proxy_url" for name in SOURCE_PROXY_NAMES},
}


def chapters_only(values: dict[str, str]) -> bool:
    """True when the library is managed by chapter number alone."""
    return values.get("chapters_only", "false") == "true"


def validate_template(key: str, template: str) -> None:
    from .library.naming import chapter_filename

    try:
        # render with and without a volume — both paths must work
        chapter_filename(template, template, "Sample Series", 12.5, 3, "Title")
        chapter_filename(template, template, "Sample Series", 12.5, None, "Title")
    except (KeyError, ValueError, IndexError) as exc:
        raise ValueError(
            f"{key} is not a valid template (use {{series}}, {{volume}}, "
            f"{{chapter}}, {{title}}): {exc}"
        ) from exc


def validate(values: dict[str, str]) -> None:
    """Reject values that would break things later if stored: a bad naming
    template fails every download at rename time, and a non-numeric monitor
    interval would abort scheduler startup. Raises ValueError."""
    from .download.images import ImageOptimization

    from .sources.torznab import validate_indexers
    from .sources.queries import validate_templates

    if "torznab_indexers" in values:
        validate_indexers(values["torznab_indexers"])
    if "torrent_query_templates" in values:
        validate_templates(values["torrent_query_templates"], required=True)
    if values.get("torrent_monitor_enabled", "false") not in {"true", "false"}:
        raise ValueError("torrent_monitor_enabled must be true or false")
    if values.get("catalog_enabled", "false") not in {"true", "false"}:
        raise ValueError("catalog_enabled must be true or false")
    if values.get("catalog_auto_confirm", "false") not in {"true", "false"}:
        raise ValueError("catalog_auto_confirm must be true or false")
    if values.get("catalog_extras", "false") not in {"true", "false"}:
        raise ValueError("catalog_extras must be true or false")
    if values.get("chapters_only", "false") not in {"true", "false"}:
        raise ValueError("chapters_only must be true or false")
    if values.get("reject_duplicate_chapters", "true") not in {"true", "false"}:
        raise ValueError("reject_duplicate_chapters must be true or false")
    ImageOptimization.from_settings(values)

    for key in ("naming_template", "naming_template_no_volume"):
        if key not in values:
            continue
        validate_template(key, values[key])
    if "monitor_interval_minutes" in values:
        raw = values["monitor_interval_minutes"]
        try:
            minutes = int(raw)
        except (TypeError, ValueError):
            raise ValueError("monitor_interval_minutes must be a whole number") from None
        if minutes < 1:
            raise ValueError("monitor_interval_minutes must be at least 1")
    for key, minimum in (
        ("torrent_auto_max_size_gib", 1),
        ("torrent_auto_min_seeders", 0),
        ("finished_series_check_days", 1),
        ("import_list_sync_hours", 1),
        ("direct_parallel_downloads", 1),
        ("backup_interval_hours", 1),
        ("backup_retention", 1),
        ("history_retention_days", 0),
    ):
        if key not in values:
            continue
        try:
            number = int(values[key])
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a whole number") from None
        if number < minimum:
            raise ValueError(f"{key} must be at least {minimum}")

    if "direct_parallel_downloads" in values and int(values["direct_parallel_downloads"]) > 10:
        raise ValueError("direct_parallel_downloads must be at most 10")
    if values.get("auto_source_fallback", "false") not in {"true", "false"}:
        raise ValueError("auto_source_fallback must be true or false")
    if values.get("chapter_list_mode", "all") not in {"main", "all"}:
        raise ValueError("chapter_list_mode must be main or all")
    if values.get("backup_enabled", "true") not in {"true", "false"}:
        raise ValueError("backup_enabled must be true or false")

    if "finished_series_mode" in values:
        from .automation import FINISHED_SERIES_MODES

        if values["finished_series_mode"] not in FINISHED_SERIES_MODES:
            raise ValueError(
                "finished_series_mode must be one of " + ", ".join(FINISHED_SERIES_MODES)
            )

    if "preferred_title_language" in values:
        if values["preferred_title_language"] not in {"provider", "english", "romaji", "native"}:
            raise ValueError(
                "preferred_title_language must be one of provider, english, romaji, native"
            )

    for key in ("download_proxy_url", *(f"source_{name}_proxy_url" for name in SOURCE_PROXY_NAMES)):
        if values.get(key):
            validate_proxy_url(values[key], key)
    for name in SOURCE_PROXY_NAMES:
        mode_key = f"source_{name}_proxy_mode"
        mode = values.get(mode_key, "inherit")
        if mode not in {"inherit", "all"}:
            raise ValueError(f"{mode_key} must be inherit or all")
        if (
            mode == "all"
            and values.get(f"source_{name}_enabled", DEFAULTS[f"source_{name}_enabled"]) == "true"
            and not values.get(f"source_{name}_proxy_url")
        ):
            raise ValueError(f"source_{name}_proxy_url is required for all source requests")

    proxy_enabled = any(
        values.get(
            f"source_{name}_enabled",
            DEFAULTS[f"source_{name}_enabled"],
        ) == "true"
        and values.get(f"source_{name}_proxy_enabled") == "true"
        and values.get(f"source_{name}_proxy_mode", "inherit") != "all"
        for name in CONTENT_SOURCE_NAMES
    )
    if proxy_enabled and not values.get("download_proxy_url"):
        raise ValueError(
            "download_proxy_url is required when a source content proxy is enabled"
        )

    if "suwayomi_sources" in values:
        import json

        try:
            parsed = json.loads(values["suwayomi_sources"] or "[]")
        except ValueError:
            raise ValueError("suwayomi_sources must be a JSON list") from None
        if not isinstance(parsed, list):
            raise ValueError("suwayomi_sources must be a JSON list")
    if values.get("suwayomi_enabled", "false") not in {"true", "false"}:
        raise ValueError("suwayomi_enabled must be true or false")
    if values.get("suwayomi_url") and not values["suwayomi_url"].startswith(("http://", "https://")):
        raise ValueError("suwayomi_url must start with http:// or https://")
    if values.get("suwayomi_web_url") and not values["suwayomi_web_url"].startswith(("http://", "https://")):
        raise ValueError("suwayomi_web_url must start with http:// or https://")
    for key, value in values.items():
        if _is_dynamic_key(key) and value not in {"true", "false"}:
            raise ValueError(f"{key} must be true or false")

    from .kavita import validate_settings as validate_kavita

    validate_kavita(values)


def _dynamic_defaults(values: dict[str, str]) -> dict[str, str]:
    """Fork: enable flags for the selected Suwayomi sources (on by default)."""
    from .sources.suwayomi import selected_names

    return {f"source_{info.mangarr_name}_enabled": "true" for info in selected_names(values)}


def _is_dynamic_key(key: str) -> bool:
    return key.startswith("source_suwa-") and key.endswith("_enabled")


async def get_all(session: AsyncSession) -> dict[str, str]:
    rows = (await session.execute(select(Setting))).scalars().all()
    values = dict(DEFAULTS)
    values.update({r.key: r.value for r in rows if r.key in DEFAULTS})
    dynamic = _dynamic_defaults(values)
    dynamic.update({r.key: r.value for r in rows if r.key in dynamic})
    values.update(dynamic)
    return values


async def get(session: AsyncSession, key: str) -> str:
    if _is_dynamic_key(key):
        return (await get_all(session)).get(key, "")
    row = await session.get(Setting, key)
    if row is not None:
        return row.value
    return DEFAULTS.get(key, "")


async def set_many(session: AsyncSession, values: dict[str, str]) -> None:
    for key, value in values.items():
        if key not in DEFAULTS and not _is_dynamic_key(key):
            continue
        row = await session.get(Setting, key)
        if row is None:
            session.add(Setting(key=key, value=value))
        else:
            row.value = value
    await session.commit()
    if "catalog_auto_confirm" in values:
        import asyncio

        from .catalog.service import get_catalog
        from .catalog.verify import set_auto

        try:
            await asyncio.to_thread(set_auto, get_catalog().store, values["catalog_auto_confirm"] == "true")
        except Exception:  # noqa: BLE001 - the catalog isn't set up: nothing to switch
            import logging

            logging.getLogger(__name__).warning("catalog: couldn't apply the automatic-confirm switch", exc_info=True)
    if "catalog_extras" in values:
        from .catalog_bridge import forget_extras_setting

        forget_extras_setting()
