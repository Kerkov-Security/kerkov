"""Shared limits for public lab catalog metadata."""

import asyncio

import httpx

MAX_BYTES = 1024 * 1024


class CatalogError(ValueError):
    """A catalog request or response error safe to show to the operator."""


async def fetch_catalog(url: str, params: dict[str, str] | None = None) -> bytes:
    data = bytearray()
    async with (
        asyncio.timeout(12),
        httpx.AsyncClient(
            follow_redirects=False, timeout=8, headers={"User-Agent": "kerkov/0.1"}
        ) as client,
    ):
        async with client.stream("GET", url, params=params) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_BYTES:
                    raise CatalogError("Catalog response exceeds the size limit.")
                data.extend(chunk)
    return bytes(data)
