"""Exercise the compliance Python prerequisite without installing packages."""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from kerkov.core.automation.ansible import (
    PYTHON_PREVIEW_TASK,
    ansible_binary,
    bundled_playbook,
    command_environment,
    compliance_python_bootstrap,
    load_summary,
)

INSTALL = "Install missing Python 3 from the target repositories"


def test_only_compliance_can_complete_a_missing_python_preview(tmp_path: Path):
    source = bundled_playbook("bootstrap_python")
    [original] = yaml.safe_load(source.read_text())
    snapshot = compliance_python_bootstrap(tmp_path)
    [play] = yaml.safe_load(snapshot.read_text())
    assert original["vars"]["kerkov_python_compliance"] is False
    assert play["vars"]["kerkov_python_compliance"] is True
    assert play["tasks"] == original["tasks"]
    _, report, _, preview, install = play["tasks"]
    assert "exit 1" in report["ansible.builtin.raw"]
    assert "not ansible_check_mode" in install["when"]
    assert "check_mode" not in install
    assert "ansible.builtin.raw" not in preview
    assert "ansible.builtin.debug" in preview
    assert preview["register"] == "kerkov_python_preview"
    assert preview["name"] == PYTHON_PREVIEW_TASK
    assert preview["changed_when"] is True


@pytest.mark.parametrize(
    "system,manager,check,expected_task",
    [
        ("rhel:9.5", "dnf", True, PYTHON_PREVIEW_TASK),
        ("rhel:10", "dnf", False, INSTALL),
        ("debian:12", "apt-get", True, PYTHON_PREVIEW_TASK),
        ("alpine:3.23", "apk", False, INSTALL),
        ("rhel:8.10", "dnf", True, None),
        ("rocky:9.5", "missing", True, None),
        ("rhel:10", "broken", True, None),
        ("fedora:42", "dnf", True, None),
        ("fedora:42", "dnf", False, None),
        ("present", "", True, "Preview the role"),
        ("missing-path", "", True, None),
    ],
)
def test_python_prerequisite_gates_role_facts_and_tasks(
    tmp_path: Path, system: str, manager: str, check: bool, expected_task: str | None
):
    binary = ansible_binary()
    if not binary:
        pytest.skip("optional Ansible installation is unavailable")
    snapshot = compliance_python_bootstrap(tmp_path)
    [play] = yaml.safe_load(snapshot.read_text())
    # Exercise the raw shell checks against a private PATH with only a fake
    # package manager. No package command or privilege escalation reaches the OS.
    tools = tmp_path / "tools"
    tools.mkdir()
    calls = tmp_path / "installs"
    release = tmp_path / "os-release"
    distribution, _, version = system.partition(":")
    release.write_text(f"ID={distribution}\nVERSION_ID={version}\n")
    if manager and manager != "missing":
        executable = tools / ("dnf" if manager == "broken" else manager)
        executable.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = --version ]; then exit {int(manager == "broken")}; fi\n'
            f'printf "%s\\n" "$*" >> {shlex.quote(str(calls))}\n'
        )
        executable.chmod(0o700)
    if system != "present":
        play["vars"]["kerkov_python_check"] = f"test -e {shlex.quote(str(calls))}"
    for task in play["tasks"]:
        if "ansible.builtin.raw" in task:
            script = task["ansible.builtin.raw"].replace(
                "/etc/os-release", shlex.quote(str(release))
            )
            task["ansible.builtin.raw"] = f"PATH={shlex.quote(str(tools))}\n{script}"
            task["become"] = False
    snapshot.write_text(json.dumps([play]))
    inventory = tmp_path / "hosts.ini"
    interpreter = {"present": sys.executable, "missing-path": "/missing/python3"}.get(
        system, "auto"
    )
    inventory.write_text(
        f"localhost ansible_connection=local ansible_python_interpreter={interpreter}\n"
    )
    role = tmp_path / "role.yml"
    role.write_text(
        "- hosts: all\n"
        "  gather_facts: true\n"
        "  tasks:\n"
        "    - name: Preview the role\n"
        "      ansible.builtin.debug: {msg: fixture}\n"
        "      changed_when: true\n"
    )
    imports = [{"ansible.builtin.import_playbook": str(snapshot)}]
    if check:
        imports.append(
            {
                "ansible.builtin.import_playbook": str(role),
                "when": "kerkov_python_preview is skipped",
            }
        )
    wrapper = tmp_path / "wrapper.yml"
    wrapper.write_text(json.dumps(imports))
    result = subprocess.run(
        [binary, "-i", str(inventory), *(["--check"] if check else []), str(wrapper)],
        cwd=tmp_path,
        env=command_environment(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    output = result.stdout + result.stderr
    assert (result.returncode == 0) == (expected_task is not None), output
    summary = load_summary(tmp_path, 1)
    tasks = [item["task"] for item in summary["changed_tasks"]]
    assert tasks == ([expected_task] if expected_task else []), output
    if expected_task == INSTALL:
        assert (
            calls.read_text().strip()
            == {
                "dnf": "-y install python3",
                "apk": "add --no-cache python3",
            }[manager]
        )
    else:
        assert not calls.exists()
