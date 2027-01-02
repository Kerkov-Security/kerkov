"""Verify automatic OpenSCAP fixes preserve the workflow's SSH access."""

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from kerkov.core.automation.ansible import (
    ansible_binary,
    command_environment,
    load_summary,
)
from kerkov.core.compliance.review import ReviewEvidence
from kerkov.core.compliance.scap_fixes import (
    _apt_package_task,
    _review_reason,
    plan_scap_fixes,
)


@pytest.mark.parametrize(
    "ssh_user,uses_sudo,access_rule",
    [
        ("root", False, "sshd_disable_root_login"),
        ("audit", True, "sudo_require_authentication"),
    ],
)
def test_access_changes_require_manual_review(
    tmp_path, ssh_user, uses_sudo, access_rule
):
    sensitive = {
        "no_empty_passwords_etc_shadow",
        "accounts_set_post_pw_existing",
        "no_shelllogin_for_systemaccounts",
        "accounts_passwords_pam_faillock_deny_root",
        "enable_authselect",
        "sssd_enable_smartcards",
        "configure_crypto_policy",
        "firewalld_loopback_traffic_trusted",
        "firewalld_sshd_port_enabled",
        "package_ufw_installed",
        "package_ufw_removed",
        "package_iptables-persistent_removed",
        "service_ufw_enabled",
        "set_nftables_base_chain",
        "nftables_ensure_default_deny_policy",
        "set_ufw_default_policy",
        "ufw_rules_for_open_ports",
        "set_ip6tables_default_policy",
        "iptables_default_policy",
        "service_nftables_enabled",
        "package_pam_sss_installed",
        "sshd_use_approved_kex_ordered_stig",
        "service_fapolicyd_enabled",
        "service_usbguard_enabled",
        "usbguard_generate_policy",
    }
    if uses_sudo:
        sensitive.update(
            {
                "sudo_remove_nopasswd",
                "sudo_remove_no_authenticate",
                "sudo_require_reauthentication",
                "disallow_bypass_password_sudo",
                "sudoers_validate_passwd",
            }
        )
    rules = (
        *sorted(sensitive),
        "sshd_disable_root_login",
        "sudo_require_authentication",
        "accounts_password_set_max_life_existing",
        "account_disable_post_pw_expiration",
        "package_firewalld_installed",
        "service_firewalld_enabled",
        "fixture_safe_rule",
    )
    rule_ids = {rule: f"xccdf_org.ssgproject.content_rule_{rule}" for rule in rules}
    evidence = Mock(spec=ReviewEvidence)
    evidence.load.return_value = (
        {
            "controls": [
                {"control_id": rule_id, "title": suffix, "xccdf_result": "fail"}
                for suffix, rule_id in rule_ids.items()
            ]
        },
        {},
    )
    playbook = yaml.safe_dump(
        [
            {
                "name": "Fixture",
                "hosts": "all",
                "vars": {},
                "tasks": [
                    {"name": rule, "tags": [rule], "ansible.builtin.debug": {}}
                    for rule in rules
                ],
            }
        ]
    ).encode()
    destination = tmp_path / "remediate.yml"
    params = {
        "workspace": tmp_path,
        "evidence": evidence,
        "assessment": {
            "engine": "openscap",
            "evidence_status": "scanned",
            "report_sha256": "a" * 64,
        },
        "pinned_playbook": playbook,
        "destination": destination,
        "ssh_user": ssh_user,
        "uses_sudo": uses_sudo,
    }
    manual = {
        *(rule_ids[rule] for rule in sensitive),
        rule_ids[access_rule],
        rule_ids["accounts_password_set_max_life_existing"],
        rule_ids["account_disable_post_pw_expiration"],
        rule_ids["package_firewalld_installed"],
        rule_ids["service_firewalld_enabled"],
    }
    for rule_id in manual:
        with pytest.raises(ValueError, match="checks with available fixes"):
            plan_scap_fixes(**params, selected=[rule_id])
    assert not destination.exists()

    plan = plan_scap_fixes(**params, selected=None)
    assert {rule["id"] for rule in plan["manual"]} == manual
    assert set(plan["selected"]) == set(rule_ids.values()) - manual
    tasks = yaml.safe_load(destination.read_text())[0]["tasks"]
    assert {rule_ids[task["name"]] for task in tasks} == set(plan["selected"])


def test_automatic_fixes_require_every_task_to_be_eligible(tmp_path):
    safe = "package_aide_installed"
    mixed = "journald_storage"
    rules = [
        safe,
        mixed,
        "sshd_disable_password_authentication",
        "package_ufw_installed",
        "new_rule",
    ]
    prefix = "xccdf_org.ssgproject.content_rule_"
    evidence = Mock(spec=ReviewEvidence)
    evidence.load.return_value = (
        {
            "controls": [
                {"control_id": prefix + rule, "title": rule, "xccdf_result": "fail"}
                for rule in rules
            ]
        },
        {},
    )
    tasks = [
        {
            "name": rule,
            "tags": [rule, "low_disruption", "low_complexity", "no_reboot_needed"],
            "ansible.builtin.debug": {},
        }
        for rule in rules
    ]
    tasks.append(
        {
            "name": "Reboot",
            "tags": [mixed, "reboot_required"],
            "ansible.builtin.debug": {},
        }
    )
    destination = tmp_path / "remediate.yml"
    params = dict(
        workspace=tmp_path,
        evidence=evidence,
        assessment={
            "engine": "openscap",
            "evidence_status": "scanned",
            "report_sha256": "a" * 64,
        },
        pinned_playbook=yaml.safe_dump(
            [{"name": "Fixture", "hosts": "all", "vars": {}, "tasks": tasks}]
        ).encode(),
        destination=destination,
        ssh_user="audit",
        uses_sudo=True,
    )
    plan = plan_scap_fixes(**params, selected=None, automatic=True)
    assert plan["selected"] == [prefix + safe]
    assert plan["manual"][0]["id"] == prefix + "package_ufw_installed"
    assert yaml.safe_load(destination.read_bytes())[0]["tasks"] == [tasks[0]]
    with pytest.raises(ValueError, match="either automatic or individual"):
        plan_scap_fixes(**params, selected=[prefix + mixed], automatic=True)
    individual = plan_scap_fixes(**params, selected=[prefix + mixed])
    assert individual["selected"] == [prefix + mixed]
    assert individual["task_count"] == 2


@pytest.mark.parametrize(
    "replacement",
    [
        {"ansible.builtin.command": "unexpected command"},
        {"ansible.builtin.file": "path=/fixture state=touch"},
        {
            "ansible.builtin.package": {"name": "aide", "state": "present"},
            "changed_when": True,
        },
        {"block": [{"ansible.builtin.shell": "unexpected command"}]},
        {"ansible.builtin.command": "/usr/sbin/service auditd restart", "args": {}},
        {"block": [{"ansible.builtin.command": "/usr/sbin/service auditd restart"}]},
        {
            "ansible.builtin.command": "find -P /etc/cron.d/ -maxdepth 0 -perm /u+s,g+xwrs,o+xwrt  -type d"
        },
    ],
)
def test_new_task_implementations_require_individual_selection(tmp_path, replacement):
    rule = "package_aide_installed"
    params, tasks = _audit_tasks(tmp_path, "rhel", 9, [rule])
    del tasks[0]["ansible.builtin.debug"]
    tasks[0].update(replacement)
    params["pinned_playbook"] = _fixture_play(tasks)
    preview = plan_scap_fixes(**params, selected=None, automatic=True)
    assert not preview["selected"] and not preview["automatic_candidates"]
    assert not preview["available"][0]["automatic"]
    assert not params["destination"].exists()


@pytest.mark.parametrize(
    "options,automatic",
    [
        ({}, True),
        ({"state": "file"}, True),
        ({"state": "directory"}, True),
        ({"state": "touch"}, False),
        ({"state": "{{ action }}"}, False),
        ({"state": ["file"]}, False),
        ({"access_time": "now"}, False),
        ({"modification_time": "now"}, False),
        ({"recurse": True}, False),
    ],
)
def test_automatic_permissions_only_accept_known_file_changes(
    tmp_path, options, automatic
):
    rule = "file_permissions_crontab"
    params, tasks = _audit_tasks(tmp_path, "rhel", 9, [rule])
    del tasks[0]["ansible.builtin.debug"]
    tasks[0]["block"] = [
        {"ansible.builtin.file": {"path": "/fixture", "mode": "0600", **options}}
    ]
    params["pinned_playbook"] = _fixture_play(tasks)
    preview = plan_scap_fixes(**params, selected=None, automatic=True)
    rule_id = preview["available"][0]["id"]
    assert preview["selected"] == ([rule_id] if automatic else [])
    assert preview["automatic_candidates"] == preview["selected"]
    if not automatic:
        assert not params["destination"].exists()
        assert plan_scap_fixes(**params, selected=[rule_id])["selected"] == [rule_id]


def _fixture_play(tasks):
    return yaml.safe_dump(
        [{"name": "Fixture", "hosts": "all", "vars": {}, "tasks": tasks}]
    ).encode()


def _restart_tasks(task):
    event = task["name"].removeprefix("audit_rules_login_events_")
    first = f"augenrules_{event}_update_result"
    second = f"auditctl_{event}_update_result"
    tags = task["tags"]
    return [
        {
            "name": f"Write {event} for {result}",
            "tags": tags,
            "ansible.builtin.lineinfile": {
                "path": path,
                "line": "{{ item.rule }}",
                "regexp": "{{ item.regex }}",
                "create": True,
                "mode": 0o600,
            },
            "with_items": "{{ " + event + "_audit_rules }}",
            "register": result,
        }
        for result, path in (
            (first, "/etc/audit/rules.d/logins.rules"),
            (second, "/etc/audit/audit.rules"),
        )
    ] + [
        {
            "name": task["name"],
            "tags": tags,
            "ansible.builtin.command": "/usr/sbin/service auditd restart",
            "when": [
                '"audit" in ansible_facts.packages',
                f"{first} is changed or {second} is changed",
            ],
            "changed_when": True,
        }
    ]


def _audit_tasks(tmp_path, os_id, major, rules, *, restart=False):
    prefix = "xccdf_org.ssgproject.content_rule_"
    evidence = Mock(spec=ReviewEvidence)
    evidence.load.return_value = (
        {
            "controls": [
                {"control_id": prefix + rule, "title": rule, "xccdf_result": "fail"}
                for rule in rules
            ]
        },
        {},
    )
    tasks = [
        {
            "name": rule,
            "tags": [rule, "low_disruption", "low_complexity", "no_reboot_needed"],
            "ansible.builtin.debug": {},
        }
        for rule in rules
    ]
    if restart:
        tasks[:2] = [step for task in tasks[:2] for step in _restart_tasks(task)]
    destination = tmp_path / "remediate.yml"
    params = dict(
        workspace=tmp_path,
        evidence=evidence,
        assessment={
            "engine": "openscap",
            "evidence_status": "scanned",
            "report_sha256": "a" * 64,
        },
        pinned_playbook=_fixture_play(tasks),
        destination=destination,
        ssh_user="audit",
        uses_sudo=True,
        os_id=os_id,
        os_major=major,
    )
    return params, tasks


@pytest.mark.parametrize(
    "os_id,major,loader",
    [
        ("almalinux", 10, True),
        ("rocky", 10, True),
        ("almalinux", 9, False),
        ("rocky", 9, False),
        ("rhel", 10, False),
        ("debian", 12, False),
    ],
)
def test_audit_rules_loader_only_for_selected_watches(tmp_path, os_id, major, loader):
    prefix = "xccdf_org.ssgproject.content_rule_"
    rules = [
        "audit_rules_login_events_lastlog",
        "audit_rules_usergroup_modification_group",
        "journald_storage",
    ]
    params, tasks = _audit_tasks(tmp_path, os_id, major, rules)
    destination = params["destination"]
    plan_scap_fixes(**params, selected=[prefix + rules[2]])
    assert yaml.safe_load(destination.read_text())[0]["tasks"] == [tasks[2]]
    plan = plan_scap_fixes(**params, selected=None, automatic=True)
    actual = yaml.safe_load(destination.read_text())[0]["tasks"]
    assert plan["task_count"] == len(actual)
    assert plan["selected"] == [prefix + r for r in rules]
    assert actual[-3:] == tasks
    if not loader:
        assert actual == tasks
        return

    facts, check, install, restrict = actual[:-3]
    assert facts["ansible.builtin.package_facts"] == {"manager": "rpm"}
    assert install["when"] == "'audit-rules' not in ansible_facts.packages"
    assert install["ansible.builtin.package"] == {
        "name": "audit-rules",
        "state": "present",
    }
    expected = "/etc/audit/rules.d/audit.rules"
    assert check["ansible.builtin.stat"]["path"] == expected
    assert restrict["ansible.builtin.file"] == {
        "path": expected,
        "state": "file",
        "mode": "go-rwx",
        "follow": False,
    }
    assert restrict["when"] == [
        f"{install['register']} is changed",
        f"not {check['register']}.stat.exists",
    ]
    individual = plan_scap_fixes(**params, selected=[prefix + rules[0]])
    assert yaml.safe_load(destination.read_text())[0]["tasks"] == actual[:5]
    assert individual["available"][0]["tasks"] == [t["name"] for t in actual[:5]]
    assert individual["available"][-1]["tasks"] == [rules[2]]


def test_future_watch_is_excluded_from_current_plan(tmp_path):
    rules = [
        "package_audit_installed",
        "audit_rules_login_events_lastlog",
        "sshd_disable_root_login",
    ]
    params, _ = _audit_tasks(tmp_path, "debian", 12, rules)
    for c in params["evidence"].load.return_value[0]["controls"][1:]:
        c["xccdf_result"] = "notapplicable"
    plan = plan_scap_fixes(**params, selected=None, automatic=True)
    prefix = "xccdf_org.ssgproject.content_rule_"
    assert set(plan["automatic_candidates"]) == {prefix + r for r in rules[:2]}
    assert plan["selected"] == [prefix + rules[0]]
    assert [r["id"] for r in plan["available"]] == plan["selected"]
    assert rules[1] not in params["destination"].read_text()


@pytest.mark.parametrize("os_id", ["rhel", "almalinux", "rocky"])
def test_service_prerequisite_only_for_selected_restarts(tmp_path, os_id):
    rules = [
        "audit_rules_login_events_faillock",
        "audit_rules_login_events_lastlog",
        "journald_storage",
    ]
    params, tasks = _audit_tasks(tmp_path, os_id, 9, rules, restart=True)
    del tasks[2]["changed_when"]
    params["pinned_playbook"] = _fixture_play(tasks)
    dest = params["destination"]
    prefix = "xccdf_org.ssgproject.content_rule_"
    plan_scap_fixes(**params, selected=[prefix + rules[-1]])
    assert yaml.safe_load(dest.read_bytes())[0]["tasks"] == tasks[-1:]
    plan = plan_scap_fixes(**params, selected=None, automatic=True)
    facts, install, *rest = yaml.safe_load(dest.read_bytes())[0]["tasks"]
    assert facts["ansible.builtin.package_facts"] == {"manager": "rpm"}
    assert install["when"] == "'initscripts-service' not in ansible_facts.packages"
    assert install["ansible.builtin.package"] == {
        "name": "initscripts-service",
        "state": "present",
    }
    assert plan["task_count"] == len(rest) + 2
    for i, event in enumerate(("faillock", "lastlog")):
        first, second, restart, restore = rest[4 * i : 4 * i + 4]
        assert [first, second] == tasks[3 * i : 3 * i + 2]
        assert restart == {**tasks[3 * i + 2], "register": f"kerkov_{event}_restart"}
        assert restore["ansible.builtin.file"] == {
            "path": "/etc/audit/audit.rules",
            "state": "file",
            "follow": False,
            "mode": "go-rwx",
        }
        assert restore["when"] == [
            f"{restart['register']} is changed",
            f"auditctl_{event}_update_result is not skipped",
        ]
    assert rest[-1] == tasks[-1]
    assert [entry["tasks"] for entry in plan["available"]] == [
        [facts["name"], install["name"], *(step["name"] for step in rest[:4])],
        [facts["name"], install["name"], *(step["name"] for step in rest[4:8])],
        [rules[-1]],
    ]
    plan_scap_fixes(**params, selected=[prefix + rules[1]])
    assert yaml.safe_load(dest.read_bytes())[0]["tasks"] == [facts, install, *rest[4:8]]


@pytest.mark.parametrize(
    "step,change",
    [
        (0, {"changed_when": True}),
        (0, {"changed_when": False}),
        (1, {"check_mode": True}),
        (1, {"register": "other_result"}),
        (1, {"with_items": "{{ lastlog_audit_rules }}"}),
        (2, {"when": None}),
        (2, {"when": True}),
        (
            2,
            {
                "when": "augenrules_faillock_update_result is changed or auditctl_faillock_update_result is changed or true"
            },
        ),
        (2, {"when": ['"audit" in ansible_facts.packages']}),
        (
            2,
            {
                "when": [
                    "augenrules_lastlog_update_result is changed or auditctl_lastlog_update_result is changed"
                ]
            },
        ),
        (
            2,
            {
                "when": [
                    "augenrules_faillock_update_result is changed or auditctl_faillock_update_result is changed or true"
                ]
            },
        ),
        (2, {"loop": ["repeat", "repeat"]}),
    ],
)
def test_automatic_audit_restart_requires_matching_writes(tmp_path, step, change):
    rule = "audit_rules_login_events_faillock"
    params, tasks = _audit_tasks(tmp_path, "rhel", 9, [rule], restart=True)
    tasks[step].update(change)
    params["pinned_playbook"] = _fixture_play(tasks)
    preview = plan_scap_fixes(**params, selected=None, automatic=True)
    assert not preview["selected"] and not preview["automatic_candidates"]
    assert not params["destination"].exists()
    rule_id = preview["available"][0]["id"]
    assert plan_scap_fixes(**params, selected=[rule_id])["selected"] == [rule_id]


@pytest.mark.parametrize("step", [0, 1])
@pytest.mark.parametrize("field", ["path", "dest"])
def test_audit_restart_requires_the_expected_audit_files(tmp_path, step, field):
    rule = "audit_rules_login_events_lastlog"
    params, tasks = _audit_tasks(tmp_path, "rhel", 9, [rule], restart=True)
    tasks[step]["ansible.builtin.lineinfile"][field] = "/unrelated"
    params["pinned_playbook"] = _fixture_play(tasks)
    preview = plan_scap_fixes(**params, selected=None, automatic=True)
    assert not preview["selected"] and not preview["automatic_candidates"]
    assert not params["destination"].exists()
    plan_scap_fixes(**params, selected=[preview["available"][0]["id"]])
    assert yaml.safe_load(params["destination"].read_bytes())[0]["tasks"][2:] == tasks


@pytest.mark.parametrize("os_id, major", [("rhel", 10), ("debian", 12), ("rhel", None)])
def test_audit_restart_permissions_only_on_el9(tmp_path, os_id, major):
    params, tasks = _audit_tasks(
        tmp_path, os_id, major, ["audit_rules_login_events_lastlog"], restart=True
    )
    plan_scap_fixes(**params, selected=None, automatic=True)
    assert yaml.safe_load(params["destination"].read_bytes())[0]["tasks"] == tasks


def test_el9_login_fix_survives_audit_rule_regeneration(tmp_path: Path):
    """Simulate augenrules regenerating the combined file at 0640 on restart."""
    binary = ansible_binary()
    if not binary or sys.platform == "win32":
        pytest.skip("optional POSIX Ansible installation is unavailable")
    params, _ = _audit_tasks(
        tmp_path, "rocky", 9, ["audit_rules_login_events_faillock"], restart=True
    )
    plan_scap_fixes(**params, selected=None, automatic=True)
    play = yaml.safe_load(params["destination"].read_bytes())[0]
    play.update(gather_facts=False, become=False, connection="local")
    play["vars"] = {
        "ansible_facts": {"packages": {"audit": {}}},
        "faillock_audit_rules": [{"rule": "fixture", "regex": "^fixture$"}],
    }
    # Drop package setup and substitute a local file operation for the restart.
    play["tasks"] = play["tasks"][2:]
    for task in play["tasks"]:
        if task.pop("ansible.builtin.command", None):
            task["ansible.builtin.file"] = {"path": "audit.rules", "mode": "0640"}
        options = task.get("ansible.builtin.lineinfile") or task["ansible.builtin.file"]
        options["path"] = str(tmp_path / Path(options["path"]).name)

    fixture = tmp_path / "fixture.yml"
    fixture.write_text(yaml.safe_dump([play]))
    inventory = tmp_path / "hosts.ini"
    inventory.write_text("selected_asset\n")
    for expected_changes in (4, 0):
        result = subprocess.run(
            [binary, "-i", str(inventory), str(fixture)],
            cwd=tmp_path,
            env=command_environment(tmp_path),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "audit.rules").stat().st_mode & 0o777 == 0o600
        assert load_summary(tmp_path, 1)["totals"]["changed"] == expected_changes


def test_audit_guard_does_not_authorize_restarts_for_another_rule(tmp_path):
    params, _ = _audit_tasks(tmp_path, "rhel", 9, ["journald_storage"], restart=True)
    preview = plan_scap_fixes(**params, selected=None, automatic=True)
    assert not preview["selected"] and not preview["automatic_candidates"]
    assert not params["destination"].exists()


@pytest.mark.parametrize("os_id", ["ubuntu", "debian"])
def test_audit_install_restricts_only_a_new_regular_file(tmp_path, os_id):
    rules = [
        "package_audit_installed",
        "package_audispd-plugins_installed",
        "journald_storage",
    ]
    params, tasks = _audit_tasks(tmp_path, os_id, 12, rules)
    dest = params["destination"]
    prefix = "xccdf_org.ssgproject.content_rule_"
    plan_scap_fixes(**params, selected=[prefix + rules[-1]])
    assert yaml.safe_load(dest.read_bytes())[0]["tasks"] == tasks[-1:]
    plan = plan_scap_fixes(**params, selected=None, automatic=True)
    prior, *ordered, after, restrict = yaml.safe_load(dest.read_bytes())[0]["tasks"]
    assert ordered == tasks
    for task in [prior, after]:
        assert task["ansible.builtin.stat"]["path"] == "/etc/audit/rules.d/audit.rules"
    assert restrict["ansible.builtin.file"] == {
        "path": "/etc/audit/rules.d/audit.rules",
        "state": "file",
        "follow": False,
        "mode": "go-rwx",
    }
    assert restrict["when"] == [
        f"{after['register']}.stat.isreg | default(false)",
        f"not {prior['register']}.stat.exists",
    ]
    assert plan["task_count"] == 6
    by_id = {rule["id"]: rule["tasks"] for rule in plan["available"]}
    for rule in rules[:2]:
        assert by_id[prefix + rule] == [
            prior["name"],
            rule,
            after["name"],
            restrict["name"],
        ]
        plan_scap_fixes(**params, selected=[prefix + rule])
        selected = yaml.safe_load(dest.read_bytes())[0]["tasks"]
        assert [t["name"] for t in selected] == by_id[prefix + rule]


@pytest.mark.parametrize("module", ["ansible.builtin.apt", "ansible.builtin.package"])
@pytest.mark.parametrize("state", ["present", "absent"])
def test_apt_waits_for_unattended_upgrades_without_retrying_the_task(module, state):
    task = {
        "name": "Manage apparmor-utils",
        "when": "linux",
        "tags": ["package_apparmor-utils"],
        module: {"name": "apparmor-utils", "state": state},
    }
    updated = _apt_package_task(task)
    assert updated == {**task, module: {**task[module], "lock_timeout": 300}}
    assert "lock_timeout" not in task[module]
    for option in ({"lock_timeout": 42}, {"state": "latest"}, {"update_cache": True}):
        other = {**task, module: {**task[module], **option}}
        assert _apt_package_task(other) == other
    if state == "absent":
        removal = {**task, module: {"name": "aide", "state": state}}
        assert _apt_package_task(removal) == {
            **removal,
            module: {**removal[module], "lock_timeout": 300},
        }


@pytest.mark.parametrize("module", ["ansible.builtin.apt", "ansible.builtin.package"])
@pytest.mark.parametrize("os_id", ["ubuntu", "debian", "rhel"])
def test_apt_aide_keeps_configuration_tools_without_optional_mta(
    tmp_path, module, os_id
):
    rule = "package_aide_installed"
    rule_id = f"xccdf_org.ssgproject.content_rule_{rule}"
    evidence = Mock(spec=ReviewEvidence)
    evidence.load.return_value = (
        {
            "controls": [
                {"control_id": rule_id, "title": "AIDE", "xccdf_result": "fail"}
            ]
        },
        {},
    )
    task = {
        "name": "Install AIDE",
        "when": "linux",
        "tags": [rule],
        module: {"name": "aide", "state": "present"},
    }
    source = [{"name": "Fixture", "hosts": "all", "vars": {}, "tasks": [task]}]
    destination = tmp_path / "remediate.yml"
    plan = plan_scap_fixes(
        workspace=tmp_path,
        evidence=evidence,
        assessment={
            "engine": "openscap",
            "evidence_status": "scanned",
            "report_sha256": "b" * 64,
        },
        pinned_playbook=yaml.safe_dump(source).encode(),
        destination=destination,
        selected=[rule_id],
        ssh_user="root",
        uses_sudo=False,
        os_id=os_id,
    )
    [actual] = yaml.safe_load(destination.read_text())[0]["tasks"]
    assert plan["available"][0]["tasks"] == [actual["name"]]
    if os_id == "rhel":
        assert actual == task
        return
    assert "ansible.builtin.package" not in actual
    assert actual["when"] == task["when"]
    assert actual["tags"] == task["tags"]
    assert "aide-common" in actual["name"]
    assert actual["ansible.builtin.apt"] == {
        "name": ["aide", "aide-common"],
        "state": "present",
        "install_recommends": False,
        "lock_timeout": 300,
    }


@pytest.mark.parametrize(
    "action", ["include", "include_tasks", "import_role", "sysctl"]
)
def test_short_actions_require_manual_review_even_in_nested_tasks(action):
    assert _review_reason({"block": [{"name": "fixture", action: {}}]}, set())
