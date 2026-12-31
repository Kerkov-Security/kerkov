"""Test platform matching for compliance recommendations."""

import pytest

from kerkov.core.compliance.recommendation import NoMatchingProfile, recommend_profile


@pytest.mark.parametrize(
    "distro,version,goal,expected",
    [
        ("ubuntu", "24.04", "stig", "mitre-ubuntu-2404-stig"),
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


def test_auto_requires_a_match_and_never_uses_other_framework_as_fallback():
    with pytest.raises(NoMatchingProfile, match="No PCI DSS"):
        recommend_profile("KERKOV_OS_RELEASE=Linux\nID=ubuntu\nVERSION_ID=24.04", "pci")
    with pytest.raises(ValueError, match="confirm a Linux host"):
        recommend_profile(
            "KERKOV_OS_RELEASE=Darwin\nID=ubuntu\nVERSION_ID=24.04", "stig"
        )
