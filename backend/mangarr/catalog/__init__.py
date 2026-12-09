"""Mangarr Catalog: persistent, portable knowledge about series and chapters.

Boundary rules (keep these so the catalog can later move to its own service):

- Nothing in this package imports Mangarr's download, library or jobs code,
  or the operational SQLAlchemy models. Callers hand it plain data.
- It owns two files under ``<data_dir>/catalog/``:
    ``catalog.db``        learned knowledge (identities, source releases,
                          canonical chapters, mappings, decision history)
    ``mangabaka.sqlite``  the nightly MangaBaka dump, replaced as a whole and
                          never edited after it is published
- ``catalog.db`` holds no paths, file ownership, monitoring or download
  preferences: everything in it should be true for anyone with the same
  series.
- The operational database only stores two link columns
  (``series.catalog_uuid`` and ``chapters.canonical_uuid``). Writes go
  catalog first, link second; every catalog write is idempotent, so a failed
  link write is simply retried.

Batch 1a is read-only towards the library: it records what refreshes already
fetched and proposes chapter rows. Nothing here changes chapters, files or
downloads.
"""
