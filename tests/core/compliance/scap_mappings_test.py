"""Mapped assessments keep the target's checks and verify the exact selected IDs."""

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from lxml import etree

from kerkov.core.compliance import openscap_runtime, scap_catalog
from kerkov.core.compliance.community_fixes import community_fix_catalog
from kerkov.core.compliance.openscap import XCCDF_NAMESPACES, datastream_benchmark
from kerkov.core.compliance.recommendation import NoMatchingProfile, recommend_profile
from kerkov.core.compliance.scap_mappings import mapped_datastream
from kerkov.tools.compliance_scan_tool import ComplianceScanParams

_X = f"{{{XCCDF_NAMESPACES[0]}}}"
_PREFIX = "xccdf_org.ssgproject.content_"
_MAPPED = [p for p in scap_catalog.pinned_presets() if p.mapping]


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("preset", _MAPPED, ids=lambda p: p.id)
def test_mapped_catalog_explains_coverage_and_uses_target_tasks_only(preset):
    source = f"ID={preset.os_id}\nVERSION_ID={preset.release}"
    goal = preset.benchmark.goal
    result = recommend_profile(
        f"KERKOV_OS_RELEASE=Linux\nKERKOV_OSCAP_READY=1\n{source}", goal
    )
    current = scap_catalog.scap_preset(result["id"])
    assert current.latest and current.fix_id == preset.fix_id
    assert current.description in result["reason"]
    assert current.playbook == preset.playbook
    assert (
        "(partial)" in preset.name and "Partial coverage" in preset.source()["coverage"]
    )
    assert preset.profile_id.startswith("xccdf_org.kerkov_profile_")
    assert preset.playbook == f"{preset.product}-playbook-cis_level2_server.yml"
    assert preset.playbook_sha256 == preset.mapping.playbook_sha256
    assert not any(item["profile_id"] == preset.id for item in community_fix_catalog())
    files = scap_catalog._release_files()
    assert preset.filename not in files
    assert files[preset.playbook] == (
        f"ansible/{preset.playbook}",
        preset.playbook_sha256,
    )
    for name, digest in preset.mapping.sources.items():
        assert files[name] == (name, digest)
    with pytest.raises(NoMatchingProfile, match="openscap_install"):
        recommend_profile(f"KERKOV_OS_RELEASE=Linux\n{source}", goal)


def _create_mock_stream(reference=False):
    raw = (Path(__file__).parent / "fixtures/openscap-datastream.xml").read_bytes()
    bench = datastream_benchmark(raw)
    profile = etree.SubElement(
        bench,
        _X + "Profile",
        id=_PREFIX + "profile_" + ("stig" if reference else "cis_level2_server"),
    )
    value = etree.SubElement(bench, _X + "Value", id="minimum")
    etree.SubElement(value, _X + "value", selector="local").text = (
        "10" if reference else "30"
    )
    disabled = etree.SubElement(bench, _X + "Group", id="disabled")
    etree.SubElement(profile, _X + "select", idref="disabled", selected="false")
    rules = [
        "a",
        "b",
        "different_reference",
        "wrong_value",
        "disabled_rule",
        "missing_dependency",
    ]
    for key in rules + (["foreign"] if reference else ["local_only"]):
        parent = disabled if key == "disabled_rule" else bench
        rule = etree.SubElement(parent, _X + "Rule", id=key, selected="false")
        number = "2" if key == "different_reference" and reference else "1"
        etree.SubElement(
            rule,
            _X + "reference",
            href="https://www.cyber.mil/stigs/downloads/?_dl_facet_stigs=operating-systems%2Cgeneral-purpose-os",
        ).text = f"SRG-OS-00000{number}-GPOS-00001"
        if key == "wrong_value":
            etree.SubElement(rule, _X + "check-export", {"value-id": "minimum"})
        if key == "missing_dependency":
            etree.SubElement(rule, _X + "requires", idref="wrong_value")
        etree.SubElement(profile, _X + "select", idref=key, selected="true")
    etree.SubElement(profile, _X + "refine-value", idref="minimum", selector="local")
    return (
        etree.tostring(bench.getroottree(), pretty_print=True)
        .replace(b"xccdf:", b"xccdf-1.2:")
        .replace(b"xmlns:xccdf=", b"xmlns:xccdf-1.2=")
    )


def _create_mock_mapping():
    target, reference = _create_mock_stream(), _create_mock_stream(True)
    preset = scap_catalog.scap_preset("stig-mapped-debian12-ssg-0.1.82")
    mapping = replace(
        preset.mapping,
        target_sha256=_digest(target),
        reference_sha256=_digest(reference),
        count=2,
        rules_sha256=_digest(b"a\nb"),
    )
    return replace(preset, mapping=mapping), target, reference


def test_latest_mapping_recomputes_rules_from_the_same_verified_release():
    preset, target, reference = _create_mock_mapping()
    template = replace(preset.mapping, count=7, rules_sha256="0" * 64)
    mapping, stream = scap_catalog.bind_mapping(template, target, reference, "a" * 64)
    assert stream == mapped_datastream(preset.mapping, target, reference)
    assert mapping.count == 2 and mapping.playbook_sha256 == "a" * 64
    assert mapping.sources == preset.mapping.sources
    mapping.verify_rule_ids({"a", "b"})
    with pytest.raises(ValueError, match="coverage differs"):
        mapping.verify_rule_ids({"a", "c"})


def test_mapping_without_shared_rules_is_unavailable():
    preset, target, reference = _create_mock_mapping()
    reference = reference.replace(b"SRG-OS-000001-", b"SRG-OS-000009-")
    with pytest.raises(scap_catalog.ScapProfileUnavailable, match="No shared controls"):
        scap_catalog.bind_mapping(preset.mapping, target, reference, "a" * 64)


def test_selects_only_shared_rules_with_matching_values_and_references():
    preset, local, foreign = _create_mock_mapping()
    raw = mapped_datastream(preset.mapping, local, foreign)
    profile = datastream_benchmark(raw).find(f"{_X}Profile[@id='{preset.profile_id}']")
    assert [item.get("idref") for item in profile.findall(_X + "select")] == ["a", "b"]
    assert b"/>\n  <xccdf-1.2:select" in raw
    assert b"local_only" in raw and b"foreign" not in raw
    with pytest.raises(ValueError, match="SHA-256"):
        mapped_datastream(preset.mapping, foreign, local)
    with pytest.raises(ValueError, match="coverage"):
        mapped_datastream(
            replace(preset.mapping, rules_sha256=_digest(b"a\nc")), local, foreign
        )


def test_mapping_cache_rechecks_sources_and_never_publishes_the_wrong_profile(tmp_path):
    preset, local, foreign = _create_mock_mapping()
    root = scap_catalog._scap_cache(tmp_path)
    root.mkdir(parents=True)
    for name, body in zip(preset.mapping.sources, [local, foreign], strict=True):
        (root / name).write_bytes(body)
    body = mapped_datastream(preset.mapping, local, foreign)
    with patch.object(
        scap_catalog, "_download_archive", new_callable=AsyncMock
    ) as download:
        with pytest.raises(ValueError, match="Mapped SCAP content"):
            asyncio.run(scap_catalog.prepare_scap_preset(tmp_path, preset))
        assert not (root / preset.filename).exists()
        preset = replace(preset, sha256=_digest(body))
        path = asyncio.run(scap_catalog.prepare_scap_preset(tmp_path, preset))
        assert path.read_bytes() == body
        path.write_bytes(b"changed")
        assert (
            asyncio.run(scap_catalog.prepare_scap_preset(tmp_path, preset)).read_bytes()
            == body
        )
        download.assert_not_awaited()
        path.write_bytes(b"changed")
        (root / name).write_bytes(b"tampered reference")
        download.side_effect = ValueError("Offline")
        with pytest.raises(ValueError, match="Offline"):
            asyncio.run(scap_catalog.prepare_scap_preset(tmp_path, preset))
        download.assert_awaited_once()


@pytest.mark.parametrize("selected", [["a"], ["a", "other"], ["a", "b"]])
def test_managed_collection_rejects_silently_skipped_or_substituted_rules(
    tmp_path, monkeypatch, selected
):
    preset, _, _ = _create_mock_mapping()
    params = ComplianceScanParams.model_validate(
        {
            "host": "192.0.2.1",
            "user": "audit",
            "profile": preset.filename,
            "private_key_file": "key",
            "known_hosts_file": "known_hosts",
            "openscap": preset.settings(),
        }
    )
    evidence = tmp_path / "openscap/selected_asset"
    evidence.mkdir(parents=True)
    (evidence / "manifest.json").write_text(
        json.dumps(
            {
                "inventory_alias": "selected_asset",
                "inventory_address": params.host,
                "distribution": "Debian",
                "distribution_version": "12.1",
                "content_sha256": preset.sha256,
                "profile_id": preset.profile_id,
                "scanner_exit_code": 2,
            }
        )
    )
    monkeypatch.setattr(openscap_runtime, "pinned_presets", lambda: (preset,))
    controls = [
        {"control_id": k, "xccdf_result": "notapplicable" if k == "b" else "fail"}
        for k in selected
    ]
    controls.append({"control_id": "ignored", "xccdf_result": "notselected"})
    with (
        patch.object(openscap_runtime, "import_report", return_value={}),
        patch.object(
            openscap_runtime,
            "assessment_controls",
            return_value=({"controls": controls}, {}),
        ),
    ):
        if selected == ["a", "b"]:
            summary = openscap_runtime._collect(
                tmp_path, params, params.openscap, tmp_path
            )
            assert summary["controls"] == controls
            assert summary["has_automatic_candidates"] is False
        else:
            with pytest.raises(ValueError, match="coverage"):
                openscap_runtime._collect(tmp_path, params, params.openscap, tmp_path)
