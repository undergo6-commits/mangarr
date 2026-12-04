# Installation

## Docker Compose

Mangarr is published to GitHub Container Registry. The repository's
`docker-compose.yml` uses the published image and keeps configuration and media
under `./data`:

```bash
git clone https://github.com/undergo6-commits/mangarr.git
cd mangarr
docker compose up -d
```

Or add the service to your own Compose file:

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

Open <http://localhost:6996> (or your Docker host's address) and follow the
setup screen to create a browser login. Do this on a trusted network before
exposing Mangarr through a reverse proxy; see
[Configuration](configuration.md#browser-access-and-upgrading).

The image's healthcheck polls `GET /ping` (no API key needed), so `docker ps`
shows the container as `healthy` once Mangarr is serving.

Keep a `restart:` policy (`unless-stopped` or `always`): restoring a database
backup restarts Mangarr.

### Storage

- **`/config`** holds the SQLite database, API key, logs and backups. Keep it on
  local storage: SQLite's WAL mode does not work reliably on NFS or SMB (see
  [Configuration](configuration.md)).
- **Media** (your root folders) can be on another disk, a NAS or a network
  share. Mount it into the container and add it under
  **Settings → Root Folders**.

## First-run checklist

1. **Settings → Root Folders**: add `/media/manga` (and, if you like, separate
   folders for manhwa or manhua; each can be marked as the default for a series
   type, see [Library Management](library-management.md#root-folders)).
2. **Settings → Sources**: enable and order the sources you want. See
   [Sources](sources.md).
3. **Settings → MangaDex Account** (recommended): create a free account at
   mangadex.org and a personal API client under *Settings → API Clients* there,
   enter the client ID, secret, username and password, then use **Test login**.
4. Optionally connect Suwayomi (below) and Kavita
   ([Integrations](integrations.md#kavita)).
5. **Add New**: search a title, pick a root folder, add. Chapters appear after
   the automatic source-linking pass. Or import an existing library
   ([Library Management](library-management.md#using-an-existing-library)).

## Suwayomi and FlareSolverr

To use Tachiyomi/Mihon extensions as sources, run Suwayomi-Server (and
optionally FlareSolverr for Cloudflare-protected sites) next to Mangarr:

```yaml
services:
  suwayomi:
    image: ghcr.io/suwayomi/suwayomi-server:stable
    environment:
      EXTENSION_STORES: '["https://raw.githubusercontent.com/keiyoushi/extensions/repo/index.min.json"]'
      FLARESOLVERR_ENABLED: "true"
      FLARESOLVERR_URL: http://flaresolverr:8191
      UPDATE_INTERVAL: "0"
    volumes:
      - ./data:/home/suwayomi/.local/share/Tachidesk
    ports:
      - "4567:4567"
    restart: unless-stopped
  flaresolverr:
    image: ghcr.io/flaresolverr/flaresolverr:latest
    restart: unless-stopped
```

Then enable it under **Settings → Suwayomi** with the server's URL. See
[Sources](sources.md#suwayomi).

## qBittorrent (optional)

Mangarr does not include a torrent client. To use torrents, connect an existing
qBittorrent container that sees the same media path; see
[Torrent Integration](torrent-integration.md#connecting-qbittorrent).

## Running as a non-root user (PUID / PGID / UMASK)

By default the container runs as root, so the files and folders Mangarr
creates are owned by root (files `0644`, folders `0755`). To have it create
them as your own user instead, for example so they stay editable over an SMB
share, set these on the container:

| Variable | Example | Description                                                |
| -------- | ------- | ---------------------------------------------------------- |
| `PUID`   | `99`    | User id to run as                                          |
| `PGID`   | `100`   | Group id to run as                                         |
| `UMASK`  | `002`   | umask for new files and folders (`002`: `664` / `775`)     |

Set `PUID` and `PGID` together; `UMASK` also works on its own. On unRAID,
`PUID=99` and `PGID=100` (`nobody:users`) are the usual choice, and
`UMASK=002` keeps new files group-writable. Leave them unset and nothing
changes.

On start, Mangarr makes its data directory (`/config`) owned by `PUID:PGID`
automatically. It never changes your library or download folders, so when
switching an existing install from root, give the new user those once, e.g.
on the host:

```bash
chown -R 99:100 /mnt/user/media/manga /mnt/user/media/torrents
```

Use your own root folder(s) and qBittorrent's downloads folder. Run
qBittorrent with the same `PUID`/`PGID` too, so Mangarr can still hardlink
the files it downloads.

## Updating

```bash
docker compose pull
docker compose up -d
```

Create a backup under **System → Database** first. Images are published from
`main` as `latest`, and also tagged `sha-<commit>`, so you can pin or roll back
to an exact build. See [Development](development.md#app-versions) for how
versions are numbered.

## Switching from the original Mangarr

Change only the `image:` line from `kirantheram/mangarr:latest` to
`ghcr.io/undergo6-commits/mangarr:latest` and keep your existing `/config`
volume and media mappings; settings, series and history carry over.

This fork's database changes only add tables and columns, which the original
application should ignore. Switching back has not been tested, so create a
backup before switching and keep it.
