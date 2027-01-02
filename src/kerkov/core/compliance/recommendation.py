"""Pick a Linux profile for a verified platform and an operator-selected goal."""

import re
import shlex
from typing import Literal

from kerkov.core.compliance.scap_catalog import scap_preset, scap_presets

AssessmentGoal = Literal[
    "hardening",
    "cis",
    "stig",
    "pci",
    "nist",
    "hipaa",
    "cis_l2",
    "bsi",
    "e8",
    "anssi",
    "iec",
]
BENCHMARKS = {
    "cis": "CIS",
    "stig": "STIG",
    "pci": "PCI DSS",
    "nist": "NIST SP 800-171 Rev. 3",
    "hipaa": "HIPAA Security Rule",
    "cis_l2": "CIS Level 2 Server",
    "bsi": "BSI SYS.1.1 and SYS.1.3",
    "e8": "ACSC Essential Eight",
    "anssi": "ANSSI BP-028 Intermediary",
    "iec": "IEC 62443-4-2 SL2",
}

_OS_RELEASE_PREFIX = "KERKOV_OS_RELEASE="
_OSCAP_READY = "KERKOV_OSCAP_READY=1"
OS_RELEASE_PROBE = (
    f"""printf '{_OS_RELEASE_PREFIX}%s\\n' "$(uname -s)" && """
    "if test -x /usr/bin/oscap && test -x /usr/bin/python3; then "
    f"printf '{_OSCAP_READY}\\n'; fi && cat /etc/os-release"
)

_STIG = {
    ("ubuntu", "22.04"): "mitre-ubuntu-2204-stig",
    ("ubuntu", "24.04"): "mitre-ubuntu-2404-stig",
    ("rhel", "8"): "mitre-rhel-8-stig",
    ("rhel", "9"): "mitre-rhel-9-stig",
}

_GOALS = {
    **BENCHMARKS,
    "hardening": "general Linux hardening",
    "cis": "CIS Linux",
    "stig": "DISA STIG",
    "pci": "PCI DSS v4.0.1",
}


class NoMatchingProfile(ValueError):
    """The identified platform has no catalog entry for this goal."""


def profile_goal(profile_id: str) -> str | None:
    """Group reviewed catalog entries without interpreting user-authored names."""
    if preset := scap_preset(profile_id):
        return preset.benchmark.goal
    if profile_id in _STIG.values():
        return "stig"
    if profile_id == "devsec-cis-linux":
        return "cis"
    if profile_id == "devsec-linux":
        return "hardening"
    return None


def recommend_profile(output: str, goal: AssessmentGoal) -> dict[str, str]:
    """Use fixed Linux detection output and compatible catalog entries."""

    lines = output.splitlines()
    headers = [i for i, line in enumerate(lines) if line.startswith(_OS_RELEASE_PREFIX)]
    # The process result also includes SSH diagnostics from stderr.
    if (
        len(output) > 16_384
        or len(headers) != 1
        or lines[headers[0]] != f"{_OS_RELEASE_PREFIX}Linux"
    ):
        raise ValueError(
            "Auto could not confirm a Linux host. Choose a profile manually."
        )
    fields = {}
    release_lines = lines[headers[0] + 1 :]
    for line in release_lines:
        key, separator, raw = line.partition("=")
        if not separator or key not in {"ID", "VERSION_ID"}:
            continue
        try:
            values = shlex.split(raw)
        except ValueError as exc:
            raise ValueError(
                "The host returned invalid OS release information."
            ) from exc
        if (
            key in fields
            or len(values) != 1
            or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", values[0])
        ):
            raise ValueError("The host returned invalid OS release information.")
        fields[key] = values[0]
    distro = fields.get("ID", "").lower()
    version = fields.get("VERSION_ID", "")
    if not distro:
        raise ValueError(
            "Auto could not identify the Linux distribution. Choose a profile manually."
        )
    platform = " ".join(
        filter(
            None,
            (
                {
                    "ubuntu": "Ubuntu",
                    "debian": "Debian",
                    "rhel": "RHEL",
                    "almalinux": "AlmaLinux",
                    "rocky": "Rocky Linux",
                }.get(distro, distro),
                version,
            ),
        )
    )
    major = version.partition(".")[0]
    stig_fallback = (
        _STIG.get((distro, major if distro == "rhel" else version))
        if goal == "stig"
        else None
    )
    # Keep MITRE available on RHEL 9 without OpenSCAP. Other RHEL
    # benchmarks retain the existing scanner provisioning path.
    use_scap = release_lines[:1] == [_OSCAP_READY] or (
        distro == "rhel" and not stig_fallback
    )
    matching = next(
        (
            preset
            for preset in scap_presets()
            if preset.matches(distro, version) and goal == preset.benchmark.goal
        ),
        None,
    )
    profile_id = matching.id if matching and use_scap else stig_fallback
    if not profile_id and goal in {"cis", "hardening"}:
        profile_id = "devsec-cis-linux" if goal == "cis" else "devsec-linux"
    if not profile_id:
        if matching:
            raise NoMatchingProfile(
                f"{matching.name} requires Python 3 and OpenSCAP on the host. "
                "Provision the scanner with builtin:openscap_install and retry detection."
            )
        raise NoMatchingProfile(
            f"No {_GOALS[goal]} profile in the catalog matches {platform}. Choose a profile manually."
        )
    reason = f"Verified {platform} over the selected SSH endpoint. "
    if matching and use_scap and matching.mapping:
        reason += matching.description
    elif matching and use_scap and matching.package:
        reason += f"{matching.package.publisher} adapted this profile from RHEL {matching.major}."
    else:
        reason += f"This profile matches the {_GOALS[goal]} goal."
    if profile_id == "devsec-cis-linux":
        reason += " This CIS profile is scan-only. For a separate whole-role fix, choose General Linux hardening on a supported host."
    return {
        "id": profile_id,
        "platform": platform,
        "reason": reason,
    }
