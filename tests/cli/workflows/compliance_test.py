"""Terminal compliance runs: setup prompts, derived requests and the gated turn."""

import asyncio
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from kerkov.cli.input_manager import InputManager
from kerkov.cli.input_parser import InputParser
from kerkov.cli.messages.workflow_message import WorkflowMessage
from kerkov.cli.workflows import compliance
from kerkov.cli.workflows.compliance import (
    SetupCancelled,
    TerminalObserver,
    apply_request,
    collect_request,
    handle,
    reassess_request,
    start_run,
)
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.compliance.baselines import builtin_baselines
from kerkov.core.compliance.profile_sources import profile_catalog
from kerkov.core.compliance.recommendation import BENCHMARKS, profile_goal
from kerkov.core.compliance.scap_catalog import scap_catalog
from kerkov.core.compliance.workflows import WorkflowRequest, WorkflowStore, new_record
from kerkov.core.knowledge_base.models import LedgerEntry, LedgerSection
from kerkov.core.session.mode_manager import ModeManager
from kerkov.core.session.modes import ModeType
from kerkov.core.workflows.registry import COMPLIANCE_WORKFLOW
from kerkov.tools.base_tool import ToolResult
from tests.core.workflows import compliance_run_test as runs
from tests.core.workflows.recording import RecordingSink


def _create_mock_rows(with_access=True):
    rows = [
        LedgerEntry(
            id=1,
            engagement_id="root",
            section=LedgerSection.ASSETS,
            entry={"kind": "ip", "value": "192.0.2.1", "name": "web"},
        ),
        LedgerEntry(
            id=2,
            engagement_id="root",
            section=LedgerSection.ASSETS,
            entry={"kind": "url", "value": "https://example.com"},
        ),
    ]
    if with_access:
        rows.append(
            LedgerEntry(
                id=3,
                engagement_id="root",
                section=LedgerSection.CREDENTIALS,
                entry={
                    "kind": "ssh",
                    "host": "192.0.2.1",
                    "username": "audit",
                    "port": 2222,
                    "private_key_file": "/keys/audit",
                    "known_hosts_file": "/keys/known_hosts",
                    "sudo": False,
                },
            )
        )
    return rows


def _create_mock_cli(choices=(), texts=None, rows=None, ledger=True):
    """A CLI stand-in whose pickers answer `choices` in order.

    Text prompts accept their prefilled default unless `texts` maps the label.
    """
    texts = texts or {}
    asked = []

    async def get_text(prompt, default=""):
        label = prompt.removeprefix("<b>").split(":</b>")[0]
        asked.append(label)
        return texts.get(label, default)

    store = (
        SimpleNamespace(
            list=AsyncMock(return_value=_create_mock_rows() if rows is None else rows)
        )
        if ledger
        else None
    )
    manager = ModeManager()
    manager.switch_mode(mode_type=ModeType.PURPLE)
    cli = SimpleNamespace(
        console=Console(record=True, width=160, color_system=None),
        input_manager=SimpleNamespace(
            choose=AsyncMock(side_effect=list(choices)),
            get_text=get_text,
            interrupt_requested=asyncio.Event(),
            reset_interrupt=MagicMock(),
            start_watching_for_interrupt=MagicMock(),
            stop_watching_for_interrupt=MagicMock(),
        ),
        get_resource_ledger=lambda: store,
        mode_manager=manager,
        tool_approval_helper=SimpleNamespace(non_interactive_auto_approve=False),
        require_provider=lambda: True,
        config=SimpleNamespace(execution_enabled=True),
        engagement_store=SimpleNamespace(engagement_id="root"),
        message_queue=None,
        interactive_approval=MagicMock(),
        output_sink=RecordingSink(),
        run_workflow_turn=AsyncMock(),
        _hold_queued_messages=MagicMock(),
        _append_message_to_conversation=MagicMock(),
    )
    cli.asked = asked
    return cli


def _create_mock_request(action="preview", **updates):
    return WorkflowRequest.model_validate(
        {
            "action": action,
            "resource_id": 1,
            "baseline_id": builtin_baselines()[0]["id"],
            "scan": {
                "host": "192.0.2.1",
                "user": "root",
                "profile": builtin_baselines()[0]["profile"],
                "private_key_file": "/keys/root",
                "known_hosts_file": "/keys/known_hosts",
            },
            **updates,
        }
    )


def test_collect_prefills_recorded_ssh_access_for_a_baseline_preview():
    baseline = builtin_baselines()[0]
    cli = _create_mock_cli(choices=["1", baseline["id"], "0", "no"])
    request = asyncio.run(collect_request(cli, "preview"))
    hosts = cli.input_manager.choose.await_args_list[0].args[1]
    assert cli.input_manager.choose.await_args_list[0].kwargs["filter_hint"]
    assert cli.input_manager.choose.await_args_list[1].kwargs["filter_hint"]
    # A URL resource cannot be assessed over SSH, so it is not offered.
    assert hosts == [("1", "#1 192.0.2.1 — web (asset)")]
    assert request.action == "preview"
    assert request.baseline_id == baseline["id"]
    assert request.scan.user == "audit" and request.scan.port == 2222
    assert request.scan.private_key_file == "/keys/audit"
    assert request.scan.sudo is False
    assert request.scan.profile == baseline["profile"]
    assert request.remediation is None and request.bootstrap_python is True
    assert "Apply can install missing Python 3" in cli.console.export_text()


def test_collect_custom_profile_assess_skips_remediation_prompts():
    cli = _create_mock_cli(
        choices=["1", compliance.CUSTOM, "yes"],
        texts={
            "SSH user": "root",
            "Private key file": "/k",
            "Trusted known_hosts file": "/kh",
            "Profile project directory": "/profiles/custom",
        },
        rows=_create_mock_rows(with_access=False),
    )
    request = asyncio.run(collect_request(cli, "assess"))
    assert request.baseline_id is None
    assert request.scan.profile == "/profiles/custom"
    assert request.scan.inputs_file is None
    assert request.scan.port == 22
    assert "Saved Ansible profile" not in cli.asked
    assert request.bootstrap_python is False
    assert "Apply can install" not in cli.console.export_text()


@pytest.mark.parametrize("preset", scap_catalog(), ids=lambda preset: preset["id"])
def test_assess_offers_every_scap_profile(tmp_path, preset):
    goal = profile_goal(preset["id"])
    cli = _create_mock_cli(choices=["1", goal, preset["id"], "0", "yes"])
    start = _assess(cli, "/assess", tmp_path)
    menu, profiles = cli.input_manager.choose.await_args_list[1:3]
    assert menu.args[0] == "Benchmark"
    assert [name for _, name in menu.args[1][: menu.kwargs["initial_count"]]] == [
        *BENCHMARKS.values(),
        "Other profiles",
    ]
    options = dict(profiles.args[1])
    assert all(profile_goal(key) == goal for key in options if key != "back")
    assert preset["name"] in options[preset["id"]]
    request = start.await_args.args[2]
    assert request.scap_preset_id == preset["id"]
    assert request.scan.profile == preset["filename"]
    if preset["release"] == "latest":
        assert request.scan.openscap is None
        assert "sha256" not in preset["openscap"]
    else:
        assert request.scan.openscap.model_dump() == preset["openscap"]
    assert request.scan.user == "audit" and request.scan.port == 2222
    assert request.baseline_id is request.remediation is None
    assert not request.bootstrap_python
    assert "Profile project directory" not in cli.asked


def test_benchmark_picker_can_go_back_and_choose_other_profiles():
    baseline = builtin_baselines()[0]
    cli = _create_mock_cli(
        choices=["1", "pci", "back", "other", baseline["id"], "0", "yes"]
    )
    request = asyncio.run(collect_request(cli, "assess"))
    assert request.baseline_id == baseline["id"]
    choices = dict(cli.input_manager.choose.await_args_list[4].args[1])
    assert compliance.CUSTOM in choices
    assert not any(item["id"] in choices for item in scap_catalog())


def test_escape_from_benchmark_profile_list_stops_before_ssh():
    cli = _create_mock_cli(choices=["1", "stig", None])
    with pytest.raises(SetupCancelled):
        asyncio.run(collect_request(cli, "assess"))
    assert not cli.asked


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ("\x1b[B\r", "stig"),
        ("\x1b[B\x1b[B\r", "pci"),
        ("rhel 10 cis\r", "rhel10"),
        ("rhel 10 cis level  1\x1b[B\r", "rhel10"),
        ("rhel 10 cis level 2\r", "rhel10-l2"),
        ("rhel 10 cis\x15\r", "cis"),
    ],
)
def test_terminal_benchmark_shortcuts_preserve_direct_profile_search(keys, expected):
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
    ):
        manager = InputManager(MagicMock())
        pipe.send_text(keys)
        value = asyncio.run(
            asyncio.wait_for(
                manager.choose(
                    "Benchmark",
                    [
                        ("cis", "CIS"),
                        ("stig", "STIG"),
                        ("pci", "PCI DSS"),
                        ("other", "Other profiles"),
                        ("rhel10", "CIS Level 1 Server · RHEL 10"),
                        ("rhel10-l2", "CIS Level 2 Server · RHEL 10 · SSG 0.1.83"),
                    ],
                    filter_hint="Search all profiles",
                    initial_count=4,
                ),
                4,
            )
        )
        assert value == expected
        assert not manager.is_switcher_active


def test_assess_rechecks_the_selected_prepared_stig_project(tmp_path):
    entry = next(
        item for item in profile_catalog() if item["id"] == "mitre-rhel-9-stig"
    )
    project = {
        "url": entry["url"],
        "commit": "a" * 40,
        "profile": str(tmp_path / "prepared"),
    }
    cli = _create_mock_cli(choices=["1", "stig", entry["id"], "0", "yes"] * 2)
    cli.config.compliance_projects_dir = tmp_path
    with patch.object(compliance, "ProfileProjects") as projects:
        cache = projects.return_value
        cache.list.return_value = [project]
        cache.get.return_value = project
        request = asyncio.run(collect_request(cli, "assess"))
        cache.get.assert_called_once_with(entry["url"], verify=True)
        options = dict(cli.input_manager.choose.await_args_list[2].args[1])
        assert entry["name"] in options[entry["id"]]
        assert request.scan.profile == project["profile"]
        assert request.baseline_id is request.scan.openscap is None
        assert "Profile project directory" not in cli.asked
        cache.get.return_value = {**project, "commit": "b" * 40}
        with pytest.raises(ValueError, match="prepared profile changed"):
            asyncio.run(collect_request(cli, "assess"))


def test_collect_custom_profile_preview_asks_for_the_ansible_plan():
    cli = _create_mock_cli(
        choices=["1", compliance.CUSTOM, compliance.MANUAL, "yes"],
        texts={
            "SSH user": "root",
            "Private key file": "/k",
            "Trusted known_hosts file": "/kh",
            "Profile project directory": "/profiles/custom",
            "Saved Ansible profile": "lab",
            "Playbook": "harden",
            "Ansible host alias": "web1",
        },
    )
    request = asyncio.run(collect_request(cli, "preview"))
    assert cli.asked[-4:] == [
        "Saved Ansible profile",
        "Playbook",
        "Ansible host alias",
        "Variables file (optional)",
    ]
    assert request.remediation.profile == "lab"
    assert request.remediation.limit == "web1"
    assert request.remediation.check is True
    assert request.remediation.bootstrap_python is True
    assert request.bootstrap_python is True


def test_collect_refuses_inventory_groups_and_needs_a_recorded_host():
    cli = _create_mock_cli(
        choices=["1", compliance.CUSTOM, compliance.MANUAL, "yes"],
        texts={
            "SSH user": "root",
            "Private key file": "/k",
            "Trusted known_hosts file": "/kh",
            "Profile project directory": "/p",
            "Saved Ansible profile": "lab",
            "Playbook": "harden",
            "Ansible host alias": "all",
        },
    )
    with pytest.raises(ValueError, match="single host alias"):
        asyncio.run(collect_request(cli, "preview"))
    with pytest.raises(ValueError, match="/asset add ip.* /asset add domain.* /assess"):
        asyncio.run(collect_request(_create_mock_cli(ledger=False), "assess"))
    with pytest.raises(ValueError, match="No IP or domain asset.* /asset add ip"):
        asyncio.run(collect_request(_create_mock_cli(rows=[]), "assess"))


def test_escape_at_a_picker_cancels_setup():
    cli = _create_mock_cli(choices=[None])
    with pytest.raises(SetupCancelled):
        asyncio.run(collect_request(cli, "assess"))


@pytest.mark.parametrize("bootstrap", [False, True])
def test_apply_reissues_the_preview_with_a_matching_signature(bootstrap):
    preview = _create_mock_request(
        "preview",
        baseline_id=None,
        bootstrap_python=bootstrap,
        remediation={
            "profile": "lab",
            "playbook": "harden",
            "limit": "web1",
            "bootstrap_python": bootstrap,
        },
    )
    preview.remediation.check = True
    record = new_record(preview, "Custom")
    record["status"] = "previewed"
    request = apply_request(record)
    assert request.action == "apply"
    assert request.preview_id == record["id"]
    assert request.remediation.check is False
    assert request.bootstrap_python is bootstrap
    assert request.remediation.bootstrap_python is bootstrap
    assert request.signature() == record["signature"]
    record["status"] = "attention"
    with pytest.raises(ValueError, match="Only a completed preview"):
        apply_request(record)


def test_reassess_keeps_the_asset_and_scan_settings_but_drops_remediation():
    record = new_record(_create_mock_request("apply", bootstrap_python=True), "B")
    with pytest.raises(ValueError, match="no prepared profile"):
        reassess_request(record)
    record["plan"] = {"profile": "/ws/plan/profile"}
    request = reassess_request(record)
    assert request.action == "assess"
    assert request.assessment_of == record["id"]
    assert request.bootstrap_python is False and request.preview_id is None
    assert request.resource_id == 1
    original = WorkflowRequest.model_validate(record["request"])
    assert request.scan_settings() == original.scan_settings()


def test_community_apply_preserves_the_selection_and_reassessment_clears_it():
    request = _create_mock_request(
        baseline_id=None, community_fixes_of="a" * 32, community_fix_id="os_hardening"
    )
    record = new_record(request, "Linux hardening")
    record.update(status="previewed", plan={"profile": "/ws/profile"})
    apply = apply_request(record)
    assert apply.signature() == request.signature()
    assert apply.community_fix_id == "os_hardening"
    assert apply.community_fixes_of == "a" * 32
    reassess = reassess_request(record)
    assert reassess.community_fix_id is reassess.community_fixes_of is None
    assert reassess.signature() == _create_mock_request(baseline_id=None).signature()


def test_observer_narrates_each_stage_once_and_escapes_markup():
    sink = RecordingSink()
    observer = TerminalObserver(sink)
    observer.updated({"stage": "readiness", "detail": "Checking [bold]x[/bold]"})
    observer.updated({"stage": "readiness", "detail": "Still checking"})
    observer.updated({"stage": "assessment", "detail": "Ready"})
    observer.updated({"stage": "finished", "detail": "Done"})
    assert sink.infos == [
        "Compliance readiness: Checking \\[bold]x\\[/bold]",
        "Compliance assessment: Ready",
    ]


def _handle(cli, line, workspace=None, *, styles=False):
    with patch.object(compliance, "get_current_workspace", return_value=workspace):
        asyncio.run(handle(cli, COMPLIANCE_WORKFLOW, line.split()))
    return cli.console.export_text(styles=styles)


def test_runs_are_refused_under_one_shot_auto_approval():
    cli = _create_mock_cli()
    cli.tool_approval_helper.non_interactive_auto_approve = True
    with pytest.raises(ValueError, match="interactive CLI"):
        _handle(cli, "assess")
    cli.input_manager.choose.assert_not_awaited()


def _assess(cli, line, workspace):
    message = InputParser.parse_for_message_type(line)
    assert isinstance(message, WorkflowMessage)
    with (
        patch.object(compliance, "get_current_workspace", return_value=workspace),
        patch.object(compliance, "start_run", new_callable=AsyncMock) as start,
    ):
        asyncio.run(message.execute(cli))
    return start


def _save_assessment(workspace, **updates):
    record = new_record(_create_mock_request("assess"), "Linux")
    record.update(
        plan={"profile": "/ws/plan/profile", "files": {"profile_sha256": "abc"}},
        status="failed",
    )
    record.update(updates)
    WorkflowStore(workspace).save(record)
    return record


def test_history_highlights_host_actions_without_run_ids(tmp_path):
    cli = _create_mock_cli()
    assert "\x1b[1m/assess\x1b[0m" in _handle(cli, "runs", tmp_path, styles=True)
    record = _save_assessment(tmp_path, id="a" * 32)
    _save_assessment(tmp_path, id="a" * 31 + "b")
    listing = _handle(cli, "runs", tmp_path, styles=True)
    assert "\x1b[1m/assess review\x1b[0m" in listing
    shown = _handle(cli, f"show {record['id']}", tmp_path, styles=True)
    assert "\x1b[1m/assess restart\x1b[0m" in shown
    assert record["id"] not in shown
    cli.run_workflow_turn.assert_not_awaited()


def test_attention_recommends_review_and_a_scan_only_recheck(tmp_path):
    record = _save_assessment(tmp_path, status="attention")
    text = _handle(_create_mock_cli(), f"show {record['id']}", tmp_path)
    assert "Review the evidence" in text
    assert "/workflow compliance reassess 192.0.2.1:22" in text
    assert "/workflow compliance preview" not in text
    assert "/workflow compliance apply" not in text


def _save_scap_assessment(workspace, preset=None, *, port=22):
    preset = preset or scap_catalog()[0]
    settings = {"sha256": "a" * 64, **preset["openscap"]}
    request = _create_mock_request(
        "assess",
        baseline_id=None,
        scap_preset_id=preset["id"],
        scan={
            **_create_mock_request().scan.model_dump(),
            "port": port,
            "profile": preset["filename"],
            "openscap": settings,
        },
    )
    record = new_record(request, preset["name"])
    record.update(
        status="attention",
        plan={
            "profile": "/ws/scan.xml",
            "files": {"profile_sha256": settings["sha256"]},
            "scap_source": {"datastream_sha256": settings["sha256"]},
        },
        before={
            "engine": "openscap",
            "evidence_status": "scanned",
            "xccdf_counts": {"fail": 3},
        },
    )
    WorkflowStore(workspace).save(record)
    return record


def test_fix_picker_uses_the_selected_host_and_scan_without_an_id(tmp_path):
    first = _save_scap_assessment(tmp_path, port=2251)
    second = _save_scap_assessment(tmp_path, port=2252)
    _save_assessment(tmp_path, status="attention")
    _save_assessment(tmp_path, status="failed")
    cli = _create_mock_cli(choices=[first["id"]])
    with patch.object(
        compliance, "start_run", new=AsyncMock(return_value={"status": "blocked"})
    ) as start:
        _handle(cli, "fix", tmp_path)
    picker = cli.input_manager.choose.await_args
    assert "apply and verify" in picker.args[0]
    assert picker.kwargs["filter_hint"]
    options = dict(picker.args[1])
    assert set(options) == {first["id"], second["id"]}
    assert "192.0.2.1:2251" in options[first["id"]]
    assert "192.0.2.1:2252" in options[second["id"]]
    assert first["label"] in options[first["id"]]
    assert first["id"][:8] not in options[first["id"]]
    assert "UTC" in options[first["id"]]
    assert "/keys/" not in str(options)
    start.assert_awaited_once()
    request = start.await_args.args[2]
    assert request.scan.port == 2251
    assert request.scap_fixes_of == first["id"]
    assert request.action == "preview" and request.scap_selection == "automatic"


@pytest.mark.parametrize("offer", [True, False])
def test_fix_picker_prefers_verified_rescan_over_superseded_scan(tmp_path, offer):
    assessment = _save_scap_assessment(tmp_path)
    prior = {
        **assessment,
        "id": "c" * 32,
        "after": assessment["before"],
        "request": {
            **assessment["request"],
            "action": "apply",
            "scap_fixes_of": assessment["id"],
            "scap_rule_ids": ["install"],
            "preview_id": "b" * 32,
        },
    }
    if offer:
        prior["scap_followup"] = ["watch", "audit"]
    WorkflowStore(tmp_path).save(prior)
    cli = _create_mock_cli(choices=[prior["id"]])
    with patch.object(
        compliance, "start_run", new=AsyncMock(return_value={"status": "blocked"})
    ) as start:
        if not offer:
            with pytest.raises(ValueError, match="No matching assessment"):
                _handle(cli, "fix", tmp_path)
            start.assert_not_awaited()
            cli.input_manager.choose.assert_not_awaited()
            return
        _handle(cli, "fix", tmp_path)
    options = dict(cli.input_manager.choose.await_args.args[1])
    assert list(options) == [prior["id"]]
    assert "Rescan (2 new automatic fixes)" in options[prior["id"]]
    assert "Apply (1 selected)" in compliance._run_option(prior)
    request = start.await_args.args[2]
    assert request.action == "preview" and request.scap_selection == "automatic"
    assert request.scap_fixes_of == prior["id"]
    assert not request.scap_rule_ids and not request.preview_id


def test_manual_only_scan_keeps_review_and_hides_automatic_fixes(tmp_path):
    record = _save_scap_assessment(tmp_path)
    record["before"]["has_automatic_candidates"] = False
    WorkflowStore(tmp_path).save(record)
    cli = _create_mock_cli(choices=[record["id"]])
    with pytest.raises(ValueError, match="No matching assessment.* /assess review"):
        _handle(cli, "fix", tmp_path)
    cli.input_manager.choose.assert_not_awaited()
    _assess(cli, "/assess review", tmp_path).assert_not_awaited()
    text = cli.console.export_text()
    assert "No remaining failures match" in text
    assert "/workflow compliance preview" in text
    assert "/assess fix" not in text


def test_fix_picker_requires_a_choice_even_for_one_scan(tmp_path):
    cli = _create_mock_cli(choices=[None])
    _save_scap_assessment(tmp_path)
    start = _assess(cli, "/assess fix", tmp_path)
    start.assert_not_awaited()
    assert "setup cancelled" in cli.console.export_text()
    cli.input_manager.choose.assert_awaited_once()


def test_host_shortcut_never_guesses_a_port_or_benchmark(tmp_path):
    one = _save_scap_assessment(tmp_path, port=2251)
    two = _save_scap_assessment(tmp_path, scap_catalog()[1], port=2251)
    other = _save_scap_assessment(tmp_path, port=2252)
    cli = _create_mock_cli(choices=[None, None])
    _assess(cli, "/assess fix 192.0.2.1:22", tmp_path).assert_not_awaited()
    cli.input_manager.choose.assert_not_awaited()
    _assess(cli, "/assess fix 192.0.2.1:2251", tmp_path).assert_not_awaited()
    matching = dict(cli.input_manager.choose.await_args.args[1])
    assert set(matching) == {one["id"], two["id"]}
    assert one["label"] in matching[one["id"]]
    assert two["label"] in matching[two["id"]]
    _assess(cli, "/assess fix 192.0.2.1", tmp_path).assert_not_awaited()
    assert other["id"] in dict(cli.input_manager.choose.await_args.args[1])


def test_review_shortcut_is_read_only_and_handles_ipv6(tmp_path):
    record = _save_scap_assessment(tmp_path, port=2251)
    record["request"]["scan"]["host"] = "2001:db8::1"
    WorkflowStore(tmp_path).save(record)
    cli = _create_mock_cli(choices=[record["id"]])
    cli.require_provider = MagicMock(return_value=False)
    _assess(cli, "/assess review [2001:db8::1]:2251", tmp_path).assert_not_awaited()
    cli.require_provider.assert_not_called()
    options = dict(cli.input_manager.choose.await_args.args[1])
    assert "[2001:db8::1]:2251" in options[record["id"]]
    assert record["id"] not in cli.console.export_text()


@pytest.mark.parametrize("choice", ["cancel", "apply"])
def test_host_apply_reviews_only_the_chosen_preview(tmp_path, choice):
    previews = []
    for changes in ("Set ownership", "Set permissions"):
        record = new_record(_create_mock_request("preview"), "Linux")
        record.update(
            status="previewed",
            plan={
                "changes": changes,
                "profile": "profile",
                "files": {"playbook": "pinned"},
                "remediation": {"check": True},
            },
        )
        WorkflowStore(tmp_path).save(record)
        previews.append(record)
    cli = _create_mock_cli(choices=[previews[0]["id"], choice])
    start = _assess(cli, "/workflow compliance apply 192.0.2.1:22", tmp_path)
    text = cli.console.export_text()
    assert "Set ownership" in text and "Set permissions" not in text
    confirm = cli.input_manager.choose.await_args
    assert "192.0.2.1:22" in confirm.args[0] and confirm.args[1][0][0] == "cancel"
    if choice == "apply":
        start.assert_awaited_once()
        assert start.await_args.args[2].preview_id == previews[0]["id"]
    else:
        start.assert_not_awaited()


def test_hexadecimal_host_cannot_apply_another_hosts_legacy_preview(tmp_path):
    record = new_record(_create_mock_request("preview"), "Linux")
    record.update(id="deadbeef" + "a" * 24, status="previewed")
    store = WorkflowStore(tmp_path)
    store.save(record)
    other = _save_assessment(tmp_path)
    other["request"]["scan"]["host"] = "DEADBEEF"
    store.save(other)
    cli = _create_mock_cli()
    _assess(cli, "/workflow compliance apply deadbeef", tmp_path).assert_not_awaited()
    assert "Include the SSH port" in cli.console.export_text()


def test_changed_host_while_picker_is_open_cannot_start_a_fix(tmp_path):
    record = _save_scap_assessment(tmp_path)
    cli = _create_mock_cli()

    async def switch(*args, **kwargs):
        record["request"]["scan"]["port"] = 2252
        WorkflowStore(tmp_path).save(record)
        return record["id"]

    cli.input_manager.choose.side_effect = switch
    _assess(cli, "/assess fix", tmp_path).assert_not_awaited()
    assert "Saved results changed" in cli.console.export_text()


def test_fix_picker_stops_on_engagement_switch(tmp_path):
    scan = _save_scap_assessment(tmp_path)
    cli = _create_mock_cli(choices=[scan["id"]])
    with (
        patch.object(compliance, "get_current_workspace", return_value=tmp_path) as ws,
        patch.object(compliance, "start_run", new_callable=AsyncMock) as start,
    ):

        async def switch(*args, **kwargs):
            ws.return_value = tmp_path / "other"
            return scan["id"]

        cli.input_manager.choose.side_effect = switch
        with pytest.raises(ValueError, match="engagement changed"):
            asyncio.run(handle(cli, COMPLIANCE_WORKFLOW, ["fix"]))
    start.assert_not_awaited()


def test_fix_picker_requires_a_usable_scan_and_an_interactive_session(tmp_path):
    cli = _create_mock_cli()
    _save_assessment(tmp_path, status="attention")
    with pytest.raises(ValueError, match="No matching assessment"):
        _handle(cli, "fix", tmp_path)
    _save_scap_assessment(tmp_path)
    cli.tool_approval_helper.non_interactive_auto_approve = True
    with pytest.raises(ValueError, match="interactive CLI"):
        _handle(cli, "fix", tmp_path)
    cli.input_manager.choose.assert_not_awaited()
    cli.run_workflow_turn.assert_not_awaited()


@pytest.mark.parametrize(
    "stop",
    [
        "",
        "queued",
        "empty",
        "blocked",
        "failed",
        "persistence",
        "interrupted",
        "changed",
    ],
)
def test_fix_command_binds_apply_to_one_successful_automatic_preview(tmp_path, stop):
    cli = _create_mock_cli()
    assessment = _save_scap_assessment(tmp_path)
    cli.input_manager.choose.side_effect = [assessment["id"]]
    if stop == "queued":
        cli.message_queue = SimpleNamespace(entries=["next"])
    calls = []

    async def start(cli, definition, request, *, continuing=False):
        calls.append(request)
        if request.action == "apply":
            assert not continuing and request.preview_id == "b" * 32
            assert request.scap_fixes_of == assessment["id"]
            assert request.scap_selection is None
            assert request.scap_rule_ids == ["first"]
            return {}
        assert continuing and request.scap_selection == "automatic"
        assert request.scap_fixes_of == assessment["id"]
        assert request.scap_rule_ids is None
        selected = [] if stop == "empty" else ["first"]
        return {
            **assessment,
            "id": "b" * 32,
            "status": (
                stop if stop in ("failed", "blocked", "interrupted") else "previewed"
            ),
            "persistence_error": "Storage failed" if stop == "persistence" else None,
            "request": {
                **request.model_dump(),
                "scap_selection": None,
                "scap_rule_ids": selected or None,
            },
            "plan": {
                **assessment["plan"],
                "remediation": {"check": True} if selected else None,
                "scap_fixes": {
                    "automatic": True,
                    "selected": selected,
                    "available": [
                        {"id": "first", "automatic": bool(selected)},
                        {"id": "other", "automatic": stop == "changed"},
                    ],
                },
            },
        }

    with patch.object(compliance, "start_run", new=start):
        if stop == "changed":
            with pytest.raises(ValueError, match="could not be verified"):
                _handle(cli, "fix 192.0.2.1:22", tmp_path)
        else:
            _handle(cli, "fix 192.0.2.1:22", tmp_path)
    assert [item.action for item in calls] == (
        ["preview"] if stop else ["preview", "apply"]
    )
    cli.input_manager.choose.assert_awaited_once()


def _pick_failed_checks(*keys):
    checks = [
        {
            "id": f"rule-{index}",
            "title": "Restrict access" if index in (64, 91) else "Other",
        }
        for index in range(103)
    ]
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
    ):
        cli = _create_mock_cli()
        cli.input_manager = InputManager(cli.console)
        choose = cli.input_manager.choose
        prompts = iter(keys)

        async def send_keys(*args, **kwargs):
            pipe.send_text(next(prompts))
            return await choose(*args, **kwargs)

        with patch.object(cli.input_manager, "choose", new=send_keys):
            try:
                return asyncio.run(
                    asyncio.wait_for(compliance._choose_fixes(cli, checks), 4)
                )
            finally:
                assert not cli.input_manager.is_switcher_active


def test_failed_check_picker_filters_by_title_and_id_and_keeps_selections():
    assert _pick_failed_checks("RESTRICT access\x1b[B\r", "rule-64\r", "\r") == [
        "rule-64",
        "rule-91",
    ]


def test_failed_check_picker_ignores_enter_with_no_match_and_allows_correction():
    assert _pick_failed_checks("rule-64x\r\x7f\r", "\r") == ["rule-64"]


def test_failed_check_picker_escape_discards_selections_during_search():
    with pytest.raises(SetupCancelled):
        _pick_failed_checks("rule-64\r", "restrict\x1b")


@pytest.mark.parametrize("preset", scap_catalog(), ids=lambda preset: preset["id"])
def test_scap_preview_only_offers_apply_after_individual_selection(tmp_path, preset):
    assessment = _save_scap_assessment(tmp_path, preset)
    cli = _create_mock_cli(choices=["0", "1", "0", "preview"])
    shown = _handle(cli, f"show {assessment['id']}", tmp_path)
    assert "/workflow compliance preview 192.0.2.1:22" in shown
    assert "/assess fix" in shown and assessment["id"] not in shown
    assert "/workflow compliance apply" not in shown

    async def prepare(run):
        assert run.saved_evidence_preview
        assert run.request.scap_fixes_of == assessment["id"]
        run.record["plan"] = {
            **assessment["plan"],
            "remediation": {"check": True},
            "scap_fixes": {
                "available": [
                    {"id": "first", "title": "First", "tasks": ["Other change"]},
                    {
                        "id": "last",
                        "title": "Last",
                        "tasks": ["[red]Selected change[/red]"],
                    },
                ],
                "manual": [{"id": "skip", "title": "SSH", "reason": "Manual only"}],
                "selected": run.request.scap_rule_ids or ["first", "last"],
            },
        }

    with patch.object(compliance.ComplianceRun, "prepare", new=prepare):
        text = _handle(cli, f"preview {assessment['id'][:12]}", tmp_path)
    cli.run_workflow_turn.assert_not_awaited()
    first_options = cli.input_manager.choose.await_args_list[0].args[1]
    assert [key for key, _ in first_options] == ["0", "1"]
    assert "Manual only" in text and "Other change" not in text
    assert "[red]Selected change[/red]" in text
    previews = [
        record
        for record in WorkflowStore(tmp_path).list()
        if record["status"] == "previewed"
    ]
    assert len(previews) == 2
    auto = next(r for r in previews if not r["request"]["scap_rule_ids"])
    subset = next(r for r in previews if r["request"]["scap_rule_ids"])
    assert text.count("/workflow compliance apply 192.0.2.1:22") == 1
    assert auto["id"] not in text and subset["id"] not in text
    with pytest.raises(ValueError, match="Select individual checks"):
        apply_request(auto)
    apply = apply_request(subset)
    assert apply.scap_rule_ids == ["last"]
    assert apply.scap_fixes_of == assessment["id"]
    assert apply.signature() == subset["signature"]
    assert apply.preview_id == subset["id"]
    subset["plan"]["scap_fixes"]["selected"] = ["first"]
    with pytest.raises(ValueError, match="Select individual checks"):
        apply_request(subset)
    cancel = _create_mock_cli(choices=[None])
    text = _handle(cancel, f"preview {auto['id']}", tmp_path)
    assert "cancelled" in text
    assert len(WorkflowStore(tmp_path).list()) == 3


@pytest.mark.skipif(
    sys.platform == "win32", reason="Compliance controller requires POSIX"
)
def test_prerequisite_apply_leads_to_a_fresh_full_preview(tmp_path):
    async def scenario():
        original, applied = await runs._apply_with_python_preview(
            tmp_path, missing=True
        )
        cli = _create_mock_cli()
        run_id = applied.record["id"]
        with (
            patch.object(compliance, "get_current_workspace", return_value=tmp_path),
            patch.object(compliance, "start_run", new_callable=AsyncMock) as start,
        ):
            await handle(cli, COMPLIANCE_WORKFLOW, ["show", run_id])
            assert (
                "/workflow compliance preview 192.0.2.1:22" in cli.console.export_text()
            )
            await handle(cli, COMPLIANCE_WORKFLOW, ["preview", run_id])
            request = start.await_args.args[2]
        assert request == original.request
        preview = compliance.ComplianceRun(applied.context, request)
        await runs._prepare(preview)
        assert preview.remediation["check"] is True
        assert Path(preview.remediation["playbook"]).name == "remediation.yml"
        await runs._assess(preview)
        tool = SimpleNamespace(name="ansible")
        assert (await preview.approve(tool, preview.remediation)).approved
        preview.result(
            "ansible",
            ToolResult(
                success=True,
                output="{}",
                metadata={
                    "check": True,
                    "playbook_sha256": preview.record["plan"]["files"]["playbook"],
                },
            ),
        )
        await preview.finish(EventInterrupt())
        assert preview.record["status"] == "previewed"
        assert not preview.record["remediation"]["prerequisites_only"]

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["builtin", "custom", "community"])
def test_preview_after_prerequisites_reuses_only_the_original_request(tmp_path, kind):
    settings = {"preview_id": "a" * 32}
    if kind == "custom":
        settings.update(
            baseline_id=None,
            remediation={
                "profile": "lab",
                "playbook": "harden",
                "limit": "web1",
                "check": False,
            },
        )
    elif kind == "community":
        settings.update(
            baseline_id=None, community_fixes_of="b" * 32, community_fix_id="rhel9_stig"
        )
    request = _create_mock_request("apply", **settings)
    record = new_record(request, "Prerequisites")
    record.update(
        status="attention",
        plan={
            "profile": "/ws/plan/profile",
            "files": {"playbook": "sha"},
            "remediation": {"playbook": "/generated/wrapper.yml"},
        },
        remediation={"success": True, "prerequisites_only": True},
        after={
            "target": {"host": "192.0.2.1", "port": 22, "user": "root"},
            "sudo": False,
        },
    )
    WorkflowStore(tmp_path).save(record)
    cli = _create_mock_cli()
    command = "/workflow compliance preview 192.0.2.1:22"
    cli.input_manager.choose.side_effect = [record["id"]]
    assert command in _handle(cli, f"show {record['id']}", tmp_path)
    preview = _assess(cli, command, tmp_path).await_args.args[2]
    assert preview.action == "preview" and preview.preview_id is None
    assert preview.signature() == request.signature()
    if kind == "custom":
        assert preview.remediation.check and preview.remediation.playbook == "harden"
    else:
        assert preview.remediation is None
    record["after"]["target"]["port"] = 2222
    WorkflowStore(tmp_path).save(record)
    assert command not in _handle(cli, f"show {record['id']}", tmp_path)
    _assess(cli, command, tmp_path).assert_not_awaited()
    if kind == "custom":
        record["after"]["target"]["port"] = 22
        request.remediation.playbook = "/generated/wrapper.yml"
        record.update(request=request.model_dump(), signature=request.signature())
        WorkflowStore(tmp_path).save(record)
        _assess(cli, command, tmp_path).assert_not_awaited()


@pytest.mark.parametrize("invalid", ["platform", "sudo", "no_failed", "imported"])
def test_scap_preview_requires_matching_scanned_failures(tmp_path, invalid):
    record = _save_scap_assessment(tmp_path)
    if invalid == "platform":
        record["request"]["scan"]["openscap"]["version"] = "11.*"
    elif invalid == "sudo":
        record["request"]["scan"].update(user="audit", sudo=False)
    elif invalid == "no_failed":
        record["before"]["xccdf_counts"] = {"error": 1}
    else:
        record["before"]["evidence_status"] = "imported"
    WorkflowStore(tmp_path).save(record)
    cli = _create_mock_cli()
    assert "/workflow compliance preview" not in _handle(
        cli, f"show {record['id']}", tmp_path
    )
    with pytest.raises(ValueError, match="OpenSCAP catalog assessment"):
        _handle(cli, f"preview {record['id']}", tmp_path)
    cli.input_manager.choose.assert_not_awaited()
    cli.run_workflow_turn.assert_not_awaited()


@pytest.mark.parametrize(
    "command", ["/ASSESS", "Can we start a compliance assessment?"]
)
def test_assess_shortcut_opens_guided_setup(tmp_path, command):
    cli = _create_mock_cli(choices=["1", builtin_baselines()[0]["id"], "0", "yes"])
    start = _assess(cli, command, tmp_path)
    request = start.await_args.args[2]
    assert request.action == "assess" and request.assessment_of is None
    assert request.scan.host == "192.0.2.1"
    assert request.remediation is None


@pytest.mark.parametrize(
    "command",
    ["/assess restart", "/workflow compliance restart", "restart compliance"],
)
def test_restart_picker_reuses_only_the_selected_assessment(tmp_path, command):
    selected = _save_assessment(tmp_path)
    _save_assessment(tmp_path, status="running")
    _save_assessment(tmp_path, plan={})
    _save_assessment(tmp_path, request=_create_mock_request("preview").model_dump())
    cli = _create_mock_cli(choices=[selected["id"]])
    start = _assess(cli, command, tmp_path)
    options = dict(cli.input_manager.choose.await_args.args[1])
    assert len(options) == 2
    assert "192.0.2.1:22 · Linux · Scan · failed" in options[selected["id"]]
    assert any("interrupted" in option for option in options.values())
    assert "/keys/" not in str(options)
    start.assert_awaited_once_with(cli, COMPLIANCE_WORKFLOW, reassess_request(selected))


def test_restart_by_id_skips_setup_but_never_applies_changes(tmp_path):
    record = _save_assessment(tmp_path, id="a" * 32)
    cli = _create_mock_cli()
    start = _assess(cli, "/assess RESTART AAAAAA", tmp_path)
    cli.input_manager.choose.assert_not_awaited()
    start.assert_awaited_once_with(cli, COMPLIANCE_WORKFLOW, reassess_request(record))
    _save_assessment(tmp_path, id="a" * 31 + "b")
    _assess(cli, "/assess restart aaaaaa", tmp_path).assert_not_awaited()
    assert "matches several" in cli.console.export_text()


def test_restart_handles_missing_snapshot_and_cancel(tmp_path):
    cli = _create_mock_cli(choices=[None])
    record = _save_assessment(tmp_path, plan={})
    for line in ("/assess restart", f"/assess restart {record['id']}", "/assess apply"):
        _assess(cli, line, tmp_path).assert_not_awaited()
        assert "/assess" in cli.console.export_text()
    cli.input_manager.choose.assert_not_awaited()
    _save_assessment(tmp_path)
    _assess(cli, "/assess restart", tmp_path).assert_not_awaited()
    assert "cancelled" in cli.console.export_text()


@pytest.mark.parametrize(
    "line",
    [
        "/assess",
        "/assess restart",
        "/assess restart aaaaaa",
        "/assess fix",
        "/assess review",
        "/workflow compliance apply",
        "run compliance",
        "restart compliance",
    ],
)
def test_assessment_shortcuts_refuse_one_shot_auto_approval(tmp_path, line):
    cli = _create_mock_cli()
    cli.tool_approval_helper.non_interactive_auto_approve = True
    _assess(cli, line, tmp_path).assert_not_awaited()
    cli.input_manager.choose.assert_not_awaited()
    assert "interactive CLI" in cli.console.export_text()


def test_wrong_arity_prints_usage_and_missing_provider_stops_early():
    with pytest.raises(ValueError, match="apply"):
        _handle(_create_mock_cli(), "apply a b")
    cli = _create_mock_cli()
    cli.require_provider = lambda: False
    _handle(cli, "preview")
    cli.input_manager.choose.assert_not_awaited()


def test_cancelled_setup_starts_nothing(tmp_path):
    cli = _create_mock_cli(choices=[None])
    text = _handle(cli, "assess", tmp_path)
    assert "Compliance setup cancelled." in text
    assert "/mode blue" not in text
    cli.run_workflow_turn.assert_not_awaited()


def test_start_run_sends_the_plan_under_the_overlay_and_records_the_outcome(
    tmp_path,
):
    cli = _create_mock_cli()

    async def scenario():
        with (
            patch.object(compliance, "get_current_workspace", return_value=tmp_path),
            patch.object(compliance.ComplianceRun, "prepare", new=AsyncMock()),
        ):
            await start_run(cli, COMPLIANCE_WORKFLOW, _create_mock_request("assess"))

    asyncio.run(scenario())
    call = cli.run_workflow_turn.await_args
    assert "Assessment arguments:" in call.args[0]
    assert call.kwargs["overlay"] == COMPLIANCE_WORKFLOW.overlay
    assert call.kwargs["tool_groups"] == ("compliance",)
    approval = call.kwargs["approval"]
    assert call.kwargs["output"] is approval.output
    assert approval.record["status"] == "incomplete"
    cli._hold_queued_messages.assert_called_once_with()
    cli.input_manager.reset_interrupt.assert_called_once()
    assert "Workflow incomplete" in cli.console.export_text()


def test_a_failed_tool_holds_the_queue_even_after_a_normal_reply(tmp_path):
    cli = _create_mock_cli()

    async def scan(*args, approval, **kwargs):
        approval.pending = "compliance_scan"
        approval.result(
            "compliance_scan", ToolResult(success=False, output="", error="No route")
        )

    cli.run_workflow_turn = AsyncMock(side_effect=scan)

    async def scenario():
        with (
            patch.object(compliance, "get_current_workspace", return_value=tmp_path),
            patch.object(compliance.ComplianceRun, "prepare", new=AsyncMock()),
        ):
            await start_run(cli, COMPLIANCE_WORKFLOW, _create_mock_request("assess"))

    asyncio.run(scenario())
    assert "No route" in cli.console.export_text()
    cli._hold_queued_messages.assert_called_once_with()


def test_stopped_run_is_recorded_as_interrupted(tmp_path):
    cli = _create_mock_cli()

    async def stop(*args, **kwargs):
        cli.input_manager.interrupt_requested.set()

    cli.run_workflow_turn = AsyncMock(side_effect=stop)

    async def scenario():
        with (
            patch.object(compliance, "get_current_workspace", return_value=tmp_path),
            patch.object(compliance.ComplianceRun, "prepare", new=AsyncMock()),
        ):
            await start_run(cli, COMPLIANCE_WORKFLOW, _create_mock_request("assess"))

    asyncio.run(scenario())
    assert "Workflow interrupted" in cli.console.export_text()
    # Escape sends what is queued next; Ctrl-C holds it where the key is handled.
    cli._hold_queued_messages.assert_not_called()


@patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False)
@patch("kerkov.cli.input_manager.signal.signal")
@patch("kerkov.cli.input_manager.signal.getsignal", return_value=signal.SIG_DFL)
def test_ctrl_c_during_readiness_stops_the_run_not_the_cli(
    mock_getsignal, mock_signal, mock_isatty, tmp_path
):
    cli = _create_mock_cli()
    # A pipe-backed session keeps InputManager from probing a real terminal.
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
    ):
        input_manager = InputManager(MagicMock())
    cli.input_manager = input_manager
    prepare_cancelled = asyncio.Event()
    watching = []

    async def prepare(run):
        watching.append(input_manager.is_watching_for_interrupt)
        installed = mock_signal.call_args.args[1]
        installed(signal.SIGINT, None)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            prepare_cancelled.set()
            raise

    async def scenario():
        with (
            patch.object(compliance, "get_current_workspace", return_value=tmp_path),
            patch.object(compliance.ComplianceRun, "prepare", new=prepare),
        ):
            await start_run(cli, COMPLIANCE_WORKFLOW, _create_mock_request("assess"))
            assert prepare_cancelled.is_set()

    asyncio.run(scenario())
    assert watching == [True]
    cli.run_workflow_turn.assert_not_awaited()
    assert "Workflow interrupted" in cli.console.export_text()
    assert not input_manager.interrupt_requested.is_set()
    assert not input_manager.is_watching_for_interrupt
    assert mock_signal.call_args.args == (signal.SIGINT, signal.SIG_DFL)


def test_readiness_failure_is_recorded_without_a_turn(tmp_path):
    cli = _create_mock_cli()

    async def scenario():
        with (
            patch.object(compliance, "get_current_workspace", return_value=tmp_path),
            patch.object(
                compliance.ComplianceRun,
                "prepare",
                new=AsyncMock(side_effect=ValueError("Install Docker")),
            ),
        ):
            await start_run(cli, COMPLIANCE_WORKFLOW, _create_mock_request("assess"))

    asyncio.run(scenario())
    cli.run_workflow_turn.assert_not_awaited()
    cli._hold_queued_messages.assert_called_once_with()
    note = cli._append_message_to_conversation.call_args.args[0]
    assert note.context_only and "192.0.2.1" in note.content
    assert "Preparation stopped" in note.content and "/keys/" not in note.content
    text = cli.console.export_text()
    assert "Workflow needs review" in text
    assert "✗ Readiness: Install Docker" in text
    assert "Start a new assessment" in text and "/assess restart" not in text


def test_readiness_failure_after_snapshot_suggests_a_specific_restart(tmp_path):
    cli = _create_mock_cli()

    async def prepare(run):
        run.record["plan"] = {
            "profile": "/ws/profile",
            "files": {"profile_sha256": "abc"},
        }
        raise ValueError("Start Docker")

    with (
        patch.object(compliance, "get_current_workspace", return_value=tmp_path),
        patch.object(compliance.ComplianceRun, "prepare", new=prepare),
    ):
        asyncio.run(start_run(cli, COMPLIANCE_WORKFLOW, _create_mock_request("assess")))
    record = WorkflowStore(tmp_path).list()[0]
    output = cli.console.export_text()
    assert "/assess restart" in output and record["id"] not in output
    cli.run_workflow_turn.assert_not_awaited()


def test_previewed_run_suggests_the_matching_apply(tmp_path):
    cli = _create_mock_cli()

    async def scenario():
        async def finish(run, interrupt):
            run.record.update(
                status="previewed",
                stage="finished",
                plan={
                    "profile": "/ws/profile",
                    "files": {"profile_sha256": "abc"},
                    "remediation": {"check": True},
                },
            )
            run.publish()
            await run.flush()

        with (
            patch.object(compliance, "get_current_workspace", return_value=tmp_path),
            patch.object(compliance.ComplianceRun, "prepare", new=AsyncMock()),
            patch.object(compliance.ComplianceRun, "finish", new=finish),
        ):
            await start_run(cli, COMPLIANCE_WORKFLOW, _create_mock_request())

    asyncio.run(scenario())
    record = WorkflowStore(tmp_path).list()[0]
    command = "/workflow compliance apply 192.0.2.1:22"
    assert command in cli.console.export_text()
    assert command in _handle(cli, f"show {record['id']}", tmp_path)
    asyncio.run(
        compliance._show_run(cli, {**record, "persistence_error": "Could not save."})
    )
    assert command not in cli.console.export_text()
    asyncio.run(
        compliance._show_run(
            cli,
            {
                **record,
                "request": {**record["request"], "action": "apply"},
                "remediation": {"success": True, "prerequisites_only": True},
                "status": "attention",
            },
        )
    )
    output = cli.console.export_text()
    assert "/workflow compliance preview" in output
    assert "/workflow compliance reassess" not in output
    record["plan"]["remediation"] = None
    WorkflowStore(tmp_path).save(record)
    assert command not in _handle(cli, f"show {record['id']}", tmp_path)
