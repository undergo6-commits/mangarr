<p align="center">
  <img src="frontend/public/mangarr-icon.svg" width="160" height="160" alt="Mangarr icon">
</p>

# Mangarr

![stack](https://img.shields.io/badge/backend-FastAPI-009688) ![stack](https://img.shields.io/badge/frontend-React-61dafb) ![stack](https://img.shields.io/badge/db-SQLite-003b57) ![license](https://img.shields.io/badge/license-GPL--3.0-blue)

**Sonarr/Radarr-style automation for manga, manhwa and manhua.**

Mangarr helps you build, organize, monitor and maintain your digital comic library. It discovers new chapters, downloads releases from the sources you configure, manages metadata and organizes your collection for readers such as [Kavita](https://www.kavitareader.com) and [Komga](https://komga.org).

Mangarr is the automation and library-management part of your reading setup, not a reader itself.

Based on the original [Mangarr project by KiranTheRam](https://github.com/KiranTheRam/mangarr), this fork focuses on download reliability, large-library management, expanded source support and a system administration experience similar to Sonarr and Radarr.

## Features

### Library management

- Search and add series using MangaUpdates, with AniList available as an alternative metadata provider.
- Browse your collection in a cover-based library, with per-series chapter tables and monitoring.
- See missing chapters on the Wanted page.
- Adopt an existing library in place, without downloading it again.
- Name files with configurable templates, set globally or per root folder, with separate patterns for chapters with and without a known volume.
- Mark root folders as the default for manga, manhwa or manhua; Add Series preselects the matching folder from the series type.
- Recognize existing CBZ, CBR and PDF files and folders of loose images; preview renames and map unmatched files by hand.

### Downloads and queue

- Monitor series and download new chapters automatically from linked sources in your priority order.
- Search for releases manually, per chapter or per series.
- Package direct downloads as CBZ archives with embedded `ComicInfo.xml`; original image quality is kept unless you opt in to [image optimization](docs/advanced.md#chapter-image-optimization).
- Pause and resume the queue, run several sources' downloads in parallel, select queue items with shift-click, and re-queue a failed chapter from another linked source (manually or automatically).
- Optional torrent downloads through an existing qBittorrent installation.

### Chapter numbering and volumes

- Choose which sources may add new chapters, for example MangaUpdates plus each series' main source, so one site's split parts or episode numbering don't create false "special" chapters.
- Review chapter-to-volume assignments from each source side by side after a Refresh, apply the one you trust, or confirm the current mapping yourself.
- Use publisher volume data from VIZ and printed-volume tables from Wikipedia where available.

### Metadata and discovery

- Retrieve descriptions, covers, publication status and chapter information.
- Discover sequels, side stories and recommendations from AniList and MangaUpdates.
- Follow AniList, MyAnimeList, MangaDex or MangaUpdates reading lists and add new entries automatically.
- See recent and expected releases on the calendar.

### Reader integration

- Organize files for Kavita and Komga.
- Ask Kavita to rescan the affected series after imports, renames, cleanups and metadata fixes, with scan requests queued and retried if Kavita is unavailable.
- Send optional webhook notifications after imports.
- Use the authenticated REST API (`/api/v1`) for scripts and other applications.

### System management

- **Status**: health checks for root folders and network shares, disk space, integrations, overdue backups, stuck downloads, Kavita scans waiting or failing, and sources that keep timing out.
- **Tasks**, **Logs**, **Blocklist** and **Statistics** pages, in the style of Sonarr and Radarr.
- **Database**: scheduled and on-demand backups, restore, compacting, integrity checks and cleanup of old history.
- **Issues**: find ComicInfo metadata problems and apply recommended fixes in bulk.
- **Cleanup**: find chapters created by inconsistent source numbering and remove them.

## Supported sources

Mangarr asks sources in the order you set under **Settings → Sources**. Availability, chapter coverage and access requirements vary by site and can change.

### Suwayomi

Connect a headless [Suwayomi-Server](https://github.com/Suwayomi/Suwayomi-Server) to use Tachiyomi/Mihon extensions as Mangarr sources. Selected Suwayomi sources join the normal priority list and download workflow; Mangarr installs and updates extensions from **Settings → Suwayomi**. See [Sources](docs/sources.md#suwayomi).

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

Nyaa and Torznab indexers (Prowlarr, Jackett) work through an existing qBittorrent installation. Torrents are optional and not needed for direct or Suwayomi downloads; their settings appear once qBittorrent is enabled. See [Torrent Integration](docs/torrent-integration.md).

## Quick start

Mangarr is published to GitHub Container Registry as `ghcr.io/undergo6-commits/mangarr:latest`.

```bash
git clone https://github.com/undergo6-commits/mangarr.git
cd mangarr
docker compose up -d
```

Or add it to your own Compose file:

```yaml
services:
  mangarr:
    image: ghcr.io/undergo6-commits/mangarr:latest
    container_name: mangarr
    ports:
      - "6996:6996"
    volumes:
      - ./data/mangarr-config:/config
      - ./data/media:/media
    restart: unless-stopped
```

Open `http://localhost:6996` (or your Docker host's address), then:

1. Create your browser login.
2. Add a root folder under **Settings → Root Folders**, for example `/media/manga`.
3. Enable and order your sources under **Settings → Sources**.
4. Optionally connect Suwayomi, Kavita and a MangaDex account.
5. Add a series, or import your existing library.

Keep the `/config` directory on local storage; the media library can be on another disk, a NAS or a network share. Create the browser login on a trusted network before exposing Mangarr through a reverse proxy.

See the [Installation Guide](docs/installation.md) for Suwayomi, file permissions, upgrades and more.

## Using an existing library

Mount your library into the container, add it as a root folder, and use **Add New → Library import** to match its folders to series. Mangarr marks what you already have as owned and keeps files in their original format.

It recognizes common names such as:

```text
Series Title - Ch. 0012.cbz
Series Title - Vol. 03.cbz
Series Title - Vol. 03 Ch. 0012.cbz
Series Title - Ch. 0012-0015.pdf
```

Each series page can scan its folder, list and map files, preview renames and change its folder. See [Library Management](docs/library-management.md).

## Integrations

| Integration | Purpose |
|---|---|
| Suwayomi | Extension-based sources for search and downloads |
| Kavita | Targeted library scans after changes |
| Komga | Compatible folder layout and ComicInfo metadata |
| qBittorrent | Optional torrent downloads |
| Prowlarr / Jackett | Optional Torznab indexers |
| Webhooks | Notifications after imports |
| REST API | Scripts and other applications |

See [Integrations](docs/integrations.md).

## Documentation

| Guide | Contents |
|---|---|
| [Installation](docs/installation.md) | Docker, Suwayomi, permissions and upgrades |
| [Configuration](docs/configuration.md) | Environment variables, storage, login and API keys |
| [Sources](docs/sources.md) | Source details, priorities, accounts and timeouts |
| [Library Management](docs/library-management.md) | Imports, naming, volumes, Issues and cleanup |
| [Integrations](docs/integrations.md) | Kavita, Komga, webhooks and the API |
| [Torrent Integration](docs/torrent-integration.md) | qBittorrent, Nyaa and Torznab |
| [Advanced Configuration](docs/advanced.md) | Proxies and chapter image optimization |
| [Troubleshooting](docs/troubleshooting.md) | Common problems and recovery |
| [Development](docs/development.md) | Local development, tests, builds and versions |
| [Changelog](CHANGELOG.md) | Development history |

## Updating

```bash
docker compose pull
docker compose up -d
```

Create a backup under **System → Database** before updating. When moving from the original Mangarr image, keep your existing `/config` and media mappings and change only the image. This fork only adds database tables and columns, but switching back to the original image has not been tested, so keep a backup from before the switch. See [Installation](docs/installation.md#switching-from-the-original-mangarr).

## Responsible use

Respect each site's access rules and rate limits, and applicable copyright law. Mangarr has no content catalog of its own and does not host chapter files.

## Upstream project

This fork is based on [KiranTheRam/mangarr](https://github.com/KiranTheRam/mangarr). The original developer's roadmap is kept in [Upstream Roadmap](docs/upstream-roadmap.md); those items are not commitments of this fork.

## Development disclosure

Development of this fork is AI-assisted, using Anthropic's Claude, guided by the requirements of a self-hosted setup and checked by the project's automated tests. Keep backups and review changes before relying on new releases.

## Reporting a bug

Check [Troubleshooting](docs/troubleshooting.md) first. If the problem remains, [open a bug report](https://github.com/undergo6-commits/mangarr/issues/new?template=bug_report.yml) with the Mangarr version (bottom of the sidebar), what happened, and the relevant lines from **System → Logs**. Remove API keys, passwords and personal paths first.

## Support

If you find this fork useful, donations are appreciated: [Support development through PayPal](https://www.paypal.com/ncp/payment/3P7UGPY6ZKZE8)

## Credits and license

Mangarr was created by [KiranTheRam](https://github.com/KiranTheRam). This fork builds on the original project's design and implementation.

Mangarr is distributed under the GNU General Public License v3.0. See [LICENSE](LICENSE).
