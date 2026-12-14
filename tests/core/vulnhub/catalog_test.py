"""Small synthetic HTML fixtures for the public catalog."""

import asyncio

import httpx
import pytest

from kerkov.core.vulnhub import catalog

PATH = "/entry/test-lab,123/"
LIST = """
<div class="card-details">
 <div class="card-title"><a href="/entry/test-lab,123/">Test &amp; Lab</a></div>
 <div class="card-date">1 May 2020</div><div class="card-author">Ada</div>
</div>
<div class="card-details"><div class="card-title">
 <a href="//outside.example/">Unexpected link</a>
</div></div>
<a class="next-page-link" href="?page=3">Next</a>
"""
DETAIL = """
<div id="release"><ul><li><b>Name</b>: Test &amp; Lab</li></ul></div>
<div id="vm"><li><b>Operating System</b>: Linux</li><li><b>Format</b>: OVA</li></div>
<div id="networking"><li><b>DHCP service</b>: Enabled</li></div>
<div id="fileinfo">
 <ul><li><b>Filename</b>: test.ova</li><li>File size: 1 GB</li><li>MD5: abc</li></ul>
 <ul><li>Filename: test.zip</li><li>SHA1: def</li><li>Hint: spoiler</li></ul>
</div>
<div id="description"><li>Filename: spoiler</li></div>
"""


@pytest.fixture
def respond(monkeypatch):
    original = httpx.AsyncClient

    def install(response):
        requests = []

        def send(request):
            requests.append(request)
            return response

        transport = httpx.MockTransport(send)
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: original(transport=transport, **kw)
        )
        return requests

    return install


def test_search_encodes_query_and_ignores_untrusted_links(respond):
    requests = respond(httpx.Response(200, text=LIST))
    result = asyncio.run(catalog.search("a & b", 2))
    assert result == catalog.Results(
        [catalog.Listing(PATH, "Test & Lab", "Ada", "1 May 2020")], True
    )
    assert len(requests) == 1
    assert requests[0].headers["User-Agent"] == "kerkov/0.1"
    assert str(requests[0].url) == "https://www.vulnhub.com/?page=2&q=a+%26+b"


def test_details_keeps_files_separate_and_excludes_spoilers(respond):
    requests = respond(httpx.Response(200, text=DETAIL))
    machine = asyncio.run(catalog.details(PATH))
    assert str(requests[0].url) == catalog.ORIGIN + PATH
    assert machine == catalog.Machine(
        PATH,
        "Test & Lab",
        "Linux",
        "OVA",
        "Enabled",
        [
            {"Filename": "test.ova", "File size": "1 GB", "MD5": "abc"},
            {"Filename": "test.zip", "SHA1": "def"},
        ],
    )


def test_empty_results_are_distinct_from_unrecognized_pages(respond):
    respond(httpx.Response(200, text="<h2>Search Result: x (0 results)</h2>"))
    assert asyncio.run(catalog.search("x")) == catalog.Results([], False)
    respond(httpx.Response(200, text="unknown layout"))
    with pytest.raises(catalog.CatalogError):
        asyncio.run(catalog.search())
    with pytest.raises(catalog.CatalogError):
        asyncio.run(catalog.details(PATH))


def test_rejects_invalid_inputs_before_network(respond):
    requests = respond(httpx.Response(200))
    for path in ("//other.example/", "/entry/../other,1/", PATH + "?q=1", None):
        with pytest.raises(catalog.CatalogError):
            asyncio.run(catalog.details(path))
    for query, page in [("x" * 101, 1), ("", True), ("", 0), ("x\n", 1)]:
        with pytest.raises(catalog.CatalogError):
            asyncio.run(catalog.search(query, page))
    assert not requests


def test_rejects_redirects_and_oversized_pages(respond):
    requests = respond(
        httpx.Response(302, headers={"Location": "https://other.example"})
    )
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(catalog.details(PATH))
    assert len(requests) == 1
    respond(httpx.Response(200, content=b"x" * (1024 * 1024 + 1)))
    with pytest.raises(catalog.CatalogError):
        asyncio.run(catalog.search())
