import httpx
import pytest

from mangarr.identity_reconciliation import (
    MangaBakaClient, MangaBakaError, compare_identity, mangaupdates_code,
    preview_cached_identity,
)


@pytest.mark.parametrize("numeric,code", [
    (50239896198, "n2vjc06"),
    (29930709927, "dqzyzl3"),
    (55250707179, "pdquei3"),
])
def test_conversion(numeric, code):
    assert mangaupdates_code(numeric) == code


@pytest.mark.parametrize("kid,ids,state", [
    (598408, [598408], "agree"),
    (1729, [569875], "conflict"),
    (554554, [6347], "conflict"),
    (72, [72, 73], "ambiguous"),
    (72, [72, 72], "agree"),
    (0, [72], "unavailable"),
    (72, [], "unavailable"),
])
def test_comparison(kid, ids, state):
    assert compare_identity(kid, ids).state == state


@pytest.mark.parametrize("value", [0, -1, True, "123"])
def test_invalid_conversion(value):
    with pytest.raises(ValueError):
        mangaupdates_code(value)


async def test_lookup_cache():
    calls = []
    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"data": {"series": [{"id": 569875}]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        catalog = MangaBakaClient(http)
        assert await catalog.lookup_mangaupdates(29930709927) == (569875,)
        assert await catalog.lookup_mangaupdates(29930709927) == (569875,)
    assert calls == ["/v1/source/manga-updates/dqzyzl3"]


async def test_rate_limit_stops_requests():
    calls = []
    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(429)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        catalog = MangaBakaClient(http)
        for value in (123, 456):
            with pytest.raises(MangaBakaError, match="Rate limited"):
                await catalog.lookup_mangaupdates(value)
    assert len(calls) == 1


async def test_preview_conflict():
    class Kavita:
        async def _request(self, method, path, **kwargs):
            assert method == "GET"
            assert path == "/api/Series/match-info"
            assert kwargs["params"] == {"seriesId": 2300}
            return httpx.Response(200, json={"hasMatch": True, "mangaBakaId": 1729})
    class Catalog:
        async def lookup_mangaupdates(self, value):
            assert value == 29930709927
            return (569875,)
    result = await preview_cached_identity(Kavita(), Catalog(), 2300, 29930709927)
    assert result.state == "conflict"
