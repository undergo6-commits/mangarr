# Features

A full list of what Mangarr does. For setup, see [Installation](installation.md).

## Library management

- Search and add series using MangaUpdates, with AniList available as an alternative metadata provider.
- Browse your collection in a cover-based library, with per-series chapter tables and monitoring.
- See missing chapters on the Wanted page.
- Adopt an existing library in place, without downloading it again.
- Name files with configurable templates, set globally or per root folder, with separate patterns for chapters with and without a known volume.
- Or manage the library by chapter alone: **Chapters only** leaves volumes out of names, ComicInfo and source data, and offers to strip existing Volume tags.
- Check each series' identity automatically against MangaBaka and Kavita, and review doubtful matches under **Needs Attention**.
- Mark root folders as the default for manga, manhwa or manhua; Add Series preselects the matching folder from the series type. Setting a series' root folder creates its folder; deleting a root folder that series still use asks first.
- Recognize existing CBZ, CBR and PDF files and folders of loose images; preview renames and map unmatched files by hand.

## Downloads and queue

- Monitor series and download new chapters automatically from linked sources in your priority order.
- Search for releases manually, per chapter or per series.
- Package direct downloads as CBZ archives with embedded `ComicInfo.xml`; original image quality is kept unless you opt in to [image optimization](advanced.md#chapter-image-optimization).
- Pause and resume the queue, run several sources' downloads in parallel, select queue items with shift-click, retry selected failures, and re-queue a failed chapter from another linked source (manually or automatically).
- Refuse a site's "chapter not available" placeholder pages instead of importing them, and (optionally) downloads that duplicate another chapter's pages.
- Keep scheduled checks quick by asking each series' preferred source first; run on-demand checks for series released in the last week, month or year.
- Optional torrent downloads through an existing qBittorrent installation.

## Chapter numbering and volumes

- Choose which sources may add new chapters, for example MangaUpdates plus each series' main source, so one site's decimal or episode numbering doesn't create false "special" chapters.
- Add whole chapters only on real evidence (a file named for the chapter, or a source listing it while the series only has its decimals); decimals stay their own chapters.
- A series with no source linked yet gets its chapters from the files named for them, so existing files match right away.
- Review chapter-to-volume assignments from each source side by side after a Refresh, apply the one you trust, or confirm the current mapping yourself.
- Use publisher volume data from VIZ and printed-volume tables from Wikipedia where available.

## Mangarr Catalog (optional)

See [Catalog](catalog.md).

- Record what every linked source lists and compare them side by side per series (**Chapter sources**).
- Match releases to chapters when sites number differently: sites that agree, a site numbered higher or lower, a site that restarts its numbering each season, ranges, notices and extras. Decimal releases are their own chapters.
- Answer plain questions per series, or confirm in bulk from the **Catalog** page after a preview; every decision is logged and can be undone.
- Hand a series to the catalog: it then downloads only releases you confirmed, each for the chapter it really is, checking again before downloading and installing.
- Choose whether bonus chapters, omakes and specials are downloaded (**Extras**).
- Check files already on disk against evidence of which chapter they are, without changing anything.
- Use a local MangaBaka snapshot for the series identity check.

## Metadata and discovery

- Retrieve descriptions, covers, publication status and chapter information.
- Discover sequels, side stories and recommendations from AniList and MangaUpdates.
- Follow AniList, MyAnimeList, MangaDex or MangaUpdates reading lists and add new entries automatically.
- See recent and expected releases on the calendar.

## Reader integration

- Organize files for Kavita and Komga.
- Ask Kavita to rescan the affected series after imports, renames, cleanups and metadata fixes, with scan requests queued and retried if Kavita is unavailable.
- Send optional webhook notifications after imports.
- Use the authenticated REST API (`/api/v1`) for scripts and other applications.

## System management

- **Status**: health checks for root folders and network shares, disk space, integrations, overdue backups, stuck downloads, Kavita scans waiting or failing, and sources that keep timing out.
- **Tasks**, **Logs**, **Blocklist** and **Statistics** pages, in the style of Sonarr and Radarr.
- **Performance**: how long checks and tasks take, chapters released, grabbed, imported and failed per day, week and month, source problems (failures, timeouts, pauses), web requests per site, and how much disk Mangarr's saved data uses. See [Troubleshooting](troubleshooting.md#a-refresh-or-search-takes-a-long-time).
- **Sources**: per-source downloads OK and failed, common errors, timeouts and refusals, Suwayomi and FlareSolverr status, and the series each source fails on. A source that keeps failing one series is blocked for that series only.
- **Database**: scheduled and on-demand backups, restore, compacting, integrity checks and cleanup of old history.
- **Issues**: find ComicInfo metadata problems and apply recommended fixes in bulk.
- **Cleanup**: find chapters created by inconsistent source numbering and remove them; add whole chapters files prove (**Missing whole chapters**); rename every series at once (**Rename library**); clean up after a source you turned off (**Retired source cleanup**).
- **Series page**: each chapter's release (scanlation group or official publisher), with filters per release.

## Supported sources

Mangarr asks sources in the order you set under **Settings → Sources**. Availability, chapter coverage and access requirements vary by site and can change.

### Suwayomi

Connect a headless [Suwayomi-Server](https://github.com/Suwayomi/Suwayomi-Server) to use Tachiyomi/Mihon extensions as Mangarr sources. Selected Suwayomi sources join the normal priority list and download workflow; Mangarr installs and updates extensions from **Settings → Suwayomi**. See [Sources](sources.md#suwayomi).

### Native sources

| Source | Content | Enabled by default |
|---|---|---|
| MangaPlus | Official Shueisha releases; only some chapters are free. Requires a residential IP | No |
| WEBTOON | Official English WEBTOON Originals; currently free episodes only | Yes |
| TCB Scans | Selected Shonen Jump series | Yes |
| MangaDex | Large community catalog; an account is recommended | Yes |
| MangaFire | Broad English-language archive | Yes |
| WeebCentral | Broad manga catalog | Yes |
| Atsumaru | Manga, manhwa and manhua | Yes |
| Asura Scans | Manhwa and manhua | Yes |
| FanFox | Public reader, including numbered extras | No |
| Toonily | Manhwa, including mature content | No |

### Volume data (no downloads)

| Source | Provides |
|---|---|
| VIZ | Printed-volume mappings for VIZ-published series |
| Wikipedia | Printed-volume tables and chapter titles for other publishers |

### Optional torrent sources

Nyaa and Torznab indexers (Prowlarr, Jackett) work through an existing qBittorrent installation. Torrents are optional and not needed for direct or Suwayomi downloads; their settings appear once qBittorrent is enabled. See [Torrent Integration](torrent-integration.md).
