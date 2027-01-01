import json
import unittest

from kerkov.core.tool_call_display import (
    MAX_VALUE_CHARS,
    PREVIEW_MAX_LINES,
    FinishedCall,
    call_folds,
    call_label,
    format_elapsed,
    group_label,
    result_note,
    summarize_call,
    summarize_output,
)


class SummarizeCallTest(unittest.TestCase):
    def test_short_call_renders_every_argument(self):
        self.assertEqual(
            summarize_call("exec", {"command": "ls -la", "timeout": 30}, 80),
            "exec(command='ls -la', timeout=30)",
        )

    def test_keeps_the_models_argument_order(self):
        summary = summarize_call("http", {"url": "https://x", "method": "GET"}, 80)
        self.assertLess(summary.index("url="), summary.index("method="))

    def test_long_strings_are_cut_and_escaped_onto_one_line(self):
        summary = summarize_call(
            "add_note", {"text": "first line\nsecond ‮" + "x" * 200}, 200
        )
        self.assertNotIn("\n", summary)
        self.assertNotIn("‮", summary)
        self.assertIn("\\n", summary)
        self.assertIn("…", summary)
        self.assertLess(len(summary), MAX_VALUE_CHARS + 40)

    def test_collections_render_as_counts(self):
        summary = summarize_call(
            "add_note",
            {"citations": ["a", "b", "c"], "headers": {"Authorization": "secret"}},
            120,
        )
        self.assertIn("citations=[3 items]", summary)
        self.assertIn("headers={1 key}", summary)
        self.assertNotIn("secret", summary)

    def test_arguments_that_do_not_fit_are_counted(self):
        params = {f"arg{n}": "v" * 30 for n in range(8)}
        summary = summarize_call("mcp__server__tool", params, 100)
        self.assertLessEqual(len(summary), 100)
        self.assertIn("arg0=", summary)
        self.assertRegex(summary, r", \+\d+ more\)$")

    def test_an_oversized_first_argument_is_clipped_to_width(self):
        summary = summarize_call("exec", {"command": "x" * 50}, 30)
        self.assertEqual(len(summary), 30)
        self.assertTrue(summary.endswith("…"))

    def test_write_omits_the_file_body(self):
        summary = summarize_call(
            "write", {"file_path": "a.py", "content": "TOKEN=hunter2\n"}, 80
        )
        self.assertEqual(summary, "write → a.py (py, 1 line)")


class SummarizeOutputTest(unittest.TestCase):
    def test_empty_output_has_no_preview(self):
        self.assertEqual(summarize_output("  \n", 80), [])

    def test_text_is_bounded_and_counts_the_rest(self):
        output = "\n".join(f"line {n}" for n in range(10))
        preview = summarize_output(output, 80)
        self.assertEqual(preview[:PREVIEW_MAX_LINES], ["line 0", "line 1", "line 2"])
        self.assertEqual(preview[-1], "… +7 more lines")

    def test_long_lines_are_clipped_and_tabs_expanded(self):
        preview = summarize_output("a\tb" + "x" * 200, 40)
        self.assertEqual(len(preview[0]), 40)
        self.assertNotIn("\t", preview[0])
        self.assertNotIn("\\t", preview[0])

    def test_json_object_shows_top_level_fields(self):
        output = json.dumps(
            {"id": 6, "status": "active", "citations": ["a", "b"], "text": "y" * 500}
        )
        self.assertEqual(
            summarize_output(output, 200),
            [
                "{id: 6, status: 'active', citations: [2 items], text: '"
                + "y" * MAX_VALUE_CHARS
                + "…'}"
            ],
        )

    def test_json_object_that_does_not_fit_counts_hidden_fields(self):
        output = json.dumps({f"key{n}": "v" * 20 for n in range(10)})
        (line,) = summarize_output(output, 80)
        self.assertLessEqual(len(line), 80)
        self.assertRegex(line, r", \+\d+ more\}$")

    def test_json_array_is_counted(self):
        self.assertEqual(summarize_output("[1, 2, 3]", 80), ["[3 items]"])

    def test_invalid_json_falls_back_to_text(self):
        self.assertEqual(summarize_output("{not json", 80), ["{not json"])

    def test_json_too_deep_to_parse_falls_back_to_text(self):
        output = "[" * 100_000
        self.assertEqual(summarize_output(output, 20), [output[:19] + "…"])


class CallLabelTest(unittest.TestCase):
    def test_labels_name_what_each_call_acts_on(self):
        for name, params, label in (
            ("exec", {"command": "nmap  -sV\n10.0.0.5"}, "nmap -sV 10.0.0.5"),
            ("process", {"action": "poll", "session_id": "s1"}, "poll s1"),
            (
                "process",
                {"action": "run", "session_id": "s1", "text": "id;\nuname  -a"},
                "run s1 id; uname -a",
            ),
            (
                "process",
                {"action": "paste", "session_id": "s1", "text": "hunter2"},
                "paste s1",
            ),
            ("http", {"url": "http://x/a"}, "GET http://x/a"),
            ("http", {"method": "post", "profile": "login"}, "POST login"),
            ("write", {"file_path": "a.py", "content": "x"}, "a.py (py, 1 line)"),
            ("sast_scan", {"target": "/srv/app"}, "/srv/app"),
            ("compliance_scan", {"host": "web01", "profile": "p"}, "web01"),
            ("recall", {"query": "nmap"}, "query='nmap'"),
            ("mcp__srv__tool", {"q": 1}, "q=1"),
            ("exec", {}, ""),
        ):
            with self.subTest(name=name, params=params):
                self.assertEqual(call_label(name, params), label)

    def test_labels_leave_out_credentials_at_any_depth(self):
        params = {
            "host": "10.0.0.5",
            "api_key": "hunter2",
            "options": {"headers": [{"Authorization": "hunter2"}]},
        }
        self.assertEqual(
            call_label("mcp__demo__status", params),
            "host='10.0.0.5', api_key=[redacted], options={1 key}",
        )
        self.assertNotIn("hunter2", summarize_call("mcp__demo__status", params, 200))

    def test_labels_are_bounded_and_escape_display_controls(self):
        label = call_label("http", {"url": "http://x/\u202e" + "a" * 500}, 80)
        self.assertEqual(len(label), 80)
        self.assertIn("\\u202e", label)

    def test_notes_report_exits_statuses_and_findings(self):
        for name, metadata, note in (
            ("exec", {"exit_code": 0}, None),
            ("exec", {"exit_code": 1}, "exit 1"),
            ("http", {"status": 404, "content_type": "text/html"}, "→ 404 · text/html"),
            ("vulnerability_scan", {"match_count": 1}, "1 finding"),
            (
                "compliance_report",
                {"counts": {"failed": 2, "passed": 9, "error": 0}},
                "9 passed · 2 failed",
            ),
            ("read", {"exit_code": 1}, None),
        ):
            with self.subTest(name=name, metadata=metadata):
                self.assertEqual(result_note(name, metadata), note)


class GroupLabelTest(unittest.TestCase):
    def test_kinds_are_counted_in_the_order_they_first_appeared(self):
        calls = [
            FinishedCall("exec"),
            FinishedCall("read", {"file_path": "a.py"}),
            FinishedCall("exec"),
        ]
        self.assertEqual(group_label(calls), "Ran 2 commands, read 1 file")

    def test_every_kind_has_a_singular_and_a_plural(self):
        for name, one, two in (
            ("exec", "Ran 1 command", "Ran 2 commands"),
            ("read", "Read 1 file", "Read 2 files"),
            ("write", "Wrote 1 file", "Wrote 2 files"),
            ("search_files", "Searched files 1 time", "Searched files 2 times"),
            ("http", "Sent 1 request", "Sent 2 requests"),
            ("web_search", "Ran 1 web search", "Ran 2 web searches"),
            ("read_url", "Read 1 page", "Read 2 pages"),
            ("cve_lookup", "Made 1 CVE lookup", "Made 2 CVE lookups"),
            ("mcp__srv__exec", "Made 1 other call", "Made 2 other calls"),
        ):
            with self.subTest(name=name):
                self.assertEqual(group_label([FinishedCall(name)]), one)
                self.assertEqual(group_label([FinishedCall(name)] * 2), two)

    def test_files_are_counted_by_distinct_path(self):
        reads = [
            FinishedCall("read", {"file_path": path})
            for path in ("a.py", "./a.py", "b.py")
        ]
        self.assertEqual(group_label(reads), "Read 2 files")

    def test_files_are_counted_by_the_saved_path_when_the_arguments_are_missing(self):
        for name, label in (("read", "Read 2 files"), ("write", "Wrote 2 files")):
            with self.subTest(name=name):
                calls = [
                    FinishedCall(name, metadata={"file_path": path})
                    for path in ("/work/a.txt", "/work/a.txt", "/work/b.txt")
                ]
                self.assertEqual(group_label(calls), label)

    def test_unlike_other_tools_are_counted_together(self):
        calls = [FinishedCall("recall"), FinishedCall("mcp__a__b")]
        self.assertEqual(group_label(calls), "Made 2 other calls")

    def test_nonzero_exits_and_notices_are_reported(self):
        failed = FinishedCall("exec", metadata={"exit_code": 1})
        self.assertEqual(
            group_label([failed, FinishedCall("exec"), FinishedCall("exec")]),
            "Ran 3 commands · 1 nonzero exit",
        )
        self.assertEqual(
            group_label([failed, failed], notices=1),
            "Ran 2 commands · 2 nonzero exits · 1 notice",
        )

    def test_time_is_the_total_and_only_when_every_call_has_one(self):
        timed = FinishedCall("exec", seconds=6.5)
        self.assertEqual(group_label([timed, timed]), "Ran 2 commands · 13s")
        self.assertEqual(group_label([timed, FinishedCall("exec")]), "Ran 2 commands")
        self.assertEqual(
            [format_elapsed(s) for s in (0.04, 9.94, 9.96, 59.4, 59.6, 125)],
            ["0.0s", "9.9s", "10s", "59s", "1m 0s", "2m 5s"],
        )

    def test_untested_compliance_checks_have_a_readable_label(self):
        counts = {"passed": 4, "no_tests": 2}
        for tool in ("compliance_scan", "compliance_report"):
            self.assertEqual(
                result_note(tool, {"counts": counts}),
                "4 passed · 2 without tests",
            )
        self.assertEqual(counts, {"passed": 4, "no_tests": 2})

    def test_summary_splits_only_matching_openscap_exclusions(self):
        metadata = {
            "counts": {"passed": 10, "failed": 18, "skipped": 749},
            "xccdf_counts": {"notapplicable": 58, "notselected": 691},
        }
        self.assertEqual(
            result_note("compliance_scan", metadata),
            "10 passed · 18 failed · 58 not applicable · 691 outside this profile",
        )
        self.assertEqual(metadata["counts"]["skipped"], 749)
        for invalid in [692, -1, "691", None]:
            metadata["xccdf_counts"]["notselected"] = invalid
            self.assertEqual(
                result_note("compliance_scan", metadata),
                "10 passed · 18 failed · 749 skipped",
            )

    def test_findings_host_changes_and_agents_never_fold(self):
        for name in (
            "vulnerability_scan",
            "sast_scan",
            "compliance_scan",
            "compliance_report",
            "ansible",
            "delegate",
        ):
            with self.subTest(name=name):
                self.assertFalse(call_folds(name))
        for name in ("exec", "agent_wait", "mcp__srv__compliance_scan"):
            with self.subTest(name=name):
                self.assertTrue(call_folds(name))


if __name__ == "__main__":
    unittest.main()
