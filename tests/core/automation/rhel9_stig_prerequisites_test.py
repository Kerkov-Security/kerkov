"""Exercise the RHEL 9 STIG package gate without running a package manager."""

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from kerkov.core.automation.ansible import (
    ansible_binary,
    bundled_playbook,
    command_environment,
)

PLAYBOOK = bundled_playbook("rhel9_stig_prerequisites")
MISSING_USB = {"missing": ("openssl-pkcs11", "usbguard"), "usbguard": "not-found"}


def _tasks(tasks: list[dict]) -> Iterator[dict]:
    for task in tasks:
        if "block" in task:
            yield from _tasks(task["block"])
        else:
            yield task


def test_only_apply_can_install_missing_packages():
    play = yaml.safe_load(PLAYBOOK.read_text())[0]
    tasks = list(_tasks(play["tasks"]))
    assert {k for task in tasks for k in task if k.startswith("ansible.")} == {
        "ansible.builtin.assert",
        "ansible.builtin.debug",
        "ansible.builtin.dnf",
        "ansible.builtin.package_facts",
        "ansible.builtin.service_facts",
    }
    repos, resolve, install = [t for t in tasks if "ansible.builtin.dnf" in t]
    assert repos["check_mode"] is resolve["check_mode"] is True
    assert repos["ansible.builtin.dnf"] == {"list": "repos", "use_backend": "dnf4"}
    assert resolve["ansible.builtin.dnf"] == install["ansible.builtin.dnf"]
    assert install["ansible.builtin.dnf"] == {
        "name": "{{ kerkov_stig_missing_packages }}",
        "state": "present",
        "use_backend": "dnf4",
    }
    assert "not ansible_check_mode" in install["when"]
    assert "check_mode" not in install
    assert play["vars"]["kerkov_stig_distribution_packages"]["RedHat"] == [
        "subscription-manager"
    ]


def _run(tmp_path: Path, path: Path, *args: str) -> subprocess.CompletedProcess:
    binary = ansible_binary()
    if not binary:
        pytest.skip("optional Ansible installation is unavailable")
    inventory = tmp_path / "hosts.ini"
    inventory.write_text("selected_asset\n")
    return subprocess.run(
        [binary, "-i", str(inventory), *args, str(path)],
        cwd=tmp_path,
        env=command_environment(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_rhel9_stig_prerequisites_syntax(tmp_path: Path):
    result = _run(tmp_path, PLAYBOOK, "--syntax-check")
    assert result.returncode == 0, result.stdout + result.stderr


def _fixture(
    tmp_path: Path,
    *,
    missing: tuple[str, ...] = (),
    usbguard: str = "disabled",
    enabled: bool = True,
    available: bool = True,
    virtualization: str = "kvm",
    major: str = "9",
) -> Path:
    play = yaml.safe_load(PLAYBOOK.read_text())[0]
    play.update(gather_facts=False, become=False)
    variables = play["vars"]
    providers = variables["kerkov_stig_service_packages"]
    installed = {"crypto-policies", "postfix", "subscription-manager"}
    if virtualization != "docker":
        installed.update(variables["kerkov_stig_host_packages"])
    variables["ansible_facts"] = {
        "distribution": "RedHat",
        "distribution_major_version": major,
        "os_family": "RedHat",
        "virtualization_type": virtualization,
        "service_mgr": "systemd",
        "packages": dict.fromkeys(installed.difference(missing)),
        "services": {
            name: {
                "name": name,
                "source": "systemd",
                "status": usbguard if name == "usbguard.service" else "enabled",
            }
            for name in providers
        },
    }
    # Only controller-side debug and assert actions can run against the fixture.
    for task in _tasks(play["tasks"]):
        if "ansible.builtin.dnf" in task:
            dnf = task.pop("ansible.builtin.dnf")
            if "list" in dnf:
                task["ansible.builtin.debug"] = {"msg": "{{ item }}"}
                task["loop"] = ["baseos"] if enabled else []
            else:
                verb = "resolve" if task.get("check_mode") else "install"
                task["ansible.builtin.debug"] = {"msg": verb + " " + dnf["name"]}
                if not available:
                    task["failed_when"] = True
        for module in (
            "ansible.builtin.package_facts",
            "ansible.builtin.service_facts",
        ):
            if module in task:
                task.pop(module)
                task["ansible.builtin.debug"] = {"msg": "fixture"}
        assert "ansible.builtin.debug" in task or "ansible.builtin.assert" in task
    play["tasks"].append(
        {
            "ansible.builtin.debug": {"msg": "continue to role preview"},
            "when": "ansible_check_mode and kerkov_stig_package_preview is skipped",
        }
    )
    fixture = tmp_path / "fixture.yml"
    fixture.write_text(json.dumps([play]))
    return fixture


@pytest.mark.parametrize(
    "check, options, outcome",
    [
        (True, {"enabled": False}, "full"),
        (True, {"missing": ("openssl-pkcs11",)}, "full"),
        (True, MISSING_USB, "packages"),
        (False, MISSING_USB, "install"),
        (True, {**MISSING_USB, "enabled": False}, "No DNF repositories"),
        (False, {**MISSING_USB, "enabled": False}, "No DNF repositories"),
        (False, {**MISSING_USB, "available": False}, "Check package availability"),
        (True, {"usbguard": "not-found"}, "restore usbguard.service"),
        (True, {"usbguard": "masked"}, "restore usbguard.service"),
        (True, {"usbguard": "not-found", "virtualization": "docker"}, "full"),
        (False, {"virtualization": "docker", "missing": ("postfix",)}, "install"),
        (False, {"major": "10", "missing": ("usbguard",)}, "Select a supported"),
    ],
)
def test_rhel9_stig_package_gate(tmp_path, check, options, outcome):
    result = _run(
        tmp_path, _fixture(tmp_path, **options), *(["--check"] if check else [])
    )
    output = result.stdout + result.stderr
    missing = list(options.get("missing", ()))
    success = outcome in {"full", "packages", "install"}
    assert (result.returncode == 0) == success, output
    if not success:
        assert outcome in output, output
    assert ("continue to role preview" in output) == (outcome == "full"), output
    assert ("This preview covers only" in output) == (outcome == "packages"), output
    assert ("install [" in output) == (outcome == "install"), output
    if missing and (success or options.get("available") is False):
        assert f"resolve {missing}" in output
    else:
        assert "resolve [" not in output
    if outcome == "install":
        assert f"install {missing}" in output
    if outcome == "packages":
        summary = json.loads((tmp_path / "summary.json").read_text())
        assert summary["changed_tasks"] == [
            {
                "host": "selected_asset",
                "task": "Kerkov | Preview requires package installation first",
            }
        ]
