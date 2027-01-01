"""Controlled Ansible CLI invocation and per-host recap processing."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from kerkov.core.automation.profiles import confined_path
from kerkov.core.credentials import sanitized_subprocess_environment
from kerkov.core.process.command_runner import (
    CommandResult,
    CommandRunner,
    SubprocessCommandRunner,
)

PYTHON_PREVIEW_TASK = "Kerkov | Preview requires Python installation first"


def callback_directory() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "ansible" / "callbacks"


def bundled_playbook(name: str) -> Path:
    return callback_directory().parent / "playbooks" / f"{name}.yml"


def ansible_binary() -> str | None:
    if sys.platform == "win32":
        return None
    return shutil.which("ansible-playbook")


def ssh_inventory_host(
    host: str, user: str, port: int, key_file: str, known_hosts_file: str
) -> dict[str, Any]:
    """Bind an Ansible inventory entry to the selected SSH identity and trust file."""
    if any(char in known_hosts_file for char in ('"', "%", "$")) or any(
        ord(char) < 32 or ord(char) == 127 for char in known_hosts_file
    ):
        raise ValueError(
            "SSH known-hosts path must not contain quotes, %, $, or control characters"
        )
    known_hosts = shlex.quote(
        'UserKnownHostsFile="' + known_hosts_file.replace("\\", "\\\\") + '"'
    )
    return {
        "ansible_host": host,
        "ansible_user": user,
        "ansible_port": port,
        "ansible_connection": "ssh",
        "ansible_private_key_file": key_file,
        "ansible_ssh_common_args": (
            "-F /dev/null -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes "
            "-o GlobalKnownHostsFile=/dev/null -o UpdateHostKeys=no -o " + known_hosts
        ),
    }


def bootstrap_playbook(playbook: Path, directory: Path) -> tuple[Path, str]:
    """Snapshot the Python bootstrap and import it before the selected playbook."""
    source = callback_directory().parent / "playbooks/bootstrap_python.yml"
    content = source.read_bytes()
    bootstrap = directory / "bootstrap_python.yml"
    bootstrap.write_bytes(content)
    wrapper = directory / "playbook.yml"
    wrapper.write_text(
        json.dumps(
            [
                {"ansible.builtin.import_playbook": str(bootstrap), "tags": ["always"]},
                {"ansible.builtin.import_playbook": str(playbook)},
            ]
        ),
        encoding="utf-8",
    )
    return wrapper, hashlib.sha256(content).hexdigest()


def compliance_python_bootstrap(directory: Path) -> Path:
    """Snapshot the bootstrap with a prerequisite-only preview for compliance."""
    source = bundled_playbook("bootstrap_python")
    [play] = yaml.safe_load(source.read_text(encoding="utf-8"))
    # Standalone Ansible must still stop before its unguarded playbook. Only the
    # compliance wrapper gates subsequent plays on this registered result.
    play["vars"]["kerkov_python_compliance"] = True
    snapshot = directory / "bootstrap_python.yml"
    snapshot.write_text(json.dumps([play]), encoding="utf-8")
    return snapshot


def run_directory(workspace: Path) -> Path:
    root = confined_path(workspace, "artifacts/ansible")
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="run-", dir=root))


def command_environment(directory: Path) -> dict[str, str]:
    config = directory / "ansible.cfg"
    config.write_text(
        "[defaults]\n"
        "stdout_callback = default\n"
        "callbacks_enabled = kerkov_summary\n"
        f"callback_plugins = {callback_directory()}\n"
        "host_key_checking = True\n"
        "retry_files_enabled = False\n"
        "display_args_to_stdout = False\n"
        "[inventory]\n"
        "enable_plugins = yaml, ini\n"
    )
    environment = {
        key: value
        for key, value in sanitized_subprocess_environment().items()
        if not key.startswith("ANSIBLE_")
    }
    environment.update(
        {
            "ANSIBLE_CONFIG": str(config),
            # Keep reviewed playbook and collection snapshots unchanged on import.
            "PYTHONDONTWRITEBYTECODE": "1",
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_LOCAL_TEMP": str(directory / "tmp"),
            "ANSIBLE_SSH_ARGS": "-o BatchMode=yes -o ControlMaster=no -o ControlPersist=no",
            "KERKOV_ANSIBLE_SUMMARY_FILE": str(directory / "summary.json"),
        }
    )
    return environment


class AnsibleExecutor:
    """Reuse the shared command runner for bounded, cancellable playbook runs."""

    def __init__(self, runner: CommandRunner | None = None) -> None:
        self.runner = runner or SubprocessCommandRunner()

    async def run(
        self, args: list[str], directory: Path, timeout: float
    ) -> CommandResult:
        return await self.runner.run(
            args,
            cwd=directory,
            timeout_seconds=timeout,
            log_path=directory / "ansible.log",
            environment=await asyncio.to_thread(command_environment, directory),
            display_name="Ansible playbook",
            inherit_environment=False,
        )


def load_summary(directory: Path, max_hosts: int) -> dict[str, Any]:
    with (directory / "summary.json").open("rb") as handle:
        raw = handle.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Ansible summary exceeds the 4 MiB processing limit")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("complete") is not True:
        raise ValueError("Ansible did not produce a complete recap")
    hosts = payload.get("hosts")
    if not isinstance(hosts, dict) or not hosts:
        raise ValueError("Ansible did not report any matched hosts")
    counters = (
        "ok",
        "changed",
        "failures",
        "unreachable",
        "skipped",
        "rescued",
        "ignored",
    )
    totals = dict.fromkeys(counters, 0)
    normalized: list[dict[str, Any]] = []
    for host, recap in hosts.items():
        if not isinstance(recap, dict) or not isinstance(host, str):
            raise ValueError("invalid Ansible host recap")
        counts = {}
        for counter in counters:
            value = recap.get(counter, 0)
            if type(value) is not int or value < 0:
                raise ValueError("invalid Ansible recap counters")
            counts[counter] = value
            totals[counter] += value
        normalized.append({"host": host[:256], **counts})
    normalized.sort(
        key=lambda item: (-item["unreachable"], -item["failures"], item["host"])
    )
    details: dict[str, Any] = {}
    if totals["failures"]:
        for flag in ("apt_lock_busy", "dnf_repo_unavailable"):
            if payload.get(flag) is True:
                details[flag] = True
    warnings = payload.get("role_warnings")
    if (
        isinstance(warnings, dict)
        and type(warnings.get("count")) is int
        and 0 < warnings["count"] <= totals["ok"]
        and isinstance(warnings.get("reboot_required"), bool)
    ):
        details["role_warnings"] = {
            "count": warnings["count"],
            "reboot_required": warnings["reboot_required"],
        }
    for key, fields, limit in (
        ("failed_tasks", ("host", "task", "kind"), max_hosts),
        ("changed_tasks", ("host", "task"), min(max_hosts, 12)),
    ):
        if key == "changed_tasks" and key not in payload:
            continue
        entries = payload.get(key, [])
        if not isinstance(entries, list) or any(
            not isinstance(entry, dict) for entry in entries[:limit]
        ):
            raise ValueError(f"invalid Ansible {key} recap")
        details[key] = [
            {field: str(entry.get(field, ""))[:300] for field in fields}
            for entry in entries[:limit]
        ]
        details[f"{key}_truncated"] = (
            bool(payload.get(f"{key}_truncated")) or len(entries) > limit
        )
    return {
        "host_count": len(hosts),
        "hosts": normalized[:max_hosts],
        "hosts_truncated": len(hosts) > max_hosts,
        "totals": totals,
        **details,
    }
