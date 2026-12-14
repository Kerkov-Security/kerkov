"""Read only public Vulhub index fields, with local search and pagination."""

import asyncio
from dataclasses import asdict
from unittest.mock import AsyncMock

import httpx
import pytest

from kerkov.core.vulhub import catalog

INDEX = b"""
[[environment]]
name = "Demo Portal"
path = "demo.js/test"
app = "Example"
cve = ["CVE-2025-12345"]
tags = ["Webserver", "CMS"]
dockerfile = { extra = "ignored" }

[[environment]]
name = "Other"
path = "lab/other"
"""


@pytest.fixture
def respond(monkeypatch):
    client = httpx.AsyncClient

    def install(response):
        requests = []

        def send(request):
            requests.append(request)
            return response

        transport = httpx.MockTransport(send)
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw)
        )
        return requests

    return install


def test_only_the_index_is_requested_and_searches_stay_local(respond):
    requests = respond(httpx.Response(200, content=INDEX))
    browser = catalog.Catalog()
    results = asyncio.run(browser.search())
    assert asdict(results.entries[0]) == {
        "path": "demo.js/test",
        "name": "Demo Portal",
        "app": "Example",
        "cve": ["CVE-2025-12345"],
        "tags": ["Webserver", "CMS"],
    }
    assert results.entries[1] == catalog.Lab("lab/other", "Other", "lab", [], [])
    for term in ("PORTAL", " example ", "cve-2025-12345", "webserver"):
        assert asyncio.run(browser.search(term)) == catalog.Results(
            results.entries[:1], 1, 1, False
        )
    assert asyncio.run(browser.search("ignored")) == catalog.Results([], 1, 0, False)
    assert requests[0].headers["User-Agent"] == "kerkov/0.1"
    assert [(request.method, str(request.url)) for request in requests] == [
        (
            "GET",
            "https://raw.githubusercontent.com/vulhub/vulhub/master/environments.toml",
        )
    ]


def test_every_word_must_match_the_same_lab_across_metadata_fields(respond):
    respond(httpx.Response(200, content=INDEX))
    browser = catalog.Catalog()
    for query in ("example CMS", "  cve-2025   portaL  ", "demo.js/test", "test cms"):
        result = asyncio.run(browser.search(query))
        assert [lab.name for lab in result.entries] == ["Demo Portal"]
    assert asyncio.run(browser.search("portal other")).total == 0
    assert asyncio.run(browser.search("   ")).total == 2


def test_cached_pages_refresh_per_connection(monkeypatch):
    data = "".join(
        f'[[environment]]\nname="Lab {n}"\npath="demo/{n}"\n' for n in range(13)
    ).encode()
    fetch = AsyncMock(side_effect=[data, INDEX, INDEX])
    monkeypatch.setattr(catalog, "_fetch", fetch)
    now = 10
    monkeypatch.setattr(catalog, "monotonic", lambda: now)
    browser = catalog.Catalog()
    first = asyncio.run(browser.search())
    assert first.page == 1 and first.has_next and len(first.entries) == 12
    second = asyncio.run(browser.search(page=2))
    assert second == catalog.Results(
        [catalog.Lab("demo/12", "Lab 12", "demo", [], [])], 2, 13, False
    )
    fetch.assert_awaited_once()
    assert asyncio.run(catalog.Catalog().search()).total == 2
    now += catalog.CACHE_SECONDS
    assert asyncio.run(browser.search()).total == 2
    assert fetch.await_count == 3


@pytest.mark.parametrize(
    "failure", [httpx.ReadTimeout("offline"), TimeoutError(), b"bad"]
)
def test_failed_refresh_keeps_cached_results_until_retry(monkeypatch, failure):
    updated = INDEX.replace(b"Demo Portal", b"Updated Portal")
    fetch = AsyncMock(side_effect=[INDEX, failure, updated])
    monkeypatch.setattr(catalog, "_fetch", fetch)
    now = 0
    monkeypatch.setattr(catalog, "monotonic", lambda: now)
    browser = catalog.Catalog()
    initial = asyncio.run(browser.search("portal"))
    now += catalog.CACHE_SECONDS
    assert asyncio.run(browser.search("portal")) == initial
    now += catalog.RETRY_SECONDS - 1
    assert asyncio.run(browser.search("other")).total == 1
    assert fetch.await_count == 2
    now += 1
    assert asyncio.run(browser.search("updated")).total == 1
    assert fetch.await_count == 3


def test_unsafe_paths_duplicate_labs_and_invalid_fields_are_excluded(respond):
    extra = b"""
[[environment]]
path = "demo.js/test"
name = "Duplicate"

[[environment]]
path = "web/ok"
name = "Test"
tags = [2, "hidden\\ncontrol", "CMS"]
cve = "wrong type"
"""
    for path in (
        "../other",
        "/abs/path",
        "lab/?query",
        "lab/dir/sub",
        "app/" + "a" * 54,
    ):
        extra += f'[[environment]]\npath="{path}"\nname="Invalid"\n'.encode()
    respond(httpx.Response(200, content=INDEX + extra))
    labs = asyncio.run(catalog.Catalog().search()).entries
    assert [lab.name for lab in labs] == ["Demo Portal", "Other", "Test"]
    assert labs[-1].tags == ["CMS"] and labs[-1].cve == []


def test_invalid_inputs_are_rejected_before_network(respond):
    requests = respond(httpx.Response(200))
    for term, page in [
        (None, 1),
        ("x" * 101, 1),
        ("a\nb", 1),
        ("", 0),
        ("", True),
        ("", 1001),
    ]:
        with pytest.raises(catalog.CatalogError):
            asyncio.run(catalog.Catalog().search(term, page))
    assert not requests


def test_malformed_index_is_not_cached_and_can_be_retried(monkeypatch):
    fetch = AsyncMock(side_effect=[b"not toml", b"\xff", b"environment = []", INDEX])
    monkeypatch.setattr(catalog, "_fetch", fetch)
    browser = catalog.Catalog()
    for _ in range(3):
        with pytest.raises(catalog.CatalogError):
            asyncio.run(browser.search())
    assert asyncio.run(browser.search()).total == 2


def test_redirects_and_oversized_responses_are_rejected(respond):
    requests = respond(httpx.Response(302, headers={"Location": "https://example.org"}))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(catalog.Catalog().search())
    assert len(requests) == 1
    respond(httpx.Response(200, content=b"x" * (1024 * 1024 + 1)))
    with pytest.raises(catalog.CatalogError, match="size limit"):
        asyncio.run(catalog.Catalog().search())
