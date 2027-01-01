"""Reviewed distribution builds of SCAP Security Guide from AppStream."""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import rpmfile  # type: ignore[import-untyped]

from kerkov.core.compliance.reports import MAX_REPORT_BYTES

MAX_PACKAGE_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class ScapPackage:
    os_id: Literal["almalinux", "rocky"]
    major: int
    release: str
    sha256: str
    datastream_sha256: str
    playbooks: dict[str, str] = field(hash=False)

    @property
    def publisher(self) -> str:
        return "AlmaLinux" if self.os_id == "almalinux" else "Rocky Linux"

    @property
    def url(self) -> str:
        filename = f"scap-security-guide-{self.release}.noarch.rpm"
        directory = f"{self.major}/AppStream/x86_64/os/Packages"
        if self.os_id == "almalinux":
            return f"https://repo.almalinux.org/almalinux/{directory}/{filename}"
        return f"https://download.rockylinux.org/pub/rocky/{directory}/s/{filename}"


# Keep the upstream AlmaLinux 9 CIS and PCI presets and their saved scans intact.
SCAP_PACKAGES = (
    ScapPackage(
        "almalinux",
        9,
        "0.1.82-2.el9_8.alma.5",
        "42b4312c60f952c6b24a4013e1c27561b2be507004c456b803eb7714b5d7cc8e",
        "86b8dce8b0196f8fe85fe06af94ef9a321dbe90c811f8534ce15fe2d9feecb77",
        {
            "stig": "8a092a8fa7d9bdc0ad9061210fa27e17266cd8fa6c25416c2abfe896e387381a",
        },
    ),
    ScapPackage(
        "almalinux",
        10,
        "0.1.82-2.el10_2.alma.4",
        "aed26e53eeb86f20235b499154d51b46a31ef4534dc978bb3ae186c91e5dffb3",
        "ca159227fdf1b688faa4f30c7085d4e3adbd8a2146dd13d84f91efb89bd3c4e6",
        {
            "anssi_bp28_intermediary": "65a81249c764eae76af968a0f32b3cee796aad0fdc789b5a4d07dbc6759fdc46",
            "bsi": "1c553449614c4068e3d94824bd820d19669054e99dfd8bbe6488f96b77f3250a",
            "cis": "99b3ea7fa25982ef6ef21b8fca5164993a52a7605a10143233fee95901f99cdf",
            "e8": "aae8fd8c42780bc8b658f565800fd087cd5911f1d77eefdfa9c6656d15fa7f55",
            "hipaa": "7db3568e51c486063b71ea810e2f7d02e9e0b4b257e6ee23c2a919b1c8a6a35d",
            "cis_server_l1": "c97df53101e270c483dabdbb0e6021259f5976e3b07d9bba70bbf858370cf929",
            "stig": "73bc4196003eaf8a5d34e7fdf4b04825e590b721ff04e64867d1d645af7724e5",
            "pci-dss": "4367e87495bcf058b4366255e91d505f91d7bf866a3fe0de5fe4ae1a8695d1e3",
        },
    ),
    ScapPackage(
        "rocky",
        9,
        "0.1.83-1.el9_9.rocky.0.1",
        "f9d90057f78a3ff422847d04e9e47049eb699aa8cd3bb4c5e9d5da456a449470",
        "e3119eea3d5f76b480599a9ecc72ea49f11c705a65e0c862ebc52b77f7973365",
        {
            "anssi_bp28_intermediary": "9f84841dcfabd0a2fa1dfc35dd017b195863db7cff59ce6dbc03fcf7f3f1e884",
            "bsi": "a3fbbd4903c2aeca0ff34400b8e207ccebc4a640bb826120c83b59526f928631",
            "cis": "4667cffbcd0b05c79579cfd3da47ec3b8f9f6c9a78a4eeaa5f198e6ee270609b",
            "cui": "2ee8acbcbb3fa5032a4a936d20432961a3a26869a2f61b719415560b6fbc034d",
            "e8": "94010217d051e5d1b3ecfa2b2a7c7de7629376ad627fdaf41f1e86e9f6b28141",
            "hipaa": "f091150d6278c5f18d044741d7ecdcfec910e8bed917e5c89f7f92b08c07cc62",
            "iec_62443_sl2": "5fdd260f4f0ce59dba154fb5ac326160e029b84f7f7cc4c6ea6a29e7bad51b9d",
            "cis_server_l1": "1102667b5ed3a032019b7b7fd9af201a5148772eaf339450ea79b78163a24c94",
            "stig": "630fafe89ffeadbbba602d8a13b81da3d1390411a01f83f9b46bf43064a30613",
            "pci-dss": "7e94440799fa0135e381cc91686ae4620f6b5f0fc7da034835f0197b1a3d9ea9",
        },
    ),
    ScapPackage(
        "rocky",
        10,
        "0.1.83-1.el10_3.rocky.0.1",
        "1df1b6d36305536af525e033a4d981d7143be861783a716c36392aa69f1b2c7b",
        "4038c99483c6d3d2fea5311a2ba81bf1ee419d7bb9c723d173b710564811d063",
        {
            "anssi_bp28_intermediary": "613dba8e18009cacc36b3c8d118503f5f4374c44c5f0bc8c1f07dbbd88de08f8",
            "bsi": "002fffbf965bc4f25a3a93d9043dfd0c168e054c9ca50b45f11e82a3cfe33fe2",
            "cis": "867f8424382a27b6646351cd0b249997ab7b360ad93000b80b2bfcabe9111bf1",
            "cui": "9e08ce73fad3b2ae605116d8e7316d14540dc6bd1414aef6ffbb652b12fc517a",
            "e8": "b2dea9b38d656d071b34891a20640b41fc8ff431fffe39f3f05dd228b4813e77",
            "hipaa": "c0d288373372c1ee45e6d7bd44a697a88bc8fef018aa32b1e98c87825630027a",
            "cis_server_l1": "f63155c47adfd0afb9ff305970178ede0d3a790fa108a05029ea6d998acefb15",
            "stig": "de904f93b289d2c61ee17f0dacaea4087fb1910e1639180e1d32bcab1691ebb7",
            "pci-dss": "42cab5fa8350083a52552bab12c84232810a9e91a58700c258cb0c3a9a891a45",
        },
    ),
)


def extract_scap_package(
    package: ScapPackage, archive: Path, stage: Path, files: dict[str, tuple[str, str]]
) -> None:
    """Read only named regular files from the exact reviewed RPM, without installing it."""
    with archive.open("rb") as handle:
        raw = handle.read(MAX_PACKAGE_BYTES + 1)
    if (
        len(raw) > MAX_PACKAGE_BYTES
        or hashlib.sha256(raw).hexdigest() != package.sha256
    ):
        raise ValueError("Downloaded SCAP package does not match the reviewed SHA-256")
    # rpmfile decompresses the payload in memory. Only pass it the verified bytes.
    try:
        with rpmfile.open(fileobj=io.BytesIO(raw)) as bundle:
            for filename, (relative, digest) in files.items():
                prefix = (
                    "./usr/share/scap-security-guide"
                    if relative.startswith("ansible/")
                    else "./usr/share/xml/scap/ssg/content"
                )
                entry = bundle.getmember(f"{prefix}/{relative}")
                if (
                    entry.isdir
                    or entry.issymlink
                    or not 0 < entry.size <= MAX_REPORT_BYTES
                ):
                    raise ValueError(
                        "SCAP package member must be a bounded regular file"
                    )
                data = bundle.extractfile(entry).read(MAX_REPORT_BYTES + 1)
                if (
                    len(data) != entry.size
                    or hashlib.sha256(data).hexdigest() != digest
                ):
                    raise ValueError(
                        "SCAP package file does not match the reviewed SHA-256"
                    )
                (stage / filename).write_bytes(data)
    except KeyError as exc:
        raise ValueError("SCAP package is missing a reviewed file") from exc
