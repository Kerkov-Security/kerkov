"""Curated, source-pinned remediation bundles for review and execution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List

from kerkov.core.automation.profiles import file_digest, read_document
from kerkov.core.compliance.cinc_runtime import snapshot_profile
from kerkov.core.compliance.profile_sources import (
    cache_generation_lock,
    profile_catalog,
)
from kerkov.core.compliance.projects import GitHubProfiles, extract_project
from kerkov.core.compliance.scap_catalog import (
    ScapPreset,
    cached_scap_playbook,
    prepare_scap_playbook,
    review_scap_playbook,
    scap_presets,
)
from kerkov.core.private_files import prepare_private_parent, write_private_json


@dataclass(frozen=True)
class Release:
    name: str
    url: str
    version: str
    commit: str


@dataclass(frozen=True)
class CommunityFix:
    id: str
    profile_id: str
    name: str
    family: str
    publisher: str
    platform: str
    scope: str
    note: str
    release: Release
    role: str = ""
    scap: ScapPreset | None = None

    def summary(self) -> dict[str, str]:
        return {
            "id": self.id,
            "profile_id": self.profile_id,
            "name": self.name,
            "family": self.family,
            "publisher": self.publisher,
            "platform": self.platform,
            "scope": self.scope,
            "note": self.note,
            "url": self.release.url,
            "version": self.release.version,
            "revision": self.release.commit,
        }


_DEVSEC = Release(
    "devsec-hardening",
    "https://github.com/dev-sec/ansible-collection-hardening",
    "11.0.0",
    "c60ead8a091cc41ce6d0cf1cd40fcc95027defce",
)
_DEVSEC_FIXES = (
    (
        "devsec-linux",
        "Linux hardening",
        "Supported Linux distributions",
        "os_hardening",
    ),
    (
        "devsec-ssh",
        "OpenSSH hardening",
        "Supported Linux hosts with OpenSSH",
        "ssh_hardening",
    ),
    (
        "devsec-nginx",
        "NGINX hardening",
        "Supported Linux hosts with NGINX",
        "nginx_hardening",
    ),
)
_STIG_FIXES = (
    (
        "mitre-ubuntu-2204-stig",
        "Ubuntu 22.04",
        "UBUNTU22-STIG",
        "2.9.0",
        "812017d433627c9fe41c493d3f93755bb4b19d52",
        "V2R9",
    ),
    (
        "mitre-ubuntu-2404-stig",
        "Ubuntu 24.04",
        "UBUNTU24-STIG",
        "1.6.0",
        "c3176df55eaf3885e9fcdf283a9cf2ae47066e36",
        "V1R6",
    ),
    (
        "mitre-rhel-8-stig",
        "RHEL 8",
        "RHEL8-STIG",
        "4.4.1",
        "bb966381dc1a0a4e32df699ff8a145b32dcbb46f",
        "V2R8",
    ),
    (
        "mitre-rhel-9-stig",
        "RHEL 9",
        "RHEL9-STIG",
        "2.9.1",
        "d01963d8216a156078a9dbcec7220b60d9eb955a",
        "V2R9",
    ),
)


def _catalog() -> dict[str, CommunityFix]:
    fixes = [
        CommunityFix(
            role,
            profile,
            title,
            "Hardening",
            "DevSec",
            platform,
            "Whole role",
            (
                "On RHEL 9 and 10 family hosts, preview checks for service and auditctl. "
                "Apply installs missing restart helpers from initscripts-service and "
                "audit (9) or audit-rules (10) before hardening."
                if role == "os_hardening"
                else "Review role variables, supported platforms and collection dependencies before running."
            ),
            _DEVSEC,
            "devsec.hardening." + role,
        )
        for profile, title, platform, role in _DEVSEC_FIXES
    ]
    for profile, platform, repository, version, commit, benchmark in _STIG_FIXES:
        note = "Compare the benchmark release with your assessment. Upstream does not guarantee check mode."
        if repository == "RHEL9-STIG":
            note += (
                " Preview checks package availability and USBGuard. Apply installs"
                " missing prerequisites from configured repositories. The role"
                " changes the firewall zone and assumes standard SSH on the host."
                " It disables user namespaces (RHEL-09-213105). Services that use"
                " PrivateUsers=yes, such as irqbalance, may fail to start after"
                " reboot. Confirm console access before applying."
            )
        source = Release(
            repository.lower(),
            f"https://github.com/ansible-lockdown/{repository}",
            version,
            commit,
        )
        fixes.append(
            CommunityFix(
                source.name,
                profile,
                f"{platform} STIG {benchmark}",
                "DISA STIG",
                "Ansible-Lockdown",
                platform,
                "Whole role",
                note,
                source,
                "lockdown_stig",
            )
        )
    for preset in scap_presets():
        # Mapped profiles may use individual target tasks, never the parent playbook as a whole.
        if preset.mapping:
            continue
        release = preset.source()
        fixes.append(
            CommunityFix(
                preset.fix_id,
                preset.id,
                preset.name,
                preset.benchmark.family,
                release["publisher"],
                preset.platform,
                "Whole profile",
                "Published profile-wide playbook. Review applicable rules and collection dependencies before running.",
                Release(
                    "scap-security-guide",
                    release["url"],
                    release["release"],
                    release.get("archive_sha256", ""),
                ),
                scap=preset,
            )
        )
    return {item.id: item for item in fixes}


_FIXES = _catalog()
_CINC_URLS = {item["id"]: item["url"] for item in profile_catalog()}
_REVIEW_BYTES = 32_000


def community_fix_catalog() -> list[dict[str, str]]:
    return [
        {**fix.summary(), "profile_url": _CINC_URLS.get(fix.profile_id, "")}
        for fix in _FIXES.values()
    ]


def _fix(fix_id: object) -> CommunityFix:
    if not isinstance(fix_id, str) or fix_id not in _FIXES:
        raise ValueError("Select a fix from the community library")
    return _FIXES[fix_id]


def _matching_role(fix_id: object, profile_url: object) -> CommunityFix:
    fix = _fix(fix_id)
    if not fix.role or profile_url != _CINC_URLS[fix.profile_id]:
        raise ValueError(
            "Choose a whole-role fix matching the assessed community profile"
        )
    return fix


def _role_tasks(directory: Path, fix: CommunityFix) -> Path:
    root = directory
    if fix.release == _DEVSEC:
        root = root / "collections/ansible_collections/devsec/hardening"
    role = root / "roles" / fix.role.rsplit(".", 1)[-1]
    for ext in (".yml", ".yaml"):
        tasks = role / f"tasks/main{ext}"
        if tasks.is_file():
            return tasks
    raise ValueError("The pinned source does not contain the selected Ansible role")


def _role_playbook(fix: CommunityFix) -> str:
    play = {
        "name": fix.name,
        "hosts": "all",
        "become": True,
        "tasks": [{"ansible.builtin.include_role": {"name": fix.role}}],
    }
    if fix.id == "rhel9-stig":
        # RHEL-09-251020 can move the interface before reloading its permanent
        # service list. Only the pinned role's SSH item needs runtime activation.
        play["module_defaults"] = {
            "ansible.posix.firewalld": {
                "immediate": "{{ (item | default('')) == 'ssh' }}"
            }
        }
    return json.dumps([play], indent=2) + "\n"


def _role_metadata(directory: Path, fix: CommunityFix, digest: str) -> dict[str, str]:
    playbook = directory / f"{fix.id}.yml"
    expected = _role_playbook(fix)
    if not playbook.is_file() or playbook.read_text(encoding="utf-8") != expected:
        raise ValueError("The community playbook does not match the catalog role")
    return {
        **fix.summary(),
        "profile_url": _CINC_URLS[fix.profile_id],
        "role": fix.role,
        "role_tasks": str(_role_tasks(directory, fix)),
        "bundle_root": str(directory),
        "bundle_sha256": digest,
        "playbook": str(playbook),
        "playbook_sha256": file_digest(playbook),
    }


def verify_community_fix(directory: Path, fix: dict[str, Any]) -> None:
    """Recheck the run-local playbook, its complete source tree and catalog identity."""
    role = _matching_role(fix.get("id"), fix.get("profile_url"))
    directory = directory.absolute()
    if directory.resolve() != directory:
        raise ValueError("The community fix directory must not use symlinks")
    # verify_role_collections checks the separately pinned dependency trees.
    dependencies: set[Path | None] = set()
    if role.id in {"rhel9-stig", "os_hardening"} and "wrapper_sha256" in fix:
        wrapper = directory / "remediation.yml"
        if (
            wrapper.is_symlink()
            or not wrapper.is_file()
            or file_digest(wrapper) != fix["wrapper_sha256"]
        ):
            raise ValueError("The reviewed community wrapper changed")
        dependencies.add(wrapper)
    for namespace in ("ansible", "community"):
        root = directory / "collections/ansible_collections" / namespace
        if root.resolve() != root:
            raise ValueError("The community fix directory must not use symlinks")
        dependencies.update(root.rglob("*"))
    digest = snapshot_profile(directory, None, directory.parent, dependencies)
    if digest != fix.get("bundle_sha256") or next(directory.rglob(".git"), None):
        raise ValueError("The reviewed community fixes bundle changed")
    expected = _role_metadata(directory, role, digest)
    if any(fix.get(key) != value for key, value in expected.items()):
        raise ValueError("The reviewed community fix metadata changed")


class CommunityFixStore:
    """Cache reviewed source trees and their single-playbook entry points."""

    def __init__(self, projects_root: Path) -> None:
        self.projects_root = projects_root.expanduser().resolve()
        self.root = self.projects_root / "fixes"

    def _bundle_path(self, release: Release) -> Path:
        path = self.root / f"{release.name}-{release.commit}"
        if path.resolve() != path:
            raise ValueError("Community fixes storage must not use symlinks")
        if os.name != "nt":
            for directory in (self.root, path):
                if directory.exists() and directory.stat().st_uid != os.geteuid():
                    raise ValueError("Community fixes storage must be owned by you")
        return path

    def _entry(
        self, fix: CommunityFix, *, verify: bool = False
    ) -> dict[str, Any] | None:
        if fix.scap:
            path = cached_scap_playbook(self.projects_root, fix.scap, verify=verify)
            return {"id": fix.id, "playbook": str(path)} if path else None

        bundle = self._bundle_path(fix.release)
        receipt = bundle / "ready.json"
        if not receipt.is_file() or receipt.is_symlink():
            return None
        data = read_document(receipt)
        if (
            not isinstance(data, dict)
            or data.get("commit") != fix.release.commit
            or not isinstance(data.get("generation"), str)
            or not re.fullmatch(r"[a-f0-9]{32}", data["generation"])
            or not isinstance(data.get("sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", data["sha256"])
        ):
            raise ValueError(
                "Invalid community fixes receipt. Import the source again."
            )
        path = bundle / data["generation"]
        if path.resolve() != path:
            raise ValueError("Invalid community fixes bundle path.")
        playbook = path / f"{fix.id}.yml"
        if not playbook.is_file() or playbook.is_symlink():
            return None
        if (
            verify
            and snapshot_profile(path, None, path.parent, set()) != data["sha256"]
        ):
            raise ValueError(
                "Community fixes bundle changed. Import the pinned source again."
            )
        if verify and playbook.read_text(encoding="utf-8") != _role_playbook(fix):
            raise ValueError(
                "Community playbook changed. Import the pinned source again."
            )
        return {
            "id": fix.id,
            "playbook": str(playbook),
            "bundle_sha256": data["sha256"],
        }

    def resolve_role(
        self,
        fix_id: object,
        profile_url: object,
        *,
        destination: Path | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, str]:
        """Verify an imported role and optionally snapshot it next to its playbook."""
        fix = _matching_role(fix_id, profile_url)
        bundle = self._bundle_path(fix.release)
        if not bundle.is_dir():
            raise ValueError("Import the pinned community fix before previewing it")
        with cache_generation_lock(bundle):
            entry = self._entry(fix)
            if not entry:
                raise ValueError("Import the pinned community fix before previewing it")
            digest = entry["bundle_sha256"]
            if expected_sha256 is not None and digest != expected_sha256:
                raise ValueError("The community fix changed since preview")
            source = Path(entry["playbook"]).parent
            if destination is None:
                if snapshot_profile(source, None, source.parent, set()) != digest:
                    raise ValueError("The imported community fixes bundle changed")
                return _role_metadata(source, fix, digest)
            destination = destination.absolute()
            if (
                destination.resolve() != destination
                or destination.exists()
                or destination.is_relative_to(self.root)
            ):
                raise ValueError("Community fixes require a new run-local directory")
            with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
                stage = Path(temporary) / "bundle"
                if snapshot_profile(source, stage, source.parent, set()) != digest:
                    raise ValueError("The imported community fixes bundle changed")
                stage.rename(destination)
            return _role_metadata(destination, fix, digest)

    def list(self) -> list[str]:
        available = []
        for fix in _FIXES.values():
            try:
                if self._entry(fix):
                    available.append(fix.id)
            except (OSError, ValueError):
                continue
        return available

    async def import_fix(self, fix_id: object) -> List[str]:
        fix = _fix(fix_id)
        if fix.scap:
            await prepare_scap_playbook(self.projects_root, fix.scap)
        else:
            async with asyncio.timeout(120):
                await self._import_repository(fix)
        return await asyncio.to_thread(self.list)

    async def _import_repository(self, fix: CommunityFix) -> None:
        bundle = self._bundle_path(fix.release)
        prepare_private_parent(self.root, managed_parent=self.root)
        prepare_private_parent(bundle, managed_parent=bundle)
        self._bundle_path(fix.release)
        try:
            with cache_generation_lock(bundle, exclusive=True, blocking=False):
                try:
                    if await asyncio.to_thread(self._entry, fix, verify=True):
                        return
                except ValueError:
                    pass  # Leave the previous generation in place until the new import is complete.
                archive = await GitHubProfiles().download(
                    {
                        "url": fix.release.url,
                        "commit": fix.release.commit,
                    }
                )
                with tempfile.TemporaryDirectory(
                    prefix=".import-", dir=bundle
                ) as directory:
                    stage = Path(directory) / "bundle"
                    build = asyncio.create_task(
                        asyncio.to_thread(self._build, fix, archive, stage)
                    )
                    try:
                        digest = await asyncio.shield(build)
                    except asyncio.CancelledError:
                        await asyncio.gather(build, return_exceptions=True)
                        raise
                    generation = uuid.uuid4().hex
                    destination = bundle / generation
                    stage.rename(destination)
                    try:
                        write_private_json(
                            bundle / "ready.json",
                            {
                                "generation": generation,
                                "commit": fix.release.commit,
                                "sha256": digest,
                            },
                            managed_parent=bundle,
                            prefix=".receipt-",
                        )
                    except OSError:
                        shutil.rmtree(destination, ignore_errors=True)
                        raise
                    for previous in bundle.iterdir():
                        if (
                            previous != destination
                            and not previous.is_symlink()
                            and re.fullmatch(r"[a-f0-9]{32}", previous.name)
                        ):
                            shutil.rmtree(previous, ignore_errors=True)
        except BlockingIOError as exc:
            raise ValueError(
                "This source is being imported. Wait and try again."
            ) from exc

    def _build(self, fix: CommunityFix, archive: bytes, stage: Path) -> str:
        if fix.release == _DEVSEC:
            repository = stage / "collections/ansible_collections/devsec/hardening"
        else:
            repository = stage / "roles" / fix.role
        extract_project(archive, repository)
        for item in _FIXES.values():
            if item.release != fix.release:
                continue
            _role_tasks(stage, item)
            (stage / f"{item.id}.yml").write_text(
                _role_playbook(item), encoding="utf-8"
            )
        return snapshot_profile(stage, None, stage.parent, set())

    def review(self, fix_id: object) -> dict[str, Any]:
        fix = _fix(fix_id)
        bundle = self._bundle_path(fix.release)
        with (
            cache_generation_lock(bundle)
            if not fix.scap and bundle.is_dir()
            else nullcontext()
        ):
            return self._read_review(fix)

    def _read_review(self, fix: CommunityFix) -> dict[str, Any]:
        entry = self._entry(fix, verify=not fix.scap)
        if not entry:
            raise ValueError("Import the source before reviewing the playbook.")
        path = Path(entry["playbook"])
        if fix.scap:
            raw, source = review_scap_playbook(self.projects_root, path, fix.scap)
            entry.update(source)
            sha256 = hashlib.sha256(raw).hexdigest()
        else:
            with path.open("rb") as handle:
                raw = handle.read(_REVIEW_BYTES + 1)
            sha256 = file_digest(path)
        role_files = {}
        if fix.role:
            main = _role_tasks(path.parent, fix)
            role_files["role_tasks"] = str(main)
            with main.open("rb") as handle:
                role_files["role_preview"] = handle.read(_REVIEW_BYTES).decode(
                    "utf-8", errors="replace"
                )
        return {
            **fix.summary(),
            **entry,
            **role_files,
            "playbook_sha256": sha256,
            "preview": raw[:_REVIEW_BYTES].decode("utf-8", errors="replace"),
            "preview_truncated": len(raw) > _REVIEW_BYTES,
        }
