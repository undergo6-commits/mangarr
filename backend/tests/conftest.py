"""Fork: reset module-level source backoff state between tests."""

import pytest


@pytest.fixture(autouse=True)
def _reset_source_backoff():
    from mangarr.jobs import tasks

    tasks._source_retry_at.clear()
    tasks._download_failures.clear()
    yield
    tasks._source_retry_at.clear()
    tasks._download_failures.clear()
