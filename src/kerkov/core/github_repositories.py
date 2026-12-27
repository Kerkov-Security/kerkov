"""Bounded, pinned downloads from public GitHub repositories."""

from __future__ import annotations

import json
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlsplit

import httpx

from kerkov.core.compliance.profile_sources import COMMIT_PATTERN, ProfileSource

_ARCHIVE_HOSTS = frozenset({"api.github.com", "codeload.github.com"})
_MAX_METADATA_BYTES = 4 * 1024 * 1024


class GitHubNotFound(ValueError):
    pass


class GitHubRepositories:
    """Resolve a ref to a commit, then download exactly that commit."""

    not_found = "Public repository or ref was not found"

    def __init__(self, client_factory: Callable[[], httpx.AsyncClient] | None = None):
        self.client_factory = client_factory or (
            lambda: httpx.AsyncClient(
                timeout=30,
                follow_redirects=False,
                trust_env=False,
                headers={"User-Agent": "Kerkov"},
            )
        )

    async def _read(
        self, client: httpx.AsyncClient, url: str, limit: int
    ) -> tuple[httpx.Response, bytes]:
        async with client.stream("GET", url) as response:
            if response.is_redirect:
                return response, b""
            if response.status_code != 200:
                if response.status_code == 404:
                    raise GitHubNotFound(self.not_found)
                if response.status_code in {403, 429}:
                    raise ValueError(
                        "GitHub refused the request or its public API rate limit was reached; retry later"
                    )
                raise ValueError(f"GitHub returned HTTP {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > limit:
                    raise ValueError(
                        "Upstream response exceeds the project download limit"
                    )
                body.extend(chunk)
            return response, bytes(body)

    async def _json(self, client: httpx.AsyncClient, url: str) -> dict[str, Any]:
        response, raw = await self._read(client, url, _MAX_METADATA_BYTES)
        if response.is_redirect:
            raise ValueError("Use the repository's current canonical GitHub URL")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Invalid GitHub repository response")
        return value

    async def _ref_commit(
        self, client: httpx.AsyncClient, source: ProfileSource, ref: str
    ) -> str:
        commits = source.api + "/commits/"
        # A bare name also accepts fork-network commit SHAs, so resolve a named ref.
        try:
            revision = await self._json(
                client, commits + quote(f"refs/heads/{ref}", safe="")
            )
        except GitHubNotFound:
            if source.ref is None:
                raise
            revision = await self._json(
                client, commits + quote(f"refs/tags/{ref}", safe="")
            )
        commit = revision.get("sha")
        if not isinstance(commit, str) or not COMMIT_PATTERN.fullmatch(commit):
            raise ValueError("Repository has no usable revision")
        return commit

    async def _reachable(
        self, client: httpx.AsyncClient, source: ProfileSource, tip: str, commit: str
    ) -> bool:
        try:
            comparison = await self._json(
                client, f"{source.api}/compare/{tip}...{commit}?per_page=1&page=2"
            )
        except GitHubNotFound:
            return False
        return comparison.get("status") in ("identical", "behind")

    async def _default_branch(
        self, client: httpx.AsyncClient, source: ProfileSource
    ) -> str:
        ref = (await self._json(client, source.api)).get("default_branch")
        if not isinstance(ref, str) or not 1 <= len(ref) <= 255:
            raise ValueError("Repository has no usable default branch")
        return ref

    async def resolve(self, source: ProfileSource) -> str:
        """The commit `source.ref` names now; no ref means the default branch.

        A full commit must be on the default branch: GitHub also serves commits
        that exist only in someone's fork.
        """
        try:
            async with self.client_factory() as client:
                pinned = source.ref and COMMIT_PATTERN.fullmatch(source.ref)
                if source.ref and not pinned:
                    return await self._ref_commit(client, source, source.ref)
                branch = await self._default_branch(client, source)
                tip = await self._ref_commit(client, source, branch)
                if not pinned or source.ref == tip:
                    return tip
                assert source.ref is not None
                if not await self._reachable(client, source, tip, source.ref):
                    raise ValueError(
                        f"Commit {source.ref} is not on the default branch {branch}"
                    )
                return source.ref
        except httpx.HTTPError as exc:
            raise ValueError(
                "Could not reach GitHub; check connectivity and retry"
            ) from exc

    async def download_commit(
        self, source: ProfileSource, commit: str, limit: int
    ) -> bytes:
        """The repository's tar.gz at `commit`, refusing more than `limit` bytes."""
        url = source.api + "/tarball/" + commit
        try:
            async with self.client_factory() as client:
                for _ in range(4):
                    parsed = urlsplit(url)
                    if (
                        parsed.scheme != "https"
                        or parsed.netloc.lower() not in _ARCHIVE_HOSTS
                    ):
                        raise ValueError("Unexpected GitHub archive redirect")
                    response, raw = await self._read(client, url, limit)
                    if not response.is_redirect:
                        return raw
                    url = urljoin(url, response.headers.get("location", ""))
            raise ValueError("Too many GitHub archive redirects")
        except httpx.HTTPError as exc:
            raise ValueError(
                "Project download failed; check connectivity and retry"
            ) from exc
