"""Write a bounded recap without copying module results into model output."""

import json
import os
from pathlib import Path
from typing import Any

from ansible.plugins.callback import CallbackBase


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "aggregate"
    CALLBACK_NAME = "kerkov_summary"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self) -> None:
        super().__init__()
        self.failures = []
        self.failure_count = 0
        self.changed_tasks: list[dict[str, str]] = []
        self.changed_count = 0
        self.role_warning_count = 0
        self.reboot_required = False
        self.apt_lock_busy = False
        self.dnf_repo_unavailable = False

    def _task_info(self, result: Any) -> dict[str, str]:
        hidden = result._result.get("_ansible_no_log") or result._task.no_log
        return {
            "host": result._host.get_name()[:256],
            "task": "[no_log]" if hidden else result._task.get_name()[:300],
        }

    def v2_runner_on_ok(self, result: Any) -> None:
        if result._result.get("changed"):
            self.changed_count += 1
            if len(self.changed_tasks) < 200:
                self.changed_tasks.append(self._task_info(result))
        # The pinned Lockdown role records one successful set_fact per warning.
        # Count those tasks without retaining module output or skipped task names.
        if result._task.action in {"set_fact", "ansible.builtin.set_fact"}:
            name = self._task_info(result)["task"]
            if name.startswith("lockdown_stig : ") and name.endswith(
                " | WARN | Set fact for manual task warning."
            ):
                self.role_warning_count += 1
                if name.startswith("lockdown_stig : Reboot_required |"):
                    self.reboot_required = True

    def _failure(self, result: Any, kind: str) -> None:
        self.failure_count += 1
        if (
            kind == "failed"
            and not result._task.no_log
            and not result._result.get("_ansible_no_log")
        ):
            stderr = result._result.get("stderr")
            message = result._result.get("msg")
            action = (
                getattr(result._task, "resolved_action", None) or result._task.action
            )
            if (
                isinstance(message, str)
                and action
                in {
                    "dnf",
                    "dnf5",
                    "package",
                    "ansible.builtin.dnf",
                    "ansible.builtin.dnf5",
                    "ansible.builtin.package",
                    "ansible.legacy.dnf",
                    "ansible.legacy.dnf5",
                    "ansible.legacy.package",
                }
                and any(
                    marker in message
                    for marker in (
                        "Failed to download metadata for repo",
                        "No URLs in mirrorlist",
                        "Cannot download repomd.xml",
                    )
                )
            ):
                self.dnf_repo_unavailable = True
            if (
                isinstance(stderr, str)
                and "Unable to acquire the dpkg frontend lock" in stderr
                and action
                in {
                    "apt",
                    "package",
                    "ansible.builtin.apt",
                    "ansible.builtin.package",
                    "ansible.legacy.apt",
                    "ansible.legacy.package",
                }
            ):
                self.apt_lock_busy = True
        if len(self.failures) >= 200:
            return
        self.failures.append({**self._task_info(result), "kind": kind})

    def v2_runner_on_failed(self, result: Any, ignore_errors: bool = False) -> None:
        self._failure(result, "ignored" if ignore_errors else "failed")

    def v2_runner_on_unreachable(self, result: Any) -> None:
        self._failure(result, "unreachable")

    def v2_playbook_on_stats(self, stats: Any) -> None:
        path = Path(os.environ["KERKOV_ANSIBLE_SUMMARY_FILE"])
        payload = {
            "complete": True,
            "hosts": {host: stats.summarize(host) for host in sorted(stats.processed)},
            "changed_tasks": self.changed_tasks,
            "changed_tasks_truncated": self.changed_count > len(self.changed_tasks),
            "failed_tasks": self.failures,
            "failed_tasks_truncated": self.failure_count > len(self.failures),
        }
        if self.apt_lock_busy:
            payload["apt_lock_busy"] = True
        if self.dnf_repo_unavailable:
            payload["dnf_repo_unavailable"] = True
        if self.role_warning_count:
            payload["role_warnings"] = {
                "count": self.role_warning_count,
                "reboot_required": self.reboot_required,
            }
        with path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
