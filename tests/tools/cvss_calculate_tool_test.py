"""Tests for the offline `cvss_calculate` tool."""

import asyncio
import unittest
from unittest.mock import patch

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.session.approval_rules import (
    ApprovalRulesEngine,
    default_approvals_source,
)
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.cvss_calculate_tool import CvssCalculateTool

V31 = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"
V40 = "CVSS:4.0/AV:N/AC:L/AT:P/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N"


def _calculate(**params: object) -> ToolResult:
    async def execute() -> ToolResult:
        # Inside the loop: starting one opens a socket pair on Windows.
        with patch("socket.socket", side_effect=AssertionError("network")):
            return await CvssCalculateTool().execute(dict(params))

    return asyncio.run(execute())


class CvssCalculateToolTest(unittest.TestCase):
    def test_v31_base_score(self) -> None:
        result = _calculate(vector=V31)

        self.assertTrue(result.success, result.error)
        self.assertEqual(
            result.output, f"CVSS v3.1 base score: 9.8 Critical\nVector: {V31}"
        )
        self.assertEqual(
            result.metadata,
            {"version": "3.1", "base_score": 9.8, "base_severity": "Critical"},
        )

    def test_v31_names_the_metrics_it_did_not_score(self) -> None:
        result = _calculate(vector=f"{V31}/E:P/RL:X/CR:H")

        self.assertIn("base score: 9.8 Critical", result.output)
        self.assertIn("Not scored: E, CR.", result.output)

    def test_v40_base_score_and_nomenclature(self) -> None:
        result = _calculate(vector=V40)

        self.assertTrue(result.success, result.error)
        self.assertEqual(
            result.output,
            f"CVSS v4.0 base score (CVSS-B): 9.2 Critical\nVector: {V40}",
        )
        self.assertEqual(result.metadata["nomenclature"], "CVSS-B")

    def test_v40_reports_the_threat_score_beside_the_base_score(self) -> None:
        result = _calculate(vector=f"{V40}/E:U")

        self.assertIn("base score (CVSS-B): 9.2 Critical", result.output)
        self.assertIn("(CVSS-BT): 7.2 High", result.output)
        self.assertEqual(result.metadata["base_score"], 9.2)
        self.assertEqual(result.metadata["score"], 7.2)

    def test_a_bare_vector_needs_its_version(self) -> None:
        bare = V40.removeprefix("CVSS:4.0/")

        self.assertFalse(_calculate(vector=bare).success)
        self.assertIn(f"Vector: {V40}", _calculate(vector=bare, version="4.0").output)

    def test_invalid_input_fails_validation_without_a_score(self) -> None:
        cases = (
            {"vector": f"{V31}/ZZ:N"},
            {"vector": "AV:N"},
            {"vector": ""},
            {"vector": "A" * 401},
            {"vector": V31, "version": "4.0"},
            {"vector": V31, "version": "2.0"},
            {},
        )
        for params in cases:
            with self.subTest(params=params):
                result = _calculate(**params)
                self.assertFalse(result.success)
                self.assertEqual(result.output, "")
                self.assertRegex(result.error or "", "Invalid param|validation failed")

    def test_packaged_rules_approve_it(self) -> None:
        engine = ApprovalRulesEngine.from_files(default_approvals_source())
        params = {"vector": V40}

        self.assertEqual(engine.evaluate("cvss_calculate", params), "allow")
        self.assertEqual(
            CvssCalculateTool().approval_scope(params), ApprovalScope.whole_tool()
        )


if __name__ == "__main__":
    unittest.main()
