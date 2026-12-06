import httpx
import pytest

from mangarr.identity_reconciliation import MangaBakaClient, MangaBakaError


@pytest.mark.parametrize("records,expected", [
    ({1: {"id": 1, "state": "active"}}, 1),
    ({1: {"id": 1, "state": "merged", "merged_with": 2},
      2: {"id": 2, "state": "active"}}, 2),
    ({1: {"id": 1, "state": "merged", "merged_with": 1}}, None),
    ({1: {"id": 1, "state": "merged", "merged_with": None}}, None),
    ({1: {"id": 1, "state": "unknown"}}, None),
])
async def test_resolve(records, expected):
    async with httpx.AsyncClient() as http:
        client = MangaBakaClient(http)

        async def series(sid):
            return records[sid]

        client.series = series
        if expected is None:
            with pytest.raises(MangaBakaError):
                await client.resolve(1)
        else:
            assert (await client.resolve(1))["id"] == expected
