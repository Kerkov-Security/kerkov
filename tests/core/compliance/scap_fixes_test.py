"""Verify automatic OpenSCAP fixes preserve the workflow's SSH access."""

from unittest.mock import Mock

import pytest
import yaml

from kerkov.core.compliance.review import ReviewEvidence
from kerkov.core.compliance.scap_fixes import _review_reason, plan_scap_fixes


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


@pytest.mark.parametrize("module", ["ansible.builtin.apt", "ansible.builtin.package"])
@pytest.mark.parametrize("os_id", ["ubuntu", "rhel"])
def test_ubuntu_aide_keeps_configuration_tools_without_optional_mta(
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
    }


@pytest.mark.parametrize(
    "action", ["include", "include_tasks", "import_role", "sysctl"]
)
def test_short_actions_require_manual_review_even_in_nested_tasks(action):
    assert _review_reason({"block": [{"name": "fixture", action: {}}]}, set())
