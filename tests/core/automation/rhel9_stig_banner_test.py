"""Render and exercise the RHEL 9 STIG wrapper entirely in a temporary workspace."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from kerkov.core.automation.ansible import ansible_binary, command_environment
from kerkov.core.automation.profiles import file_digest
from kerkov.core.workflows.compliance import ComplianceRun
from tests.core.automation.rhel9_stig_prerequisites_test import MISSING_USB, _fixture
from tests.core.workflows.compliance_run_test import (
    _create_mock_front_end,
    _create_mock_request,
)

_BANNER = 'You are accessing a system.\n\nBy using this IS (including\ndevices), you consent:\n\n-Read "terms" first.\n'
_PREFIX = "[org/gnome/login-screen]\nbanner-message-enable = true\n"
_RESIDUE = (
    '\nBy using this IS (including devices), you consent:\n\n-Read "terms" first.\n'
)
_SUFFIX = "# Local settings\ndisable-user-list = true\n"


def _wrapper(directory: Path, preview: dict | None = None) -> Path:
    root = directory / "community"
    root.mkdir(parents=True)
    source = root / "rhel9-stig.yml"
    source.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - ansible.builtin.assert:
        that: rhel_09_171011 is false
        success_msg: Fixture role ran
""")
    request = _create_mock_request(
        directory,
        "apply" if preview else "preview",
        baseline_id=None,
        community_fix_id="rhel9-stig",
        community_fixes_of="a" * 32,
    )
    run = ComplianceRun(_create_mock_front_end(directory).context, request)
    run._stage_prerequisites(directory, source, preview)
    return root / "remediation.yml"


def test_stig_banner_is_bound_to_the_reviewed_wrapper(tmp_path):
    wrapper = _wrapper(tmp_path / "preview")
    prep, banner, role = json.loads(wrapper.read_text())
    assert prep == {
        "ansible.builtin.import_playbook": str(
            Path("..") / "rhel9_stig_prerequisites.yml"
        )
    }
    assert banner["become"] and not banner["gather_facts"]
    assert role == {
        "ansible.builtin.import_playbook": "rhel9-stig.yml",
        "when": "kerkov_stig_package_preview is skipped",
        "vars": {"rhel_09_171011": False},
    }
    preview = {
        "remediation": {
            "success": True,
            "check": True,
            "prerequisites_only": False,
            "playbook_sha256": file_digest(wrapper),
        }
    }
    assert _wrapper(tmp_path / "apply", preview).read_bytes() == wrapper.read_bytes()
    # A check-mode recap for the old wrapper did not preview the banner repair.
    role.pop("vars")
    old = json.dumps([prep, role]).encode()
    preview["remediation"]["playbook_sha256"] = hashlib.sha256(old).hexdigest()
    with pytest.raises(ValueError, match="Preview the current prerequisites"):
        _wrapper(tmp_path / "stale", preview)


def _isolated_playbook(tmp_path: Path, packages_only: bool) -> Path:
    wrapper = _wrapper(tmp_path)
    prep, banner, role = json.loads(wrapper.read_text())
    # The existing fixture replaces package and service operations with debug actions.
    prep["ansible.builtin.import_playbook"] = str(
        _fixture(tmp_path, **(MISSING_USB if packages_only else {}))
    )
    defaults = wrapper.parent / "roles/lockdown_stig/defaults/main/main.yml"
    defaults.parent.mkdir(parents=True)
    defaults.write_text(json.dumps({"rhel9stig_logon_banner_nice": _BANNER}))
    banner["become"] = False
    variables = banner["vars"]
    assert variables["kerkov_banner_file"] == "/etc/dconf/db/local.d/01-banner-message"
    variables["kerkov_banner_file"] = str(tmp_path / "01-banner-message")
    variables["ansible_facts"] = {"packages": {"dconf": []}}
    probe, block = banner["tasks"]
    assert probe["ansible.builtin.stat"]["path"] == "/usr/share/gnome/gnome-version.xml"
    probe["ansible.builtin.stat"]["path"] = str(tmp_path / "gnome-version.xml")
    inspect, regular, repair, write = block["block"]
    assert inspect["ansible.builtin.stat"]["path"] == "{{ kerkov_banner_file }}"
    assert "ansible.builtin.assert" in regular
    assert repair["ansible.builtin.replace"]["path"] == "{{ kerkov_banner_file }}"
    # Render the actual INI value without installing a collection or running dconf.
    ini = write.pop("community.general.ini_file")
    assert ini["path"] == "{{ kerkov_banner_file }}"
    assert ini["section"] == "org/gnome/login-screen"
    assert ini["option"] == "banner-message-text"
    write["ansible.builtin.copy"] = {
        "content": ini["value"],
        "dest": str(tmp_path / "rendered"),
    }
    (handler,) = banner["handlers"]
    assert handler.pop("ansible.builtin.command") == "dconf update"
    handler["ansible.builtin.debug"] = {"msg": "Refreshing fixture database"}
    wrapper.write_text(json.dumps([prep, banner, role]))
    return wrapper


@pytest.mark.parametrize(
    "case", ["packages", "preview", "headless", "repair", "custom", "symlink"]
)
def test_stig_banner_executes_only_for_graphical_full_runs(tmp_path, case):
    binary = ansible_binary()
    if not binary:
        pytest.skip("optional Ansible installation is unavailable")
    wrapper = _isolated_playbook(tmp_path, packages_only=case == "packages")
    if case != "headless":
        (tmp_path / "gnome-version.xml").touch()
    banner = tmp_path / "01-banner-message"
    original = (
        _PREFIX
        + ("\n# Different content\n" if case == "custom" else _RESIDUE)
        + _SUFFIX
    )
    if case == "symlink":
        target = tmp_path / "other"
        target.write_text(original)
        banner.symlink_to(target)
    else:
        banner.write_text(original)
    env = command_environment(tmp_path)
    env.update(
        HOME=str(tmp_path),
        ANSIBLE_HOME=str(tmp_path / ".ansible"),
        ANSIBLE_REMOTE_TEMP=str(tmp_path / "remote"),
        ANSIBLE_COLLECTIONS_PATH=str(tmp_path / "collections"),
        ANSIBLE_PYTHON_INTERPRETER=sys.executable,
    )
    inventory = tmp_path / "hosts.ini"
    inventory.write_text("selected_asset ansible_connection=local\n")
    args = [binary, "-i", str(inventory), "-c", "local", str(wrapper)]
    if case in {"packages", "preview"}:
        args.append("--check")
    result = subprocess.run(
        args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )
    output = result.stdout + result.stderr
    if case == "symlink":
        assert result.returncode != 0 and "Require a regular banner file" in output
        assert "Fixture role ran" not in output
        assert banner.is_symlink() and banner.read_text() == original
        assert not (tmp_path / "rendered").exists()
        return
    assert result.returncode == 0, output
    summary = json.loads((tmp_path / "summary.json").read_text())
    changed = [task["task"] for task in summary.get("changed_tasks", [])]
    if case == "packages":
        assert changed == ["Kerkov | Preview requires package installation first"]
    elif case == "preview":
        assert any("banner" in task for task in changed)
    elif case == "headless":
        assert not changed
    assert ("This preview covers only" in output) == (case == "packages"), output
    assert ("Fixture role ran" in output) == (case != "packages"), output
    applied = case in {"repair", "custom"}
    assert ("Refreshing fixture database" in output) == applied, output
    assert banner.read_text() == (_PREFIX + _SUFFIX if case == "repair" else original)
    rendered = tmp_path / "rendered"
    if applied:
        assert rendered.read_text() == json.dumps(" ".join(_BANNER.split()))
    else:
        assert not rendered.exists()
