"""Select remediation for failed rules from a pinned OpenSCAP playbook."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from kerkov.core.compliance.openscap import ScapProfileUnavailable
from kerkov.core.compliance.scap_modules import SCAP_MODULES

if TYPE_CHECKING:
    from kerkov.core.compliance.review import ReviewEvidence

_RULE_PREFIX = "xccdf_org.ssgproject.content_rule_"
_NESTED_TASKS = ("block", "rescue", "always")
_SHARED_FACT_MODULES = {
    "ansible.builtin.package_facts",
    "ansible.builtin.service_facts",
}

# Upstream marks some changes to login, firewall and services low disruption.
# Keep new rules and changes requiring local policy decisions opt-in.
_AUTOMATIC_RULES = {
    "audit_rules_login_events_faillock",
    "audit_rules_login_events_faillog",
    "audit_rules_login_events_lastlog",
    "audit_rules_session_events_btmp",
    "audit_rules_session_events_utmp",
    "audit_rules_session_events_wtmp",
    "audit_rules_usergroup_modification_group",
    "audit_rules_usergroup_modification_gshadow",
    "audit_rules_usergroup_modification_opasswd",
    "audit_rules_usergroup_modification_passwd",
    "audit_rules_usergroup_modification_shadow",
    "coredump_disable_backtraces",
    "coredump_disable_storage",
    "disable_users_coredumps",
    "file_permissions_cron_d",
    "file_permissions_cron_daily",
    "file_permissions_cron_hourly",
    "file_permissions_cron_monthly",
    "file_permissions_cron_weekly",
    "file_permissions_crontab",
    "file_permissions_etc_audit_rulesd",
    "journald_compress",
    "journald_storage",
    "package_aide_installed",
    "package_apparmor-utils_installed",
    "package_audispd-plugins_installed",
    "package_audit-audispd-plugins_installed",
    "package_audit_installed",
    "package_gnutls-utils_installed",
    "package_nss-tools_installed",
    "package_rsyslog-gnutls_installed",
    "package_sequoia-sq_installed",
}
_AUTOMATIC_TAGS = {"low_disruption", "low_complexity", "no_reboot_needed"}
# A new release may change the implementation while retaining the same rule and tags.
_AUTOMATIC_MODULES = {
    "ansible.builtin.apt",
    "ansible.builtin.copy",
    "ansible.builtin.debug",
    "ansible.builtin.find",
    "ansible.builtin.lineinfile",
    "ansible.builtin.package",
    "ansible.builtin.replace",
    "ansible.builtin.set_fact",
    "ansible.builtin.stat",
    "community.general.ini_file",
}
_AUDIT_RESTART = "/usr/sbin/service auditd restart"
_AUDIT_RESTART_EVENTS = {
    "audit_rules_login_events_faillock": "faillock",
    "audit_rules_login_events_lastlog": "lastlog",
}
_AUTOMATIC_FIND_COMMANDS = {
    'find -P /etc/audit/rules.d/ -maxdepth 1 -perm /u+xs,g+xwrs,o+xwrt  -type f -regextype posix-extended -regex "^.*rules$"',
    *(
        f"find -P /etc/cron.{period}/ -maxdepth 0 -perm /u+s,g+xwrs,o+xwrt  -type d"
        for period in ("d", "hourly", "daily", "weekly", "monthly")
    ),
}
_AUDIT_WATCHES = (
    "audit_rules_login_events_",
    "audit_rules_session_events_",
    "audit_rules_usergroup_modification_",
)
_DEFAULT_RULES_FILE = "/etc/audit/rules.d/audit.rules"
_RPM_FACTS_TASK = {
    "name": "Check installed audit prerequisites in the local RPM database",
    "ansible.builtin.package_facts": {"manager": "rpm"},
}
_AUDIT_SERVICE_TASK = {
    "name": "Ensure initscripts-service is installed for the auditd restart",
    "ansible.builtin.package": {"name": "initscripts-service", "state": "present"},
    "when": "'initscripts-service' not in ansible_facts.packages",
}
_APT_AUDIT_PACKAGES = {
    "package_audit_installed",
    "package_audit-audispd-plugins_installed",
    "package_audispd-plugins_installed",
}


def _audit_file_check(name: str, register: str) -> dict[str, Any]:
    return {
        "name": name,
        "ansible.builtin.stat": {
            "path": _DEFAULT_RULES_FILE,
            "get_checksum": False,
            "get_mime": False,
        },
        "register": register,
    }


def _audit_package_tasks(
    install_loader: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # Both EL 10's separate loader and Debian's auditd can create a 0640
    # default file. Only tighten a file created during this package install.
    check = _audit_file_check(
        "Check for an existing audit.rules file", "kerkov_prior_rules"
    )
    restrict = {
        "name": "Remove group and other access from the new audit.rules file",
        "ansible.builtin.file": {
            "path": _DEFAULT_RULES_FILE,
            "state": "file",
            "follow": False,
            "mode": "go-rwx",
        },
        "when": [
            (
                "kerkov_rules_install is changed"
                if install_loader
                else "kerkov_new_rules.stat.isreg | default(false)"
            ),
            "not kerkov_prior_rules.stat.exists",
        ],
    }
    if install_loader:
        install = {
            "name": "Ensure audit-rules is installed to load the selected audit watches",
            "ansible.builtin.package": {"name": "audit-rules", "state": "present"},
            "register": "kerkov_rules_install",
            "when": "'audit-rules' not in ansible_facts.packages",
        }
        return [_RPM_FACTS_TASK, check, install, restrict], []
    after = _audit_file_check(
        "Check whether auditd created audit.rules", "kerkov_new_rules"
    )
    return [check], [after, restrict]


def is_automatic_candidate(rule_id: str) -> bool:
    """A matching ID still needs the pinned playbook and task checks at preview."""
    return (
        rule_id.startswith(_RULE_PREFIX)
        and rule_id.removeprefix(_RULE_PREFIX) in _AUTOMATIC_RULES
    )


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
    if {"ufw", "iptables", "ip6tables", "nftables"}.intersection(
        rule.replace("-", "_").split("_")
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


def _apt_package_task(task: dict[str, Any]) -> dict[str, Any]:
    for module in ("ansible.builtin.package", "ansible.builtin.apt"):
        options = task.get(module)
        if (
            not isinstance(options, dict)
            or set(options) != {"name", "state"}
            or options["state"] not in ("present", "absent")
        ):
            continue
        # Unattended upgrades can hold the dpkg frontend lock for several
        # minutes. Let apt wait for the owner without replaying any tasks.
        package = {**options, "lock_timeout": 300}
        result = task.copy()
        if options == {"name": "aide", "state": "present"}:
            # aide-common supplies aideinit, but its optional mail client pulls in Postfix.
            del result[module]
            result["name"] = (
                f"{task['name']} (aide and aide-common without recommended packages)"
            )
            module = "ansible.builtin.apt"
            package.update(name=["aide", "aide-common"], install_recommends=False)
        result[module] = package
        return result
    return task


def _profile_vars(values: Any) -> bool:
    return isinstance(values, dict) and all(
        isinstance(key, str) and not key.startswith("ansible_") for key in values
    )


def _valid_task(task: Any, depth: int = 0) -> bool:
    if (
        depth > 16
        or not isinstance(task, dict)
        or not all(isinstance(key, str) for key in task)
        or not (depth or isinstance(task.get("name"), str))
        or not _profile_vars(task.get("vars", {}))
    ):
        return False
    tags = task.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return False
    for group in _NESTED_TASKS:
        children = task.get(group, [])
        if not isinstance(children, list) or not all(
            _valid_task(child, depth + 1) for child in children
        ):
            return False
    return True


def _automatic_task(task: dict[str, Any]) -> bool:
    if task.get("changed_when", False) is not False:
        return False
    for key, value in task.items():
        if key in _NESTED_TASKS:
            if not all(_automatic_task(child) for child in value):
                return False
        elif key == "ansible.builtin.file":
            if (
                not isinstance(value, dict)
                or set(value) not in ({"path", "mode"}, {"path", "mode", "state"})
                or value.get("state", "file") not in ("file", "directory")
            ):
                return False
        elif key == "ansible.builtin.command":
            if (
                not isinstance(value, str)
                or value.strip() not in _AUTOMATIC_FIND_COMMANDS
                or task.get("changed_when") is not False
            ):
                return False
        elif key not in _AUTOMATIC_MODULES and key not in {
            "name",
            "tags",
            "when",
            "register",
            "loop",
            "with_items",
            "failed_when",
            "changed_when",
            "check_mode",
        }:
            return False
    return True


def _guarded_audit_restart(
    rule_id: str, group: list[tuple[int, dict[str, Any]]], position: int
) -> bool:
    event = _AUDIT_RESTART_EVENTS.get(rule_id.removeprefix(_RULE_PREFIX))
    if not event or position < 2:
        return False
    index, task = group[position]
    first = f"augenrules_{event}_update_result"
    second = f"auditctl_{event}_update_result"
    when = task.get("when")
    if (
        task.keys()
        - {"name", "tags", "ansible.builtin.command", "when", "changed_when"}
        or task.get("changed_when", True) is not True
        or not isinstance(when, list)
        or f"{first} is changed or {second} is changed" not in when
    ):
        return False

    # Require both results to come directly from the preceding audit writes.
    for offset, result, path in (
        (2, first, "/etc/audit/rules.d/logins.rules"),
        (1, second, "/etc/audit/audit.rules"),
    ):
        prior_index, write = group[position - offset]
        if (
            prior_index != index - offset
            or write.get("ansible.builtin.lineinfile")
            != {
                "path": path,
                "line": "{{ item.rule }}",
                "regexp": "{{ item.regex }}",
                "create": True,
                "mode": 0o600,
            }
            or write.get("register") != result
            or write.get("with_items") != "{{ " + event + "_audit_rules }}"
            or "changed_when" in write
            or "check_mode" in write
        ):
            return False
    return True


def _automatic_group(rule_id: str, group: list[tuple[int, dict[str, Any]]]) -> bool:
    for position, (_, task) in enumerate(group):
        if not _AUTOMATIC_TAGS.issubset(task["tags"]):
            return False
        if task.get("ansible.builtin.command") == _AUDIT_RESTART:
            if not _guarded_audit_restart(rule_id, group, position):
                return False
        elif not _automatic_task(task):
            return False
    return True


def _el9_login_tasks(
    event: str, group: list[tuple[int, dict[str, Any]]]
) -> list[tuple[int, dict[str, Any]]]:
    # On EL 9, augenrules can rebuild the combined file as 0640 during
    # restart. That undoes the reviewed 0600 write and triggers a second restart.
    result = []
    for index, task in group:
        if task.get("ansible.builtin.command") != _AUDIT_RESTART:
            result.append((index, task))
            continue
        restart = f"kerkov_{event}_restart"
        result.append((index, {**task, "register": restart}))
        restrict = {
            "name": f"Restore audit.rules permissions after restarting auditd for {event}",
            "ansible.builtin.file": {
                "path": "/etc/audit/audit.rules",
                "state": "file",
                "follow": False,
                "mode": "go-rwx",
            },
            "when": [
                f"{restart} is changed",
                f"auditctl_{event}_update_result is not skipped",
            ],
        }
        result.append((index, restrict))
    return result


def validated_scap_play(pinned_playbook: bytes) -> dict[str, Any]:
    """Require the known profile play format before publishing or selecting tasks."""
    try:
        source = yaml.safe_load(pinned_playbook)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError("The pinned OpenSCAP playbook is invalid") from exc
    if (
        not isinstance(source, list)
        or len(source) != 1
        or not isinstance(source[0], dict)
        or set(source[0]) != {"name", "hosts", "vars", "tasks"}
        or source[0]["hosts"] != "all"
        or not _profile_vars(source[0]["vars"])
        or not isinstance(source[0]["tasks"], list)
        or not source[0]["tasks"]
        or not all(_valid_task(task) for task in source[0]["tasks"])
    ):
        raise ScapProfileUnavailable(
            "The pinned OpenSCAP playbook has an unsupported structure"
        )
    return source[0]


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
    os_major: int | None = None,
    automatic: bool = False,
) -> dict[str, Any]:
    """Write a single-host play from the matching, runnable rule task groups."""
    if automatic and selected is not None:
        raise ValueError("Choose either automatic or individual OpenSCAP fixes")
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
    candidates = {
        rule_id for rule_id in tagged.values() if is_automatic_candidate(rule_id)
    }
    inspect_rules = candidates | failed.keys()
    play = validated_scap_play(pinned_playbook)
    reasons: dict[str, str] = {}
    rule_modules: dict[str, set[str]] = defaultdict(set)
    groups: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    shared_facts: list[tuple[int, dict[str, Any]]] = []
    for index, task in enumerate(play["tasks"]):
        if os_id in {"ubuntu", "debian"}:
            task = _apt_package_task(task)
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
        for rule_id in rule_ids & inspect_rules:
            groups[rule_id].append((index, task))
            if len(rule_ids) != 1:
                reasons[rule_id] = "This task is shared with another rule."
            elif reason := _review_reason(task, rule_modules[rule_id]):
                reasons[rule_id] = reason

    # Verification can make previously inapplicable checks fail. Only offer
    # another pass if the same pinned play has eligible tasks for those checks.
    eligible = {
        rule_id
        for rule_id in candidates
        if groups[rule_id]
        and rule_id not in reasons
        and not _access_risk(rule_id.removeprefix(_RULE_PREFIX), ssh_user, uses_sudo)
        and _automatic_group(rule_id, groups[rule_id])
    }
    available = []
    manual = []
    install_loader = os_id in {"almalinux", "rocky"} and os_major == 10
    before_audit, after_audit = _audit_package_tasks(install_loader)
    audit_packages: set[str] = set()
    restart_audit: set[str] = set()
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
            suffix = rule_id.removeprefix(_RULE_PREFIX)
            if (
                os_id in {"rhel", "almalinux", "rocky"}
                and os_major == 9
                and any(
                    task.get("ansible.builtin.command") == _AUDIT_RESTART
                    for _, task in groups[rule_id]
                )
            ):
                restart_audit.add(rule_id)
                if rule_id in eligible:
                    groups[rule_id] = _el9_login_tasks(
                        _AUDIT_RESTART_EVENTS[suffix], groups[rule_id]
                    )
            task_names = [task["name"] for _, task in groups[rule_id]]
            if rule_id in restart_audit:
                task_names[:0] = [_RPM_FACTS_TASK["name"], _AUDIT_SERVICE_TASK["name"]]
            if (install_loader and suffix.startswith(_AUDIT_WATCHES)) or (
                os_id in {"debian", "ubuntu"} and suffix in _APT_AUDIT_PACKAGES
            ):
                audit_packages.add(rule_id)
                task_names[:0] = [task["name"] for task in before_audit]
                task_names.extend(task["name"] for task in after_audit)
            available.append(
                {
                    "id": rule_id,
                    "title": title,
                    "automatic": rule_id in eligible,
                    "tasks": task_names,
                }
            )
    allowed = {rule["id"] for rule in available}
    selection = allowed if selected is None else set(selected)
    if automatic:
        selection = {rule["id"] for rule in available if rule["automatic"]}
    if selected is not None and (
        len(selection) != len(selected) or not selection <= allowed
    ):
        raise ValueError("Choose distinct OpenSCAP checks with available fixes")
    tasks = before_audit if selection & audit_packages else []
    if selection & restart_audit:
        tasks.extend([_RPM_FACTS_TASK, _AUDIT_SERVICE_TASK])
    if selection:
        # An EL 9 permission task shares the restart's index and must stay after it.
        ordered = sorted(
            [*shared_facts, *(item for rule in selection for item in groups[rule])],
            key=lambda item: item[0],
        )
        tasks.extend(task for _, task in ordered)
        if selection & audit_packages:
            tasks.extend(after_audit)
        destination.write_text(
            yaml.safe_dump(
                [
                    {
                        **play,
                        "hosts": "selected_asset",
                        "tasks": tasks,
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
        "automatic": automatic,
        "automatic_candidates": sorted(eligible),
        "manual": manual,
        "selected": sorted(selection),
        "task_count": len(tasks),
        "source_sha256": assessment["report_sha256"],
    }
