# Library management

## Using an existing library

Mangarr can sit on top of a library you already have and adopt it in place —
it won't re-download what's on disk.

1. **Mount your library** into the mangarr container and add it as a root
   folder. In `docker-compose.yml`, add a volume (e.g.
   `- /mnt/nas/manga:/library`), then Settings → Root Folders → add `/library`.
2. **Import the folders**: Add New → **Library import** lists every folder in
   the root that no series uses yet, matches each to a MangaUpdates entry by
   name, and adds the ones you confirm in one go (each keeps its folder). You
   can also add series one at a time: on add (and on every refresh) mangarr
   finds the matching folder in the root. Either way it scans the folder and
   marks chapters/volumes you already have as owned, so the Wanted list shows
   only what's genuinely missing.
3. **Per-series tools** (on the series page):
   - **Scan Disk** — re-scan the folder and adopt any new files.
   - **Files** — see everything found, with unmatched files you can map to a
     chapter by hand. With **Chapters only** on, each unmatched file has one
     chapter box, filled in from its name; **Map** adds the chapter if the
     series doesn't have it yet (an excluded chapter is never brought back).
     **Scan Disk** opens the Unmatched list by itself when it finds any, with
     every row ticked: untick or correct the ones that are wrong, then
     **Map N selected** maps them all at once. A row that can't be mapped is
     skipped with the reason. Only Mangarr's chapter list changes; no file is
     renamed or moved.
   - **Rename** — preview and apply mangarr's naming convention
     (see [File naming](#file-naming)). Renaming **preserves the original
     format** (a `.cbr` stays `.cbr`), never overwrites an existing file, and
     never deletes anything.
   - **Change folder** — browse the filesystem to point a series at its folder,
     including a subfolder for collections (e.g. `Attack On Titan/Attack On
     Titan`).

Matching is filename-based and handles the usual variety: `Series - Ch. 12.cbz`,
`Series ch. 12`, `Vol.01 Chapter 001.cbz`, `Volume 03.cbr`, `Series v03 (2019).cbz`,
whole-volume archives (which mark every chapter in that volume), and folders of
loose images. A file with a chapter number in its name is matched by that number;
the volume in its name doesn't matter. With **Chapters only** on, such a file is
that chapter or nothing: it is never read as a whole-volume archive. A series
with no source linked yet gets a chapter for every file named as a whole chapter,
so its files match right away (a re-sync, which rebuilds the list from the
sources, doesn't add chapters from disk).
Library Import and Scan Disk also recognize existing PDFs. Use chapter or
volume names such as `Series - Ch. 12.pdf`, `Series Ch. 12-15.pdf`, or
`Series Vol. 03.pdf`. Mangarr keeps the original PDFs in place and marks
matched chapters as owned. Use **Files** to map any unmatched PDFs by hand.

## Fixing a wrong match

A series' cover, title, description and chapter list come from its
MangaUpdates (or AniList) entry. If the cover is wrong, or files can't be
mapped because the chapter list is too short, the series is probably matched to
another manga with a similar name.

Use **Fix Match** on the series page: search MangaUpdates or AniList (try
another name if needed), pick the entry by its cover, year and chapter count,
and confirm. By default Mangarr also forgets the download-source links (they
were found with the old titles; the refresh finds them again) and removes
chapter rows that have no file. Files and the folder are not changed. The
series is then refreshed and its folder rescanned. An entry already used by
another series in your library can't be picked twice.

### Series identity (automatic)

Mangarr checks each series' MangaUpdates match on its own, without searching
by title:

- **MangaBaka** is asked which catalog record has that MangaUpdates ID. That
  gives every other name the series goes by (Korean, Japanese, fan
  translations) and its AniList and MyAnimeList IDs.
- **Kavita**, if connected, is asked what its own metadata match is for the
  series' folder (Kavita+ matches through MangaBaka too).

If both agree, or MangaBaka has the entry and the files fit it, the identity
is **confirmed**: the series page shows "Identity confirmed", and MangaBaka's
names are used when linking download sources. If Kavita matched the folder to
a different series, it's a **conflict** and appears under **System → Needs
Attention** with **Use Kavita's match** (it asks you to confirm before switching)
next to Fix Match and Match is right. Series that MangaBaka doesn't know stay
**unverified** and are left as they are. Series matched only to AniList (no
MangaUpdates ID) can't be looked up and are counted separately as **without a
MangaUpdates ID**.

The check runs in the background (a batch every 6 hours, starting 10 minutes
after startup; the first pass over a large library takes a while because
MangaBaka is asked slowly, well under its rate limit). Each series is checked
again after 30 days or when its match changes. **Check now** on Needs
Attention starts it at once. It never changes a match by itself. Works
without Kavita; MangaBaka data is credited to MangaBaka and the catalogs it
draws from.

### Match Check

Mangarr flags a series that is probably matched to the wrong entry when:

- you have chapters well beyond the entry's chapter count (more than 10, or a
  quarter, past it). The count is the higher of the one saved when the series
  was added and MangaBaka's current count, since the saved one goes stale for
  ongoing series. When the folder (or the site the files came from) is one of
  the entry's names and no linked site disagrees, this alone doesn't flag the
  series (entry counts are often stale or count volumes); it is shown as a
  note. Entries listing 5 chapters or fewer are still flagged;
- most of its linked sites call it a name the entry doesn't list;
- its folder name isn't one of the entry's names (only the folder's own name
  counts, even when the series folder is stored as a full path);
- the site its files came from (see [Root folders](#root-folders)) calls it a
  name the entry doesn't list, or no longer lists it.

Flagged series show a warning on the series page and are listed under **System
→ Needs Attention**, and **System → Status** shows how many there are. For each,
use **Choose a different entry** (Fix Match), or **Keep this match** if the entry is
correct (**Open entry** shows it on MangaUpdates or AniList); the warning
then stays away until the series is matched to a different entry. Picking an
entry with Fix Match counts as confirming it. Series the identity check
confirmed are not listed. An unverified series shows the specific problems
next to its identity status.

## Root folders

Add root folders under **Settings → Root Folders**. Each root folder can:

- be marked as the default for **manga**, **manhwa** and/or **manhua**. Add Series
  then preselects the matching folder from the series' MangaUpdates/AniList
  type, which keeps, for example, black-and-white manga and color manhwa in
  separate folders;
- have its own **naming templates** (blank fields use the global templates).
- say which source its files **came from**. Suwayomi saves each site's series
  in a folder named after the site (`/media/suwayomi/Asura Scans (EN)`), so a
  series folder there carries that site's exact title. **Automatic** (the
  default) picks the selected Suwayomi source named like the root folder;
  choose **No single source** for folders such as an FMD2 manga folder that mix
  sites. Mangarr then searches that source by the series' folder name first
  when linking, and Match Check warns when that site uses a name the
  metadata entry doesn't know or no longer lists the series.

Setting a series' root folder (series **Edit** or the bulk editor) creates the
series' folder in it right away; the root folder itself is never created.
Deleting a root folder that series still use asks first and says how many; those
series are then left without a root folder and nothing is downloaded for them
until you set a new one.

**System → Status** shows the disk space of each root folder and warns when a
root folder or network share is unavailable.

## File naming

Naming templates are set under **Settings → Media Management** and can be
overridden per root folder. There are two templates:

- **Chapter naming (with volume)**: used when the chapter has a known volume.
- **Chapter naming (no volume)**: used otherwise.

Both default to chapter-only names, `{series} - Ch. {chapter:04.1f}`, with
the volume stored in each file's `ComicInfo.xml`. To put the volume in the
filename as well, set *Chapter naming (with volume)* to:

```text
{series} - Vol. {volume:02d} Ch. {chapter:04.1f}
```

and use **Rename** on each series. Things to know:

- The template uses whatever volume each chapter currently has, whichever source
  supplied it, so check the series' volume mapping first (see [Volumes](#volumes)).
- New downloads follow the template too.
- In an ongoing series, the newest chapters often have no volume yet and keep
  the chapter-only name, so one folder can contain both styles. Some readers
  group such folders less cleanly; renaming completed series avoids this.

Renaming keeps each file's format (a `.cbr` stays `.cbr`), refuses to
overwrite existing files and doesn't delete anything. Kavita is asked to rescan
the series afterwards.

## Volumes

After **Refresh** on a series page, a **Volume mappings** dialog shows the
chapter-to-volume mapping each linked source offers, side by side with the
chapter-by-chapter changes:

- **Recommended merge** combines sources by strength (VIZ, then Wikipedia, then
  others; see [Sources](sources.md#volume-data-viz-and-wikipedia)) and may fill
  gaps from weaker sources or from volume archives on disk.
- Picking a single source (for example **VIZ** or **Wikipedia**) applies only
  that source's mapping; chapters it doesn't place stay unassigned.
- **These volumes are correct** (shown when the displayed mapping matches the
  current assignments) marks every assigned chapter as your own verified volume,
  as if you had edited each one by hand. Use it after checking a mapping against
  the printed volumes, for series no official source covers. It asks for a
  second click to confirm.

Volumes marked with **These volumes are correct** are locked against later refreshes. When you edit a single chapter, you choose whether to lock its volume.

### Chapters only (no volumes)

If volumes cause more trouble than they are worth, turn on **Settings → Media
management → Chapters only (no volumes)**. Then:

- File names never include a volume, whatever the naming templates say.
- New downloads get no `Volume` tag in `ComicInfo.xml`.
- Volume data from sources (MangaDex, MangaUpdates, VIZ, Wikipedia) is ignored,
  and a refresh no longer opens **Volume mappings**.
- **Issues** lists every archive that still has a Volume tag as *ComicInfo has a
  Volume tag, but volumes are turned off*. Review the list, then use **Apply
  recommended fixes** to remove just that tag. Whole-volume archives (files
  that name no chapter) keep their tag.
- To drop volumes from existing **file names**, use **Rename** on a series,
  or **System → Cleanup → Rename library** for every series at once: the
  preview shows each new name before anything is changed.

Nothing is deleted: the volume numbers already stored stay in the database,
unused, so turning the setting off again brings the old behaviour back.

## Issues

**Issues** lists metadata problems in your archives, such as a `ComicInfo.xml`
chapter number, series name, page count or volume that disagrees with Mangarr.
Each issue has a recommended fix. You can ignore or restore issues, and apply
recommended fixes to many at once (one archive write per chapter, one re-check
per series).

When a chapter's volume comes from VIZ, Wikipedia or your own assignment and its
file has no Volume tag, Issues offers **ComicInfo has no volume**, with the fix
of writing it. Volumes from other sources are not offered.

Large bulk fixes take time on a network share; filtering Issues to one series
at a time keeps each batch short.

## Chapter cleanup

**System → Cleanup** finds chapters that a source's own numbering added (for
example its decimals), based on the *New chapters come from* setting (see
[Sources](sources.md#which-sources-may-add-chapters)).

- Chapters without files can be removed in bulk.
- For chapters with files, **Delete files** works per series. Just before
  deleting, Mangarr judges the series again; a file is deleted only when every
  chapter that uses it is part of the deletion, so shared volume archives are
  kept. Items that were kept or failed stay listed with the reason.

Chapters added because a file on disk is named for them (see below) are
kept here: a whole chapter with a file inside the series' range, or one a
source lists while the series also has its decimals.

### Releases (groups) on the series page

Some sites host several releases of a series under one entry, each numbered
its own way: one team numbers every release as a whole chapter, another uses
decimals (3-1, 3-2), listed as 3.1 and 3.2. Mangarr keeps all of
them and labels each chapter with its release in the **Release** column:

- the group recorded when Mangarr downloaded the file, or
- the one group the linked sources list for that number (Suwayomi sources and
  MangaDex report groups; Weeb Central doesn't).

Several groups listing one number, or none, shows as unknown. Each group gets
its own color, and groups on **Settings → Media Management → Official
releases** (or with "official" in the name) are tagged Official. When a series
has more than one release, the buttons above the chapter list show each with
its count; click one to see only its chapters.

This is display only: nothing is skipped, chosen, renamed or written into
files because of it, and file names stay as Kavita expects them.

### Missing whole chapters

Some sources list a chapter as decimals (10.1, 10.2) with no plain 10. Files
named for the whole chapter (`Ch. 0010.cbz`) then can't match. Decimals are
kept as their own chapters, because they are often extras, and a decimal on
its own never adds a whole chapter (some series really start a chapter at
10.1). A whole chapter is added only on real evidence:

- a file explicitly named for it ("Ch." or "Chapter", with or without a volume
  in the name), inside the range of chapters the series already has. Scan
  Disk and library scans add these and match the files;
- a linked source that lists it while the series has only its decimals, even
  in "MangaUpdates + each series' top source" mode.

**System → Cleanup → Missing whole chapters** finds every series this affects
first, without changing anything: it lists the chapters each series would
gain and the file that proves each one. **Add chapters to selected** then
scans those series. Files on disk are not changed.

### Retired source cleanup

For a source you turned off that is still linked to series or still owns
files Mangarr downloaded from it. Pick it in **System → Cleanup → Retired
source cleanup** and click **Preview**; nothing changes until **Clean up
selected**. The source's other releases (another team's numbering, its decimal
numbering) are kept and labeled under Release. Only these go:

- broken files: 0 bytes, or not a readable archive;
- whole volumes it saved as one chapter: at least 3× the series' usual page
  count (median of up to 12 of its other files) and 90+ pages. A series with
  fewer than 3 other files isn't judged;
- its links to the series.

A deleted file's chapter is cleared so it is downloaded again from another
source, or removed when it is a decimal that no enabled source lists. A file
another chapter also uses is never deleted. Each series is checked again just
before it is cleaned, and Kavita rescans it.

### Rename library

**System → Cleanup → Rename library** runs the series page's Rename across
the whole library. **Preview renames** lists every series with files whose
names don't match the naming template, with the number of files and an
example; **Show all** lists every rename for a series, and names that are
already taken are flagged (those files are skipped). **Rename selected** then
renames the chosen series one at a time. Each series is planned again just
before its files move, files are renamed in place, an existing file is never
overwritten, nothing is deleted, and Kavita rescans each renamed series.

The series page's **Clean up** finds duplicate or orphaned files for that
series and deletes the ones you select.

## Database

**System → Database** offers:

- scheduled and on-demand **backups** (download, upload and delete);
- **restore**: the backup is checked and unpacked next to the current database
  first; if that fails, the current database is kept. A copy of the current
  database is saved before it is replaced, and Mangarr restarts with the queue
  paused so you can review before downloads resume. Restore waits up to two
  minutes for running downloads and does nothing if they don't finish;
- **compact** (VACUUM), **integrity check**, and **cleanup** of old history.
  With history retention on (at least 30 days), cleanup also removes old
  finished, failed and user-removed downloads.
