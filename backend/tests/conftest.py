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
