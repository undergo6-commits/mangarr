"""Kavita library-scan notifications.

Kavita only notices new CBZ files when it scans, and its own folder-watching
is optional and coarse. After mangarr changes a series' files it therefore
asks Kavita to rescan that series, so downloads show up in the reader without
waiting for Kavita's nightly pass.

This module is the Kavita API client and the library/path matching. The
requests themselves are queued, debounced, persisted and retried by
``kavita_sync`` (fork). A *series* scan (``POST /api/Series/scan``) is used
whenever Kavita already knows the series — found by its folder, else by
title — and its id is remembered. A series Kavita has never seen needs a
library scan, which is rate-limited per library.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

import httpx

from . import USER_AGENT
from .util import normalize_title

log = logging.getLogger(__name__)

PLUGIN_NAME = "mangarr"
TIMEOUT = 30.0

# Chapters of one series import one after another; each would otherwise fire
# its own scan. Collect a burst and scan once when it goes quiet.
DEBOUNCE_SECONDS = 15.0

# Direct downloads finish a chapter every half minute or so — further apart
# than the debounce window — so a long queue would still scan once per chapter.
# A series is therefore rescanned at most this often; chapters that land in
# between are picked up by that next scan.
RESCAN_SECONDS = 300.0


class KavitaError(RuntimeError):
    pass


@dataclass
class KavitaLibrary:
    id: int
    name: str
    folders: list[str] = field(default_factory=list)


class KavitaClient:
    """Kavita API v1 client, authenticated with an account's API key.

    The API key is exchanged for a short-lived JWT via the Plugin endpoint;
    every client instance authenticates once and reuses the token.
    """

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._client = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT
        )
        self._token = ""
        self.version = ""

    async def close(self) -> None:
        await self._client.aclose()

    async def _authenticate(self) -> None:
        try:
            resp = await self._client.post(
                f"{self.base_url}/api/Plugin/authenticate",
                params={"apiKey": self.api_key, "pluginName": PLUGIN_NAME},
            )
        except httpx.HTTPError as exc:
            raise KavitaError("Cannot reach Kavita") from None
        if resp.status_code in (400, 401):
            raise KavitaError("Kavita rejected the API key")
        if resp.status_code >= 300:
            raise KavitaError(
                f"Kavita authentication failed: HTTP {resp.status_code}"
            )
        try:
            data = resp.json()
        except ValueError as exc:
            # a reverse proxy or the wrong host answering with an HTML page
            raise KavitaError(
                "Server did not return a Kavita API response"
            ) from exc
        self._token = data.get("token") or ""
        self.version = data.get("kavitaVersion") or ""
        if not self._token:
            raise KavitaError("Kavita returned no authentication token")

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        if not self._token:
            await self._authenticate()
        headers = {"Authorization": f"Bearer {self._token}"}
        try:
            resp = await self._client.request(
                method, f"{self.base_url}{path}", headers=headers, **kwargs
            )
            if resp.status_code == 401:  # token expired mid-run
                await self._authenticate()
                headers = {"Authorization": f"Bearer {self._token}"}
                resp = await self._client.request(
                    method, f"{self.base_url}{path}", headers=headers, **kwargs
                )
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise KavitaError(
                f"Kavita request {method} {path} failed (HTTP {exc.response.status_code})"
            ) from None
        except httpx.HTTPError as exc:
            raise KavitaError(f"Kavita request {method} {path} failed ({type(exc).__name__})") from None
        return resp

    async def libraries(self) -> list[KavitaLibrary]:
        resp = await self._request("GET", "/api/Library/libraries")
        try:
            rows = resp.json()
        except ValueError as exc:
            raise KavitaError("Kavita returned an unreadable library list") from exc
        return [
            KavitaLibrary(
                id=int(row["id"]),
                name=str(row.get("name", "")),
                folders=[str(f) for f in (row.get("folders") or [])],
            )
            for row in rows
            if row.get("id") is not None
        ]

    async def scan_library(self, library_id: int, force: bool = False) -> None:
        await self._request(
            "POST", "/api/Library/scan",
            params={"libraryId": library_id, "force": str(force).lower()},
        )

    async def scan_series(
        self, library_id: int, series_id: int, force: bool = False
    ) -> None:
        await self._request(
            "POST", "/api/Series/scan",
            json={"libraryId": library_id, "seriesId": series_id, "forceUpdate": force},
        )

    async def find_series_by_folder(self, library_id: int, folder: str) -> int | None:
        """Fork (review KAV-02): Kavita's series id for the series stored in
        `folder` (Kavita's own path to it), via the v2 series filter on the
        folder path. None when Kavita has no such series, more than one, or
        doesn't understand the filter — the caller then falls back."""
        variants = [folder]
        if ":" in folder[:3] or folder.startswith("\\\\"):
            variants.append(folder.replace("/", "\\"))  # Windows-style paths
        for value in variants:
            try:
                resp = await self._request(
                    "POST", "/api/Series/v2",
                    params={"PageNumber": 1, "PageSize": 5},
                    json={
                        # field 24 = folder path, comparison 0 = equal
                        "statements": [{"field": 24, "comparison": 0, "value": value}],
                        "combination": 1, "limitTo": 0,
                    },
                )
                rows = resp.json() or []
            except (KavitaError, ValueError) as exc:
                log.info("Kavita folder lookup unavailable (%s); using title search", exc)
                return None
            ids = {
                int(row["id"]) for row in rows
                if isinstance(row, dict) and row.get("id") is not None
                and int(row.get("libraryId", library_id)) == library_id
            }
            if len(ids) == 1:
                return ids.pop()
            if len(ids) > 1:
                return None
        return None

    async def find_series_id(self, library_id: int, titles: list[str]) -> int | None:
        """Kavita's series id for the first title that matches unambiguously.

        Kavita's search is fuzzy, so results are re-checked against the
        requested title: a near-miss must not send a scan to the wrong series.
        A title matching more than one series in the library is treated as no
        match — scanning the wrong one would leave the new chapters
        undiscovered, while giving up here falls back to a library scan that
        finds them.
        """
        for title in titles:
            if not title.strip():
                continue
            wanted = normalize_title(title)
            if not wanted:
                continue
            try:
                resp = await self._request(
                    "GET", "/api/Search/search",
                    params={"queryString": title, "includeChapterAndFiles": "false"},
                )
                results = (resp.json() or {}).get("series") or []
            except (KavitaError, ValueError):
                return None
            matches: set[int] = set()
            for row in results:
                if int(row.get("libraryId", 0)) != library_id:
                    continue
                names = (
                    row.get("name"), row.get("originalName"),
                    row.get("localizedName"), row.get("sortName"),
                )
                if any(normalize_title(str(n)) == wanted for n in names if n):
                    matches.add(int(row["seriesId"]))
            if len(matches) == 1:
                return matches.pop()
            if len(matches) > 1:
                log.info(
                    "%r matches %d Kavita series in library %d; scanning the "
                    "library instead of guessing", title, len(matches), library_id
                )
                return None
        return None


async def test_connection(base_url: str, api_key: str) -> tuple[str, list[KavitaLibrary]]:
    """Returns (Kavita version, libraries) or raises KavitaError."""
    client = KavitaClient(base_url, api_key)
    try:
        libraries = await client.libraries()
        return client.version, libraries
    finally:
        await client.close()


# ------------------------------------------------------------ library mapping

def _path_parts(path: str) -> list[str]:
    """Case-folded path components, for either separator.

    mangarr and Kavita usually run in different containers, so the same share
    is mounted at different absolute paths — only the trailing components are
    comparable.
    """
    cleaned = path.strip().replace("\\", "/")
    parts = PurePosixPath(cleaned).parts if "/" in cleaned else PureWindowsPath(cleaned).parts
    return [p.lower() for p in parts if p not in ("/", "\\", "")]


def match_library(
    libraries: list[KavitaLibrary], root_path: str
) -> KavitaLibrary | None:
    """Guess which Kavita library holds `root_path`.

    mangarr and Kavita usually mount the same share at different absolute
    paths, so the leading components rarely agree — the library folder's own
    name is the signal. A candidate must share at least its last component
    (``/data/manga`` matches ``/mnt/media/manga``); among candidates that do,
    the one sharing the most trailing components wins, so an exact path always
    beats a same-name folder elsewhere. Users whose paths share nothing can map
    root folders explicitly in Settings.
    """
    root = _path_parts(root_path)
    if not root:
        return None
    best = 0
    winners: dict[int, KavitaLibrary] = {}
    for library in libraries:
        for folder in library.folders:
            shared = _shared_tail(root, _path_parts(folder))
            if shared == 0 or shared < best:
                continue
            if shared > best:
                best, winners = shared, {}
            winners[library.id] = library
    if len(winners) > 1:
        # Fork (review KAV-07): two libraries match equally well — guessing
        # could scan the wrong one; an explicit mapping decides instead
        log.warning(
            "root folder %s matches Kavita libraries %s equally well; map it in "
            "Settings → Kavita", root_path, ", ".join(sorted(lib.name for lib in winners.values())),
        )
        return None
    return next(iter(winners.values()), None)


def _shared_tail(mine: list[str], theirs: list[str]) -> int:
    shared = 0
    for a, b in zip(reversed(mine), reversed(theirs)):
        if a != b:
            break
        shared += 1
    return shared


def library_folder(library: KavitaLibrary, root_path: str) -> str | None:
    """The library folder (Kavita's path) that corresponds to a mangarr root
    folder: the one sharing the longest path tail, or the only folder of a
    library the root was explicitly mapped to."""
    root = _path_parts(root_path)
    best, found = 0, None
    for folder in library.folders:
        shared = _shared_tail(root, _path_parts(folder))
        if shared > best:
            best, found = shared, folder
    if found is None and len(library.folders) == 1:
        found = library.folders[0]
    return found


def parse_path_map(raw: str) -> dict[int, str]:
    """Fork (review KR-05): root folder id → Kavita's path to that folder."""
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("kavita_path_map is not valid JSON; ignoring it")
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[int, str] = {}
    for key, value in data.items():
        try:
            if str(value).strip():
                out[int(key)] = str(value).strip()
        except (TypeError, ValueError):
            continue
    return out


def kavita_series_folder(
    values: dict[str, str], root_folder_id: int | None, root_path: str,
    relative: str, library: KavitaLibrary | None,
) -> str | None:
    """Kavita's path to a series folder: the mapped (or matched) Kavita path
    of its root folder plus the series folder's path below the root. Kavita
    stores paths with forward slashes."""
    mapping = parse_path_map(values.get("kavita_path_map", ""))
    base = mapping.get(root_folder_id) if root_folder_id is not None else None
    if base is None and library is not None:
        base = library_folder(library, root_path)
    if not base:
        return None
    rel = relative.replace("\\", "/").strip("/")
    return base.replace("\\", "/").rstrip("/") + "/" + rel


def parse_library_map(raw: str) -> dict[int, int]:
    """Explicit root-folder-id → Kavita-library-id overrides, stored as JSON.

    Unparseable content maps nothing rather than raising: a corrupted setting
    must degrade to auto-detection, not break every import.
    """
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("kavita_library_map is not valid JSON; ignoring it")
        return {}
    if not isinstance(data, dict):
        return {}
    mapping: dict[int, int] = {}
    for key, value in data.items():
        try:
            library_id = int(value)
        except (TypeError, ValueError):
            continue
        try:
            root_id = int(key)
        except (TypeError, ValueError):
            continue
        if library_id > 0:
            mapping[root_id] = library_id
    return mapping


async def resolve_library_id(
    client: KavitaClient, values: dict[str, str],
    root_folder_id: int | None, root_path: str,
    libraries: list[KavitaLibrary] | None = None,
) -> int | None:
    """The Kavita library for a mangarr root folder: explicit mapping first,
    then a path-based guess. None means "don't scan" — better than scanning an
    unrelated library."""
    mapping = parse_library_map(values.get("kavita_library_map", ""))
    if root_folder_id is not None and root_folder_id in mapping:
        return mapping[root_folder_id]
    if libraries is None:
        libraries = await client.libraries()
    match = match_library(libraries, root_path)
    if match is None:
        log.warning(
            "no Kavita library matches root folder %s; map it in Settings → Kavita",
            root_path,
        )
        return None
    return match.id


def is_configured(values: dict[str, str]) -> bool:
    return (
        values.get("kavita_enabled") == "true"
        and bool(values.get("kavita_url", "").strip())
        and bool(values.get("kavita_api_key", "").strip())
    )


def validate_settings(values: dict[str, str]) -> None:
    """Raises ValueError for Kavita settings that would silently never work."""
    url = values.get("kavita_url", "").strip()
    if url:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("kavita_url must be a valid http:// or https:// URL")
    if values.get("kavita_enabled") == "true":
        if not url:
            raise ValueError("kavita_url is required when the Kavita connection is enabled")
        if not values.get("kavita_api_key", "").strip():
            raise ValueError(
                "kavita_api_key is required when the Kavita connection is enabled"
            )
    mode = values.get("kavita_scan_mode")
    if mode is not None and mode not in ("series", "library"):
        raise ValueError("kavita_scan_mode must be 'series' or 'library'")
    raw_paths = values.get("kavita_path_map", "")
    if raw_paths and raw_paths.strip():
        try:
            paths = json.loads(raw_paths)
        except json.JSONDecodeError as exc:
            raise ValueError("kavita_path_map must be valid JSON") from exc
        if not isinstance(paths, dict):
            raise ValueError("kavita_path_map must be a JSON object")
    raw = values.get("kavita_library_map", "")
    if raw and raw.strip():
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError("kavita_library_map must be valid JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("kavita_library_map must be a JSON object")
