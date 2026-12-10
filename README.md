<p align="center">
  <img src="docs/branding/logo-primary.png" width="480" alt="Mangarr, with Pícaro the pirate cat">
</p>

# Mangarr

![stack](https://img.shields.io/badge/backend-FastAPI-009688) ![stack](https://img.shields.io/badge/frontend-React-61dafb) ![stack](https://img.shields.io/badge/db-SQLite-003b57) ![license](https://img.shields.io/badge/license-GPL--3.0-blue)

**Sonarr/Radarr-style automation for manga, manhwa and manhua.**

Mangarr finds new chapters, downloads them from the sources you choose, and keeps your library named and organized for readers such as [Kavita](https://www.kavitareader.com) and [Komga](https://komga.org). It is not a reader itself.

This is a fork of [KiranTheRam/mangarr](https://github.com/KiranTheRam/mangarr) focused on download reliability, large libraries and Sonarr-style system pages.

## Highlights

- Monitors series and downloads new chapters automatically, in your source priority order.
- Native sources plus any Tachiyomi/Mihon extension through [Suwayomi](https://github.com/Suwayomi/Suwayomi-Server).
- Imports an existing library in place, with configurable file naming, or chapters only.
- Optional Mangarr Catalog: compares how every source numbers a series, asks you when they disagree, and downloads each release as the chapter it really is.
- Targeted Kavita rescans after changes.
- Status, Tasks, Logs, Blocklist, Statistics, Database backups and metadata Issues pages.

See the [full feature list](docs/features.md).

## Quick start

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

Run `docker compose up -d`, open `http://<your-host>:6996`, create your login, add a root folder and enable your sources. The [Installation guide](docs/installation.md) covers the rest.

## Documentation

[Features](docs/features.md) · [Installation](docs/installation.md) · [Configuration](docs/configuration.md) · [Sources](docs/sources.md) · [Library Management](docs/library-management.md) · [Catalog](docs/catalog.md) · [Integrations](docs/integrations.md) · [Torrents](docs/torrent-integration.md) · [Advanced](docs/advanced.md) · [Troubleshooting](docs/troubleshooting.md) · [Development](docs/development.md) · [Changelog](CHANGELOG.md)

The same guides are also in the [wiki](https://github.com/undergo6-commits/mangarr/wiki).

## Reporting a bug

Check [Troubleshooting](docs/troubleshooting.md) first, then [open a bug report](https://github.com/undergo6-commits/mangarr/issues/new?template=bug_report.yml).

## Responsible use

Respect each site's access rules and rate limits, and applicable copyright law. Mangarr has no content catalog of its own and does not host chapter files.

## Development disclosure

Development of this fork is AI-assisted, using Anthropic's Claude, guided by the requirements of a self-hosted setup and checked by the project's automated tests. Keep backups and review changes before relying on new releases.

## Support

If you find this fork useful, donations are appreciated: [Support development through PayPal](https://www.paypal.com/ncp/payment/3P7UGPY6ZKZE8)

## Credits and license

Mangarr was created by [KiranTheRam](https://github.com/KiranTheRam). The original roadmap is kept in [Upstream Roadmap](docs/upstream-roadmap.md). Mangarr is distributed under the GNU General Public License v3.0. See [LICENSE](LICENSE).
