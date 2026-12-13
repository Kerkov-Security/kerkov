"""Read public VulnHub listings and a small, spoiler-free subset of release fields."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup, Tag

ORIGIN = "https://www.vulnhub.com"
ENTRY = re.compile(r"/entry/[a-zA-Z0-9_-]{1,180},[1-9][0-9]{0,8}/")
MAX_BYTES = 1024 * 1024


class CatalogError(ValueError):
    """A request or response that cannot be used as VulnHub metadata."""


@dataclass(frozen=True)
class Listing:
    path: str
    name: str
    author: str
    released: str


@dataclass(frozen=True)
class Results:
    entries: list[Listing]
    has_next: bool


@dataclass(frozen=True)
class Machine:
    path: str
    name: str
    os: str
    format: str
    dhcp: str
    files: list[dict[str, str]]


async def _fetch(path: str, params: dict[str, str]) -> bytes:
    data = bytearray()
    async with (
        asyncio.timeout(12),
        httpx.AsyncClient(
            follow_redirects=False, timeout=8, headers={"User-Agent": "kerkov/0.1"}
        ) as client,
    ):
        async with client.stream("GET", ORIGIN + path, params=params) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_BYTES:
                    raise CatalogError("VulnHub page exceeds the size limit.")
                data.extend(chunk)
    return bytes(data)


def _text(node: Tag | None) -> str:
    return " ".join(node.stripped_strings)[:256] if node else ""


def _results(data: bytes) -> Results:
    soup = BeautifulSoup(data, "lxml")
    entries = []
    for card in soup.select(".card-details", limit=48):
        link = card.select_one(".card-title a[href]")
        if link is None:
            continue
        path = str(link["href"])
        if ENTRY.fullmatch(path) and (name := _text(link)):
            entries.append(
                Listing(
                    path,
                    name,
                    _text(card.select_one(".card-author")),
                    _text(card.select_one(".card-date")),
                )
            )
    if not entries and not any(
        _text(title).endswith("(0 results)") for title in soup.select("h2")
    ):
        raise CatalogError("Unrecognized VulnHub listing.")
    return Results(entries, soup.select_one(".next-page-link[href]") is not None)


def _fields(panel: Tag | None, allowed: set[str]) -> dict[str, str]:
    fields = {}
    if panel:
        for item in panel.select("li", limit=32):
            key, _, value = _text(item).partition(":")
            if key.strip() in allowed and value.strip():
                fields[key.strip()] = value.strip()
    return fields


def _machine(path: str, data: bytes) -> Machine:
    soup = BeautifulSoup(data, "lxml")
    name = _fields(soup.select_one("#release"), {"Name"}).get("Name")
    if not name:
        raise CatalogError("Unrecognized VulnHub release.")
    vm = _fields(soup.select_one("#vm"), {"Operating System", "Format"})
    network = _fields(soup.select_one("#networking"), {"DHCP service"})
    files = []
    for group in soup.select("#fileinfo ul", limit=16):
        info = _fields(group, {"Filename", "File size", "MD5", "SHA1", "SHA256"})
        if info:
            files.append(info)
    return Machine(
        path,
        name,
        vm.get("Operating System", ""),
        vm.get("Format", ""),
        network.get("DHCP service", ""),
        files,
    )


async def search(query: str = "", page: int = 1) -> Results:
    if not isinstance(query, str) or len(query) > 100 or not query.isprintable():
        raise CatalogError("Invalid search text.")
    if type(page) is not int or not 1 <= page <= 1000:
        raise CatalogError("Invalid page.")
    params = {"page": str(page)} if page > 1 else {}
    if query.strip():
        params["q"] = query.strip()
    return await asyncio.to_thread(_results, await _fetch("/", params))


async def details(path: str) -> Machine:
    if not isinstance(path, str) or not ENTRY.fullmatch(path):
        raise CatalogError("Invalid entry path.")
    return await asyncio.to_thread(_machine, path, await _fetch(path, {}))
