"""PERF-06: outgoing web requests are counted per site and reason."""

from __future__ import annotations

import logging

import httpx
import pytest

from mangarr import request_stats


@pytest.fixture(autouse=True)
def _fresh():
    request_stats.install()
    request_stats.reset()
    yield
    request_stats.reset()


def _client():
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/slow-down":
            return httpx.Response(429)
        if request.url.path == "/missing":
            return httpx.Response(404)
        if request.url.path == "/down":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, text="ok")

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


def _site(summary, host):
    return next(s for s in summary["sites"] if s["site"] == host)


async def test_requests_are_counted_per_site_and_reason():
    async def monitor():
        async with _client() as client:
            await client.get("https://source.example/chapters?id=1")
            await client.get("https://source.example/chapters?id=1")  # same URL again
            await client.get("https://source.example/chapters?id=2")
            await client.get("https://source.example/slow-down")
            await client.get("https://source.example/missing")
            with pytest.raises(httpx.ConnectError):
                await client.get("https://source.example/down")
            await client.get("https://other.example/x")

    await request_stats.labelled("monitor", monitor)()
    async with _client() as client:
        await client.get("https://other.example/y")  # no label

    hour = request_stats.snapshot()["this_hour"]
    assert hour["requests"] == 8
    assert hour["by_reason"] == {"monitor": 7, "other": 1}
    source = _site(hour, "source.example")
    assert source["requests"] == 6 and source["repeated"] == 1
    assert source["rate_limited"] == 1 and source["errors"] == 1 and source["failed"] == 1
    assert source["by_reason"] == {"monitor": 6}
    assert hour["sites"][0]["site"] == "source.example"  # busiest first
    assert _site(hour, "other.example")["by_reason"] == {"monitor": 1, "other": 1}


async def test_the_hourly_log_line_resets_the_hour_but_not_the_total(caplog):
    async with _client() as client:
        await client.get("https://source.example/a?apikey=SECRET")
    with caplog.at_level(logging.INFO, logger="mangarr.request_stats"):
        request_stats.log_and_reset_hour()
    text = caplog.text
    assert "Source requests, last" in text and "source.example: 1 requests" in text
    assert "SECRET" not in text and "/a" not in text  # only the host is ever shown
    snap = request_stats.snapshot()
    assert snap["this_hour"]["requests"] == 0 and snap["since_start"]["requests"] == 1


async def test_page_requests_count_as_manual():
    seen = []

    async def endpoint(request):
        seen.append(request_stats.purpose.get())
        return "response"

    assert await request_stats.label_page_requests(object(), endpoint) == "response"
    assert seen == ["manual"] and request_stats.purpose.get() == "other"


def test_plain_scheduled_functions_are_left_alone():
    def plain():
        return 1

    assert request_stats.labelled("x", plain) is plain


async def test_a_counting_failure_never_breaks_the_request(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(request_stats._hour, "add", broken)
    async with _client() as client:
        assert (await client.get("https://source.example/a")).text == "ok"


async def test_the_api_shows_the_counts():
    from mangarr.api.system import request_counts

    async with _client() as client:
        await client.get("https://source.example/a")
    data = await request_counts()
    assert data["since_start"]["sites"][0]["site"] == "source.example"


async def test_posts_with_different_bodies_are_not_repeats():
    async with _client() as client:
        await client.post("https://api.example/graphql", json={"query": "a"})
        await client.post("https://api.example/graphql", json={"query": "b"})
        await client.post("https://api.example/graphql", json={"query": "a"})
    site = _site(request_stats.snapshot()["this_hour"], "api.example")
    assert site["requests"] == 3 and site["repeated"] == 1
