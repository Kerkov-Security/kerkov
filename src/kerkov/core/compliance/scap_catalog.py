"""SCAP catalog choices, resolved releases and immutable saved benchmarks."""

from __future__ import annotations

import asyncio
import hashlib
import re
import tempfile
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import aiofiles
import httpx

from kerkov.core.compliance.openscap import ScapProfileUnavailable, datastream_bytes
from kerkov.core.compliance.reports import MAX_REPORT_BYTES
from kerkov.core.compliance.scap_fixes import validated_scap_play
from kerkov.core.compliance.scap_mappings import (
    ControlMapping,
    bind_mapping,
    mapped_datastream,
)
from kerkov.core.compliance.scap_packages import (
    MAX_PACKAGE_BYTES,
    SCAP_PACKAGES,
    ScapPackage,
    extract_scap_package,
)
from kerkov.core.compliance.scap_releases import (
    RELEASES,
    ScapRelease,
    bind_release,
    cache_lock,
    current_release,
    open_release,
    release_cache,
)
from kerkov.core.private_files import prepare_private_parent

_RELEASE = "0.1.82"
_RELEASE_NAME = f"scap-security-guide-{_RELEASE}"
_RELEASE_URL = f"{RELEASES}/tag/v{_RELEASE}"
_ARCHIVE_URL = f"{RELEASES}/download/v{_RELEASE}/{_RELEASE_NAME}.zip"
_ARCHIVE_SHA256 = "765e84bdce7f9055f9b9c2dd0ee2b713d4255f8eec94eac6d35ea4973c28919c"
_MAX_ARCHIVE_BYTES = 190 * 1024 * 1024


@dataclass(frozen=True)
class ScapBenchmark:
    profile: str
    goal: str
    family: str
    title: str


_PCI = ScapBenchmark("pci-dss", "pci", "PCI DSS", "PCI DSS v4.0.1")
_CIS = ScapBenchmark("cis_server_l1", "cis", "CIS", "CIS Level 1 Server")
_DEB_CIS = ScapBenchmark("cis_level1_server", "cis", "CIS", "CIS Level 1 Server")
_NIST = ScapBenchmark("cui", "nist", "NIST SP 800-171", "NIST SP 800-171 Rev. 3")
_HIPAA = ScapBenchmark("hipaa", "hipaa", "HIPAA", "HIPAA Security Rule")
_CIS_L2 = ScapBenchmark("cis", "cis_l2", "CIS", "CIS Level 2 Server")
_DEB_CIS_L2 = replace(_CIS_L2, profile="cis_level2_server")
_BSI = ScapBenchmark("bsi", "bsi", "BSI", "BSI SYS.1.1 and SYS.1.3")
_E8 = ScapBenchmark("e8", "e8", "Essential Eight", "ACSC Essential Eight")
_ANSSI = ScapBenchmark(
    "anssi_bp28_intermediary", "anssi", "ANSSI", "ANSSI BP-028 Intermediary"
)
_IEC = ScapBenchmark("iec_62443_sl2", "iec", "IEC 62443", "IEC 62443-4-2 SL2")
_SERVER = (_CIS_L2, _HIPAA, _NIST, _BSI, _E8, _ANSSI)
_STIG = ScapBenchmark("stig", "stig", "DISA STIG", "DISA STIG")
_DERIVED_STIG = ScapBenchmark("stig", "stig", "STIG-aligned", "STIG-aligned")
_MAPPED_STIG = ScapBenchmark(
    "stig_mapped", "stig", "STIG mapped (partial)", "STIG mapped (partial)"
)
_MAPPED_PCI = ScapBenchmark(
    "pci_dss_mapped", "pci", "PCI DSS", "PCI DSS mapped (partial)"
)

_Distribution = Literal["rhel", "ubuntu", "debian", "almalinux", "rocky"]
_DISTRIBUTIONS: dict[_Distribution, str] = {
    "rhel": "RedHat",
    "ubuntu": "Ubuntu",
    "debian": "Debian",
    "almalinux": "AlmaLinux",
    "rocky": "Rocky",
}


@dataclass(frozen=True)
class ScapPreset:
    major: int
    sha256: str
    benchmark: ScapBenchmark = _PCI
    os_id: _Distribution = "rhel"
    package: ScapPackage | None = None
    mapping: ControlMapping | None = None
    latest: bool = False
    upstream: ScapRelease | None = None
    upstream_playbook_sha256: str = ""

    @property
    def release(self) -> str:
        return f"{self.major}.04" if self.os_id == "ubuntu" else str(self.major)

    @property
    def product(self) -> str:
        # Rocky ships both rlN and rhelN. Only the former targets Rocky Linux.
        prefix = "rl" if self.os_id == "rocky" else self.os_id
        return prefix + self.release.replace(".", "")

    @property
    def platform(self) -> str:
        if self.os_id == "ubuntu":
            return f"Ubuntu {self.release} LTS"
        if self.os_id == "rocky":
            return f"Rocky Linux {self.major}"
        name = "RHEL" if self.os_id == "rhel" else _DISTRIBUTIONS[self.os_id]
        return f"{name} {self.major}"

    def matches(self, distro: str, version: str) -> bool:
        if distro != self.os_id:
            return False
        return self.release == (
            version if distro == "ubuntu" else version.partition(".")[0]
        )

    @property
    def fix_id(self) -> str:
        target = self.os_id + self.release.replace(".", "")
        return f"{self.benchmark.profile.replace('_', '-')}-{target}"

    @property
    def id(self) -> str:
        release = (
            self.package.release
            if self.package
            else "latest" if self.latest else _RELEASE
        )
        return f"{self.fix_id}-ssg-{release}"

    @property
    def name(self) -> str:
        return f"{self.benchmark.title} · {self.platform}"

    @property
    def description(self) -> str:
        if self.mapping and self.latest and not self.upstream:
            return "Partial coverage. Only shared rules with matching values and target OS fixes are used."
        if self.mapping:
            return f"Partial coverage with {self.mapping.count} checks for {self.platform}. Automatic fixes cover eligible failures."
        if self.package:
            return f"Uses the benchmark adapted for {self.platform}. Review OS-specific differences."
        return "Scan with OpenSCAP. Use automatic fixes for eligible failures or choose individual checks."

    @property
    def filename(self) -> str:
        if self.mapping:
            return f"ssg-{self.product}-{self.benchmark.profile}-ds.xml"
        return f"ssg-{self.product}-ds.xml"

    @property
    def profile_id(self) -> str:
        if self.mapping:
            return self.mapping.profile_id
        return f"xccdf_org.ssgproject.content_profile_{self.benchmark.profile}"

    @property
    def playbook(self) -> str:
        if self.mapping:
            return f"{self.product}-playbook-cis_level2_server.yml"
        return f"{self.product}-playbook-{self.benchmark.profile}.yml"

    @property
    def playbook_sha256(self) -> str:
        if self.latest:
            if not self.upstream_playbook_sha256:
                raise ValueError("Resolve the SCAP release before using its playbook")
            return self.upstream_playbook_sha256
        if self.mapping:
            return self.mapping.playbook_sha256
        if self.package:
            return self.package.playbooks[self.benchmark.profile]
        return _FIX_FILES[self.os_id, self.major][self.benchmark]

    def settings(self) -> dict[str, str]:
        return {
            "distribution": _DISTRIBUTIONS[self.os_id],
            "version": self.release if self.os_id == "ubuntu" else f"{self.major}.*",
            "profile_id": self.profile_id,
            **({"sha256": self.sha256} if self.sha256 else {}),
        }

    def matches_settings(self, settings: object) -> bool:
        if not isinstance(settings, dict):
            return False
        if self.sha256:
            return settings == self.settings()
        digest = settings.get("sha256")
        return (
            isinstance(digest, str)
            and re.fullmatch(r"[a-f0-9]{64}", digest) is not None
            and settings == {**self.settings(), "sha256": digest}
        )

    def source(self) -> dict[str, str]:
        if self.package:
            return {
                "publisher": self.package.publisher,
                "url": self.package.url,
                "release": self.package.release,
                "archive_sha256": self.package.sha256,
                "filename": self.filename,
            }
        if self.latest:
            source = {
                "publisher": (
                    "Kerkov via ComplianceAsCode"
                    if self.mapping
                    else "ComplianceAsCode"
                ),
                "url": f"{RELEASES}/latest",
                "release": "latest",
                "filename": self.filename,
            }
            if self.upstream:
                source.update(
                    url=f"{RELEASES}/tag/v{self.upstream.version}",
                    release=self.upstream.version,
                    archive_sha256=self.upstream.sha256,
                    datastream_sha256=self.sha256,
                    playbook_sha256=self.playbook_sha256,
                )
            if self.mapping:
                source["coverage"] = (
                    self.mapping.description if self.upstream else self.description
                )
            return source
        return {
            "publisher": (
                "Kerkov via ComplianceAsCode" if self.mapping else "ComplianceAsCode"
            ),
            "url": _RELEASE_URL,
            "release": _RELEASE,
            "archive_sha256": _ARCHIVE_SHA256,
            "filename": self.filename,
            **({"coverage": self.mapping.description} if self.mapping else {}),
        }


_DATASTREAMS: dict[tuple[_Distribution, int], str] = {
    ("rhel", 8): "82592d3cff74a82ce652a65ba67cd755cf57550269798d4c449c2069417c1028",
    ("rhel", 9): "92204daafbf4f38011671ef034fae4cffb48f708516186710346a9ec702a1f8f",
    ("rhel", 10): "3a22f1f747ef7b895268b2da838f680b6a7ea421c5132d6ac4141d858afc60c6",
    ("ubuntu", 24): "e311189ac70ff73be54121311fca324d6188f8c12ab53416090f595ff00e070c",
    (
        "almalinux",
        9,
    ): "d5fb1e81a047aa433035cbb8edde011f27ffa918f56ee760d04afdff8b1065af",
    ("debian", 12): "7d4ccaf3962405d61b00f5ab3c6fb38de3e6cf25075b68837bddf5e17afe65b3",
    ("debian", 13): "7e7f3522177e52608c37530ff25e5585b24a5eb5f6c936f9fa9ed2ee59273511",
}
_FIX_FILES: dict[tuple[_Distribution, int], dict[ScapBenchmark, str]] = {
    ("rhel", 8): {
        _PCI: "41f1910c702786ae9939d32768d19af8f0ac21ff5b28ad9044bc274252c68885",
    },
    ("rhel", 9): {
        _PCI: "e221f28c61516997eb6aeb0bf55dac086ae2aaab11065659dacc768557188a46",
        _CIS: "344e4c633c6d73da036f8f5ad3c383ee6c08de51bba3a13d382ce98c703f52d5",
        _STIG: "8c6959ca8be361b1d1b426868c0c8af2f31143fb10dc6006dc2e183966f30b45",
    },
    ("rhel", 10): {
        _PCI: "a89e524ff6e6ea363c82b0750a8929d885527b3685848cf1db98b03e3664d111",
        _CIS: "0996994284789794fd454fdaeaa7891beb00211e08e3c5d7fa0e89630e46de91",
        _STIG: "7c449b41af4307fe901a93877d52f3573e4eabddc6de0ecb7723f0d6bca60287",
    },
    ("ubuntu", 24): {
        _DEB_CIS: "47c59cbc3022c177e986cfafb4385d6758bf5aa8a3c41cf6f89153cffe9e5dc0",
        _STIG: "9235cdfe233223d8b30ca1ab02a43db0585f605799de94ee4c6d12779d1458e6",
    },
    ("almalinux", 9): {
        _CIS: "601b4453317acd43bf2e75fd65d337de3e0f409aeea5f6013f8828645f9f4413",
        _PCI: "d80b38f31098e8fcaa014980565583b99fe46533af35bc5143e8ec7d0fd31ab1",
    },
    ("debian", 12): {
        _DEB_CIS: "b3a78ae0d18582f2f8c6c54c35433cb21461945b200db01b0b1968517b04cf73",
    },
    ("debian", 13): {
        _DEB_CIS: "a2ea850bf77a53051c9afd493741f4e5c6e1fe0a422ba0155c753af73257abb0",
    },
}
_PRESETS = {
    preset.id: preset
    for preset in (
        ScapPreset(major, _DATASTREAMS[os_id, major], benchmark, os_id)
        for (os_id, major), benchmarks in _FIX_FILES.items()
        for benchmark in benchmarks
    )
}
for _package in SCAP_PACKAGES:
    for _benchmark in (_CIS, _DERIVED_STIG, _PCI, *_SERVER, _IEC):
        if _benchmark.profile in _package.playbooks:
            _preset = ScapPreset(
                _package.major,
                _package.datastream_sha256,
                _benchmark,
                _package.os_id,
                _package,
            )
            _PRESETS[_preset.id] = _preset


_MAPPING_PLAYBOOKS: dict[tuple[_Distribution, int], str] = {
    ("debian", 12): "b9fadc10047d65357d9b658373f9032bf0ee9460e0f77a5df9ac8c77ba7e4fa0",
    ("debian", 13): "719a3888b13d00e99def5a905f0c988b0e5b00740c2f899f0ee285aa02fe514f",
    ("ubuntu", 24): "ed7ff029fcb6463113a336f08182a8571bcba0e9295f53bc81728086614ca6af",
}


def _mapped_preset(
    distro: _Distribution,
    major: int,
    benchmark: ScapBenchmark,
    count: int,
    digest: str,
    rules_sha256: str,
) -> ScapPreset:
    base = ScapPreset(major, digest, benchmark, distro)
    if benchmark == _MAPPED_PCI:
        reference, ref_hash = "rhel10", _DATASTREAMS["rhel", 10]
    elif major == 12:
        reference = "ubuntu2204"
        ref_hash = "18a09c7dc5d05d8c10ca89f0514014da322d4f0430ca6f66b69e71b02fddb12a"
    else:
        reference, ref_hash = "ubuntu2404", _DATASTREAMS["ubuntu", 24]
    mapping = ControlMapping(
        base.product,
        _DATASTREAMS[distro, major],
        reference,
        ref_hash,
        "pci-dss" if benchmark == _MAPPED_PCI else "stig",
        count,
        _MAPPING_PLAYBOOKS[distro, major],
        rules_sha256,
    )
    return ScapPreset(major, digest, benchmark, distro, mapping=mapping)


for _preset in (
    _mapped_preset(
        "debian",
        12,
        _MAPPED_STIG,
        84,
        "790759320576f04b760d6eafd29a66425286b6117912e0588e84639a3f7ef8f8",
        "d5fa94b4ad8604a3e637c606898321427c476c48b6e346304ebfdf87c0a55a1f",
    ),
    _mapped_preset(
        "debian",
        13,
        _MAPPED_STIG,
        86,
        "df78602578de301c43919b10f2858fda93e6d09954a8d55ee44e50ea045ebf15",
        "bfbd6bfab45b1bec70baaa92857f90f60a4cad2398c2e6f50cf6513384afa5d4",
    ),
    _mapped_preset(
        "debian",
        12,
        _MAPPED_PCI,
        160,
        "bd88c3e4b676483738294bb6ab632cc7a1ae279a2f10c7ac4ff24fce0eb35fb9",
        "a0b02751b2667a2673c21b74b3885ca22e161b091fe212f9329e4cc3f8c87deb",
    ),
    _mapped_preset(
        "debian",
        13,
        _MAPPED_PCI,
        160,
        "6f0a0d3faba132f88fbddb24368e2463ef2f4b28c0e906f5c771f2cec5fb29b4",
        "af1c1d88e6bdba3ab89f84e4814752fe5c9d3681554e27526a0c10929c9785a9",
    ),
    _mapped_preset(
        "ubuntu",
        24,
        _MAPPED_PCI,
        156,
        "22b054f974f300fb97f40e25d912df5b722c4be179bf4b1582840a108107a674",
        "2407f7e6e7d1238cd06c53438a180cf2105c7a951214ef327e461b112c8cffa7",
    ),
):
    _PRESETS[_preset.id] = _preset


def _choices() -> dict[str, ScapPreset]:
    # Immutable release IDs stay valid for saved runs. New upstream selections
    # resolve only after the workflow admits a scan, never while listing profiles.
    presets = [
        p if p.package else replace(p, sha256="", latest=True)
        for p in _PRESETS.values()
    ]
    extra: dict[tuple[_Distribution, int], tuple[ScapBenchmark, ...]] = {
        ("rhel", 9): (*_SERVER, _IEC),
        ("rhel", 10): _SERVER,
        ("almalinux", 9): (*_SERVER, _IEC),
        ("debian", 12): (_DEB_CIS_L2, _ANSSI),
        ("debian", 13): (_DEB_CIS_L2, _ANSSI),
        ("ubuntu", 24): (_DEB_CIS_L2,),
    }
    for (os_id, major), benchmarks in extra.items():
        presets.extend(
            ScapPreset(major, "", benchmark, os_id, latest=True)
            for benchmark in benchmarks
        )
    return {item.id: item for item in presets}


_CHOICES = _choices()


def scap_preset(preset_id: str | None) -> ScapPreset | None:
    if not preset_id:
        return None
    return _PRESETS.get(preset_id) or _CHOICES.get(preset_id)


def pinned_presets() -> tuple[ScapPreset, ...]:
    """Return historical and distribution builds whose digests are known offline."""
    return tuple(_PRESETS.values())


def scap_presets() -> tuple[ScapPreset, ...]:
    return tuple(_CHOICES.values())


def scap_catalog() -> list[dict[str, Any]]:
    previous = {
        p.fix_id: {"previous_id": p.id, "previous_sha256": p.sha256}
        for p in pinned_presets()
        if not p.package
    }
    return [
        {
            **preset.source(),
            **previous.get(preset.fix_id, {}),
            "id": preset.id,
            "name": preset.name,
            "platform": (
                preset.platform
                if preset.os_id != "rhel"
                else f"Red Hat Enterprise Linux {preset.major}"
            ),
            "description": preset.description,
            "openscap": preset.settings(),
        }
        for preset in scap_presets()
    ]


async def _download_archive(path: Path, package: ScapPackage | None = None) -> None:
    digest = hashlib.sha256()
    size = 0
    url = package.url if package else _ARCHIVE_URL
    limit = MAX_PACKAGE_BYTES if package else _MAX_ARCHIVE_BYTES
    try:
        async with httpx.AsyncClient(
            timeout=30, follow_redirects=True, trust_env=False
        ) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                async with aiofiles.open(path, "wb") as handle:
                    async for chunk in response.aiter_bytes(chunk_size=512 * 1024):
                        size += len(chunk)
                        if size > limit:
                            raise ValueError("SCAP release exceeds the download limit")
                        digest.update(chunk)
                        await handle.write(chunk)
    except httpx.HTTPError as exc:
        source = package.publisher if package else "GitHub"
        raise ValueError(
            f"Could not download the pinned SCAP release from {source}. Check connectivity and retry."
        ) from exc
    if digest.hexdigest() != (package.sha256 if package else _ARCHIVE_SHA256):
        raise ValueError("Downloaded SCAP release does not match the reviewed SHA-256")


def _release_files(package: ScapPackage | None = None) -> dict[str, tuple[str, str]]:
    presets = [p for p in _PRESETS.values() if p.package == package]
    return {
        **{
            preset.filename: (preset.filename, preset.sha256)
            for preset in presets
            if not preset.mapping
        },
        **{
            name: (name, digest)
            for preset in presets
            if preset.mapping
            for name, digest in preset.mapping.sources.items()
        },
        **{
            preset.playbook: (f"ansible/{preset.playbook}", preset.playbook_sha256)
            for preset in presets
        },
    }


def _extract_release(
    archive: Path, stage: Path, files: dict[str, tuple[str, str]]
) -> None:
    try:
        with zipfile.ZipFile(archive) as bundle:
            for filename, (relative, sha256) in files.items():
                entry = bundle.getinfo(f"{_RELEASE_NAME}/{relative}")
                if not 0 < entry.file_size <= MAX_REPORT_BYTES:
                    raise ValueError("SCAP release file exceeds the processing limit")
                data = bundle.read(entry)
                if hashlib.sha256(data).hexdigest() != sha256:
                    raise ValueError(
                        "SCAP release file does not match the reviewed SHA-256"
                    )
                (stage / filename).write_bytes(data)
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ValueError("SCAP release archive is incomplete or invalid") from exc


def _cached_match(path: Path, sha256: str) -> bool:
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > MAX_REPORT_BYTES
    ):
        return False
    with path.open("rb") as handle:
        return hashlib.sha256(handle.read(MAX_REPORT_BYTES + 1)).hexdigest() == sha256


def _scap_cache(root: Path, package: ScapPackage | None = None) -> Path:
    # Vendor builds can share a filename and upstream version with different bytes.
    key = package.sha256 if package else f"v{_RELEASE}"
    directory = root.expanduser().resolve() / "scap" / key
    if directory.resolve() != directory:
        raise ValueError("SCAP cache directory must not use symlinks")
    return directory


def _upstream_dir(root: Path, release: ScapRelease) -> Path:
    directory = release_cache(root) / release.sha256
    if directory.resolve() != directory:
        raise ValueError("SCAP cache directory must not use symlinks")
    return directory


def _release_member(
    bundle: zipfile.ZipFile, release: ScapRelease, relative: str
) -> bytes:
    name = f"{release.name}/{relative}"
    entries = [e for e in bundle.infolist() if e.filename == name]
    if not entries:
        raise ScapProfileUnavailable(f"Missing SCAP release file {relative}")
    if len(entries) != 1 or not 0 < entries[0].file_size <= MAX_REPORT_BYTES:
        raise ValueError(
            f"Invalid, ambiguous or oversized SCAP release file {relative}"
        )
    return bundle.read(entries[0])


def _bind_upstream(
    root: Path,
    preset: ScapPreset,
    release: ScapRelease,
    archive: Path,
    saved: dict[str, Any] | None,
) -> ScapPreset:
    if preset.benchmark == _NIST and tuple(map(int, release.version.split("."))) < (
        0,
        1,
        83,
    ):
        raise ValueError("This release predates the NIST SP 800-171 Rev. 3 profiles")
    with open_release(archive, release) as bundle:
        book = _release_member(bundle, release, f"ansible/{preset.playbook}")
        playbook_sha256 = hashlib.sha256(book).hexdigest()
        stream = _release_member(bundle, release, f"ssg-{preset.product}-ds.xml")
        mapping = preset.mapping
        if mapping:
            reference = _release_member(
                bundle, release, f"ssg-{mapping.reference}-ds.xml"
            )
            mapping, stream = bind_mapping(mapping, stream, reference, playbook_sha256)
    if saved is None:
        validated_scap_play(book)
    resolved = replace(
        preset,
        upstream=release,
        sha256=hashlib.sha256(stream).hexdigest(),
        upstream_playbook_sha256=playbook_sha256,
        mapping=mapping,
    )
    if saved is not None and any(
        saved.get(k) != v for k, v in resolved.source().items()
    ):
        raise ValueError(
            "The benchmark or playbook differs from the saved SCAP assessment"
        )
    directory = _upstream_dir(root, release)
    prepare_private_parent(directory, managed_parent=directory)
    with tempfile.TemporaryDirectory(dir=directory) as name:
        stage = Path(name)
        (stage / preset.filename).write_bytes(stream)
        datastream_bytes(stage / preset.filename, resolved.sha256, preset.profile_id)
        (stage / preset.playbook).write_bytes(book)
        for filename, digest in (
            (preset.filename, resolved.sha256),
            (preset.playbook, playbook_sha256),
        ):
            if not _cached_match(directory / filename, digest):
                (stage / filename).replace(directory / filename)
    return resolved


async def resolve_scap_release(
    root: Path, preset: ScapPreset, saved: dict[str, Any] | None = None
) -> tuple[ScapPreset, bool]:
    """Bind a catalog choice to verified content before approval and preserve it for recovery."""
    if not preset.latest:
        return preset, False

    async def bind(release: ScapRelease, archive: Path) -> ScapPreset:
        extract = asyncio.create_task(
            asyncio.to_thread(_bind_upstream, root, preset, release, archive, saved)
        )
        try:
            return await asyncio.shield(extract)
        except asyncio.CancelledError:
            await asyncio.gather(extract, return_exceptions=True)
            raise

    return await bind_release(root, preset.id, saved, bind)


async def prepare_scap_preset(root: Path, preset: ScapPreset) -> Path:
    if preset.latest:
        if not preset.upstream:
            raise ValueError("Resolve the SCAP release before scanning")
        return _upstream_dir(root, preset.upstream) / preset.filename
    return await _prepare_release_file(
        root, preset.filename, preset.sha256, preset.package, preset.mapping
    )


async def prepare_scap_playbook(root: Path, preset: ScapPreset) -> Path:
    if preset.latest:
        if not preset.upstream:
            preset, _ = await resolve_scap_release(root, preset)
        assert preset.upstream is not None
        return _upstream_dir(root, preset.upstream) / preset.playbook
    return await _prepare_release_file(
        root, preset.playbook, preset.playbook_sha256, preset.package
    )


def read_scap_playbook(path: Path, preset: ScapPreset) -> bytes:
    """Read exactly the Ansible content pinned for this profile and release."""
    with path.open("rb") as handle:
        body = handle.read(MAX_REPORT_BYTES + 1)
    if (
        len(body) > MAX_REPORT_BYTES
        or hashlib.sha256(body).hexdigest() != preset.playbook_sha256
    ):
        raise ValueError("The SCAP playbook does not match its pinned SHA-256")
    return body


def review_scap_playbook(
    root: Path, path: Path, preset: ScapPreset
) -> tuple[bytes, dict[str, str]]:
    """Verify an imported playbook against its cached release, without fetching updates."""
    if not preset.latest:
        return read_scap_playbook(path, preset), {}
    release = current_release(root, preset.id)
    if (
        release is None
        or path != _upstream_dir(root, release) / preset.playbook
        or path.is_symlink()
    ):
        raise ValueError("The SCAP release changed. Import the playbook again.")
    with open_release(release_cache(root) / f"{release.sha256}.zip", release) as bundle:
        book = _release_member(bundle, release, f"ansible/{preset.playbook}")
    resolved = replace(
        preset,
        upstream=release,
        upstream_playbook_sha256=hashlib.sha256(book).hexdigest(),
    )
    return read_scap_playbook(path, resolved), {
        "url": f"{RELEASES}/tag/v{release.version}",
        "version": release.version,
        "revision": release.sha256,
    }


def cached_scap_playbook(
    root: Path, preset: ScapPreset, *, verify: bool = False
) -> Path | None:
    if preset.latest:
        release = preset.upstream or current_release(root, preset.id)
        if not release:
            return None
        path = _upstream_dir(root, release) / preset.playbook
    else:
        path = _scap_cache(root, preset.package) / preset.playbook
    if not path.is_file() or path.is_symlink():
        return None
    if verify:
        try:
            review_scap_playbook(root, path, preset)
        except (OSError, ValueError):
            return None
    return path


def _has_sources(root: Path, mapping: ControlMapping) -> bool:
    return all(
        _cached_match(root / name, digest) for name, digest in mapping.sources.items()
    )


def _stage_mapping(
    root: Path, mapping: ControlMapping, destination: Path, digest: str
) -> None:
    inputs = []
    for name in mapping.sources:
        with (root / name).open("rb") as handle:
            inputs.append(handle.read(MAX_REPORT_BYTES + 1))
    body = mapped_datastream(mapping, *inputs)
    if len(body) > MAX_REPORT_BYTES or hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("Mapped SCAP content does not match the reviewed SHA-256")
    destination.write_bytes(body)


async def _prepare_release_file(
    root: Path,
    filename: str,
    sha256: str,
    package: ScapPackage | None,
    mapping: ControlMapping | None = None,
) -> Path:
    directory = _scap_cache(root, package)
    destination = directory / filename
    async with cache_lock(directory):
        if await asyncio.to_thread(_cached_match, destination, sha256):
            return destination
        with tempfile.TemporaryDirectory(prefix=".stage-", dir=directory) as name:
            stage = Path(name)
            cached = mapping is not None and await asyncio.to_thread(
                _has_sources, directory, mapping
            )
            archive = stage / ("release.rpm" if package else "release.zip")
            if not cached:
                await _download_archive(archive, package)
            files = {} if cached else _release_files(package)

            def prepare() -> None:
                if package:
                    extract_scap_package(package, archive, stage, files)
                elif not cached:
                    _extract_release(archive, stage, files)
                if mapping:
                    _stage_mapping(
                        directory if cached else stage,
                        mapping,
                        stage / filename,
                        sha256,
                    )

            extract = asyncio.create_task(asyncio.to_thread(prepare))
            try:
                await asyncio.shield(extract)
            except asyncio.CancelledError:
                await asyncio.gather(extract, return_exceptions=True)
                raise
            for name in files:
                (stage / name).replace(directory / name)
            if mapping:
                (stage / filename).replace(destination)
    return destination
