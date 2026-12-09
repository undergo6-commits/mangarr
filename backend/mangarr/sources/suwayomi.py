"""Fork: Suwayomi bridge.

A headless Suwayomi-Server runs the Tachiyomi/Mihon extensions; every
Suwayomi source the user selects in Settings → Suwayomi becomes a Mangarr
direct source named ``suwa-<source id>``. Mangarr asks Suwayomi to search,
list chapters and resolve pages, then downloads the page images *from
Suwayomi* (which fetches them from the site with the extension's own
headers, cookies and FlareSolverr) and builds the CBZ itself as usual.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

import httpx

from ..util import RateLimiter, rl_request
from .base import DirectSource, SourceChapter, SourceSeries

log = logging.getLogger(__name__)

PREFIX = "suwa-"
NAME_RE = re.compile(r"^suwa-(\d+)$")
# Suwayomi fetches from the site per request; pace the API a little
_api_limiter = RateLimiter(rate=4, per_seconds=1)
_image_limiter = RateLimiter(rate=12, per_seconds=1)
CHAPTER_PREFIX_RE = re.compile(
    r"^\s*(?:vol(?:ume)?\.?\s*\d+\s*)?(?:ch(?:apter)?|ep(?:isode)?)\.?\s*\d+(?:\.\d+)?\s*[:\-–—]?\s*",
    re.IGNORECASE,
)
VOLUME_RE = re.compile(r"\bvol(?:ume)?\.?\s*(\d+)", re.IGNORECASE)


class SuwayomiError(RuntimeError):
    pass


class SuwayomiServerError(ConnectionError):
    """Suwayomi itself is failing (HTTP 5xx, its database closed, refused
    connection): transient, and it affects every Suwayomi source at once.
    ConnectionError makes util.is_transient_error treat it as temporary."""


class SuwayomiSourceError(ConnectionError):
    """One site failed temporarily through Suwayomi (its page returned 5xx,
    a timeout, Cloudflare): transient for that source only."""


SITE_TRANSIENT_MARKERS = (
    "timeout", "timed out", "429", "too many requests", "cloudflare",
    "connection reset", "connect", "http error 5", "502", "503", "504",
)

# GraphQL errors that mean the server is broken, not that one site failed
SERVER_FAILURE_MARKERS = (
    "database has been closed", "jdbcsql", "outofmemory", "connection pool",
    "h2.", "exposedsqlexception",
)


def is_server_failure(exc: BaseException | None) -> bool:
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, SuwayomiServerError):
            return True
        exc = exc.__cause__
    return False


def gql_str(value: str) -> str:
    """A GraphQL string literal (JSON string syntax is valid GraphQL)."""
    return json.dumps(value)


class SuwayomiClient:
    def __init__(self, base_url: str, timeout: float = 180.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def absolute(self, path: str) -> str:
        if not path:
            return ""
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    async def gql(self, query: str, client: httpx.AsyncClient | None = None) -> dict:
        if not self.base_url:
            raise SuwayomiError("Suwayomi URL is not set")

        async def send(c: httpx.AsyncClient) -> dict:
            try:
                resp = await rl_request(
                    c, "POST", f"{self.base_url}/api/graphql",
                    limiter=_api_limiter, json={"query": query},
                )
            except httpx.TransportError as exc:
                raise SuwayomiServerError(f"Suwayomi is unreachable: {exc}") from exc
            if resp.status_code >= 500:
                raise SuwayomiServerError(f"Suwayomi returned HTTP {resp.status_code}")
            if resp.status_code >= 400:
                raise SuwayomiError(f"Suwayomi returned HTTP {resp.status_code}")
            body = resp.json()
            if body.get("errors"):
                message = "; ".join(str(e.get("message", e)) for e in body["errors"])
                lowered = message.lower()
                if any(marker in lowered for marker in SERVER_FAILURE_MARKERS):
                    raise SuwayomiServerError(f"Suwayomi: {message[:300]}")
                if any(marker in lowered for marker in SITE_TRANSIENT_MARKERS):
                    raise SuwayomiSourceError(f"Suwayomi: {message[:300]}")
                raise SuwayomiError(f"Suwayomi: {message[:500]}")
            return body.get("data") or {}

        if client is not None:
            return await send(client)
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as c:
            return await send(c)

    # ---- status / extensions -------------------------------------------

    async def about(self) -> dict:
        data = await self.gql("{ aboutServer { name version buildType } }")
        return data.get("aboutServer") or {}

    async def extensions(self, refresh: bool = False) -> list[dict]:
        fields = "pkgName name lang versionName isInstalled hasUpdate isObsolete iconUrl"
        if refresh:
            data = await self.gql(f"mutation {{ fetchExtensions(input: {{}}) {{ extensions {{ {fields} }} }} }}")
            return (data.get("fetchExtensions") or {}).get("extensions") or []
        data = await self.gql(f"{{ extensions {{ nodes {{ {fields} }} }} }}")
        return (data.get("extensions") or {}).get("nodes") or []

    async def set_extensions(self, pkg_names: list[str], action: str) -> None:
        if action not in {"install", "update", "uninstall"}:
            raise ValueError(action)
        if not pkg_names:
            return
        ids = ", ".join(gql_str(p) for p in pkg_names)
        await self.gql(
            f"mutation {{ updateExtensions(input: {{ ids: [{ids}], patch: {{ {action}: true }} }})"
            f" {{ extensions {{ pkgName isInstalled hasUpdate }} }} }}"
        )

    async def sources(self) -> list[dict]:
        data = await self.gql(
            "{ sources { nodes { id name lang displayName iconUrl extension { pkgName name } } } }"
        )
        return (data.get("sources") or {}).get("nodes") or []


@dataclass
class SourceInfo:
    id: str
    name: str
    lang: str = ""

    @property
    def mangarr_name(self) -> str:
        return f"{PREFIX}{self.id}"

    @property
    def label(self) -> str:
        # Suwayomi's display names usually carry the language already
        # ("Asura Scans (EN)"); only add it when they don't
        lang = ""
        if self.lang and self.lang not in {"all", "other"} and not self.name.rstrip().endswith(")"):
            lang = f" ({self.lang.upper()})"
        return f"{self.name}{lang} · Suwayomi"


class SuwayomiSource(DirectSource):
    image_limiter = _image_limiter
    # each page request makes Suwayomi fetch the image from the site (about
    # a second each), and the extension applies the site's own rate limit,
    # so more pages in flight is what makes these chapters fast
    page_concurrency = 6

    def __init__(self, info: SourceInfo, client: SuwayomiClient) -> None:
        self.info = info
        self.name = info.mangarr_name
        self.client = client

    async def search_series(self, query: str) -> list[SourceSeries]:
        data = await self.client.gql(
            "mutation { fetchSourceManga(input: { source: %s, type: SEARCH, page: 1, query: %s })"
            " { mangas { id title url realUrl thumbnailUrl description } } }"
            % (gql_str(self.info.id), gql_str(query))
        )
        mangas = (data.get("fetchSourceManga") or {}).get("mangas") or []
        return [
            SourceSeries(
                source_name=self.name,
                external_id=str(m["id"]),
                title=m.get("title") or "",
                url=m.get("realUrl") or "",
                cover_url=self.client.absolute(m.get("thumbnailUrl") or ""),
                description=m.get("description") or "",
            )
            for m in mangas[:self.manual_search_limit]
        ]

    async def list_chapters(self, external_id: str) -> list[SourceChapter]:
        manga_id = int(external_id)
        data = await self.client.gql(
            "mutation { fetchChapters(input: { mangaId: %d })"
            " { chapters { id name chapterNumber scanlator realUrl sourceOrder } } }" % manga_id
        )
        chapters = (data.get("fetchChapters") or {}).get("chapters") or []
        return chapters_from_nodes(self.name, chapters)

    async def get_pages(self, chapter_external_id: str) -> list[str]:
        data = await self.client.gql(
            "mutation { fetchChapterPages(input: { chapterId: %d }) { pages } }"
            % int(chapter_external_id)
        )
        pages = (data.get("fetchChapterPages") or {}).get("pages") or []
        return [self.client.absolute(p) for p in pages]

    async def download_page(self, client: httpx.AsyncClient, url: str) -> bytes:
        try:
            resp = await rl_request(client, "GET", url, limiter=self.image_limiter)
        except httpx.TransportError as exc:
            raise SuwayomiServerError(f"Suwayomi is unreachable: {exc}") from exc
        if resp.status_code >= 500:
            # Suwayomi answers 500 when the site fails behind it: that source
            # is having trouble, not necessarily Suwayomi itself
            raise SuwayomiSourceError(f"Suwayomi page request returned HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise SuwayomiError(f"Suwayomi page request returned HTTP {resp.status_code}")
        return resp.content


def chapters_from_nodes(source_name: str, nodes: list[dict]) -> list[SourceChapter]:
    out = []
    # Tachiyomi sources list newest first (sourceOrder 0 = newest); keep a
    # stable newest-last order like the built-in sources
    for node in sorted(nodes, key=lambda n: -(n.get("sourceOrder") or 0)):
        number = node.get("chapterNumber")
        if number is None or number < 0:
            continue  # the extension could not tell the chapter number
        name = node.get("name") or ""
        volume_match = VOLUME_RE.search(name)
        title = CHAPTER_PREFIX_RE.sub("", name).strip()
        if re.fullmatch(r"[\d.\s]*", title):
            title = ""
        out.append(SourceChapter(
            source_name=source_name,
            external_id=str(node["id"]),
            number=float(number),
            volume=int(volume_match.group(1)) if volume_match else None,
            title=title,
            url=node.get("realUrl") or "",
            group=(node.get("scanlator") or "").strip(),
            # the extension has already parsed chapterNumber into a float,
            # so only the listed name is original text
            raw_name=node.get("name"),
            provider_order=node.get("sourceOrder"),
        ))
    return out


# ---- dynamic registration --------------------------------------------------

_registered: dict[str, SuwayomiSource] = {}
_signature: tuple = ()


def parse_selected(raw: str) -> list[SourceInfo]:
    try:
        items = json.loads(raw or "[]")
    except ValueError:
        return []
    out = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and str(item.get("id", "")).isdigit():
            out.append(SourceInfo(str(item["id"]), str(item.get("name") or item["id"]), str(item.get("lang") or "")))
    return out


def sync(direct_sources: dict[str, DirectSource], values: dict[str, str]) -> None:
    """Make DIRECT_SOURCES hold exactly the selected Suwayomi sources."""
    global _signature
    enabled = values.get("suwayomi_enabled") == "true" and bool(values.get("suwayomi_url"))
    selected = parse_selected(values.get("suwayomi_sources", "[]")) if enabled else []
    signature = (values.get("suwayomi_url", ""), tuple((s.id, s.name, s.lang) for s in selected))
    if signature == _signature:
        return
    _signature = signature
    client = SuwayomiClient(values.get("suwayomi_url", ""))
    wanted = {info.mangarr_name: info for info in selected}
    for name in list(_registered):
        if name not in wanted:
            direct_sources.pop(name, None)
            _registered.pop(name, None)
    for name, info in wanted.items():
        src = SuwayomiSource(info, client)
        _registered[name] = src
        direct_sources[name] = src


def registered() -> dict[str, SuwayomiSource]:
    return dict(_registered)


def selected_names(values: dict[str, str]) -> list[SourceInfo]:
    if values.get("suwayomi_enabled") != "true":
        return []
    return parse_selected(values.get("suwayomi_sources", "[]"))
