"""Fork: reset module-level source backoff and refresh-pass state between tests."""

import pytest


@pytest.fixture(autouse=True)
def _reset_source_backoff():
    from mangarr.jobs import tasks

    tasks._source_retry_at.clear()
    tasks._download_failures.clear()
    tasks._refusal_streak.clear()
    tasks._refusing.clear()
    tasks._full_check_at.clear()
    tasks._other_sources_memo.clear()
    tasks._folder_scan_at.clear()
    yield
    tasks._source_retry_at.clear()
    tasks._download_failures.clear()
    tasks._refusal_streak.clear()
    tasks._refusing.clear()
    tasks._full_check_at.clear()
    tasks._other_sources_memo.clear()
    tasks._folder_scan_at.clear()


@pytest.fixture(autouse=True)
def _comicinfo_journal(tmp_path, monkeypatch):
    """Fork: keep in-place ComicInfo journals inside each test's temp dir."""
    from mangarr import comicinfo

    folder = tmp_path / "comicinfo-journal"
    monkeypatch.setattr(comicinfo, "journal_dir", lambda: folder)
    # The existing ComicInfo tests cover the full-copy path (temp file,
    # ownership and ACL copying); test_comicinfo_in_place.py turns this on.
    monkeypatch.setattr(comicinfo, "PATCH_IN_PLACE", False)
    yield folder


@pytest.fixture(autouse=True)
def _saved_archive_signatures(tmp_path, monkeypatch):
    """Fork: saved page signatures go to each test's temp dir, never ./data."""
    from mangarr.library import matcher

    saved = matcher.SavedSignatures(tmp_path / "archive-cache.db")
    monkeypatch.setattr(matcher._source_page_signature_cache, "_saved", saved)
    monkeypatch.setattr(matcher, "saved_signatures", saved)
    yield saved
    saved.close()


@pytest.fixture(autouse=True)
def _saved_metadata_lists(tmp_path, monkeypatch):
    """Fork: saved Wikipedia/Viz lists go to each test's temp dir, never ./data."""
    from mangarr.sources import saved_metadata

    saved = saved_metadata.SavedMetadata(tmp_path / "metadata-cache.db")
    monkeypatch.setattr(saved_metadata, "saved_metadata", saved)
    yield saved
    saved.close()
