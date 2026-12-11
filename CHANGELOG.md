# Changelog

Changes in this fork, newest first. Pull request numbers refer to this
repository.

## December 2026

### System → Performance
- A new **Performance** tab under System shows how long the last
  new-chapter check and Catalog check took, how long each task takes (last
  20 runs), web requests per site (this hour, last hour, since start; how
  often a site said to slow down or failed), and how much disk the saved
  data uses next to the free space.
- It also shows chapters released, grabbed, imported and failed in the last
  24 hours, 7 days and 30 days, and per source over 7 days: imports,
  failures, timeouts and how often and how long it was paused for failing
  or refusing. Pauses are now saved (`source_pauses` table, kept 90 days),
  so these survive a restart; request counts and task times start over.

### Performance: saved chapter lists, tidier saved caches
- Chapter and volume lists from Wikipedia and Viz are kept on disk for their
  24 hours (`metadata-cache.db` in the data folder), so the first check for
  new chapters after a restart doesn't fetch them all again (about 5 MB for
  500 series). The file can be deleted at any time.
- The hourly maintenance task now drops saved file fingerprints nothing has
  used for 60 days, and chapter lists that expired over a week ago. Saved
  fingerprints (about 1 KB per chapter file) are capped at 200,000 files,
  roughly 200 MB, dropping the least recently used first.

### Performance: count web requests per site
- Mangarr now counts every request it makes to a website (sources,
  MangaUpdates, AniList, Suwayomi, Kavita...), per site and per reason
  (new-chapter check, downloads, a page or button, each task). Once an hour
  the log shows a summary: requests, how many asked for the same address
  again, rate-limit answers, errors and average time. **System → Tasks**
  lists it as "Log web request counts per site"; `GET /api/v1/system/requests`
  shows the current hour and the totals since start.
- Measurement only: nothing about the requests changes, and only site names
  are kept (never addresses or keys).

### Catalog bulk actions continue after a restart
- A Catalog bulk action (agree, split, control, leftovers, link files) that
  a restart or update cuts short now carries on at the next series when
  Mangarr starts again; series it already finished aren't redone. Its
  progress is kept in `catalog/bulk-job.json` while it runs.
- **Fix files** is the exception, because it renames and moves files: after
  a restart it shows how far it got and you run it again for the rest.

### Performance: database indexes
- Indexes for the lookups that read a whole table before: the download
  queue (checked every 10 seconds), the Wanted page, and one series'
  history, downloads and issues. They're created on the first start after
  updating and change no data.

### Performance: saved file fingerprints
- The page fingerprints used by the download duplicate check are saved in
  `archive-cache.db` in the data folder, so the first download after a
  restart doesn't re-open every other chapter file in the series. A file
  that changed is read again; the cache can be deleted at any time.

### Performance: Catalog checks only redo what changed
- The Catalog page's results are saved, so after a restart they show at
  once, and **Check again** only recounts series that changed since the last
  check (about 9 times faster when little changed). **Recheck everything**
  recounts every series.
- catalog.db keeps a change counter per series (updated automatically by
  the database on every change, including fixes run by hand). Everything is
  recounted once a day and after each update of Mangarr.

### Performance: fewer file lookups per download
- Before saving a download, Mangarr checks it isn't a copy of another
  chapter in the series. That check now makes one file lookup per chapter
  instead of about five, which matters most on network shares (SMB).

### Performance: faster Catalog recounts
- After a bulk action on the Catalog page, only the series it touched are
  recounted, not the whole library. **Check again** still recounts
  everything.
- The whole-library check does less repeated work (about 20% faster on a
  1,000-series test library).

### Performance: less wasted Catalog work
- Answering a question on the Catalog page recalculates only that series'
  row instead of reading the whole library first (about 85 times faster on a
  1,000-series test library).
- A full Catalog check opens catalog.db once instead of three or more times
  per series.
- While a job runs, the Catalog page polls a small progress summary and
  reloads the series list only when the result changes (0.6 KB instead of
  about 340 KB every 3 seconds on 1,000 series). Results are unchanged.

### Performance: baseline measurements
- `scripts/perf_baseline.py` builds a throwaway fake library and times the
  Catalog overview, one series' row, one series' readiness, the Catalog page's
  poll size and the download duplicate-page check, with query, catalog.db and
  file system call counts. Used to compare the performance PRs before and after.
- The log now says how long each Catalog overview and bulk action took.

### Mangarr Catalog: confirm automatically (step 5)
- Settings → Catalog → **Confirm automatically** (off by default): releases at
  least two sites number the same way, and the next chapter on a site whose
  numbering you confirmed, are confirmed without asking and can be downloaded.
  Different numbering is always asked. Each refresh re-checks them; one the
  rules no longer back is withdrawn.
- Catalog page → **Automatic checking**: the series with automatic
  confirmations and **Leave out** (undo them there and stop). Turning the
  setting off returns every automatic confirmation to a suggestion.

### Branding
- Pícaro the pirate cat: new favicon (16–64 px), home-screen and app icons,
  sidebar logo, and gold sidebar navigation marks that still show the current
  page and hover (the active tab on phones keeps the accent colour). README
  logo. The old icon files are kept.

### Documentation
- New [Catalog](docs/catalog.md) guide; Features, Library Management, Sources,
  Troubleshooting and the README brought up to date with December's changes.

### Mangarr Catalog: no automatic chapter parts
- The sites this library uses don't split chapters. A decimal release (45.5,
  3.1) is now its own chapter (a special, side story or announcement), and a
  story-arc title like "Rift (1)" is just a title. Parts are never proposed, the
  "whole chapter or only part 1?" questions are gone, and nothing is held as
  "only available in parts". A release can still be marked as a part by hand.
  The Catalog page's "Match chapters released in parts" and "Whole chapter or
  only part 1?" steps only appear if a library still has something for them.
- Repair (run once): part confirmations from the "chapters in parts" step or the
  grouped "whole or part 1?" answer go back to undecided and are proposed again
  as their own chapters; parts you set by hand on a single release are kept.
- File check: a ComicInfo title Mangarr wrote from the chapter's own title is no
  longer counted as evidence (it only repeated the number).

### Mangarr Catalog: extras, chapters combined from parts, numbering restarts
- Settings → Catalog → **Extras**: catalog-managed series download confirmed
  bonus chapters, omakes and specials when on; off (default) keeps holding them.
- A chapter no source has whole, but one site has every part of (parts you
  confirmed by hand, with a known number of parts), is downloaded as **one file
  combined from its parts**, in order. A whole release from any source still comes first.
  Sources that check each chapter's identity (Fanfox, Toonily) aren't used for this.
- New question in Chapter sources: **a site that restarts its numbering each
  season** ("Season 2 Chapter 1") can be numbered continuously (season 2 chapter
  1 becomes the chapter after season 1's last). Only explicit season markers
  count; the site's own numbers stay on the release; "No" stops asking.

### Matching files on disk
- A series with no source linked yet now gets chapter rows from files named as
  whole chapters, so they match right away (before, they stayed unmatched until
  a source was linked).
- With **Chapters only** on, a file named with a chapter number is that chapter
  or nothing: it is never read as a whole-volume file covering other chapters.

### Mangarr Catalog: file check (files on disk)
- Catalog page → **Files on disk**: files linked to catalog chapters by the
  number in their name are checked against real evidence of which chapter they
  are, using only mappings you confirmed: the release Mangarr downloaded the file
  from, the site the folder came from (a Suwayomi folder: the site lists this
  file name, or numbers the chapter that way, offset included), or a ComicInfo
  title that isn't just "Chapter N". A bare number never counts.
- Results: **Evidence matches**, **Don't match** (evidence says another chapter, only
  part of a chapter, or several chapters together; listed with the reason),
  **Number only**. Evidence collection only, while the chapter/volume
  architecture is reviewed: nothing is confirmed (the link stays "by number"),
  no file is moved, renamed or downloaded, and nothing is un-wanted.
- A chapter downloaded on a catalog-managed series records its release as
  evidence when it is installed. A check only applies to the file it looked at:
  a new file drops the old result.

### Root folders
- Setting a series' root folder (Edit or the bulk editor) creates the series'
  folder in it. Deleting a root folder that series still use asks first ("Delete
  it anyway?") and says how many series are left without one.
- The catalog never treats a series without a root folder as ready.

### Mangarr Catalog: automatic checking (trial)
- Catalog page → **Automatic checking (trial)**: rules that would confirm
  matches without asking (sites agree on 2+ sites; the next chapter on a site
  whose plain numbering you confirmed; different numbering with 8+ matching
  titles) only take notes and are scored against your decisions. Nothing is
  confirmed and downloads don't change until a rule is switched on.

### Mangarr Catalog: Catalog page
- New **Catalog** page: totals, the big steps with a preview each (confirm
  where sites agree, let the catalog decide for fully ready series, stop
  wanting leftover chapters), background progress with skipped reasons, and the
  series list by status. Issues shows a count and a link.
- A chapter only one site lists waits for a second site; it is asked about only
  after 14 days and only if you're missing it. **Not sure — decide later** on
  every question. Leftovers are only wanted chapters no site lists at all.
- Settings → Catalog → **Analyze my library** (was Collect the library), with
  **Retry failed**.

### Mangarr Catalog: foundations
- Downloads use only matches you confirmed by hand; extras are held; each
  series gets a readiness state; a release a site stops listing is noticed
  without being confused by group filters.

### Mangarr Catalog: simpler Chapter sources window
- The window now starts with one line about the sources, who decides downloads,
  and **Needs your decision**: plain questions with their answers as buttons —
  "9 sources agree on 115 chapters. Confirm?", "Weeb Central numbers chapters 1
  higher … Match them that way? Yes / No", "Only ClanManhwa lists chapter 26.5;
  the other 8 sources don't. Keep it? Keep / Ignore it", "MangaDex lists “3”, but
  other sources release chapter 3 in parts: Whole chapter 3 / Only part 1 /
  Ignore it". Agreeing sources are one question, and all split chapters are one
  question instead of one per site. *(The part questions were removed on
  December 10: see "no automatic chapter parts".)*
- Ignored releases (with Undo), the side-by-side comparison and past decisions
  are folded away. In the comparison, clicking an entry opens its editor right
  under that row (before, it opened at the top of the window, out of sight).

### Mangarr Catalog, Batch 2: catalog-controlled downloads (per series, off by default)
- Chapter sources → **Downloads** → **Let the catalog control downloads**: for
  that series, only chapters you confirmed are expected (rows are added or
  linked, never removed or renumbered; a label the numeric chapter list can't
  hold, like 1.10 next to 1.1, is reported instead of forced) and only
  confirmed whole releases are downloaded, each for the chapter it is mapped
  to: a source numbering one higher still fills the right chapter.
- A source without a confirmed release for a chapter is skipped for it and the
  next source in your order with one is used. A chapter confirmed only in parts
  is held until a whole release is confirmed *(since December 10: or combined
  from its parts when one site has them all)*. Automatic torrent grabs are off
  for these series; manual search and Grab only offer confirmed releases.
- Before downloading and again before installing, the mapping is checked; if it
  changed or is no longer confirmed, the download stops with "held by the
  catalog" (not counted against the source). If the catalog can't be read, a
  controlled series waits: it never falls back to the old number matching.
- Other series behave as before; with the catalog on, a grab the catalog
  disagrees with is noted in the series history ("catalog_warning").
- Return to legacy rules at any time from the same panel.

### Mangarr Catalog, stage 1b
- **Chapter sources** now proposes which chapter each release is, with the
  evidence: numbering offsets (a run of at least 5 releases whose names match
  another source at a constant difference, or titles like "Chapter 280 - 237";
  only inside that run), chapters released in parts ("Part 1", "(1)",
  "[1/2]", "Chapter 3: Chapter 3.1: …", or W.1/W.2 numbering) shown as one
  chapter with p1/p2 *(no longer proposed since December 10; decimals are their
  own chapters)*, and ranges ("Chapters 10-12"). A part never counts as the
  whole chapter; a lone release that could be either stays under "Not placed".
  Notices and extras numbered over a real chapter are not placed.
- **Suggestions**: accept or reject a source's whole pattern at once (e.g.
  "numbered 1 higher, its chapters 101-180"). Click any cell, or **Set…** on a
  release that wasn't placed, to say what it is, mark it "Don't use", or clear
  your decision. Decisions are logged per series, kept through refreshes, and
  never changed by automation.
- Fix Match and "Match is right" record the chosen entry as a manual catalog
  fact; the replaced entry is recorded as wrong for that series. Sources that
  are no longer linked stop taking part (their history is kept).
- Settings → Catalog → **Collect the library** *(now **Analyze my library**)*: collects every series with
  linked sources, one at a time (Collect new series / Collect all / Resume /
  Stop; resumes after a restart).
- Wider Chapter sources view with the chapter column fixed, short source names,
  no empty Wikipedia column and no "Unknown" group noise.

### Mangarr Catalog, stage 1a (off by default)
- Settings → **Catalog**: when on, every chapter refresh also records what each
  linked source lists (its own chapter label, the listed name, release ID,
  group) in a separate `catalog/catalog.db`. Off records nothing. This stage
  never changes chapters, files or downloads.
- Series page → **Chapter sources** (shown when the catalog is on): one row per
  chapter label, one column per source, the source's own label in each cell,
  filters for rows a source is missing and rows whose labels disagree, the
  releases that couldn't be placed (e.g. a float 1.1 when another source
  lists both "1.1" and "1.10"), and **Collect now** to ask every linked
  source immediately.
- MangaBaka's nightly database can be imported (download, or a
  `series.sqlite` placed in `catalog/staging/manual/`). The identity check
  then uses the local copy instead of the MangaBaka API. The snapshot is
  never edited; Mangarr's lookups live in a separate index file, and the
  previous snapshot is kept until a new one passes every check.
- Database backups now include `catalog.db` (the MangaBaka snapshot is left
  out: it can be re-imported). Restoring an older backup without it leaves
  the catalog as it is.
- New columns, added in place: `series.catalog_uuid`, `chapters.canonical_uuid`
  (the latter stays empty until mappings are confirmed in a later stage).

### Retired source cleanup
- System → Cleanup → **Retired source cleanup**: for a turned-off source
  (e.g. Manga Ball), preview and remove only its broken files (0 bytes or
  unreadable), whole volumes it filed as one chapter, and its series links.
  Its other releases are kept. Cleared chapters download again from another
  source; decimals no enabled source lists are removed.

### Releases on the series page
- Each chapter shows its release (scanlation group or official publisher) in
  a new Release column, colored per group, with Official ones highlighted
  (Settings → Media Management → Official releases). Buttons above the list
  show each release's chapter count and filter to it.
- The groups the sources list per chapter are recorded on every chapter
  refresh (new `chapters.listed_groups` column, added in place). Display
  only: downloads, file names and ComicInfo are unchanged.

### Rename library
- System → Cleanup → **Rename library**: read-only preview of every series'
  renames (counts, an example, the full list per series, taken names
  flagged), then **Rename selected**. Same rules as the series page's Rename;
  each series is re-planned just before its files move and Kavita rescans it.

### Chapter numbering: whole chapters from real evidence
- A file explicitly named for a whole chapter ("Ch. 0010") inside the series'
  chapter range adds that chapter on Scan Disk and library scans, so files no
  longer stay unmatched when a source listed the chapter only as decimals
  (10.1, 10.2). Decimals are kept, and a decimal on its own never adds a whole
  chapter.
- A linked source may add a whole chapter the series only has decimals of,
  even in "MangaUpdates + each series' top source" mode.
- System → Cleanup → **Missing whole chapters**: library-wide, read-only
  preview of the chapters each series would gain, then **Add chapters to
  selected**. The existing chapter cleanup keeps these chapters.
- Edit sources: **Chapters** previews a source entry's chapter list (count,
  first and last numbers, numbering style, coverage of the series) before or
  after linking it.
- Files on disk: with Chapters only on, an unmatched file is mapped with one
  chapter box filled in from its name; a chapter the series lacks is added.

### Bulk retry of rejected duplicates
- **Retry selected** in Activity now retries items that failed with "duplicate
  pages rejected" when **Reject duplicate chapters** is off. With the setting
  on, they are still skipped and left to Try another source.

### Faster metadata fixes
- The check that no other chapter shares an archive no longer looks at every
  same-named file in the library (generic names like "Chapter 001.cbz" matched
  tens of thousands of files, about 40 s over SMB per fix). Same-named files in
  other folders are checked only when the series' file is hardlinked or a
  symlink, or the folder is the series' folder under another path.
- That check is built once per series for a fix or a batch and reused for
  each archive, instead of once per archive.
- ComicInfo fixes edit the archive in place: only the new ComicInfo.xml and the
  ZIP directory are written at the end of the file (a few KB) instead of copying
  every page. The overwritten bytes are journaled locally and put back if the
  write fails, and an edit interrupted by a crash is undone at the next start.
  Archives that can't be patched safely are still copied as before.
- With **Chapters only** on, a fix rechecks only the archives it changed instead
  of every archive in the series.
- **Apply recommended fixes** asks Kavita to rescan once the whole batch is
  written, and logs progress every 25 series and a summary when it finishes.

### Quicker new-chapter checks
- **System → Tasks** has three on-demand checks for series released (MangaUpdates
  date) or imported in the last week, month or year. They run the same check as
  **Check for new chapters**, on those series only, and refuse to start while
  the full check is running.

### Chapters only
- **Settings → Chapters only (no volumes)** turns volumes off: no volume in file
  names or new ComicInfo, source volume data ignored, no volume mapping review,
  and no volume-map fetch on every refresh. Issues offers to remove existing
  Volume tags in bulk; whole-volume archives are left alone.

### Kavita
- Scan requests are stored in the database and retried with growing waits,
  so they survive restarts and Kavita outages (#3).
- Series scans find the series by its folder, remember Kavita's id and fall
  back to one library scan (at most every 10 minutes per library) for series
  Kavita hasn't seen yet (#3).
- Root folders map to Kavita libraries by folder name; ties are not guessed.
  Optional **Kavita's path** per mapping (#3).
- **System → Status** lists waiting and failing scans with **Retry now**; each
  series has **Rescan in Kavita** (#3).
- Renames, Chapter Cleanup and series **Clean up** request scans; pending scans
  requested just before shutdown are saved (#3, #11).

### Volumes
- Wikipedia: confirmed numbering of plain chapter lists (#2).
- Issues offers to add a missing `ComicInfo.xml` Volume when the volume comes
  from VIZ, Wikipedia or a manual confirmation (#4).
- **These volumes are correct** marks a checked volume mapping as verified and
  locks it, with a two-click confirm (#5, #9).

### Sources
- Refresh asks linked sources at the same time, each with a 90-second limit
  (#7).
- **System → Status** warns about a source that keeps timing out and suggests
  what to do (#7, #11).
- **Test login** for the MangaDex account (#8).
- **Settings → Reject duplicate chapters** (on by default): turn it off to keep a
  download whose pages exactly match another chapter, and to skip the
  comparison against the series' other files on every download.

### Source health
- **System → Sources**: downloads OK/failed per source, common errors,
  timeouts, refusals, Suwayomi and FlareSolverr status, and the series each
  source fails on; **Source health** on each series page.
- A source that fails 5 downloads in a row for one series is blocked for that
  series only.
- A site refusing every request is paused for an hour; placeholder "not
  available" pages are refused; duplicate check no longer stalls the app;
  **Retry selected** in Activity; Suwayomi sources can be blocked per series.

### Faster scheduled refresh
- The scheduled pass asks a series' preferred source first and the other linked
  sources only when the preferred one lists chapters the series doesn't have,
  can't supply a chapter you want, or fails. Every source is asked again every
  72 hours, on manual refresh, when adding a series and after Fix Match; after a
  restart the first pass asks everything.
- The folder scan runs when chapters changed, when something wanted can be
  downloaded, or once a day, instead of every pass.
- The log gets one line per pass with its duration and how many source requests
  and folder scans were skipped ("monitor pass: …").

### Series identity
- Each series' MangaUpdates match is checked automatically against MangaBaka
  (by ID) and Kavita's own match for the folder; agreement confirms it, a
  disagreement shows under **System → Needs Attention** (renamed from Match
  Check) with **Use Kavita's match**. Identity status next to the series title.
- Confirmed series use MangaBaka's other names when linking download sources.
- A series you matched to an AniList entry stays confirmed when the refresh
  afterwards adds a MangaUpdates ID found by title; before, it came back to
  Needs Attention.
- More chapters than the entry lists no longer flags a series whose folder or
  source name matches the entry (shown as a note); entries listing 5 chapters or
  fewer are still flagged. Series without a MangaUpdates ID are counted as such
  instead of "not checked yet". Fix Match shows its error next to the button.
- Needs Attention rows now say what is matched and what is on disk ("Matched to"
  the entry, "Your folder"), with an **Open entry** link, plainer problem
  wording, and the buttons **Choose a different entry** and **Keep this match**.
- Match Check uses MangaBaka's current chapter count when the saved one is
  stale, compares only the folder's own name (not a full path), and no longer
  lists series the identity check confirmed. Unverified series show the
  specific problems. All series are rechecked once under the new rules.

### Code review V1.4
- Automatic per-series block: only failures from the last 7 days and since the
  source was last unblocked count (Unblock or Automation); an unblock clears
  the "Blocked automatically" label.
- Placeholder images are learned per source and only after two different
  chapters; **Forget** on System → Sources.
- **Retry selected** skips sources blocked for the series.
- Suwayomi health isn't checked while Suwayomi is off; FlareSolverr counts as
  reachable only when FlareSolverr itself answers.

### Library
- Root folders record which source their files came from (automatic for
  Suwayomi folders); series are linked there by folder name, and Match Check
  uses it.
- **Match Check**: series probably matched to the wrong manga are flagged on
  the series page, listed under System → Match Check and counted on Status.
- **Fix Match** on the series page: switch a series to the right MangaUpdates
  or AniList entry (cover, title, chapter list), optionally relinking sources.
- A chapter you unmonitored and don't have (a creator's note, say) no longer
  counts as missing, so the series can reach 100%.

### Settings
- qBittorrent sync pauses when qBittorrent is off; torrent sources and proxy
  options stay hidden until they are set up (#6).

### Reliability (code review V1.0 and follow-ups)
- Database restore is atomic and restarts with the queue paused (#1, #11).
- Chapter Cleanup skips an archive that another chapter still uses, and
  rechecks each series right before deleting (#1, #11).
- Bulk metadata fixes save per chapter; health checks don't pile up on a hung
  mount; backups and compacting can't overlap; the queue list is size-limited
  (#1).
- CI tests against the versions the Docker image pins (#2).

### Documentation
- README shortened to an overview; details in `docs/`, copied to the wiki automatically. Bug report form added.

## Earlier fork changes

- **Queue**: shift-click range selection, click-anywhere row selection,
  **Pause / Resume**, parallel downloads across sources, **Try another source**
  (manual or automatic), superseded failures hidden.
- **Database**: "database is locked" fixes for network shares; **System →
  Database** with backups, restore, compact, integrity check and cleanup.
- **System pages**: Status (health and disk space), Tasks, Logs, Blocklist,
  Statistics.
- **Issues**: bulk ignore and restore, **Apply recommended fixes**, much faster
  fixes on large libraries.
- **Suwayomi bridge**: use Tachiyomi/Mihon extensions as Mangarr sources,
  manage extensions from Mangarr, update banner.
- **Chapter numbering**: **New chapters come from** (per series), and **System →
  Cleanup** for chapters added by a site's own numbering.
- **Naming**: per-root-folder naming templates, including volumes.

For the original project's history, see
[KiranTheRam/mangarr](https://github.com/KiranTheRam/mangarr).
