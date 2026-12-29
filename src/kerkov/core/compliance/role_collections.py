"""Pin the collections needed by curated whole-role remediation playbooks."""

from __future__ import annotations

import os
import tarfile
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from kerkov.core.compliance.cinc_runtime import snapshot_profile
from kerkov.core.compliance.profile_sources import ProfileSource
from kerkov.core.compliance.projects import _disk, extract_project
from kerkov.core.github_repositories import GitHubRepositories
from kerkov.core.private_files import prepare_private_parent

_MAX_ARCHIVE = 8 * 1024 * 1024


@dataclass(frozen=True)
class Collection:
    name: str
    version: str
    commit: str
    sha256: str

    def path(self, root: Path) -> Path:
        return root.joinpath(*self.name.split("."))


_POSIX = Collection(
    "ansible.posix",
    "2.2.2",
    "e98d9a0756458be1ac710988498000973889075c",
    "9379fee7ec84635bb1f69b27041f39369cb6849a164b987fbc3aa5cd551ac781",
)
_GENERAL = Collection(
    "community.general",
    "13.4.0",
    "049524674b13ad9782849c427266935c8ec61954",
    "c0c272110052ebad36e612f18d419e524f89a7e14ee008262691257563bdf6f8",
)
_CRYPTO = Collection(
    "community.crypto",
    "3.0.4",
    "520e7c62785c08e291837b38f21a17aa6f65d12d",
    "ba80900e03eeffa26abb3d3b64c0b59a5ed7eb32a3ca948029a06cbc4475f50b",
)
# The pinned RHEL 8 role caps both collections for its platform Python.
_RHEL8_GENERAL = Collection(
    "community.general",
    "11.4.0",
    "49e620cb6aef7d37d1341f7a8d5f367c8be7f373",
    "608247c4742b1a78dd269fde624d43aa402217ae7974033e3c891243b3e32ad3",
)
_RHEL8_CRYPTO = Collection(
    "community.crypto",
    "2.26.5",
    "0148434e3621db9eb48be00eb01bc8170236a206",
    "22fe296073147844def78317fbbe031b1eac2409c8fc89c6c4e3b79daf195f07",
)
_COLLECTIONS = {
    "os_hardening": (_POSIX, _GENERAL),
    "ssh_hardening": (_GENERAL, _CRYPTO),
    "nginx_hardening": (_CRYPTO,),
    "ubuntu22-stig": (_POSIX, _GENERAL),
    "ubuntu24-stig": (_POSIX, _GENERAL),
    "rhel8-stig": (_POSIX, _RHEL8_GENERAL, _RHEL8_CRYPTO),
    "rhel9-stig": (_POSIX, _GENERAL),
}


def _sources(fix_id: str) -> tuple[Collection, ...]:
    if fix_id not in _COLLECTIONS:
        raise ValueError("No pinned collections for this community role")
    return _COLLECTIONS[fix_id]


def _verify(path: Path, source: Collection) -> None:
    if (
        path.resolve() != path
        or snapshot_profile(path, None, path.parent, set()) != source.sha256
        or next(path.rglob(".git"), None)
    ):
        raise ValueError(f"The pinned Ansible collection {source.name} changed")


def _stage(root: Path, source: Collection, cache: Path, data: bytes | None) -> bool:
    if cache.resolve() != cache:
        raise ValueError("The Ansible collection cache must not use symlinks")
    if data is None:
        if not cache.is_file():
            return False
        with cache.open("rb") as handle:
            data = handle.read(_MAX_ARCHIVE + 1)
        if len(data) > _MAX_ARCHIVE:
            return False
        cached = True
    else:
        cached = False
    path = source.path(root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
        stage = Path(temporary) / "collection"
        try:
            # Test fixtures in upstream archives contain links. Only stage runtime files.
            extract_project(
                data,
                stage,
                include=lambda parts: parts[:1] == ("plugins",)
                or parts == ("meta", "runtime.yml"),
            )
            _verify(stage, source)
        except (EOFError, OSError, tarfile.TarError, ValueError, zlib.error) as exc:
            if cached:
                return False
            raise ValueError(
                f"Could not verify the pinned Ansible collection {source.name}"
            ) from exc
        stage.rename(path)
    if not cached:
        prepare_private_parent(cache.parent, managed_parent=cache.parent)
        if os.name != "nt" and cache.parent.stat().st_uid != os.geteuid():
            raise ValueError("The Ansible collection cache must be owned by you")
        with tempfile.TemporaryDirectory(dir=cache.parent) as directory:
            archive = Path(directory) / cache.name
            archive.write_bytes(data)
            archive.replace(cache)
    return True


def _collection_root(directory: Path) -> Path:
    root = directory.absolute() / "community/collections/ansible_collections"
    if root.resolve() != root:
        raise ValueError("The Ansible collection directory must not use symlinks")
    return root


async def prepare_role_collections(
    projects_root: Path, directory: Path, fix_id: str
) -> dict[str, str]:
    """Stage verified plugins beside the role without modifying installed Ansible."""
    sources = _sources(fix_id)
    root = _collection_root(directory)
    cache = projects_root.expanduser().resolve() / "fixes/collections"
    for namespace in ("ansible", "community"):
        if (root / namespace).exists() or (root / namespace).is_symlink():
            raise ValueError("Unexpected collection namespace in the community role")
    for source in sources:
        archive = cache / f"{source.sha256}.tar.gz"
        if await _disk(_stage, root, source, archive, None):
            continue
        repository = ProfileSource.parse(
            f"https://github.com/ansible-collections/{source.name}"
        )
        data = await GitHubRepositories().download_commit(
            repository, source.commit, _MAX_ARCHIVE
        )
        await _disk(_stage, root, source, archive, data)
    return {s.name: f"{s.version} ({s.sha256})" for s in sources}


def verify_role_collections(directory: Path, fix_id: str) -> None:
    """Recheck every runtime file and reject unexpected collection providers."""
    sources = _sources(fix_id)
    root = _collection_root(directory)
    expected = {s.path(root) for s in sources}
    for namespace in ("ansible", "community"):
        parent = root / namespace
        if parent.is_symlink() or (
            parent.exists()
            and (not parent.is_dir() or set(parent.iterdir()) - expected)
        ):
            raise ValueError("Unexpected files in the reviewed Ansible collections")
    for source in sources:
        _verify(source.path(root), source)
