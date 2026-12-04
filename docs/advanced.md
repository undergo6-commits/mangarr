# Advanced configuration

## Source proxies

The proxy settings are folded into a collapsed **Proxy settings** section under
**Settings → Sources** until a proxy is in use, and each source's **Proxy**
switch appears only once a proxy address is set.

The shared **Content proxy URL** and source **Proxy** toggles route only chapter
image bytes. Search, metadata, and page manifests stay direct by default;
upgrading preserves these settings and routes.

Under **Settings → Source request proxies**, MangaFire and WeebCentral each
have an independent HTTP(S) proxy URL and routing selector. Choose **Proxy all
source requests and images** to explicitly route that source's search, chapter
metadata, page manifests, and images through its URL. MangaFire's frontend,
JavaScript retrieval, and token generation use that same route. This mode
overrides the shared content proxy and toggle for that source. Other sources
retain their existing content-only proxy support.

Proxy routes fail closed: missing or unreachable proxies produce an error,
without retrying directly. Disabled sources keep their routing requirements;
re-enabling a source requires its selected proxy URL. Saved proxy URLs are
masked because they may contain credentials. To replace a saved URL, enter
the complete address; to remove it, clear the field and select the default
routing mode (also clear the content toggle if direct images are wanted).
Settings changes apply to new requests/jobs. An active download keeps the
route it started with, including its page manifest and images.

WeebCentral sends browser-compatible HTML request headers. Neither headers
nor a proxy guarantee access: HTTP 403 can still depend on site policy and
network conditions. Mangarr does not solve challenges or bypass access controls.

## Chapter image optimization

In **Settings → Chapter Image Optimization**, opt in to reducing new direct-download
chapter sizes before CBZ packaging. It is **off by default**: original image bytes
are preserved. Existing library files and torrent imports are never recompressed.
Each active download snapshots the saved policy when the worker starts; changes
apply to subsequent downloads.

The live sample preview compares the original image with output from the same
encoder used by downloads. Drag the quality slider or change format/width to see
updated image bytes, dimensions and file-size savings without saving settings or
starting a download. Use **View at actual size (100%)** and scroll each image to
inspect fine text and artwork. The built-in sample is generated locally and
contains text, line art, halftones and color gradients; it never fetches external
images or modifies library files. With optimization off, both views show the
original image. Savings on the sample do not predict every chapter's savings.

- Choose lossy **WebP** (default) or **JPEG**, with quality **1–100** (default **85**).
  Even quality 100 is lossy. Savings depend on the source; inspect fine text, line
  art and gradients before choosing a lower quality. Some readers support JPEG
  more widely than WebP. Pages may retain mixed formats within a CBZ.
- **Maximum width** is **0** (original dimensions) by default, or **1–10000** pixels.
  EXIF orientation is applied first; resizing preserves aspect ratio, rounds the
  height to the nearest pixel, and never enlarges a page.
- If encoding is larger or equal in size, keep the original. When a supported
  page exceeds the explicit width limit, the resized output takes precedence
  over this size fallback, even if it is larger.
- Static JPEG, PNG and WebP can be optimized using Pillow. Animation (including
  APNG/WebP), GIF, AVIF, unsupported color modes, decoder/encoder failures, and
  pages above **32 MiB compressed or 20 megapixels** keep their original bytes.
  JPEG preserves transparent pages by keeping the original; WebP keeps alpha.
  ICC profiles are retained; rewritten pages discard other embedded metadata.
- Very tall pages that cannot fit the selected encoder (WebP: 16383 pixels per
  side; JPEG: 65500) stay original. Safety and format preservation take priority
  over the width limit. Skipped transformations are logged; pages are never
  silently dropped or split.

The packaged image extensions follow their actual bytes; page order and
ComicInfo metadata are retained. Archives whose page bytes changed include a small
`MangarrPageProvenance.json` member binding ordered original page CRC/size pairs
to the archived page identities. This keeps source-alias duplicate detection
working across format, quality, resize and enabled/disabled policy changes,
without treating identical lossy output from different originals as duplicates.
Volume merging carries these original identities forward.
Older archives continue using their actual page identities. Modified or invalid
provenance is ignored for duplicate decisions.

Transforms run off the async event loop, with one decoded page at a time and a
pixel/input-size limit. Cancellation waits for the current bounded transform to
finish, then prevents archive publication. The existing atomic CBZ publication
and partial-file cleanup remain in use. The downloader still holds the chapter's
compressed output page bytes in memory; optimization does not impose a new total
chapter size limit. WebP/JPEG encoder availability is checked when enabling the feature;
standard Pillow wheels in the Docker image supply both codecs. Custom Pillow
builds must provide the selected encoder.

## Worker pools

Library file work (archive reads and writes, scans), health and disk-space
checks, and long optional jobs (folder-size measuring) each use a separate pool
of worker threads. A slow or stalled network mount therefore ties up only the
pool doing that work. Health checks for a path that doesn't answer are not
started again while one is still waiting, and the path is reported as not
responding for a few minutes before it is probed again.

