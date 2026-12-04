# Integrations

## Kavita

Kavita picks up new or changed files only when it scans. Mangarr can ask it to
rescan after changes, so they show up in the reader without waiting for
Kavita's scheduled scan.

### Setup

1. In Kavita, go to **Settings → Account** and copy the **API Key**.
2. In Mangarr, go to **Settings → Connect — Kavita**, turn it on, enter
   Kavita's URL (for example `http://kavita:5000`) and the API key, then select
   **Test Connection**. This also loads Kavita's libraries.
3. Check the **Library mapping** rows. Mangarr matches a root folder to a
   Kavita library by folder name, so `/media/manga` finds a library at
   `/data/manga` even when the containers mount it differently. Pick a library
   explicitly if the paths have nothing in common, or if two Kavita libraries
   match equally well (Mangarr won't guess between them).
4. Leave **Kavita's path** in each mapping row empty unless Mangarr can't find
   your series by folder; then enter the path Kavita uses for that folder (for
   example `Z:\Manga`).

### How scans work

**Scan scope** decides how much Kavita re-reads. *Series* scans only the
affected series folder, which is much cheaper on a large library. *Whole
library every time* always scans the library.

- Scan requests are stored in Mangarr's database and sent by a job every 15
  seconds, so requests made shortly before a restart are kept.
- Mangarr finds the series in Kavita by its folder (else by title) and
  remembers Kavita's id for later scans.
- A series Kavita has never seen needs a library scan. Those are sent at most
  once per library every 10 minutes, and one scan covers every new series in
  that library. Until then, a new series waits.
- A burst of imports for one series becomes one scan. While imports keep
  arriving, the scan is still sent within about 10 minutes of the first one.
- A scan is held back while Mangarr is writing that series' files.
- If Kavita can't be reached, the request is retried with growing waits, up to
  once an hour. Kavita errors are not reported as download failures.
- Imports, upgrades, volume merges, metadata fixes, renames, root-folder moves,
  Chapter Cleanup and the series **Clean up** all request a scan. Removing a
  series from Mangarr keeps its files, so it doesn't.

Kavita runs scans in the background and may ignore a library-scan request while
that library is already scanning, so a requested scan can still take a while to
appear in Kavita.

**System → Status** lists waiting and failing scans with **Retry now**. Each
series page has **Rescan in Kavita**.

### Volumes in Kavita

Kavita groups chapters into volumes, and offers whole-volume downloads, when it
can tell each file's volume: from a volume in the filename (for example
`Vol. 03`) or from the `Volume` field in `ComicInfo.xml`. See
[Library Management](library-management.md#file-naming) for naming and
[Issues](library-management.md#issues) for writing missing volume tags.

## Komga

Mangarr's folder layout (one folder per series, one CBZ per chapter) and the
embedded `ComicInfo.xml` follow conventions Komga reads. There is no direct
Komga connection: use Komga's own library scanning.

## Webhooks

Mangarr can POST a small JSON event to a URL of your choice whenever chapters
are imported, so a request manager (for example NextPanel) sees them right
away. Set it up under **Settings → Connect — Webhook**. An optional secret is
sent as `X-Webhook-Secret`. An endpoint that is down is logged and does not
fail the download.

## REST API

Everything is available under `/api/v1` with `X-Api-Key` authentication. The
web UI's key is generated on first start; create named keys for scripts and
other applications under **Settings → API Keys**. See
[Configuration](configuration.md).

## Suwayomi

See [Sources](sources.md#suwayomi) and
[Installation](installation.md#suwayomi-and-flaresolverr).

## qBittorrent, Prowlarr and Jackett

See [Torrent Integration](torrent-integration.md).
