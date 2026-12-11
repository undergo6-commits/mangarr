# Troubleshooting

Start with **System → Status** (health checks, disk space, Kavita scans) and
**System → Logs**. Most problems below show up there first.

## The disk on the Mangarr host fills up

Each local image build leaves Docker build cache behind. Check with
`docker system df` and clear it with
`docker builder prune -f --keep-storage 2GB`. A Suwayomi container keeps a page
cache per source under its `cache` folder; a source you no longer use can have
its folder removed.

**System → Performance** shows free space and the size of Mangarr's own saved
data. Besides the databases, Mangarr keeps a few files to save work after a
restart, all in the data folder and all safe to delete (they're rebuilt as
needed):

| File | What | Size |
|---|---|---|
| `catalog/overview.json` | Saved Catalog page results | under 1 MB for 1,000 series |
| `archive-cache.db` | Page fingerprints of chapter files (download duplicate check) | about 1 KB per file, capped at about 200 MB |
| `metadata-cache.db` | VIZ and Wikipedia lists | about 5 MB for 500 series |

Old entries are removed by the hourly maintenance task.

`catalog/staging/manual/` keeps a MangaBaka dump you imported by hand. On the
same disk it shares its space with `catalog/mangabaka.sqlite` (a hard link),
so deleting it frees nothing.

## A refresh or search takes a long time

Each source call is limited to about 90 seconds, and sources are asked in
parallel, so one slow source no longer holds up the others. A source that keeps
timing out is listed as a warning under **System → Status** with a suggestion
to lower it or turn it off. See
[Sources](sources.md#timeouts-and-slow-sources).

**System → Performance** shows where the time goes: how long the last
**Check for new chapters** and each task took, and per site how many requests
Mangarr sent, how long they took on average, how often a site said to slow
down, and how often it failed. The log also gets a "Source requests" summary
every hour.

## Downloads fail

- Check **Activity** for the error. Select failed items and use **Retry
  selected** or **Try another source**.
- Open **System → Sources** to see which source is failing and on which
  series. A source that fails one series 5 times in a row is blocked there
  automatically; **Unblock** allows it again. See
  [Sources](sources.md#source-health).
- "returned no pages": the site lists the chapter but has no pages for it.
  Block the source for that series under **Automation**, or turn on **Settings
  → Media Management → When a source fails a chapter → Try the next source
  right away**.
- HTTP 403 often comes from the site's own policy or Cloudflare. FlareSolverr
  (through Suwayomi) or a proxy can help with some sites but not all. See
  [Advanced](advanced.md#source-proxies).
- See [Sources](sources.md#when-a-download-fails).

## "held by the catalog" / a managed series doesn't download a chapter

For a series the [catalog](catalog.md) decides for, only releases you confirmed
are downloaded. "held by the catalog" in Activity means the match changed or
was no longer confirmed between queuing and installing; it isn't counted
against the source. Open the series' **Chapter sources**: the chapter may need
an answer under **Needs your decision**, be waiting for a second site (a
chapter only one site lists is matched once another lists it), or be held as an
extra (**Settings → Catalog → Extras**). A series with no root folder never
downloads. **Go back to Mangarr's rules** returns the series to number matching
at any time; nothing downloaded is touched.

## A source refuses every request

If **System → Status** says a source "refused its last 8 requests", test from
the server, replacing the address with one of the site's pages:

```bash
curl -s -o /dev/null -w "%{http_code}\n" -A "Mozilla/5.0" "https://example.com/"
```

`403` means the site is blocking your server; a Cloudflare page saying "Sorry,
you have been blocked" can't be bypassed with FlareSolverr. Turn the source off
under **Settings → Sources** and test again later.

## A chapter is a single "not available" image

Delete the file, then use **Scan Disk** on the series page so the chapter shows as
missing again. Once a source has sent the same placeholder pages for two
chapters, Mangarr refuses them from that source; **Forget** on System →
Sources undoes that. See
[Sources](sources.md#when-a-download-fails).

## Suwayomi sources stop working

**System → Sources** shows whether Suwayomi and its FlareSolverr are reachable
and which extension version each source uses, with a note when an update is
available. Update extensions under **Settings → Suwayomi**.

## Files are owned by the wrong user or can't be written

Set `PUID`, `PGID` and `UMASK` to match the owner of your library folders. See
[Installation](installation.md#running-as-a-non-root-user-puid--pgid--umask).

## New chapters don't appear in Kavita

- Check the **Kavita scans** list under **System → Status** for waiting or
  failing scans, and use **Retry now**.
- A series Kavita has never seen waits for a library scan, which is sent at
  most once every 10 minutes per library.
- Check the **Library mapping** rows under **Settings → Connect — Kavita**. If
  Mangarr can't find the series by folder, fill in **Kavita's path**.
- Use **Rescan in Kavita** on the series page.

See [Integrations](integrations.md#kavita).

## Kavita doesn't show volumes

Kavita needs a volume in the filename or in `ComicInfo.xml`. Use a naming
template with `{volume}` and **Rename**, or write missing volume tags from
**Issues**. With **Chapters only** turned on, volumes are intentionally left
out. See [Library Management](library-management.md#volumes).

## "Apply recommended fixes" takes a long time

Each fix edits ComicInfo.xml in place, writing only a few KB at the end of the
archive, so most of the time goes to checking files. With **Chapters only** on,
only the changed archives are rechecked; otherwise the whole series is. The log
shows progress (`bulk metadata fix: 25 of 300 series …`) and a summary when it
ends, and Kavita is asked to rescan once the batch is done. Issues whose
recommendation changed since they were listed (for example old volume issues
after turning on **Chapters only**) are skipped, not applied. Restarting
Mangarr stops the job; the remaining issues stay listed.

If Mangarr stops in the middle of an edit (crash or power loss), the next start
puts that archive's original bytes back and logs "restored N archive(s) whose
ComicInfo edit was interrupted".

## "has the same ordered page images as chapter …"

A source sent a chapter that is an exact copy of one you already have. See
[Sources](sources.md#duplicate-chapters).

## MangaDex login fails

Use **Test login** under the MangaDex settings. It shows MangaDex's reason for
refusing the login and, where it can tell, whether to check the client ID and
secret (the API client must be approved) or the username and password. See
[Sources](sources.md#mangadex-account).

## "database is locked" or a slow database

Library scans don't hold SQLite's write lock while they read the disk. If the
database has grown large, use the tools under
[Library Management](library-management.md#database). Back up before you
restore or compact.

## Can't log in after an update

See [Configuration](configuration.md#browser-access-and-upgrading).

## Reporting a bug

If none of the above helps, [open a bug report](https://github.com/undergo6-commits/mangarr/issues/new?template=bug_report.yml). Include the Mangarr version (shown at the bottom of the sidebar), what
happened, the steps that led to it and the relevant lines from
**System → Logs**. Remove API keys, passwords and personal paths first.
