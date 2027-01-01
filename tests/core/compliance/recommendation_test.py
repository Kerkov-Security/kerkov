"""Test platform matching for compliance recommendations."""

from typing import get_args

import pytest

from kerkov.core.compliance.recommendation import (
    BENCHMARKS,
    AssessmentGoal,
    NoMatchingProfile,
    profile_goal,
    recommend_profile,
)
from kerkov.core.compliance.scap_catalog import scap_preset, scap_presets


@pytest.mark.parametrize(
    "distro,version,goal,expected",
    [
        ("ubuntu", "24.04", "stig", "mitre-ubuntu-2404-stig"),
        ("ubuntu", "24.04", "cis", "devsec-cis-linux"),
        ("rhel", "9.6", "stig", "mitre-rhel-9-stig"),
        ("rhel", "10.1", "stig", "stig-rhel10-ssg-"),
        ("rhel", "9.6", "cis", "cis-server-l1-rhel9-ssg-"),
        ("rhel", "10.0", "cis", "cis-server-l1-rhel10-ssg-"),
        ("rhel", "8.9", "cis", "devsec-cis-linux"),
        ("rhel", "10.1", "pci", "pci-dss-rhel10-"),
        ("debian", "13", "cis", "devsec-cis-linux"),
        ("fedora", "43", "hardening", "devsec-linux"),
    ],
)
def test_auto_matches_verified_distro_release_and_goal(distro, version, goal, expected):
    result = recommend_profile(
        f'KERKOV_OS_RELEASE=Linux\nID={distro}\nVERSION_ID="{version}"', goal
    )
    assert result["id"].startswith(expected)
    assert version in result["reason"]


def test_rhel9_prefers_individual_stig_fixes_only_when_scanner_is_ready():
    header = "KERKOV_OS_RELEASE=Linux\n"
    ready = header + "KERKOV_OSCAP_READY=1\n"
    release = "ID=rhel\nVERSION_ID=9.9"
    assert recommend_profile(ready + release, "stig")["id"] == "stig-rhel9-ssg-latest"
    assert recommend_profile(header + release, "stig")["id"] == "mitre-rhel-9-stig"
    assert (
        recommend_profile(ready + "ID=rhel\nVERSION_ID=8.9", "stig")["id"]
        == "mitre-rhel-8-stig"
    )


@pytest.mark.parametrize(
    "goal, profile", [("cis", "cis-level1-server"), ("stig", "stig")]
)
def test_ubuntu_selective_fixes_require_the_matching_release_and_scanner(goal, profile):
    output = "KERKOV_OS_RELEASE=Linux\nKERKOV_OSCAP_READY=1\nID=ubuntu\nVERSION_ID="
    assert (
        recommend_profile(output + "24.04", goal)["id"]
        == f"{profile}-ubuntu2404-ssg-latest"
    )
    assert "ubuntu2404" not in recommend_profile(output + "22.04", goal)["id"]
    with pytest.raises(ValueError, match="No PCI DSS"):
        recommend_profile(output + "24.10", "pci")


@pytest.mark.parametrize(
    "distro,version,goal,expected",
    [
        ("debian", "12", "cis", "cis-level1-server-debian12"),
        ("debian", "13", "cis", "cis-level1-server-debian13"),
        ("almalinux", "9.9", "cis", "cis-server-l1-almalinux9"),
        ("almalinux", "9.9", "pci", "pci-dss-almalinux9"),
    ],
)
def test_additional_catalog_profiles_require_exact_platform_and_tools(
    distro, version, goal, expected
):
    ready = "KERKOV_OS_RELEASE=Linux\nKERKOV_OSCAP_READY=1\n"
    release = f"ID={distro}\nVERSION_ID={version}"
    assert recommend_profile(ready + release, goal)["id"] == expected + "-ssg-latest"
    for other in (
        "ID=rocky\nVERSION_ID=8.9",
        "ID=almalinux\nVERSION_ID=11.0",
        "ID=debian\nVERSION_ID=11",
    ):
        with pytest.raises(NoMatchingProfile):
            recommend_profile(ready + other, "pci")
        fallback = recommend_profile(ready + other, "cis")
        assert fallback["id"] == "devsec-cis-linux"
        assert "scan-only" in fallback["reason"]
    assert (
        recommend_profile("KERKOV_OS_RELEASE=Linux\n" + release, "cis")["id"]
        == "devsec-cis-linux"
    )


def test_auto_requires_a_match_and_never_uses_other_framework_as_fallback():
    with pytest.raises(NoMatchingProfile, match="No PCI DSS"):
        recommend_profile("KERKOV_OS_RELEASE=Linux\nID=ubuntu\nVERSION_ID=22.04", "pci")
    with pytest.raises(ValueError, match="confirm a Linux host"):
        recommend_profile(
            "KERKOV_OS_RELEASE=Darwin\nID=ubuntu\nVERSION_ID=24.04", "stig"
        )


@pytest.mark.parametrize("distro", ["almalinux", "rocky"])
@pytest.mark.parametrize("major", [9, 10])
@pytest.mark.parametrize("goal", ["cis", "stig", "pci"])
def test_distribution_profile_choice_matches_ssh_probe_and_scanner_readiness(
    distro, major, goal
):
    release = f"ID={distro}\nVERSION_ID={major}.3"
    header = "KERKOV_OS_RELEASE=Linux\n"
    ready = recommend_profile(header + "KERKOV_OSCAP_READY=1\n" + release, goal)
    preset = scap_preset(ready["id"])
    assert (preset.os_id, preset.major, preset.benchmark.goal) == (distro, major, goal)
    assert preset.matches(distro, f"{major}.3")
    assert not preset.matches("rhel", f"{major}.3")
    assert not preset.matches(distro, f"{major + 1}.0")
    if preset.package:
        assert f"adapted this profile from RHEL {major}" in ready["reason"]
    if goal == "cis":
        assert recommend_profile(header + release, goal)["id"] == "devsec-cis-linux"
    else:
        with pytest.raises(NoMatchingProfile, match="openscap_install"):
            recommend_profile(header + release, goal)


@pytest.mark.parametrize(
    "distro,version,goals",
    [
        ("rhel", "9.9", "nist hipaa cis_l2 bsi e8 anssi iec"),
        ("rhel", "10.3", "nist hipaa cis_l2 bsi e8 anssi"),
        ("almalinux", "9.9", "nist hipaa cis_l2 bsi e8 anssi iec"),
        ("almalinux", "10.3", "hipaa cis_l2 bsi e8 anssi"),
        ("rocky", "9.9", "nist hipaa cis_l2 bsi e8 anssi iec"),
        ("rocky", "10.3", "nist hipaa cis_l2 bsi e8 anssi"),
        ("debian", "12", "cis_l2 anssi"),
        ("debian", "13", "cis_l2 anssi"),
        ("ubuntu", "24.04", "cis_l2"),
        ("ubuntu", "22.04", ""),
        ("fedora", "43", ""),
    ],
)
def test_new_goals_only_offer_native_profiles_with_remediation(distro, version, goals):
    assert set(get_args(AssessmentGoal)) == {"hardening", *BENCHMARKS}
    header = "KERKOV_OS_RELEASE=Linux\nKERKOV_OSCAP_READY=1\n"
    probe = f"{header}ID={distro}\nVERSION_ID={version}"
    for goal in BENCHMARKS.keys() - {"cis", "stig", "pci"}:
        if goal not in goals.split():
            with pytest.raises(NoMatchingProfile):
                recommend_profile(probe, goal)
            continue
        choice = recommend_profile(probe, goal)
        preset = scap_preset(choice["id"])
        assert preset in scap_presets() and preset.matches(distro, version)
        assert profile_goal(preset.id) == goal and not preset.mapping
        if preset.package:
            assert preset.playbook_sha256 and preset.matches_settings(preset.settings())
        else:
            assert preset.latest and not preset.sha256
            assert not preset.matches_settings(preset.settings())
            assert preset.matches_settings({**preset.settings(), "sha256": "a" * 64})
