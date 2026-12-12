"""Search a connection-local copy of Vulhub's public lab index."""

from __future__ import annotations

import asyncio
import re
import tomllib
from dataclasses import dataclass
from time import monotonic

import httpx

INDEX_URL = "https://raw.githubusercontent.com/vulhub/vulhub/master/environments.toml"
MAX_BYTES = 1024 * 1024
PAGE_SIZE = 12
CACHE_SECONDS = 900
LAB_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")


class CatalogError(ValueError):
    """Invalid catalog request or unrecognized metadata."""


@dataclass(frozen=True)
class Lab:
    path: str
    name: str
    app: str
    cve: list[str]
    tags: list[str]


@dataclass(frozen=True)
class Results:
    entries: list[Lab]
    page: int
    total: int
    has_next: bool


async def _fetch() -> bytes:
    data = bytearray()
    async with (
        asyncio.timeout(12),
        httpx.AsyncClient(follow_redirects=False, timeout=8) as client,
    ):
        async with client.stream("GET", INDEX_URL) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_BYTES:
                    raise CatalogError("Vulhub index exceeds the size limit.")
                data.extend(chunk)
    return bytes(data)


def _text(value: object, limit: int) -> str:
    if isinstance(value, str) and len(value) <= limit and value.isprintable():
        return value.strip()
    return ""


def _labels(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [label for item in value[:16] if (label := _text(item, 64))]


def _parse(data: bytes) -> list[Lab]:
    try:
        rows = tomllib.loads(data.decode("utf-8")).get("environment")
    except (ValueError, RecursionError):
        raise CatalogError("Invalid Vulhub index.") from None
    labs: dict[str, Lab] = {}
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            path = row.get("path")
            # The inventory stores the identity as a single 64-character tag.
            if (
                not isinstance(path, str)
                or len(path) > 57
                or not LAB_PATH.fullmatch(path)
                or path in labs
            ):
                continue
            name = _text(row.get("name"), 256)
            if not name:
                continue
            app = _text(row.get("app"), 64) or path.split("/")[0]
            cve = _labels(row.get("cve"))
            labs[path] = Lab(path, name, app, cve, _labels(row.get("tags")))
    if not labs:
        raise CatalogError("No recognized labs in the Vulhub index.")
    return list(labs.values())


class Catalog:
    def __init__(self) -> None:
        self._labs: list[Lab] = []
        self._expires = 0.0

    async def search(self, query: str = "", page: int = 1) -> Results:
        if type(query) is not str or len(query) > 100 or not query.isprintable():
            raise CatalogError("Invalid search text.")
        if type(page) is not int or not 1 <= page <= 1000:
            raise CatalogError("Invalid page.")
        if not self._labs or monotonic() >= self._expires:
            self._labs = await asyncio.to_thread(_parse, await _fetch())
            self._expires = monotonic() + CACHE_SECONDS

        term = query.strip().casefold()
        matches = [
            lab
            for lab in self._labs
            if not term
            or any(
                term in field.casefold()
                for field in (lab.name, lab.app, *lab.cve, *lab.tags)
            )
        ]
        end = page * PAGE_SIZE
        return Results(
            matches[end - PAGE_SIZE : end], page, len(matches), end < len(matches)
        )
