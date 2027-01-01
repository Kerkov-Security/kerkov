"""Select remediation for failed rules from a pinned OpenSCAP playbook."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

from kerkov.core.compliance.review import ReviewEvidence
from kerkov.core.compliance.scap_modules import SCAP_MODULES

_RULE_PREFIX = "xccdf_org.ssgproject.content_rule_"
_NESTED_TASKS = ("block", "rescue", "always")
_SHARED_FACT_MODULES = {
    "ansible.builtin.package_facts",
    "ansible.builtin.service_facts",
}


def _controls(
    evidence: ReviewEvidence, workspace: Path, assessment: dict[str, Any]
) -> list[dict[str, Any]]:
    if (
        assessment.get("engine") != "openscap"
        or assessment.get("evidence_status") != "scanned"
    ):
        raise ValueError("Use a saved assessment scanned by Kerkov")
    report, _ = evidence.load(workspace, assessment)
    return report["controls"]


def failed_scap_rules(
    evidence: ReviewEvidence, workspace: Path, assessment: dict[str, Any]
) -> set[str]:
    """Get all failed rule IDs from the complete verified report."""
    return {
        control["control_id"]
        for control in _controls(evidence, workspace, assessment)
        if control["xccdf_result"] == "fail"
    }


_TASK_DIRECTIVES = {
    *_NESTED_TASKS,
    "name",
    "tags",
    "when",
    "register",
    "changed_when",
    "failed_when",
    "ignore_errors",
    "loop",
    "loop_control",
    "with_items",
    "with_dict",
    "with_fileglob",
    "with_first_found",
    "with_list",
    "with_subelements",
    "check_mode",
    "become",
    "become_user",
    "vars",
    "environment",
    "retries",
    "delay",
    "until",
    "args",
    "no_log",
    "notify",
    "run_once",
}


def _review_reason(task: dict[str, Any], modules: set[str]) -> str | None:
    if {key.removeprefix("ansible.builtin.") for key in task} & {
        "delegate_to",
        "local_action",
        "connection",
        "action",
        "include",
        "include_tasks",
        "import_tasks",
        "include_role",
        "import_role",
        "include_vars",
        "import_playbook",
        "add_host",
        "group_by",
        "meta",
    }:
        return "This task needs a separately reviewed execution scope."
    for key in task:
        if key.startswith("ansible.builtin.") or key in _TASK_DIRECTIVES:
            continue
        if key not in SCAP_MODULES:
            return "This fix requires a fully qualified, reviewed Ansible module."
        modules.add(key)
    for group in _NESTED_TASKS:
        for child in task.get(group, []):
            reason = _review_reason(child, modules)
            if reason:
                return reason
    return None


def _access_risk(rule: str, ssh_user: str, uses_sudo: bool) -> str | None:
    if ssh_user == "root" and rule == "sshd_disable_root_login":
        return "This fix would disable the SSH login used by the workflow."
    if uses_sudo and rule in {
        "sudo_require_authentication",
        "sudo_require_reauthentication",
        "sudo_remove_no_authenticate",
        "sudo_remove_nopasswd",
        "sudoers_validate_passwd",
        "disallow_bypass_password_sudo",
        "sudo_restrict_privilege_elevation_to_authorized",
    }:
        return "Changing sudo authorization could prevent the workflow from running as root."
    if rule in {
        "accounts_password_set_max_life_existing",
        "account_disable_post_pw_expiration",
        "accounts_set_post_pw_existing",
        "accounts_no_uid_except_zero",
        "no_empty_passwords_etc_shadow",
        "no_password_auth_for_systemaccounts",
        "no_shelllogin_for_systemaccounts",
        "no_invalid_shell_accounts_unlocked",
    }:
        return "This fix could expire or lock the account used by the workflow."
    if rule.startswith(
        ("account_password_pam_faillock_", "accounts_passwords_pam_faillock_", "sssd_")
    ) or rule in {
        "enable_authselect",
        "sshd_enable_pam",
        "sshd_limit_user_access",
        "package_pam_sss_installed",
        "package_sssd_installed",
        "service_sssd_enabled",
        "sshd_use_strong_macs",
        "sshd_use_strong_kex",
        "sshd_use_approved_ciphers_ordered_stig",
        "sshd_use_approved_kex_ordered_stig",
        "sshd_use_approved_macs_ordered_stig",
        "configure_crypto_policy",
        "configure_custom_crypto_policy_cis",
    }:
        return (
            "Changing authentication or cryptographic policy could prevent SSH access."
        )
    if rule.startswith(
        (
            "package_ufw_",
            "service_ufw_",
            "package_iptables",
            "package_nftables_",
            "service_nftables_",
            "set_nftables_",
        )
    ):
        return "Changing host firewall packages or rules could interrupt the workflow's SSH connection."
    # Some loopback and SSH exception groups install firewalld themselves.
    if rule.startswith("firewalld_") or rule in {
        "firewalld-backend",
        "package_firewalld_installed",
        "service_firewalld_enabled",
        "configured_firewalld_default_deny",
        "configure_firewalld_ports",
    }:
        return "Installing or changing firewalld could interrupt the workflow's SSH connection."
    if rule in {
        "service_fapolicyd_enabled",
        "service_usbguard_enabled",
        "usbguard_generate_policy",
        "auditd_data_retention_admin_space_left_action",
        "auditd_overflow_action",
    }:
        return "This policy could interrupt access or block the remaining remediation tasks."
    return None


def _ubuntu_aide_task(task: dict[str, Any]) -> dict[str, Any]:
    # aide-common supplies aideinit, but its optional mail client pulls in Postfix.
    for module in ("ansible.builtin.package", "ansible.builtin.apt"):
        if task.get(module) == {"name": "aide", "state": "present"}:
            result = task.copy()
            del result[module]
            result["name"] = (
                f"{task['name']} (aide and aide-common without recommended packages)"
            )
            result["ansible.builtin.apt"] = {
                "name": ["aide", "aide-common"],
                "state": "present",
                "install_recommends": False,
            }
            return result
    return task


def plan_scap_fixes(
    *,
    workspace: Path,
    evidence: ReviewEvidence,
    assessment: dict[str, Any],
    pinned_playbook: bytes,
    destination: Path,
    selected: list[str] | None,
    ssh_user: str,
    uses_sudo: bool,
    os_id: str = "rhel",
) -> dict[str, Any]:
    """Write a single-host play from the matching, runnable rule task groups."""
    controls = _controls(evidence, workspace, assessment)
    tagged = {
        control["control_id"].removeprefix(_RULE_PREFIX): control["control_id"]
        for control in controls
        if control["control_id"].startswith(_RULE_PREFIX)
    }
    failed = {
        control["control_id"]: control["title"] or control["control_id"]
        for control in controls
        if control["xccdf_result"] == "fail"
    }
    if not failed:
        raise ValueError("The saved OpenSCAP assessment has no failed checks")
    try:
        source = yaml.safe_load(pinned_playbook)
    except yaml.YAMLError as exc:
        raise ValueError("The pinned OpenSCAP playbook is invalid") from exc
    if (
        not isinstance(source, list)
        or len(source) != 1
        or not isinstance(source[0], dict)
        or set(source[0]) != {"name", "hosts", "vars", "tasks"}
        or source[0]["hosts"] != "all"
        or not isinstance(source[0]["vars"], dict)
        or not isinstance(source[0]["tasks"], list)
    ):
        raise ValueError("The pinned OpenSCAP playbook has an unsupported structure")
    play = source[0]
    reasons: dict[str, str] = {}
    rule_modules: dict[str, set[str]] = defaultdict(set)
    groups: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    shared_facts: list[tuple[int, dict[str, Any]]] = []
    for index, task in enumerate(play["tasks"]):
        if os_id == "ubuntu":
            task = _ubuntu_aide_task(task)
        tags = task.get("tags", [])
        rule_ids = {tagged[tag] for tag in tags if tag in tagged}
        if not rule_ids and "always" in tags:
            modules = task.keys() - {"name", "tags"}
            if len(modules) != 1 or not modules <= _SHARED_FACT_MODULES:
                raise ValueError(
                    "The pinned OpenSCAP playbook contains an unsupported shared task"
                )
            shared_facts.append((index, task))
            continue
        for rule_id in rule_ids & failed.keys():
            groups[rule_id].append((index, task))
            if len(rule_ids) != 1:
                reasons[rule_id] = "This task is shared with another rule."
            elif reason := _review_reason(task, rule_modules[rule_id]):
                reasons[rule_id] = reason

    available = []
    manual = []
    for rule_id, title in sorted(failed.items()):
        reason = _access_risk(
            rule_id.removeprefix(_RULE_PREFIX), ssh_user, uses_sudo
        ) or reasons.get(rule_id)
        if reason or not groups[rule_id]:
            manual.append(
                {
                    "id": rule_id,
                    "title": title,
                    "reason": reason or "The pinned playbook has no matching task.",
                }
            )
        else:
            available.append(
                {
                    "id": rule_id,
                    "title": title,
                    "tasks": [task["name"] for _, task in groups[rule_id]],
                }
            )
    allowed = {rule["id"] for rule in available}
    selection = allowed if selected is None else set(selected)
    if selected is not None and (
        len(selection) != len(selected) or not selection <= allowed
    ):
        raise ValueError("Choose distinct OpenSCAP checks with available fixes")
    tasks = (
        sorted([*shared_facts, *(item for rule in selection for item in groups[rule])])
        if selection
        else []
    )
    if tasks:
        destination.write_text(
            yaml.safe_dump(
                [
                    {
                        **play,
                        "hosts": "selected_asset",
                        "tasks": [task for _, task in tasks],
                    }
                ],
                sort_keys=False,
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
    modules = {
        name: {
            "version": SCAP_MODULES[name].version,
            "sha256": SCAP_MODULES[name].sha256,
        }
        for name in sorted({name for rule in selection for name in rule_modules[rule]})
    }
    return {
        "modules": modules,
        "available": available,
        "manual": manual,
        "selected": sorted(selection),
        "task_count": len(tasks),
        "source_sha256": assessment["report_sha256"],
    }
