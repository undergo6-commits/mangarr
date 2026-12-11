# Mangarr Catalog

Sites often number the same manga differently: one is a chapter ahead, another
starts again at 1 for season 2, another lists an announcement as a chapter. The
catalog compares what every linked source lists, works out which release is
which chapter, and asks you when it can't tell. For series you hand over to it,
downloads then follow those confirmed chapters instead of plain number matching.

The catalog is off by default, and turning it on changes nothing by itself: it
only records and compares. Downloads change only for series you switch to
**Let the catalog decide**. It never moves, renames or deletes files.

## Turning it on

**Settings → Catalog**:

- **Mangarr Catalog**: on records what each linked source lists on every
  chapter refresh (its own chapter label, the listed name, release ID and
  group) in a separate database, `catalog/catalog.db` in the config folder.
  Off records nothing, and series the catalog manages wait instead of
  downloading.
- **Extras**: for series the catalog manages, on downloads confirmed bonus
  chapters, omakes and specials like any other chapter. Off (the default) keeps
  them listed but held.
- **MangaBaka snapshot**: **Download from MangaBaka** (about 400 MB; it needs
  about 12 GB free while importing) or **Import file** for a `series.sqlite`
  (or `series.sqlite.tar.gz`) you placed in the folder shown. The series
  identity check then uses this local copy instead of MangaBaka's API. The
  snapshot is never edited, and the previous one is kept until a new one passes
  every check.
- **Analyze my library**: normal refreshes record series as they come up.
  **Analyze new series** or **Analyze all again** checks every series with
  linked sources now, one at a time, with each source keeping its rate limits.
  It can be stopped and resumed, survives a restart, and **Retry failed** asks
  again where a source didn't answer.

Database backups include `catalog.db`; the MangaBaka snapshot is left out
because it can be imported again.

## How releases are matched

The catalog proposes which chapter each release is, with the reason, and
nothing counts until you confirm it:

- **Sites agree**: releases that several sites number the same way.
- **Different numbering**: a site numbered consistently higher or lower than
  the others, proven by a run of at least five releases whose titles line up
  (or names like "Chapter 280 - 237"), and only inside that run.
- **Decimals are chapters**: a decimal release (45.5, 3.1) is its own chapter,
  usually a special, side story or announcement. Mangarr never treats one as a
  piece of another chapter by itself, and a title like "Rift (1)" is a story
  arc, not part 1. If a site really does split a chapter, mark its releases as
  parts by hand (see [Correcting a release](#correcting-a-release)).
- **Numbering restarts**: when a site's names say "Season 2" or "S2" and its
  numbers start again at 1, the catalog asks whether to number that site's
  later seasons continuously (season 2 chapter 1 becomes the chapter after
  season 1's last). The site's own numbers stay visible. Answering no stops the
  question for that site. Only explicit season markers count.
- **Only one site lists it**: such a chapter waits for a second site. It is
  matched as soon as another site lists it, and only asked about after 14 days,
  and only if you don't have that chapter.
- **Notices and extras**: announcements, notices and extras numbered on top of
  a real chapter are not placed on that chapter.
- **Ranges**: a release covering several chapters ("Chapters 10-12") is
  matched to each of them.
- **1.1 and 1.10** are different chapters when a source writes them that way.

Your decisions are logged per series, kept through refreshes, never changed by
automation, and can be undone.

## Chapter sources (series page)

**Chapter sources** on a series page shows the catalog's view of that series:

- A summary line and **Check sources now**, which asks every linked source at
  once.
- **Downloads**: who decides what the series downloads, with **Let the catalog
  decide** or **Go back to Mangarr's rules**. A series that isn't fully ready
  shows what is still open; you can switch it anyway after confirming.
- **Needs your decision**: plain questions with their answers as buttons, for
  example "9 sources agree on 115 chapters. Confirm?", "Weeb Central numbers
  chapters 1 higher … Match them that way?", "Only ClanManhwa lists chapter
  26.5 … Keep it?", or a numbering restart. Every question has **Not sure —
  decide later**: it stays listed but no longer blocks the series.
- Folded away: **Ignored releases** (each with **Undo**), **Compare all
  sources side by side** (one row per chapter, one column per source, each
  source's own label in its cell), and the series' past decisions.

### Correcting a release

Click a release in **Compare all sources side by side** to open its editor
right under that row, and say what it is: a chapter, a part of a chapter (with
its part number), or several chapters together; or **Ignore it** (don't use
it). **Undo my choice** clears your decision so the catalog proposes again.

## The Catalog page

**Catalog** in the sidebar is the library-wide view:

- **Totals**: series checked, ready and managed, questions open (and put off),
  and series not yet analyzed.
- **Big steps**, each with a preview where you pick the series first, run in the
  background one series at a time (skipped series are listed with the reason):
  1. **Confirm chapters where the sites agree**. Series where at least two sites
     agree are preselected. Only what the preview showed is confirmed;
     anything that changed meanwhile is skipped.
  2. **Let the catalog decide for ready series**: fully ready series only
     (nothing open, nothing held, a root folder set).
  3. **Stop wanting leftover chapters**: wanted chapters of catalog-managed
     series that no site lists at all (usually old numbering). They are
     excluded, not deleted, and can be included again on the series page.
- **Series list** by status (needs your decision, ready, managed, …) with
  what's open in each, linking to its Chapter sources.
- **Check again** recounts only the series that changed since the last check;
  **Recheck everything** recounts all of them. The results are saved, so after
  a restart the page shows them at once. Everything is recounted once a day
  and after each Mangarr update.
- A big step that a restart or update cuts short carries on at the next
  series when Mangarr starts again. **Fix files** is the exception, because it
  renames and moves files: it shows how far it got, and you run it again for
  the rest.
- **Files on disk** and **Automatic checking** (both below).

**Issues** shows a count of catalog questions with a link to this page.

## Downloads for catalog-managed series

When the catalog decides for a series:

- Its chapter list comes from the chapters you confirmed. Rows are added or
  linked, never removed or renumbered; a label the chapter list can't hold
  (1.10 next to 1.1) is reported instead of forced.
- Only releases you confirmed are downloaded, each for the chapter it is
  matched to: a site numbering one higher still fills the right chapter. A
  source without a confirmed release for a chapter is skipped for it and the
  next source in your order is used.
- **Held** chapters aren't downloaded: extras (until **Extras** is on) and
  chapters you confirmed only as parts. When one site has every part of such a
  chapter, Mangarr downloads the parts and saves them as one file, in order; a
  whole release from any source always comes first.
- The match is checked again before downloading and before installing. If it
  changed, the download stops with **held by the catalog**, which isn't counted
  against the source. If the catalog can't be read, the series waits; it never
  falls back to number matching.
- Automatic torrent grabs are off for these series, and manual search only
  offers confirmed releases.
- A series without a root folder is never ready, and the bulk step skips it.

Series the catalog doesn't decide for keep Mangarr's own rules. With the
catalog on, a grab that the catalog disagrees with is noted in the series'
history.

## Files on disk

When a series is switched over, its existing files are linked to chapters by
the number in their name, which is wrong when a file came from a site that
numbers differently. **Catalog → Files on disk → Check files of managed series**
(or **Check every linked series again**) looks for real evidence of which
chapter each file is, using only matches you confirmed:

1. the release Mangarr downloaded the file from;
2. the site the folder came from (a Suwayomi folder): that site lists a release
   with exactly this file name, or numbers the chapter that way, different
   numbering included;
3. a ComicInfo title that says more than "Chapter 12" and that Mangarr didn't
   write there itself.

A bare number never counts. Results: **Evidence matches**, **Don't match**
(the evidence points to another chapter, only part of one, or several together,
listed with the reason), and **Number only** (no evidence either way).

Checking only collects evidence. Nothing is confirmed, and no file is moved,
renamed, downloaded or un-wanted because of a result. A result only applies to
the file it looked at: a new file for the chapter clears it.

## Automatic checking

**Settings → Catalog → Confirm automatically** (off by default) lets two rules
confirm matches without asking; downloads then use them like your own. The
Catalog page lists the series with automatic confirmations, with **Leave out**
to undo them for a series and stop there. Turning the setting off returns every
automatic confirmation to a suggestion. Each refresh re-checks them, and one
the rules no longer back is withdrawn. The rules are scored against your own
decisions on the Catalog page:

- **Sites agree**: at least two sites list the chapter the same way.
- **Next chapter on a trusted site**: the next whole chapter on a site whose
  plain numbering you already confirmed for at least ten chapters.
- **Different numbering**: at least eight matching titles. This one stays a
  question; in testing it disagreed with your decisions.

Different numbering is never confirmed automatically.
