"""Tests for RecallTool — the read path over the engagement knowledge base."""

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Optional

from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
from kerkov.tools.recall_tool import (
    MAX_BODY_CHARS,
    MAX_LIMIT,
    MAX_TOTAL_BODY_CHARS,
    RecallTool,
)

NMAP_OUTPUT = """PORT     STATE SERVICE VERSION
22/tcp   open  ssh     OpenSSH 8.2p1
8080/tcp open  http    Apache Tomcat 9.0.30
"""

SMB_OUTPUT = "SMB signing is disabled on 10.10.10.7 (relay is possible)"


def _run(coro):
    return asyncio.run(coro)


def _create_mock_getter(kb: Optional[EngagementKnowledgeBase]):
    """Late-bound knowledge base getter, as the CLI supplies."""
    return lambda: kb


class _RecallTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp())
        self.kb = EngagementKnowledgeBase("root-1", self.tmpdir)
        self.tool = RecallTool(_create_mock_getter(self.kb))

    def tearDown(self) -> None:
        self.kb.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add(self, **kwargs) -> int:
        kwargs.setdefault("engagement_id", "root-1")
        return _run(self.kb.add_artifact(**kwargs))

    def _execute(self, **params):
        return _run(self.tool.execute(params))


class SnippetSearchTest(_RecallTestCase):
    def test_returns_ranked_snippets_with_source_and_id(self):
        artifact_id = self._add(
            body=NMAP_OUTPUT, source="exec", title="nmap 10.10.10.5"
        )

        result = self._execute(query="port 8080")

        self.assertTrue(result.success)
        self.assertIn(f"artifact#{artifact_id}", result.output)
        self.assertIn("nmap 10.10.10.5", result.output)
        self.assertIn("via exec", result.output)
        self.assertEqual(result.metadata["count"], 1)
        self.assertEqual(result.metadata["hits"][0]["artifact_id"], artifact_id)

    def test_snippet_mode_does_not_dump_the_whole_body(self):
        self._add(body="HEADER\n" + ("filler line\n" * 500) + "TRAILER", source="exec")

        result = self._execute(query="filler")

        self.assertTrue(result.success)
        self.assertNotIn("TRAILER", result.output)
        self.assertIn("Expand any of these", result.output)

    def test_full_returns_complete_bodies(self):
        self._add(body=NMAP_OUTPUT, source="exec")

        result = self._execute(query="tomcat", full=True)

        self.assertIn("OpenSSH 8.2p1", result.output)
        self.assertIn("Apache Tomcat 9.0.30", result.output)
        self.assertNotIn("Expand any of these", result.output)

    def test_limit_is_capped(self):
        for i in range(MAX_LIMIT + 15):
            self._add(body=f"tomcat host {i}", source="exec")

        result = self._execute(query="tomcat", limit=999)

        self.assertEqual(result.metadata["count"], MAX_LIMIT)

    def test_kind_and_source_filters_are_passed_through(self):
        self._add(body="tomcat via http", source="http://a", kind="http_response")
        exec_id = self._add(body="tomcat via exec", source="exec", kind="tool_output")

        result = self._execute(query="tomcat", kind="tool_output", source="exec")

        self.assertEqual(result.metadata["count"], 1)
        self.assertEqual(result.metadata["hits"][0]["artifact_id"], exec_id)

    def test_all_term_matches_are_not_labelled_as_looser(self):
        self._add(body="SMB signing disabled on 10.0.0.5", source="exec")

        result = self._execute(query="10.0.0.5 smb")

        self.assertEqual(result.metadata["match"], "all_terms")
        self.assertNotIn("every term", result.output)

    def test_unicode_terms_select_only_artifacts_matching_every_term(self):
        tokyo = self._add(body="backup 東京支店 café")
        lima = self._add(body="backup Lima")
        archive = self._add(body="archive.１２８")
        self._add(body="archive number １２８")

        for query, expected in (
            ("東京支店", tokyo),
            ("backup 東京支店", tokyo),
            ("café", tokyo),
            ("backup Lima", lima),
            ("archive.１２８", archive),
        ):
            with self.subTest(query=query):
                result = self._execute(query=query)
                self.assertTrue(result.success)
                self.assertEqual(result.metadata["match"], "all_terms")
                self.assertEqual(
                    [hit["artifact_id"] for hit in result.metadata["hits"]], [expected]
                )

    def test_mixed_unicode_query_reports_any_term_fallback(self):
        tokyo = self._add(body="backup 東京支店")
        lima = self._add(body="backup Lima")
        self._add(body="backup Paris")

        result = self._execute(query="東京支店 Lima")

        self.assertTrue(result.success)
        self.assertEqual(result.metadata["match"], "any_term")
        self.assertCountEqual(
            [hit["artifact_id"] for hit in result.metadata["hits"]], [tokyo, lima]
        )
        self.assertIn("No stored artifact matches every term", result.output)

    def test_any_term_fallback_is_labelled(self):
        # Neither artifact has both terms, so these are looser matches: the
        # SMB result is for a different host than the one asked about.
        self._add(body="SMB signing disabled on 10.0.0.9", source="exec")
        self._add(body="HTTP on 10.0.0.5 port 80", source="exec")

        result = self._execute(query="10.0.0.5 smb")

        self.assertTrue(result.success)
        self.assertEqual(result.metadata["count"], 2)
        self.assertEqual(result.metadata["match"], "any_term")
        self.assertTrue(
            result.output.startswith(
                "No stored artifact matches every term of '10.0.0.5 smb'."
            )
        )


class ArtifactExpansionTest(_RecallTestCase):
    def test_artifact_reference_query_returns_the_full_body(self):
        artifact_id = self._add(body=NMAP_OUTPUT, source="exec", title="nmap")

        result = self._execute(query=f"artifact#{artifact_id}")

        self.assertTrue(result.success)
        self.assertIn("OpenSSH 8.2p1", result.output)
        self.assertEqual(result.metadata["artifact_id"], artifact_id)

    def test_artifact_reference_is_recognized_between_keywords(self):
        artifact_id = self._add(body=NMAP_OUTPUT, source="exec")

        result = self._execute(query=f"OpenSSH artifact#{artifact_id} 8.2p1")

        self.assertTrue(result.success)
        self.assertIn("OpenSSH 8.2p1", result.output)

    def test_artifact_reference_inside_a_sentence_returns_the_full_body(self):
        artifact_id = self._add(body=NMAP_OUTPUT, source="exec")
        for query in (
            f"show me artifact#{artifact_id} please",
            f"please fetch the full body of artifact#{artifact_id}",
            f"artifact#{artifact_id} artifact#4242 2 of me",
        ):
            with self.subTest(query=query):
                result = self._execute(query=query)
                self.assertIn(NMAP_OUTPUT, result.output)
                self.assertNotIn("Matching excerpts", result.output)
                self.assertNotIn("Keywords not found", result.output)

    def test_handle_and_excerpts_respect_the_same_filters_as_search(self):
        artifact_id = self._add(
            body="sample contents",
            engagement_id="agent-a",
            kind="file",
            source="read",
            title="read: /tmp/notes.txt",
        )
        for query in (f"artifact#{artifact_id}", f"sample artifact#{artifact_id}"):
            for filters in (
                {"engagement": "root-1"},
                {"kind": "http_response"},
                {"source": "other"},
                {"source": "n_tes"},
                {"source": "%"},
            ):
                with self.subTest(query=query, filters=filters):
                    result = self._execute(query=query, **filters)
                    self.assertFalse(result.success)
                    self.assertIn(f"artifact#{artifact_id}", result.error)
                    self.assertNotIn("sample contents", result.output)
            for source in ("READ", "NOTES.txt"):
                with self.subTest(query=query, source=source):
                    result = self._execute(
                        query=query, engagement="agent-a", kind="file", source=source
                    )
                    self.assertTrue(result.success)
                    self.assertIn("sample contents", result.output)
        self.assertTrue(self._execute(query=f"artifact#{artifact_id}").success)

    def test_unknown_artifact_reference_fails_clearly(self):
        result = self._execute(query="artifact#4242")

        self.assertFalse(result.success)
        self.assertIn("4242", result.error)


class EngagementScopeTest(_RecallTestCase):
    def test_defaults_to_the_whole_engagement_tree(self):
        self._add(body=NMAP_OUTPUT, source="exec")
        self._add(body=SMB_OUTPUT, source="exec", engagement_id="agent-a")

        result = self._execute(query="tomcat OR signing")

        engagements = {h["engagement_id"] for h in result.metadata["hits"]}
        self.assertEqual(engagements, {"root-1", "agent-a"})

    def test_engagement_filter_drills_into_one_agent(self):
        self._add(body=NMAP_OUTPUT, source="exec")
        self._add(
            body=SMB_OUTPUT,
            source="exec",
            engagement_id="agent-a",
            agent_type="recon",
        )

        result = self._execute(query="signing", engagement="agent-a")

        self.assertEqual(result.metadata["count"], 1)
        self.assertEqual(result.metadata["hits"][0]["engagement_id"], "agent-a")
        self.assertIn("recon", result.output)

    def test_empty_engagement_is_reported_differently_from_no_match(self):
        # These are different facts: the second should send the model back
        # with another query, the first should not.
        self._add(body=NMAP_OUTPUT, source="exec")

        never_wrote = self._execute(query="anything", engagement="agent-ghost")
        no_match = self._execute(query="kerberoasting")

        self.assertTrue(never_wrote.success)
        self.assertIn(
            "No artifacts recorded for engagement 'agent-ghost'", never_wrote.output
        )
        self.assertEqual(never_wrote.metadata["stored_in_scope"], 0)

        self.assertTrue(no_match.success)
        self.assertIn("No stored artifact matches", no_match.output)
        self.assertEqual(no_match.metadata["stored_in_scope"], 1)

    def test_empty_engagement_message_lists_engagements_that_do_have_artifacts(self):
        self._add(body=SMB_OUTPUT, engagement_id="agent-a")

        result = self._execute(query="anything", engagement="agent-ghost")

        self.assertIn("agent-a", result.output)


class ValidationTest(_RecallTestCase):
    def test_blank_query_is_rejected(self):
        result = self._execute(query="   ")

        self.assertFalse(result.success)
        self.assertIn("query is required", result.error)

    def test_zero_limit_is_rejected(self):
        result = self._execute(query="tomcat", limit=0)

        self.assertFalse(result.success)
        self.assertIn("limit must be at least 1", result.error)

    def test_unknown_kind_is_rejected_rather_than_matching_nothing(self):
        self._add(body=NMAP_OUTPUT, source="exec")

        result = self._execute(query="tomcat", kind="credential")

        self.assertFalse(result.success)
        self.assertIn("kind", result.error)

    def test_query_of_pure_punctuation_returns_no_match_not_a_crash(self):
        self._add(body=NMAP_OUTPUT, source="exec")

        result = self._execute(query="???")

        self.assertTrue(result.success)
        self.assertEqual(result.metadata["count"], 0)


class NoKnowledgeBaseTest(unittest.TestCase):
    def test_reports_cleanly_when_no_engagement_is_active(self):
        tool = RecallTool(_create_mock_getter(None))

        result = _run(tool.execute({"query": "tomcat"}))

        self.assertFalse(result.success)
        self.assertIn("No knowledge base is active", result.error)


class SchemaTest(_RecallTestCase):
    def test_schema_documents_the_agent_drilldown(self):
        schema = self.tool.get_generic_schema()

        self.assertEqual(schema.name, "recall")
        self.assertIn("engagement", schema.parameters["properties"])
        self.assertIn("delegated agent", self.tool.description)


if __name__ == "__main__":
    unittest.main()


class OutputBudgetTest(_RecallTestCase):
    """A recalled body is exempt from ingest clipping, so recall bounds itself."""

    def test_expanded_artifact_is_capped(self):
        artifact_id = self._add(body="A" * (MAX_BODY_CHARS * 4), source="http")

        result = self._execute(query=f"artifact#{artifact_id}")

        self.assertTrue(result.success)
        self.assertLess(len(result.output), MAX_BODY_CHARS * 2)
        self.assertIn("characters elided", result.output)
        self.assertIn(f"artifact#{artifact_id}", result.output)

    def test_keyword_reference_recovers_controls_hidden_by_head_tail_clipping(self):
        body = (
            "HEAD"
            + "x" * MAX_BODY_CHARS
            + '\n{"control_id":"SV-270743","status":"failed"}\n'
            + "x" * MAX_BODY_CHARS
            + "TAIL"
        )
        artifact_id = self._add(body=body, source="compliance_scan")
        self.assertNotIn(
            "SV-270743", self._execute(query=f"artifact#{artifact_id}").output
        )

        for query in (
            f'artifact#{artifact_id} "SV-270743"',
            f'"SV-270743" artifact#{artifact_id}',
            f'"SV-270743" artifact#{artifact_id} failed',
        ):
            with self.subTest(query=query):
                result = self._execute(query=query, full=True)

                self.assertIn(
                    '"control_id":"SV-270743","status":"failed"', result.output
                )
                self.assertIn("not the full artifact", result.output)
                self.assertNotIn("HEAD", result.output)
                self.assertLess(len(result.output), MAX_BODY_CHARS)

    def test_keyword_reference_stays_scoped_and_reports_missing_terms(self):
        artifact_id = self._add(
            body="Selected control SV-270743 is failed", source="exec"
        )
        self._add(body="Other artifact: SV-999999 passed", source="exec")

        result = self._execute(query=f"artifact#{artifact_id} sv-270743 SV-999999")

        self.assertIn("SV-270743 is failed", result.output)
        self.assertIn("Keywords not found: SV-999999", result.output)
        self.assertNotIn("Other artifact", result.output)

    def test_keyword_reference_never_substitutes_unmatched_head(self):
        artifact_id = self._add(body="Unrelated report header", source="exec")

        result = self._execute(query=f"artifact#{artifact_id} missing-control")

        self.assertIn("No matching region", result.output)
        self.assertNotIn("Unrelated report header", result.output)

    def test_capped_body_keeps_both_ends(self):
        artifact_id = self._add(
            body="HEAD-MARKER" + ("x" * MAX_BODY_CHARS * 2) + "TAIL-MARKER",
            source="http",
        )

        result = self._execute(query=f"artifact#{artifact_id}")

        self.assertIn("HEAD-MARKER", result.output)
        self.assertIn("TAIL-MARKER", result.output)

    def test_small_body_is_returned_whole_and_unannotated(self):
        self._add(body=NMAP_OUTPUT, source="exec")

        result = self._execute(query="tomcat", full=True)

        self.assertIn("Apache Tomcat 9.0.30", result.output)
        self.assertNotIn("characters elided", result.output)

    def test_full_over_many_hits_is_bounded_in_total(self):
        for i in range(10):
            self._add(body=f"tomcat {i} " + ("y" * MAX_BODY_CHARS), source="exec")

        result = self._execute(query="tomcat", full=True, limit=10)

        self.assertTrue(result.success)
        self.assertEqual(result.metadata["count"], 10)
        # Without a total budget this is limit x body — the shape that put
        # 8.5 MB into one agent's context.
        self.assertLess(len(result.output), MAX_TOTAL_BODY_CHARS * 2)
        self.assertIn("output budget", result.output)
