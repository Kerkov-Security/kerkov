"""XCCDF interpretation preserves uncertainty and selects evidence explicitly."""

import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
from lxml import etree

from kerkov.core.compliance.openscap import (
    ARF_NAMESPACE,
    RESULTS,
    XCCDF_NAMESPACES,
    datastream_bytes,
    inspect_datastream,
    parse_report,
)
from kerkov.core.compliance.review import _assertions

FIXTURE = Path(__file__).parent / "fixtures" / "results.xml"
DATASTREAM_FIXTURE = Path(__file__).parent / "fixtures" / "openscap-datastream.xml"
NS = "{" + XCCDF_NAMESPACES[0] + "}"


def _create_mock_report(outcomes=("pass",), result_id="assessment"):
    result = etree.Element(NS + "TestResult", nsmap={None: XCCDF_NAMESPACES[0]})
    result.set("id", result_id)
    result.set("end-time", "2026-10-25T12:00:00Z")
    etree.SubElement(result, NS + "profile", idref="xccdf_example_profile_server")
    for index, outcome in enumerate(outcomes):
        rule = etree.SubElement(result, NS + "rule-result", idref=f"rule_{index}")
        etree.SubElement(rule, NS + "result").text = outcome
    return result


def test_inspection_pins_bytes_and_only_lists_default_checklist_profiles(tmp_path):
    raw = DATASTREAM_FIXTURE.read_bytes()
    path = tmp_path / "datastream.xml"
    path.write_bytes(raw)
    digest, profiles = inspect_datastream(path)
    assert digest == hashlib.sha256(raw).hexdigest()
    assert profiles == [
        {"id": "xccdf_example_profile_server", "title": "Server baseline"},
        {"id": "xccdf_example_profile_workstation", "title": "Workstation baseline"},
    ]
    assert datastream_bytes(path, digest, profiles[0]["id"]) == raw
    for unavailable in (
        "xccdf_example_profile_template",
        "xccdf_example_profile_other",
    ):
        with pytest.raises(ValueError, match="unavailable in the default checklist"):
            datastream_bytes(path, digest, unavailable)
    path.write_bytes(raw + b"\n")
    with pytest.raises(ValueError, match="reviewed SHA-256"):
        datastream_bytes(path, digest, profiles[0]["id"])


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (
            b"#scap_example_comp_default",
            b"https://example.com/checklist.xml",
            "embedded component",
        ),
        (
            b"xccdf_example_profile_workstation",
            b"xccdf_example_profile_server",
            "duplicate profile IDs",
        ),
        (
            b"<ds:data-stream-collection",
            b"<!DOCTYPE data-stream-collection SYSTEM 'file:///dev/null'>"
            b"<ds:data-stream-collection",
            "must not contain a DTD",
        ),
    ],
)
def test_inspection_rejects_unusable_datastreams(tmp_path, old, new, message):
    path = tmp_path / "datastream.xml"
    path.write_bytes(DATASTREAM_FIXTURE.read_bytes().replace(old, new, 1))
    with pytest.raises(ValueError, match=message):
        inspect_datastream(path)


class OpenScapReportTest(unittest.TestCase):
    def test_preserves_every_outcome_and_multicheck_instances(self):
        parsed = parse_report(FIXTURE.read_bytes())
        self.assertEqual(parsed["rule_result_count"], 10)
        self.assertEqual(parsed["unique_rule_count"], 9)
        self.assertEqual(
            parsed["counts"],
            {
                value: 0 if value == "waived" else 2 if value == "fail" else 1
                for value in RESULTS
            },
        )
        self.assertTrue(parsed["has_failures"])
        self.assertTrue(parsed["has_inconclusive_results"])
        self.assertEqual(parsed["rules"][0]["result"], "error")
        self.assertEqual(parsed["benchmark_version"], "1.0")
        self.assertEqual(parsed["reported_targets"], ["server-one"])
        ssh = next(item for item in parsed["rules"] if item["rule_id"].endswith("_ssh"))
        self.assertEqual(ssh["title"], "Disable direct root SSH login")
        self.assertEqual(ssh["identifiers"], ["EXAMPLE-1"])
        permissions = [
            item for item in parsed["rules"] if item["rule_id"].endswith("_permissions")
        ]
        self.assertEqual(
            {item["instances"][0] for item in permissions},
            {"/etc/passwd", "/etc/shadow"},
        )
        self.assertNotIn("raw-secret", json.dumps(parsed))
        self.assertNotIn("score", parsed)

    def test_standalone_results_and_xccdf_11_are_supported(self):
        raw = etree.tostring(_create_mock_report()).replace(b"xccdf/1.2", b"xccdf/1.1")
        parsed = parse_report(raw)
        self.assertEqual(parsed["counts"]["pass"], 1)
        self.assertFalse(parsed["has_failures"])
        self.assertFalse(parsed["has_inconclusive_results"])
        self.assertIsNone(parsed["benchmark_id"])

    def test_arf_ignores_results_in_report_requests_and_selects_explicit_result(self):
        arf = etree.Element("{" + ARF_NAMESPACE + "}asset-report-collection")
        request = etree.SubElement(arf, "{" + ARF_NAMESPACE + "}report-requests")
        request.append(_create_mock_report(result_id="not_a_report"))
        reports = etree.SubElement(arf, "{" + ARF_NAMESPACE + "}reports")
        for name, outcome in (("before", "fail"), ("after", "pass")):
            report = etree.SubElement(reports, "{" + ARF_NAMESPACE + "}report")
            content = etree.SubElement(report, "{" + ARF_NAMESPACE + "}content")
            content.append(_create_mock_report((outcome,), result_id=name))
        raw = etree.tostring(arf)
        with self.assertRaisesRegex(ValueError, "multiple TestResults"):
            parse_report(raw)
        parsed = parse_report(raw, result_id="after")
        self.assertEqual(parsed["format"], "arf")
        self.assertEqual(parsed["counts"]["pass"], 1)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            parse_report(raw, result_id="not_a_report")

    def test_profile_must_match_the_exact_selected_result(self):
        raw = etree.tostring(_create_mock_report())
        parse_report(raw, expected_profile="xccdf_example_profile_server")
        with self.assertRaisesRegex(ValueError, "expected_profile"):
            parse_report(raw, expected_profile="server")

    def test_selected_result_rejects_ambiguous_profile_or_benchmark(self):
        for field, attribute in (("profile", "idref"), ("benchmark", "id")):
            root = etree.fromstring(FIXTURE.read_bytes())
            result = root.find(NS + "TestResult")
            etree.SubElement(result, NS + field, {attribute: "other"})
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "duplicate"),
            ):
                parse_report(
                    etree.tostring(root),
                    expected_profile="xccdf_example_profile_server",
                )

    def test_benchmark_reference_must_agree_with_parent_when_present(self):
        root = etree.fromstring(FIXTURE.read_bytes())
        result = root.find(NS + "TestResult")
        reference = result.find(NS + "benchmark")
        reference.set("id", "other")
        with self.assertRaisesRegex(ValueError, "benchmark"):
            parse_report(etree.tostring(root))
        del reference.attrib["id"]
        result.remove(result.find(NS + "profile"))
        parsed = parse_report(etree.tostring(root))
        self.assertEqual(parsed["benchmark_id"], root.get("id"))
        self.assertIsNone(parsed["profile_id"])
        reference.set("id", root.attrib.pop("id"))
        self.assertEqual(
            parse_report(etree.tostring(root))["benchmark_id"], reference.get("id")
        )

    def test_arf_titles_come_from_one_exact_matching_embedded_benchmark(self):
        arf = etree.Element("{" + ARF_NAMESPACE + "}asset-report-collection")
        requests = etree.SubElement(arf, "{" + ARF_NAMESPACE + "}report-requests")
        request = etree.SubElement(requests, "{" + ARF_NAMESPACE + "}report-request")
        content = etree.SubElement(request, "{" + ARF_NAMESPACE + "}content")
        benchmark = etree.fromstring(FIXTURE.read_bytes())
        result = benchmark.find(NS + "TestResult")
        benchmark.remove(result)
        content.append(benchmark)
        reports = etree.SubElement(arf, "{" + ARF_NAMESPACE + "}reports")
        report = etree.SubElement(reports, "{" + ARF_NAMESPACE + "}report")
        etree.SubElement(report, "{" + ARF_NAMESPACE + "}content").append(result)
        parsed = parse_report(etree.tostring(arf))
        ssh = next(item for item in parsed["rules"] if item["rule_id"].endswith("_ssh"))
        self.assertEqual(ssh["title"], "Disable direct root SSH login")
        self.assertEqual(parsed["benchmark_version"], "1.0")
        content.append(etree.fromstring(etree.tostring(benchmark)))
        ambiguous = parse_report(etree.tostring(arf))
        self.assertEqual(ambiguous["benchmark_version"], "")
        self.assertTrue(all(item["title"] == "" for item in ambiguous["rules"]))

    def test_real_scanner_arf_resolves_benchmark_inside_datastream_component(self):
        parsed = parse_report(FIXTURE.with_name("openscap-arf.xml").read_bytes())
        self.assertEqual(parsed["format"], "arf")
        self.assertEqual(parsed["counts"]["pass"], 1)
        self.assertEqual(parsed["benchmark_version"], "0.1.82")
        self.assertEqual(parsed["rules"][0]["title"], "Check account configuration")
        self.assertEqual(parsed["reported_targets"], [])

    def test_no_pass_is_inferred_from_unknown_na_or_fixed(self):
        for outcome in (
            "unknown",
            "error",
            "notchecked",
            "fixed",
            "notapplicable",
            "notselected",
            "informational",
        ):
            with self.subTest(outcome=outcome):
                parsed = parse_report(etree.tostring(_create_mock_report((outcome,))))
                self.assertEqual(parsed["counts"]["pass"], 0)
                self.assertEqual(parsed["evaluated_rule_result_count"], 0)
                self.assertEqual(
                    parsed["has_inconclusive_results"],
                    outcome in {"unknown", "error", "notchecked", "fixed"},
                )

    def test_incomplete_empty_and_malformed_results_are_rejected(self):
        for mutation in (
            "end-time",
            "id",
            "outcome",
            "empty",
            "duplicate_outcome",
            "bad_date",
        ):
            result = _create_mock_report()
            if mutation in {"end-time", "id"}:
                del result.attrib[mutation]
            elif mutation == "empty":
                result.remove(result.find(NS + "rule-result"))
            elif mutation == "duplicate_outcome":
                etree.SubElement(
                    result.find(NS + "rule-result"), NS + "result"
                ).text = "pass"
            elif mutation == "bad_date":
                result.set("end-time", "unfinished")
            else:
                result.find(NS + "rule-result/" + NS + "result").text = "compliant"
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                parse_report(etree.tostring(result))
        for raw in (b"<TestResult/>", b"<broken", b"<not-a-report/>"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_report(raw)

    def test_duplicate_result_ids_are_rejected_even_with_explicit_selection(self):
        benchmark = etree.Element(NS + "Benchmark")
        benchmark.extend([_create_mock_report(), _create_mock_report()])
        with self.assertRaisesRegex(ValueError, "duplicate TestResult"):
            parse_report(etree.tostring(benchmark), result_id="assessment")

    def test_xml_never_resolves_dtds_or_entities_including_utf16(self):
        raw = """<?xml version="1.0"?><!DOCTYPE TestResult [<!ENTITY secret SYSTEM "file:///etc/passwd">]>
        <TestResult xmlns="http://checklists.nist.gov/xccdf/1.2" id="a" end-time="2026-10-25T12:00:00">
          <target>&secret;</target><rule-result idref="r"><result>pass</result></rule-result>
        </TestResult>"""
        for encoded in (
            raw.encode(),
            raw.replace('version="1.0"', 'version="1.0" encoding="UTF-16"').encode(
                "utf-16"
            ),
        ):
            with (
                self.subTest(encoding=encoded[:10]),
                self.assertRaisesRegex(ValueError, "DTD"),
            ):
                parse_report(encoded)

    def test_size_and_rule_count_limits_are_enforced(self):
        with patch("kerkov.core.compliance.openscap.MAX_ARF_BYTES", 5):
            with self.assertRaisesRegex(ValueError, "processing limit"):
                parse_report(b"012345")
        with patch("kerkov.core.compliance.openscap.MAX_RULE_RESULTS", 1):
            with self.assertRaisesRegex(ValueError, "rule results"):
                parse_report(etree.tostring(_create_mock_report(("pass", "fail"))))

    def test_repeated_definitions_cannot_amplify_beyond_the_normalization_budget(self):
        root = etree.Element(NS + "Benchmark")
        definition = etree.SubElement(root, NS + "Rule", id="rule_0")
        etree.SubElement(definition, NS + "title").text = "title" * 100
        for index in range(20):
            etree.SubElement(definition, NS + "ident").text = str(index) + "x" * 250
        result = _create_mock_report(("pass",) * 100)
        for rule in result.findall(NS + "rule-result"):
            rule.set("idref", "rule_0")
        root.append(result)
        raw = etree.tostring(root)
        self.assertLess(len(raw), 20000)
        with patch("kerkov.core.compliance.openscap.MAX_NORMALIZED_RULE_BYTES", 32000):
            with self.assertRaisesRegex(ValueError, "normalization limit"):
                parse_report(raw)

    def test_rule_guidance_is_bounded_and_kept_separate_from_target_messages(self):
        raw = etree.fromstring(FIXTURE.read_bytes())
        definition = next(raw.iter(NS + "Rule"))
        definition.find(NS + "description").text = "guidance" * 1000
        parsed = parse_report(etree.tostring(raw))
        rule = next(r for r in parsed["rules"] if r["rule_id"].endswith("_ssh"))
        evidence = _assertions([rule])
        self.assertEqual(len(evidence["description"]), 2000)
        self.assertEqual(
            evidence["rationale"], "Individual accounts preserve accountability."
        )
        self.assertNotIn("raw-secret", json.dumps(evidence))


def test_overrides_never_count_as_passes_and_preserve_adjudication():
    from kerkov.core.compliance.openscap import assessment_controls

    raw = FIXTURE.with_name("openscap-overrides.xml").read_bytes()
    for namespace in (b"xccdf/1.2", b"xccdf/1.1"):
        parsed = parse_report(raw.replace(b"xccdf/1.2", namespace))
        assert parsed["counts"]["pass"] == 1
        assert parsed["counts"]["waived"] == 1
        assert parsed["has_inconclusive_results"]
        summary, instances = assessment_controls(parsed)
        assert summary["counts"]["passed"] == 1
        assert summary["counts"]["waived"] == 1
        waived = instances[(parsed["profile_id"], "waived_rule")]
        override = waived[0]["overrides"][0]
        assert override["old_result"] == "fail"
        assert override["new_result"] == "pass"
        assert override["authority"] == "Example operator"
        assertion = _assertions(waived)["tests"][0]
        assert assertion["status"] == "waived"
        assert "Accepted exception" in assertion["message"]


@pytest.mark.parametrize("field", ["old-result", "new-result"])
def test_each_override_requires_unambiguous_outcomes(field):
    root = etree.fromstring(FIXTURE.with_name("openscap-overrides.xml").read_bytes())
    rule = root.find(NS + "rule-result")
    override = rule.find(NS + "override")
    second = etree.fromstring(etree.tostring(override))
    rule.append(second)
    parsed = parse_report(etree.tostring(root))
    assert len(parsed["rules"][0]["overrides"]) == 2
    etree.SubElement(second, NS + field).text = "error"
    with pytest.raises(ValueError, match="duplicate"):
        parse_report(etree.tostring(root))


def test_arf_has_a_separate_bounded_input_limit():
    raw = FIXTURE.with_name("openscap-arf.xml").read_bytes()
    with patch("kerkov.core.compliance.openscap.MAX_REPORT_BYTES", 100):
        assert parse_report(raw)["format"] == "arf"
        with unittest.TestCase().assertRaisesRegex(ValueError, "64 MiB"):
            parse_report(FIXTURE.read_bytes())
    with patch("kerkov.core.compliance.openscap.MAX_ARF_BYTES", 100):
        with unittest.TestCase().assertRaisesRegex(ValueError, "processing limit"):
            parse_report(raw)
