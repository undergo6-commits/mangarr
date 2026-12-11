# Sources

Mangarr links each series to every enabled source that has it, then asks
sources in the priority order set under **Settings → Sources** (use the arrows
to move a source up or down). A series can override that order, or block sources, under its
**Automation** button.

A series usually has several linked download sources, so a chapter missing from
one site can come from the next, plus VIZ and/or Wikipedia for volume data.
Linked sources are listed (and can be fixed) under **Edit sources** on the
series page.

## Native sources

- **MangaPlus** (Shueisha, official) — the true same-day source for Shonen
  Jump titles (One Piece, Kagurabachi, Dandadan, Jujutsu Kaisen…). Only the
  first and latest few chapters of each title are free, which is exactly the
  new-chapter use case. **Off by default**: the API bans datacenter IPs, so
  it only works from a residential IP (e.g. a home server). Enable it in
  Settings once you've confirmed it reaches the API from your host.
- **WEBTOON** (official) — English WEBTOON Originals. Only episodes that
  are currently free are listed (coin-locked Daily Pass / Fast Pass
  episodes are skipped), so it's most useful for ongoing series.
- **TCB Scans** (scraper) — fastest scanlations of the big Jump titles,
  usually within hours. Small catalog of major series only.
- **MangaDex** (API) — huge, well-tagged archive; supplies volume data. Works
  anonymously but limits guests to 10 chapters/day — add a free account +
  personal API client in Settings for normal use.
- **MangaFire** (API) — broad English archive and an additional direct source
  for decimal-numbered bonus and special chapters.
- **FanFox** (scraper, opt-in) — public mobile reader, including numbered extras.
  Mangarr checks the public reader and its first image before offering a release.
- **WeebCentral** (scraper) — broad catalog, no account needed.
- **Atsumaru** (API) — broad archive of manga, manhwa, and manhua. Where
  several groups translated a chapter, the best-rated one is used. Recent
  uploads are AVIF images, which Kavita and Komga read natively.
- **Asura Scans** (API) — Korean/Chinese webtoons and manhwa (not Japanese
  manga). Skips locked early-access (premium) chapters automatically.
- **Toonily** (scraper, opt-in) — English manhwa, including mature content.
  Enable it in Settings → Sources. Title searches include up to three pages.
  Mangarr checks the public reader and its first image before offering a
  release. Explicit chapter numbers (including decimals) are preserved when
  they identify one release. Separate side-story numbering and episodes that
  share a chapter number need distinct identities and are omitted. Image
  requests support the per-source content proxy and preserve the reader
  Referer. JPEG URLs explicitly request the CDN's JPEG variant. Returned
  bytes are preserved without recompression.
  WebP responses are still packaged as WebP even at a `.jpg` URL.

## Suwayomi

Connect a headless [Suwayomi-Server](https://github.com/Suwayomi/Suwayomi-Server)
(see [Installation](installation.md#suwayomi-and-flaresolverr)) to use
Tachiyomi/Mihon extensions as Mangarr sources.

- **Settings → Suwayomi**: test the connection, install, update or uninstall
  extensions, and choose which Suwayomi sources Mangarr uses.
- Each selected Suwayomi source joins the normal priority list. Mangarr
  searches, lists chapters and downloads pages through Suwayomi (including its
  FlareSolverr support) and builds the CBZ files itself, fetching up to 8 pages
  of a chapter at a time.
- When extension updates are available, a banner offers **Update all**.
  Extensions are not updated automatically.
- Suwayomi sources are shown by name, for example "Flame Comics (EN) ·
  Suwayomi", throughout the app, including the health warnings on
  **System → Status**.
- A **Suwayomi** link in the sidebar opens Suwayomi's own web page. If the
  address Mangarr uses (often a Docker name) doesn't work from your browser,
  fill in **Web address** under **Settings → Suwayomi**.

Avoid enabling the same site twice (for example FanFox natively and MangaFox
through Suwayomi): it would be counted as two sources.

## MangaDex account

MangaDex works anonymously but limits guests to 10 chapters a day. Create a
free account at mangadex.org and a personal API client (*Settings → API
Clients* there), then enter the client ID, client secret, username and password
under **Settings → MangaDex Account**.

**Test login** signs in with the values as typed (saved secrets are used for
masked fields) and shows the account name, or says whether MangaDex rejected the
API client or the username and password. If a login fails during normal use,
Mangarr continues anonymously and tries again after 15 minutes.

## Volume data: VIZ and Wikipedia

VIZ and Wikipedia never download chapters; they supply chapter-to-volume
mappings (and Wikipedia chapter titles).

- **VIZ** covers series with chapter pages on viz.com (Shonen Jump and VIZ
  Manga).
- **Wikipedia** reads "List of … chapters" pages. Wikipedia often lists Japanese
  volumes before their English release. A volume written as a plain numbered
  list (without chapter numbers) is used only when the neighbouring volumes'
  chapter numbers confirm its count; otherwise those chapters stay unassigned.

When several sources supply volume numbers, the stronger source wins:
VIZ, then Wikipedia, then MangaPlus, then other sources (MangaDex, …), with
MangaUpdates last. Normal refreshes fill in missing volumes; changing existing
assignments goes through the volume preview you confirm. See
[Library Management](library-management.md#volumes).

VIZ and Wikipedia lists are kept for 24 hours, on disk, so a restart doesn't
fetch them all again.

## Which sources may add chapters

Different sites often number the same release differently (decimals such as
154.1/154.2, episode numbering). **Settings → Media Management → New chapters
come from** (also per series) decides which sources may create new chapter
entries. With *MangaUpdates + each series' top source*, only MangaUpdates and
the series' numbering source (the linked source with the most whole chapters)
add chapters; other sources supply chapters that are already listed.

**System → Cleanup** finds chapters created earlier by inconsistent numbering;
see [Library Management](library-management.md#chapter-cleanup). To match each
site's releases to the right chapters, whatever their numbering, use the
optional [Catalog](catalog.md).

## Timeouts and slow sources

During a refresh, all of a series' linked sources are asked at the same time,
and each has 90 seconds to answer. A source that doesn't answer in time is
skipped for that refresh (logged as "no answer within 90s") and asked again
next time; it is not put on a cooldown.

Mangarr keeps a 7-day count of how often each source answers in time. If an
enabled source timed out in at least 80% of 5 or more requests, or in 5
requests in a row within the past week, **System → Status** names it and the
last series it stalled on, and suggests disabling it, moving it lower or
replacing it with another site that has the same series.

Sources that fail with errors (rather than timing out) sit out for a short
cooldown; **System → Blocklist** lists them and the chapters blocked on a source
after failed downloads, with **Unblock** and retry options.

A site that refuses requests (HTTP 401 or 403) for one series is normal. If a
source refuses 8 requests in a row with no success in between, the site is
probably blocking your server: Mangarr pauses it for an hour, logs "refused its
last 8 requests" once, and **System → Status** suggests turning it off. A
successful request resets the count.

## Source health

**System → Sources** shows, for the last 7 days, how many downloads each source
finished and failed, its most common errors, refresh timeouts, and whether it
is paused or refusing requests. Suwayomi sources also show their extension and
version, and the top of the page shows whether Suwayomi and its FlareSolverr
are reachable. Click a source to see the series it failed on. **System → Performance** adds
how many times each source was paused in the last 7 days and for how long,
and how many requests Mangarr sends to each site.

A source that fails 5 downloads in a row for one series (different chapters,
nothing finished in between, all in the last 7 days and since the source was
last unblocked there; network blips, a missing library and duplicate pages
don't count) is blocked **for that series only**. Every other series
keeps using it. The block shows in History, on System → Sources and under
**Source health** on the series page, where **Unblock** allows it again
(removing it from the series' Automation block list does the same). After an
unblock it takes 5 new failures to block it again. **Retry selected** in
Activity skips items from a source blocked for their series; retrying a single
item still works.

## Previewing a source's chapters

In **Edit sources** on a series page, **Chapters** next to a linked source or
a search result shows that entry's chapter list before you link it (or after):
how many chapters it lists (whole, decimal, and decimals without their whole
chapter), the first and last ten numbers, how many of the series' whole
chapters it has, and the numbers the series doesn't have. A note sums it up:

- **whole chapters** — numbers line up with the series;
- **split** — many chapters are listed only as decimals (10.1, 10.2 without
  10). Those stay decimal chapters and won't match whole-chapter files
  (see [Missing whole chapters](library-management.md#missing-whole-chapters));
- **doesn't line up** — it lists fewer than half of the series' whole
  chapters: different numbering, or the wrong series.

## When a download fails

In **Activity**, **Retry selected** tries every selected failed item again from
its own source, and **Try another source** re-queues each one from the next
linked source that has the chapter. While **Reject duplicate chapters** is on,
Retry selected skips items rejected for having another chapter's pages, since
the same source would send the same pages again; use Try another source for
those. With it off, those items are retried like any other failure and the
download is kept. Failures can also move to the next
source automatically (**Settings → Media Management → When a source fails a
chapter**).

Some sites serve the same one- or two-image "not available" page for chapters
they don't have. When a chapter that short has exactly the pages of another
chapter, Mangarr notes it. Once the same source has sent those pages for two
different chapters, it treats them as that source's placeholder and refuses
them from that source (other sites are not affected). The log line ("treating
them as a placeholder image") names the earlier file that is probably the same
placeholder: delete it and use **Scan Disk** on the series page so the real
chapter is downloaded. Existing files are never deleted automatically. **System
→ Sources** shows how many placeholder images each source has, with **Forget**
to stop refusing them.

To stop one series using a source, including a Suwayomi source, block it under
the series' **Automation** button; other series keep using it. Turning a source
off in **Settings** stops it everywhere at once: refreshes and grabs skip it,
items already queued from it fail with "source is disabled" (use **Try another
source**), and its links stay on each series, unused, in case you turn it back
on. Files it already downloaded are not touched.

### Duplicate chapters

A download whose pages are exactly the pages of another chapter in the series is
refused ("has the same ordered page images as chapter …"). This stops a site
that lists one chapter under several numbers (159.01, 159.02 …) from filling the
library with copies. **Settings → Media Management → Reject duplicate chapters**
(on by default) turns the check off: every download is then kept, and downloads
no longer read the series' other files to compare. Leave it on unless you have a
reason to keep exact copies.

If one source keeps producing these, block it for that series, or turn it off.
Its leftover fractional chapters (its own decimal numbering, whole volumes filed
as "8.1", other translations) show up in **System → Cleanup**; review each series there
before **Delete files**, which deletes permanently.

Once a newer download of the same chapter exists or the chapter is imported,
the old failure is hidden from the queue but still keeps the monitor away from
that source for that chapter.

## How grabbing works

1. When you add a series, mangarr links it to each enabled source by title
   (including MangaUpdates associated titles). Links are per-source, so a
   site changing its layout normally affects only that source.
2. The monitor job (default: every 60 minutes) diffs source chapter lists against
   the library. New monitored, missing chapters are grabbed from the highest
   priority source that has them (`Settings → Sources → priority`).
3. To keep that pass quick, each series asks its **preferred source** (the
   first linked source that isn't cooling down) first. The other sources are
   asked only when the preferred one has something new, when a wanted chapter
   is still missing, or when the series hasn't had a full check in 3 days. The
   folder is rescanned only when something changed or after a day. The first
   pass after a restart checks everything. Each pass ends with a log line such
   as `monitor pass: 970 series in 1840s; 900 checked their preferred source
   only …`.

### Checking only recently active series

**System → Tasks** has three on-demand tasks that run the same check on fewer
series: series with a chapter **released in the last week, month or year**
(MangaUpdates release dates), or with a chapter imported in that window. Use
them when you want new chapters for active series now, without waiting for, or
running, the full check. They don't start while **Check for new chapters** is
running, since that pass already covers those series. The log line names the
window: `monitor pass (released within 7 days): …`.
3. Direct grabs download pages with per-source rate limits and pack them into
   a CBZ. Add-time torrent searches inspect the small `.torrent` metadata
   first and rank releases by exact file coverage, special-chapter coverage,
   seeders, and size. The selected release goes to qBittorrent under the
   `mangarr` category and is imported when complete.

Please be a good citizen: respect source access controls, don't lower the rate
limits, and use a MangaDex account so their team can see the traffic is
legitimate.
