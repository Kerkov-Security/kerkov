"""Tests for the approval rules engine."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pydantic import ConfigDict

from kerkov.core.approval_scope import ApprovalScope, exact_pattern
from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.core.session.approval_rules import (
    ApprovalRule,
    ApprovalRulesEngine,
    _parse_rule_string,
    _rule_matches,
    allow_rule_choices,
    append_rule_to_file,
    broad_allow_rule,
    default_approvals_source,
    exact_allow_rule,
    parse_rules,
    render_call_string,
)
from kerkov.tools.base_tool import ToolParams
from kerkov.tools.exec_tool import ExecTool
from kerkov.tools.http_tool import HTTPTool
from kerkov.tools.process_tool import ProcessTool
from kerkov.tools.read_tool import ReadTool
from kerkov.tools.web_search_tool import WebSearchTool
from kerkov.tools.write_tool import WriteTool


class _StyledParams(ToolParams):
    model_config = ConfigDict(extra="allow")

    name: str = "report"
    style: str = "plain"
    duration: int = 1


def _create_mock_tool(scope: ApprovalScope) -> MagicMock:
    tool = MagicMock()
    tool.name = "t"
    tool.approval_scope.return_value = scope
    tool.get_params_class.return_value = _StyledParams
    return tool


class ParseRuleStringTest(unittest.TestCase):
    def test_simple_glob(self):
        tool, params = _parse_rule_string("exec({'command': 'ping *'})")
        self.assertEqual(tool, "exec")
        self.assertEqual(params, {"command": "ping *"})

    def test_empty_params(self):
        tool, params = _parse_rule_string("read({})")
        self.assertEqual(tool, "read")
        self.assertEqual(params, {})

    def test_empty_parens(self):
        tool, params = _parse_rule_string("read()")
        self.assertEqual(tool, "read")
        self.assertEqual(params, {})

    def test_multiple_fields(self):
        tool, params = _parse_rule_string("http({'method': 'GET', 'url': 'https://*'})")
        self.assertEqual(tool, "http")
        self.assertEqual(params, {"method": "GET", "url": "https://*"})

    def test_regex_prefix_preserved(self):
        tool, params = _parse_rule_string("exec({'command': 're:.*sudo.*'})")
        self.assertEqual(params["command"], "re:.*sudo.*")

    def test_missing_paren_raises(self):
        with self.assertRaises(ValueError):
            _parse_rule_string("exec")

    def test_non_dict_raises(self):
        with self.assertRaises(ValueError):
            _parse_rule_string("exec(['ls'])")


class ParseRulesTest(unittest.TestCase):
    def test_allow_entry(self):
        rules = parse_rules([{"allow": "exec({'command': 'ls *'})"}])
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].action, "allow")
        self.assertEqual(rules[0].tool, "exec")
        self.assertEqual(rules[0].params, {"command": "ls *"})

    def test_deny_entry(self):
        rules = parse_rules([{"deny": "exec({'command': 'rm *'})"}])
        self.assertEqual(rules[0].action, "deny")

    def test_mixed_list(self):
        rules = parse_rules(
            [
                {"deny": "exec({'command': 'rm *'})"},
                {"allow": "exec({'command': 'ls *'})"},
            ]
        )
        self.assertEqual(rules[0].action, "deny")
        self.assertEqual(rules[1].action, "allow")

    def test_unknown_key_raises(self):
        with self.assertRaises(ValueError):
            parse_rules([{"noop": "exec({})"}])


class RuleMatchesTest(unittest.TestCase):
    def _rule(self, action: str, tool: str, **params: str) -> ApprovalRule:
        return ApprovalRule(action=action, tool=tool, params=params)  # type: ignore[arg-type]

    def test_tool_name_mismatch(self):
        rule = self._rule("allow", "read")
        self.assertFalse(_rule_matches(rule, "exec", {}))

    def test_empty_params_matches_any_call(self):
        rule = self._rule("allow", "read")
        self.assertTrue(_rule_matches(rule, "read", {"path": "/etc/passwd"}))

    def test_glob_match(self):
        rule = self._rule("deny", "exec", command="rm *")
        self.assertTrue(_rule_matches(rule, "exec", {"command": "rm foo"}))
        self.assertFalse(_rule_matches(rule, "exec", {"command": "ls foo"}))

    def test_glob_wildcard_any(self):
        rule = self._rule("allow", "exec", command="ping *")
        self.assertTrue(_rule_matches(rule, "exec", {"command": "ping google.com"}))

    def test_regex_match(self):
        rule = self._rule("deny", "exec", command="re:.*sudo.*")
        self.assertTrue(_rule_matches(rule, "exec", {"command": "sudo rm -rf /"}))
        self.assertFalse(_rule_matches(rule, "exec", {"command": "ls"}))

    def test_partial_match_ignores_extra_params(self):
        rule = self._rule("allow", "http", method="GET")
        self.assertTrue(
            _rule_matches(rule, "http", {"method": "GET", "url": "https://example.com"})
        )

    def test_missing_field_no_match(self):
        rule = self._rule("allow", "exec", command="ls *")
        self.assertFalse(_rule_matches(rule, "exec", {}))


class RenderCallStringTest(unittest.TestCase):
    def test_sorted_keys(self):
        result = render_call_string("exec", {"mode": "one_shot", "command": "ls"})
        self.assertEqual(result, "exec({'command': 'ls', 'mode': 'one_shot'})")

    def test_empty_params(self):
        result = render_call_string("read", {})
        self.assertEqual(result, "read({})")

    def test_write_content_is_summarized(self):
        result = render_call_string(
            "write",
            {
                "file_path": "scripts/check.py",
                "content": "print('first')\nprint('second')\n",
            },
        )

        self.assertEqual(result, "write → scripts/check.py (py, 2 lines)")
        self.assertNotIn("print", result)

    def test_write_append_action_is_visible(self):
        result = render_call_string(
            "write",
            {"file_path": "notes.txt", "content": "next", "append": "yes"},
        )

        self.assertEqual(result, "append → notes.txt (txt, 1 line)")

    def test_write_false_string_uses_overwrite_action(self):
        result = render_call_string(
            "write",
            {"file_path": "notes.txt", "content": "next", "append": "false"},
        )

        self.assertEqual(result, "write → notes.txt (txt, 1 line)")

    def test_write_append_action_survives_unrelated_invalid_fields(self):
        for append in (True, "yes", 1):
            for extra in ({}, {"content": None}, {"content": ["invalid"]}):
                with self.subTest(append=append, extra=extra):
                    result = render_call_string(
                        "write", {"file_path": "notes.txt", "append": append, **extra}
                    )
                    self.assertTrue(result.startswith("append → notes.txt"))

    def test_write_invalid_append_is_disclosed(self):
        result = render_call_string(
            "write",
            {"file_path": "notes.txt", "content": "next", "append": "invalid"},
        )

        self.assertEqual(result, "write (invalid append) → notes.txt (txt, 1 line)")

    def test_write_line_counts_use_only_lf(self):
        for content, expected in (
            ("", "0 lines"),
            ("\n", "1 line"),
            ("first\n", "1 line"),
            ("first\n\n", "2 lines"),
            ("first\nsecond", "2 lines"),
            ("first\r\nsecond\r\n", "2 lines"),
            ("first\v\f\r\x1c\x1d\x1e\x85\u2028\u2029second", "1 line"),
        ):
            with self.subTest(content=content):
                result = render_call_string(
                    "write", {"file_path": "notes.txt", "content": content}
                )
                self.assertEqual(result, f"write → notes.txt (txt, {expected})")

    def test_write_path_control_characters_are_escaped(self):
        result = render_call_string(
            "write",
            {
                "file_path": "scripts/\u202eevil\nname.py\u2066",
                "content": "print('safe')",
            },
        )

        self.assertEqual(
            result,
            "write → scripts/\\u202eevil\\nname.py\\u2066 " "(py\\u2066, 1 line)",
        )
        self.assertNotIn("\n", result)
        self.assertNotIn("\u202e", result)
        self.assertNotIn("\u2066", result)

    def test_write_path_preserves_printable_unicode(self):
        result = render_call_string(
            "write",
            {"file_path": "scripts/résumé-🐍.py", "content": "print('safe')"},
        )

        self.assertEqual(result, "write → scripts/résumé-🐍.py (py, 1 line)")


class ApprovalRulesEngineTest(unittest.TestCase):
    def test_no_rules_returns_none(self):
        engine = ApprovalRulesEngine()
        result = engine.evaluate("exec", {"command": "ls"})
        self.assertIsNone(result)

    def test_allow_rule_matched(self):
        engine = ApprovalRulesEngine(
            file_rules=[ApprovalRule(action="allow", tool="read", params={})]
        )
        result = engine.evaluate("read", {"path": "/tmp/file"})
        self.assertEqual(result, "allow")

    def test_deny_rule_matched(self):
        engine = ApprovalRulesEngine(
            file_rules=[
                ApprovalRule(action="deny", tool="exec", params={"command": "rm *"})
            ]
        )
        self.assertEqual(engine.evaluate("exec", {"command": "rm foo"}), "deny")

    def test_first_match_wins(self):
        engine = ApprovalRulesEngine(
            file_rules=[
                ApprovalRule(action="deny", tool="exec", params={"command": "rm *"}),
                ApprovalRule(action="allow", tool="exec", params={}),
            ]
        )
        self.assertEqual(engine.evaluate("exec", {"command": "rm foo"}), "deny")
        self.assertEqual(engine.evaluate("exec", {"command": "ls"}), "allow")

    def test_session_rules_checked_before_file_rules(self):
        """Session rules outrank file rules — but never a file deny."""
        engine = ApprovalRulesEngine(
            file_rules=[
                ApprovalRule(action="allow", tool="exec", params={"command": "ls *"})
            ]
        )
        engine.add_session_rule(
            ApprovalRule(action="deny", tool="exec", params={"command": "ls /tmp"})
        )
        self.assertEqual(engine.evaluate("exec", {"command": "ls /tmp"}), "deny")
        self.assertEqual(engine.evaluate("exec", {"command": "ls /var"}), "allow")

    def test_clear_session_rules(self):
        engine = ApprovalRulesEngine()
        engine.add_session_rule(ApprovalRule(action="allow", tool="read", params={}))
        engine.clear_session_rules()
        self.assertIsNone(engine.evaluate("read", {}))

    def test_from_file_missing(self):
        engine = ApprovalRulesEngine.from_file(Path("/nonexistent/approvals.yaml"))
        self.assertIsNone(engine.evaluate("exec", {"command": "ls"}))

    def test_from_file_loads_rules(self):
        content = (
            "rules:\n"
            '  - allow: "read({})"\n'
            "  - deny: \"exec({'command': 'rm *'})\"\n"
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as tmp:
            tmp.write(content)
            tmp_path = Path(tmp.name)

        try:
            engine = ApprovalRulesEngine.from_file(tmp_path)
            self.assertEqual(engine.evaluate("read", {"path": "/tmp/x"}), "allow")
            self.assertEqual(engine.evaluate("exec", {"command": "rm foo"}), "deny")
            self.assertIsNone(
                engine.evaluate("write", {"path": "/tmp/x", "content": ""})
            )
        finally:
            tmp_path.unlink()


class FromFilesTest(unittest.TestCase):
    def test_single_file_loaded(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write('rules:\n  - allow: "read({})"\n')
            path = Path(f.name)
        try:
            engine = ApprovalRulesEngine.from_files(path)
            self.assertEqual(engine.evaluate("read", {}), "allow")
        finally:
            path.unlink()

    def test_missing_files_skipped(self):
        engine = ApprovalRulesEngine.from_files(
            Path("/nonexistent/user.yaml"),
            Path("/nonexistent/project.yaml"),
        )
        self.assertIsNone(engine.evaluate("read", {}))

    def test_earlier_file_takes_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_path = Path(tmp) / "user.yaml"
            project_path = Path(tmp) / "project.yaml"
            user_path.write_text('rules:\n  - allow: "exec({})"\n', encoding="utf-8")
            project_path.write_text('rules:\n  - deny: "exec({})"\n', encoding="utf-8")
            engine = ApprovalRulesEngine.from_files(user_path, project_path)
            self.assertEqual(engine.evaluate("exec", {"command": "ls"}), "allow")

    def test_later_file_rules_apply_when_no_earlier_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_path = Path(tmp) / "user.yaml"
            project_path = Path(tmp) / "project.yaml"
            user_path.write_text('rules:\n  - allow: "read({})"\n', encoding="utf-8")
            project_path.write_text('rules:\n  - deny: "exec({})"\n', encoding="utf-8")
            engine = ApprovalRulesEngine.from_files(user_path, project_path)
            self.assertEqual(engine.evaluate("read", {}), "allow")
            self.assertEqual(engine.evaluate("exec", {"command": "rm foo"}), "deny")

    def test_partial_missing_still_loads_present_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_path = Path(tmp) / "project.yaml"
            project_path.write_text('rules:\n  - deny: "exec({})"\n', encoding="utf-8")
            engine = ApprovalRulesEngine.from_files(
                Path(tmp) / "user.yaml",  # missing
                project_path,
            )
            self.assertEqual(engine.evaluate("exec", {"command": "ls"}), "deny")

    def test_source_checkout_default_uses_repo_config(self):
        repo_root = Path(__file__).resolve().parents[2]
        source = default_approvals_source(start_dir=Path(__file__))
        self.assertEqual(source, repo_root / "config" / "approvals.yaml")

    def test_packaged_default_rules_load_without_repo_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = default_approvals_source(start_dir=Path(tmp))
            engine = ApprovalRulesEngine.from_files(source)

        self.assertEqual(engine.evaluate("exec", {"command": "sudo whoami"}), "deny")
        self.assertEqual(engine.evaluate("read", {"file_path": "/tmp/x"}), "allow")

    def test_zap_read_only_actions_are_allowed_but_scans_require_decision(self):
        source = default_approvals_source(start_dir=Path(__file__))
        engine = ApprovalRulesEngine.from_files(source)

        for action in ["status", "spider_status", "active_scan_status", "alerts"]:
            with self.subTest(action=action):
                self.assertEqual(engine.evaluate("zap", {"action": action}), "allow")
        self.assertIsNone(
            engine.evaluate(
                "zap",
                {"action": "active_scan_start", "target": "https://example.test"},
            )
        )
        self.assertIsNone(
            engine.evaluate("zap", {"action": "scan_stop", "scan_id": "1"})
        )


class AppendRuleToFileTest(unittest.TestCase):
    def _allow_rule(self, tool: str, **params: str) -> ApprovalRule:
        return ApprovalRule(action="allow", tool=tool, params=params)

    def _deny_rule(self, tool: str, **params: str) -> ApprovalRule:
        return ApprovalRule(action="deny", tool=tool, params=params)

    def test_creates_file_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "approvals.yaml"
            rule = self._allow_rule("read")
            append_rule_to_file(path, rule)
            self.assertTrue(path.exists())
            engine = ApprovalRulesEngine.from_file(path)
            self.assertEqual(engine.evaluate("read", {}), "allow")

    def test_appends_to_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "approvals.yaml"
            append_rule_to_file(path, self._allow_rule("read"))
            append_rule_to_file(path, self._deny_rule("exec", command="rm *"))
            engine = ApprovalRulesEngine.from_file(path)
            self.assertEqual(engine.evaluate("read", {}), "allow")
            self.assertEqual(engine.evaluate("exec", {"command": "rm foo"}), "deny")

    def test_round_trip_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "approvals.yaml"
            rule = self._allow_rule("exec", command="ping *", mode="one_shot")
            append_rule_to_file(path, rule)
            engine = ApprovalRulesEngine.from_file(path)
            self.assertEqual(
                engine.evaluate(
                    "exec", {"command": "ping 8.8.8.8", "mode": "one_shot"}
                ),
                "allow",
            )
            self.assertIsNone(
                engine.evaluate("exec", {"command": "ls", "mode": "one_shot"})
            )

    def test_creates_parent_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "dir" / "approvals.yaml"
            append_rule_to_file(path, self._allow_rule("read"))
            self.assertTrue(path.exists())

    def test_hand_written_comments_and_order_are_kept(self):
        original = (
            "# Engagement rules\n"
            "rules:\n"
            "  # never touch the DC\n"
            "  - deny: \"exec({'command': '*10.0.0.1*'})\"\n"
            "  - allow: \"exec({'command': 'nmap *'})\"\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "approvals.yaml"
            path.write_text(original, encoding="utf-8")
            append_rule_to_file(path, self._allow_rule("exec", command="whoami"))
            text = path.read_text(encoding="utf-8")
            engine = ApprovalRulesEngine.from_file(path)

        self.assertTrue(text.startswith(original))
        self.assertEqual(
            [(r.action, r.params.get("command")) for r in engine.file_rules],
            [("deny", "*10.0.0.1*"), ("allow", "nmap *"), ("allow", "whoami")],
        )

    def test_line_endings_are_kept(self):
        for newline in (b"\n", b"\r\n"):
            original = b"# mine" + newline + b"rules:" + newline + b"- allow: read({})"
            with self.subTest(newline=newline), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "approvals.yaml"
                path.write_bytes(original + newline)
                append_rule_to_file(path, self._allow_rule("exec", command="id"))
                raw = path.read_bytes()
                self.assertTrue(raw.startswith(original + newline))
                self.assertEqual(raw.count(b"\n"), raw.count(newline))

    def test_layouts_without_a_block_list_still_gain_the_rule(self):
        for original in (
            "rules: []\n",
            "# empty\n",
            "rules:\n- allow: read({})\n",
            "rules: [{allow: 'read({})'}]\nother: 1\n",
        ):
            with self.subTest(original=original):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "approvals.yaml"
                    path.write_text(original, encoding="utf-8")
                    append_rule_to_file(path, self._allow_rule("exec", command="id"))
                    engine = ApprovalRulesEngine.from_file(path)
                self.assertEqual(
                    engine.evaluate("exec", {"command": "id"}), "allow", original
                )

    def test_a_failed_write_leaves_the_file_untouched(self):
        original = "# keep me\nrules: []\n"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "approvals.yaml"
            path.write_text(original, encoding="utf-8")
            with patch(
                "kerkov.core.session.approval_rules.os.replace",
                side_effect=OSError("disk full"),
            ):
                with self.assertRaises(OSError):
                    append_rule_to_file(path, self._allow_rule("read"))
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertEqual(list(Path(tmp).iterdir()), [path])


if __name__ == "__main__":
    unittest.main()


class AllowRuleChoicesTest(unittest.TestCase):
    def test_http_broad_rung_scopes_to_origin_and_method(self):
        choices = allow_rule_choices(
            HTTPTool(),
            {
                "method": "GET",
                "timeout": 30,
                "url": "https://course.example.com/lectures.html",
            },
        )
        self.assertEqual(len(choices), 2)
        self.assertEqual(
            choices[0].rule.params,
            {"method": "GET", "url": "https://course.example.com/*"},
        )

    def test_http_origin_keeps_non_default_port(self):
        rule = broad_allow_rule(
            HTTPTool(), {"method": "GET", "url": "http://192.0.2.10:8080/admin/login"}
        )
        assert rule is not None
        self.assertEqual(rule.params["url"], "http://192.0.2.10:8080/*")

    def test_http_origin_drops_url_credentials(self):
        rule = broad_allow_rule(
            HTTPTool(), {"method": "GET", "url": "https://user:pw@example.org/a"}
        )
        assert rule is not None
        self.assertNotIn("pw", rule.params["url"])
        self.assertEqual(rule.params["url"], "https://example.org/*")

    def test_http_profile_call_scopes_to_profile(self):
        rule = broad_allow_rule(
            HTTPTool(), {"method": "POST", "profile": "htb", "path": "/api/x"}
        )
        assert rule is not None
        self.assertEqual(rule.params, {"profile": "htb", "method": "POST"})

    def test_http_without_url_or_profile_has_no_broad_rung(self):
        self.assertIsNone(broad_allow_rule(HTTPTool(), {"method": "GET"}))

    def test_exec_is_exact_only(self):
        params = {"command": "sudo -l", "mode": "one_shot"}
        self.assertIsNone(broad_allow_rule(ExecTool(), params))
        choices = allow_rule_choices(ExecTool(), params)
        self.assertEqual(len(choices), 1)
        self.assertEqual(choices[0].rule, exact_allow_rule(ExecTool(), params))
        self.assertEqual(choices[0].rule.params["command"], "sudo -l")

    def test_path_tools_scope_to_parent_directory(self):
        rule = broad_allow_rule(ReadTool(), {"file_path": "/etc/passwd"})
        assert rule is not None
        # macOS resolves /etc through the /private/etc symlink. Saved allows
        # intentionally use the canonical directory on every platform.
        parent = Path("/etc/passwd").resolve().parent
        self.assertEqual(rule.params, {"file_path": f"{parent.as_posix()}/*"})

    def test_bare_filename_has_no_directory_boundary(self):
        self.assertIsNone(broad_allow_rule(ReadTool(), {"file_path": "passwd"}))

    def test_action_tools_scope_to_action(self):
        rule = broad_allow_rule(ProcessTool(), {"action": "kill", "session_id": "s3"})
        assert rule is not None
        self.assertEqual(rule.params, {"action": "kill"})

    def test_tool_without_boundary_offers_blanket(self):
        rule = broad_allow_rule(WebSearchTool(), {"query": "cve-2024-1234"})
        assert rule is not None
        self.assertEqual(rule.params, {})

    def test_volatile_params_dropped_from_exact_rule(self):
        rule = exact_allow_rule(
            HTTPTool(), {"method": "GET", "url": "https://example.net/a", "timeout": 30}
        )
        self.assertNotIn("timeout", rule.params)
        self.assertEqual(rule.params["method"], "GET")
        self.assertEqual(rule.params["url"], "https://example.net/a")

    def test_write_content_never_reaches_a_rule(self):
        params = {"file_path": "/tmp/a.env", "content": "TOKEN=hunter2\n"}
        for rule_string in (
            c.rule_string for c in allow_rule_choices(WriteTool(), params)
        ):
            self.assertNotIn("hunter2", rule_string)

    def test_url_credentials_never_reach_the_exact_rule(self):
        """The URL identifies the call, so it is sanitized rather than dropped."""
        params = {"method": "GET", "url": "https://user:pw@example.org/admin?x=1"}
        for choice in allow_rule_choices(HTTPTool(), params):
            self.assertNotIn("pw", choice.rule_string)
            self.assertNotIn("user", choice.rule_string)
        exact = exact_allow_rule(HTTPTool(), params)
        self.assertEqual(exact.params["url"], "https://example.org/admin[?]x=1")

    def test_sanitized_exact_url_still_matches_the_call_it_came_from(self):
        engine = ApprovalRulesEngine()
        params = {"method": "GET", "url": "https://user:pw@example.org/admin"}
        engine.add_workspace_rule(exact_allow_rule(HTTPTool(), params))
        self.assertEqual(engine.evaluate_call(HTTPTool(), params), "allow")

    def test_request_bodies_never_reach_a_rule(self):
        params = {
            "method": "POST",
            "url": "https://example.org/login",
            "json": {"password": "hunter2"},
            "data": "token=hunter2",
        }
        for choice in allow_rule_choices(HTTPTool(), params):
            self.assertNotIn("hunter2", choice.rule_string)

    def test_http_headers_never_reach_a_rule(self):
        params = {
            "method": "GET",
            "url": "https://example.net/a",
            "headers": {"Authorization": "Bearer tok"},
        }
        for rule_string in (
            c.rule_string for c in allow_rule_choices(HTTPTool(), params)
        ):
            self.assertNotIn("tok", rule_string)

    def test_glob_metacharacters_in_value_are_escaped(self):
        rule = exact_allow_rule(ReadTool(), {"file_path": "/tmp/a[1]*.txt"})
        self.assertTrue(_rule_matches(rule, "read", {"file_path": "/tmp/a[1]*.txt"}))
        self.assertFalse(_rule_matches(rule, "read", {"file_path": "/tmp/a1x.txt"}))

    def test_broad_rung_omitted_when_identical_to_exact(self):
        choices = allow_rule_choices(ProcessTool(), {"action": "list"})
        self.assertEqual(len(choices), 1)
        self.assertEqual(choices[0].label, "this exact call")

    def test_exact_rung_is_always_last(self):
        for tool, params in (
            (HTTPTool(), {"method": "GET", "url": "https://example.net/a"}),
            (ReadTool(), {"file_path": "/etc/passwd"}),
            (ExecTool(), {"command": "ls", "mode": "one_shot"}),
        ):
            self.assertEqual(
                allow_rule_choices(tool, params)[-1].label, "this exact call"
            )


class ProcessRunApprovalTest(unittest.TestCase):
    """`run` types and submits, but it is a grant of its own."""

    RUN = {"action": "run", "session_id": "s1", "text": "id", "timeout": 5000}

    def _evaluate(self, *rules):
        engine = ApprovalRulesEngine(file_rules=parse_rules(list(rules)))
        return engine.evaluate_call(ProcessTool(), self.RUN)

    def test_saved_approvals_for_other_actions_do_not_allow_run(self):
        tool, engine = ProcessTool(), ApprovalRulesEngine()
        for action in ("paste", "submit", "poll"):
            for choice in allow_rule_choices(tool, {**self.RUN, "action": action}):
                engine.add_session_rule(choice.rule)
        self.assertIsNone(engine.evaluate_call(tool, self.RUN))

    def test_default_rules_do_not_allow_run(self):
        engine = ApprovalRulesEngine.from_file(default_approvals_source())
        self.assertIsNone(engine.evaluate_call(ProcessTool(), self.RUN))

    def test_saved_run_approval_covers_only_run(self):
        tool, engine = ProcessTool(), ApprovalRulesEngine()
        rule = broad_allow_rule(tool, self.RUN)
        assert rule is not None
        engine.add_session_rule(rule)
        self.assertEqual(engine.evaluate_call(tool, {**self.RUN, "text": "w"}), "allow")
        for action in ("paste", "submit", "kill"):
            self.assertIsNone(
                engine.evaluate_call(tool, {**self.RUN, "action": action})
            )

    def test_an_exact_approval_survives_a_different_wait(self):
        tool, engine = ProcessTool(), ApprovalRulesEngine()
        poll = {"action": "poll", "session_id": "s1", "timeout": 5000}
        rule = exact_allow_rule(tool, poll)
        assert rule is not None
        engine.add_session_rule(rule)
        self.assertEqual(engine.evaluate_call(tool, {**poll, "timeout": 1}), "allow")
        self.assertIsNone(engine.evaluate_call(tool, {**poll, "session_id": "s2"}))

    def test_a_written_rule_for_one_text_rejects_changed_text(self):
        rule = {"allow": "process({'action': 'run', 'text': 'id'})"}
        engine = ApprovalRulesEngine(file_rules=parse_rules([rule]))
        tool = ProcessTool()
        self.assertEqual(engine.evaluate_call(tool, self.RUN), "allow")
        self.assertIsNone(engine.evaluate_call(tool, {**self.RUN, "text": "w"}))

    def test_typed_input_never_reaches_a_saved_rule(self):
        for typed in (
            {"action": "run", "text": "s3cret"},
            {"action": "paste", "text": "s3cret", "bracketed": False},
            {"action": "write", "data": "s3cret"},
            {"action": "send_keys", "literal": "s3cret"},
            {"action": "send_keys", "keys": ["s3cret"]},
            {"action": "send_keys", "hex_bytes": ["s3cret"]},
        ):
            call = {**typed, "session_id": "s1"}
            with self.subTest(call=call):
                self.assertIsNone(exact_allow_rule(ProcessTool(), call))
                (choice,) = allow_rule_choices(ProcessTool(), call)
                self.assertEqual(choice.rule.params, {"action": typed["action"]})
                self.assertFalse(choice.exact)
                self.assertEqual(choice.label, "any matching process call")

    def test_an_invalid_call_with_typed_input_offers_no_rule(self):
        call = {**self.RUN, "timeout": "soon"}
        self.assertEqual(allow_rule_choices(ProcessTool(), call), [])

    def test_denying_what_run_does_denies_run(self):
        allow_run = {"allow": "process({'action': 'run'})"}
        for denied in (
            "process({'action': 'paste'})",
            "process({'action': 'submit'})",
            "process({'action': 'paste', 'text': 'i*'})",
            "process({'action': 'poll'})",
            "process({'action': 'poll', 'session_id': 's1'})",
        ):
            with self.subTest(denied=denied):
                self.assertEqual(self._evaluate(allow_run, {"deny": denied}), "deny")
        other_text = {"deny": "process({'action': 'paste', 'text': 'rm *'})"}
        self.assertEqual(self._evaluate(allow_run, other_text), "allow")
        other_session = {"deny": "process({'action': 'poll', 'session_id': 's2'})"}
        self.assertEqual(self._evaluate(allow_run, other_session), "allow")
        self.assertIsNone(self._evaluate({"deny": "process({'action': 'kill'})"}))

    def test_an_exact_rule_switched_to_deny_also_denies_run(self):
        """An exact rule pins the defaults of a direct call, which has no text."""
        tool = ProcessTool()
        for action in ("poll", "submit"):
            with self.subTest(action=action):
                direct = {"action": action, "session_id": "s1"}
                rule = exact_allow_rule(tool, direct)
                assert rule is not None
                engine = ApprovalRulesEngine()
                engine.add_session_rule(
                    ApprovalRule(
                        action="allow", tool="process", params={"action": "run"}
                    )
                )
                engine.add_session_rule(rule.model_copy(update={"action": "deny"}))

                self.assertEqual(engine.evaluate_call(tool, direct), "deny")
                self.assertEqual(engine.evaluate_call(tool, self.RUN), "deny")
                other = {**self.RUN, "session_id": "s2"}
                self.assertEqual(engine.evaluate_call(tool, other), "allow")


class BroadRuleBoundaryTest(unittest.TestCase):
    """The origin rung must not leak past the host it was granted for."""

    def setUp(self):
        self.engine = ApprovalRulesEngine()
        rule = broad_allow_rule(
            HTTPTool(), {"method": "GET", "url": "https://example.com/lectures.html"}
        )
        assert rule is not None
        self.engine.add_workspace_rule(rule)

    def _evaluate(self, **params):
        return self.engine.evaluate("http", params)

    def test_sibling_path_is_allowed(self):
        self.assertEqual(
            self._evaluate(method="GET", url="https://example.com/notes.html"), "allow"
        )

    def test_timeout_variation_does_not_break_the_match(self):
        self.assertEqual(
            self._evaluate(method="GET", url="https://example.com/a", timeout=60),
            "allow",
        )
        self.assertEqual(
            self._evaluate(method="GET", url="https://example.com/a"), "allow"
        )

    def test_other_method_still_prompts(self):
        self.assertIsNone(self._evaluate(method="POST", url="https://example.com/a"))

    def test_other_host_still_prompts(self):
        self.assertIsNone(
            self._evaluate(method="GET", url="https://elsewhere.example/a")
        )

    def test_suffix_lookalike_host_still_prompts(self):
        self.assertIsNone(
            self._evaluate(method="GET", url="https://example.com.attacker.example/a")
        )

    def test_other_scheme_still_prompts(self):
        self.assertIsNone(self._evaluate(method="GET", url="http://example.com/a"))

    def test_other_port_still_prompts(self):
        self.assertIsNone(
            self._evaluate(method="GET", url="https://example.com:8443/a")
        )


class SavedRuleBoundaryTest(unittest.TestCase):
    def test_directory_rule_round_trip_blocks_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            allowed = root / "reports"
            allowed.mkdir()
            outside = root / "private"
            outside.mkdir()
            (allowed / "link").symlink_to(outside, target_is_directory=True)
            workspace_token = set_current_workspace(root)
            self.addCleanup(reset_current_workspace, workspace_token)
            for tool in (ReadTool(), WriteTool()):
                with self.subTest(tool=tool.name):
                    rule = broad_allow_rule(tool, {"file_path": "reports/first.txt"})
                    assert rule is not None
                    rules_file = root / f"{tool.name}-approvals.yaml"
                    append_rule_to_file(rules_file, rule)
                    engine = ApprovalRulesEngine.from_file(rules_file)
                    for target in ("reports/next.txt", str(allowed / "next.txt")):
                        self.assertEqual(
                            engine.evaluate(tool.name, {"file_path": target}), "allow"
                        )
                    for target in (
                        "reports/../private/secret.txt",
                        str(allowed / ".." / "private" / "secret.txt"),
                        "reports/link/secret.txt",
                        str(allowed / "link" / "secret.txt"),
                    ):
                        self.assertIsNone(
                            engine.evaluate(tool.name, {"file_path": target}), target
                        )

    def test_exact_file_rule_does_not_follow_a_retargeted_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link = root / "link.txt"
            link.symlink_to(root / "first.txt")
            params = {"file_path": str(link), "content": "x"}
            rule = exact_allow_rule(WriteTool(), params)
            assert rule is not None
            engine = ApprovalRulesEngine(file_rules=[rule])
            self.assertEqual(engine.evaluate_call(WriteTool(), params), "allow")
            link.unlink()
            link.symlink_to(root / "second.txt")
            self.assertIsNone(engine.evaluate_call(WriteTool(), params))

    def test_deny_still_matches_original_path_and_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "link").symlink_to(root / "target")
            for tool, field, value in (
                ("write", "file_path", str(root / "link")),
                ("http", "url", "https://user:pw@example.org/a"),
            ):
                rule = ApprovalRule(action="deny", tool=tool, params={field: value})
                self.assertTrue(_rule_matches(rule, tool, {field: value}))

    def test_http_rules_round_trip_with_credentials_and_ipv6(self):
        with tempfile.TemporaryDirectory() as tmp:
            for host in ("example.org", "[2001:db8::1]", "[2001:db8::1]:8443"):
                params = {"method": "POST", "url": f"https://user:pw@{host}/a?x=1"}
                for index, choice in enumerate(allow_rule_choices(HTTPTool(), params)):
                    with self.subTest(host=host, label=choice.label):
                        path = Path(tmp) / f"{host.replace(':', '_')}-{index}.yaml"
                        append_rule_to_file(path, choice.rule)
                        self.assertNotIn("user:pw", path.read_text())
                        engine = ApprovalRulesEngine.from_file(path)
                        self.assertEqual(
                            engine.evaluate_call(HTTPTool(), params), "allow"
                        )
                        self.assertIsNone(
                            engine.evaluate_call(
                                HTTPTool(), {**params, "method": "GET"}
                            )
                        )
                        self.assertIsNone(
                            engine.evaluate_call(
                                HTTPTool(),
                                {**params, "url": "https://elsewhere.example/a?x=1"},
                            )
                        )
                        sibling = {**params, "url": f"https://user:pw@{host}/b"}
                        self.assertEqual(
                            engine.evaluate_call(HTTPTool(), sibling),
                            "allow" if index == 0 else None,
                        )

    def test_invalid_urls_offer_no_saved_grant(self):
        for url in (
            "https://user:pw@example.org:invalid/a",
            "https://example.org:70000/a",
            "https://[broken]/a",
            "https:///missing-host",
        ):
            with self.subTest(url=url):
                params = {"method": "POST", "url": url}
                self.assertEqual(allow_rule_choices(HTTPTool(), params), [])
                self.assertIsNone(exact_allow_rule(HTTPTool(), params))
                self.assertIsNone(broad_allow_rule(HTTPTool(), params))

    def test_packaged_and_source_defaults_require_http_approval(self):
        root = Path(__file__).resolve().parents[2]
        source = ApprovalRulesEngine.from_file(root / "config/approvals.yaml")
        packaged = ApprovalRulesEngine.from_file(
            root / "src/kerkov/config/approvals.yaml"
        )
        self.assertEqual(source.file_rules, packaged.file_rules)
        for engine in (source, packaged):
            self.assertIsNone(
                engine.evaluate(
                    "http", {"method": "GET", "url": "https://unapproved.example/"}
                )
            )


class DenyPrecedenceTest(unittest.TestCase):
    """A deny in any tier outranks an allow in any tier."""

    def setUp(self):
        self.engine = ApprovalRulesEngine(
            file_rules=parse_rules(
                [{"deny": "exec({'command': 're:(^|[^a-z])sudo($|[^a-z])'})"}]
            )
        )

    def test_blanket_workspace_allow_cannot_retire_a_file_deny(self):
        self.engine.add_workspace_rule(
            ApprovalRule(action="allow", tool="exec", params={})
        )
        self.assertEqual(self.engine.evaluate("exec", {"command": "sudo -l"}), "deny")

    def test_session_allow_cannot_retire_a_file_deny(self):
        self.engine.add_session_rule(
            ApprovalRule(action="allow", tool="exec", params={"command": "sudo *"})
        )
        self.assertEqual(self.engine.evaluate("exec", {"command": "sudo -l"}), "deny")

    def test_unrelated_calls_still_allowed(self):
        self.engine.add_workspace_rule(
            ApprovalRule(action="allow", tool="exec", params={})
        )
        self.assertEqual(self.engine.evaluate("exec", {"command": "ls -la"}), "allow")

    def test_no_match_still_returns_none(self):
        self.assertIsNone(self.engine.evaluate("http", {"method": "GET"}))

    def test_hand_written_file_allow_still_overrides_a_later_file_deny(self):
        """The floor is under saved rules only; files keep their own order."""
        engine = ApprovalRulesEngine(
            file_rules=parse_rules(
                [{"allow": "exec({'command': 'sudo -l'})"}, {"deny": "exec({})"}]
            )
        )
        self.assertEqual(engine.evaluate("exec", {"command": "sudo -l"}), "allow")

    def test_saved_deny_still_outranks_a_file_allow(self):
        engine = ApprovalRulesEngine(file_rules=parse_rules([{"allow": "exec({})"}]))
        engine.add_workspace_rule(
            ApprovalRule(action="deny", tool="exec", params={"command": "curl *"})
        )
        self.assertEqual(engine.evaluate("exec", {"command": "curl x"}), "deny")
        self.assertEqual(engine.evaluate("exec", {"command": "ls"}), "allow")


def _shipped_engines():
    root = Path(__file__).resolve().parents[2]
    return [
        ApprovalRulesEngine.from_file(root / "config/approvals.yaml"),
        ApprovalRulesEngine.from_file(root / "src/kerkov/config/approvals.yaml"),
    ]


class ShippedRmDenyTest(unittest.TestCase):
    """The shipped rm deny names rm as a command, not as a substring."""

    def test_routine_commands_are_not_denied(self):
        for command in (
            "docker run --rm -it kalilinux/kali-rolling bash",
            "hydra -l admin -P pw.txt 10.0.0.5 http-post-form "
            "'/login:u=^USER^&p=^PASS^:F=incorrect' -f",
            "curl -sS http://10.0.0.5/firmware.bin -o fw.bin -f",
            "docker rm -f web",
            "rm notes.txt",
            "rm notes.txt && curl -f http://10.0.0.5/",
            "rm notes.txt\ncurl -f http://10.0.0.5/",
            "rmdir -p a/b",
        ):
            for engine in _shipped_engines():
                with self.subTest(command=command):
                    self.assertIsNone(engine.evaluate("exec", {"command": command}))

    def test_recursive_or_forced_deletions_are_denied(self):
        for command in (
            "rm -rf /",
            "rm -fr /",
            "rm -r -f build",
            "rm -v -R build",
            "rm build -rf",
            "rm --recursive build",
            "rm --force notes.txt",
            "sudo rm -r x",
            "cd x && rm -rf y",
            "cd x;rm -rf y",
            "ls\nrm -rf y",
            "rm\t-rf y",
            "echo $(rm -rf y)",
            "/bin/rm -rf y",
            "bash -c 'rm -rf y'",
            "find . -print0 | xargs -0 rm -rf",
            "for f in a b; do rm -rf $f; done",
        ):
            for engine in _shipped_engines():
                with self.subTest(command=command):
                    self.assertEqual(
                        engine.evaluate("exec", {"command": command}), "deny"
                    )


class ShippedReadRulesTest(unittest.TestCase):
    """Reads stay auto-approved except for Kerkov's own secrets."""

    def test_kerkov_secrets_are_denied(self):
        home = Path.home()
        for path in (
            home / ".kerkov" / "credentials.json",
            home / ".kerkov" / "settings.json",
            home / ".KERKOV" / "Credentials.json",
            Path("/opt/kerkov/data/providers/codex/auth.json"),
            Path("/opt/kerkov/data/providers/codex/auth-plan.json"),
            home / ".kerkov" / "providers" / "codex" / "auth-plan-host.json",
        ):
            for engine in _shipped_engines():
                with self.subTest(path=path):
                    self.assertEqual(
                        engine.evaluate("read", {"file_path": str(path)}), "deny"
                    )

    def test_other_reads_are_still_allowed(self):
        home = Path.home()
        for path in (
            Path("/etc/passwd"),
            home / ".kerkov" / "approvals.yaml",
            home / "project" / "credentials.json",
            home / "project" / "auth.json",
        ):
            for engine in _shipped_engines():
                with self.subTest(path=path):
                    self.assertEqual(
                        engine.evaluate("read", {"file_path": str(path)}), "allow"
                    )


class ExactRuleDefaultsTest(unittest.TestCase):
    """An exact rule pins omitted params to the defaults the call ran with."""

    def setUp(self):
        self.call = {"command": "python run.py", "mode": "one_shot"}
        rule = exact_allow_rule(ExecTool(), self.call)
        assert rule is not None
        self.rule = rule
        self.engine = ApprovalRulesEngine()
        self.engine.add_session_rule(rule)

    def _evaluate(self, **changes):
        return self.engine.evaluate_call(ExecTool(), {**self.call, **changes})

    def test_rule_records_defaults_but_not_volatile_params(self):
        self.assertIsNone(self.rule.params["workdir"])
        self.assertEqual(self.rule.params["stdio"], "auto")
        self.assertNotIn("timeout", self.rule.params)
        self.assertNotIn("no_output_timeout", self.rule.params)

    def test_the_same_call_is_allowed(self):
        self.assertEqual(self._evaluate(), "allow")
        self.assertEqual(self._evaluate(workdir=None, stdio="auto"), "allow")
        self.assertEqual(self._evaluate(timeout=900), "allow")

    def test_another_workdir_or_stdio_prompts(self):
        self.assertIsNone(self._evaluate(workdir="/tmp/other"))
        self.assertIsNone(self._evaluate(stdio="pty"))

    def test_rule_survives_the_rules_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "approvals.yaml"
            append_rule_to_file(path, self.rule)
            engine = ApprovalRulesEngine.from_file(path)
        self.assertEqual(engine.evaluate_call(ExecTool(), self.call), "allow")
        self.assertIsNone(
            engine.evaluate_call(ExecTool(), {**self.call, "workdir": "/tmp/other"})
        )

    def test_a_null_default_and_a_directory_named_none_are_different_calls(self):
        named = {**self.call, "workdir": "None"}
        for approved, other in ((self.call, named), (named, self.call)):
            rule = exact_allow_rule(ExecTool(), approved)
            with self.subTest(rule=rule), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "approvals.yaml"
                append_rule_to_file(path, rule)
                engine = ApprovalRulesEngine.from_file(path)
                self.assertEqual(engine.evaluate_call(ExecTool(), approved), "allow")
                self.assertIsNone(engine.evaluate_call(ExecTool(), other))

    def test_a_call_that_fails_validation_offers_no_saved_rule(self):
        scope = ApprovalScope.whole_tool(volatile=("duration",))
        tool = _create_mock_tool(scope)
        valid = {"name": "report", "duration": 5}
        self.assertEqual(
            allow_rule_choices(tool, valid)[-1].rule.params,
            {"name": "report", "style": "plain"},
        )
        self.assertEqual(allow_rule_choices(tool, {**valid, "duration": "soon"}), [])

    def test_a_call_that_fails_validation_is_still_denied_as_sent(self):
        engine = ApprovalRulesEngine(
            file_rules=parse_rules([{"deny": "exec({'command': 'sudo *'})"}])
        )
        call = {"command": "sudo id", "timeout": "soon"}
        self.assertEqual(engine.evaluate_call(ExecTool(), call), "deny")

    def test_rules_naming_only_some_fields_still_match_partially(self):
        engine = ApprovalRulesEngine(
            file_rules=parse_rules([{"allow": "exec({'command': 'python *'})"}])
        )
        self.assertEqual(
            engine.evaluate_call(ExecTool(), {**self.call, "workdir": "/x"}), "allow"
        )


class GlobCaseTest(unittest.TestCase):
    """Allow globs never fold case; deny globs fold it where the OS does."""

    def test_allow_glob_is_case_sensitive_on_every_platform(self):
        rule = ApprovalRule(action="allow", tool="exec", params={"command": "nmap *"})
        self.assertTrue(_rule_matches(rule, "exec", {"command": "nmap -sV x"}))
        with patch("fnmatch.os.path.normcase", side_effect=str.lower):
            self.assertFalse(_rule_matches(rule, "exec", {"command": "NMAP -sV x"}))

    def test_deny_glob_folds_case_where_the_platform_does(self):
        rule = ApprovalRule(action="deny", tool="exec", params={"command": "curl *"})
        with patch("fnmatch.os.path.normcase", side_effect=str.lower):
            self.assertTrue(_rule_matches(rule, "exec", {"command": "CURL x"}))


class TypedRuleValueTest(unittest.TestCase):
    """Allow rules compare types; denies keep comparing text."""

    def _matches(self, action, pattern, value):
        rule = ApprovalRule(action=action, tool="t", params={"x": pattern})
        return _rule_matches(rule, "t", {"x": value})

    def test_allow_literal_matches_only_its_own_type(self):
        values = [None, True, False, 1, 0, 30, ["a"], "None", "True", "1", "['a']"]
        for approved in values:
            for value in values:
                with self.subTest(approved=approved, value=value):
                    same = type(approved) is type(value) and approved == value
                    self.assertEqual(
                        self._matches("allow", exact_pattern(approved), value), same
                    )

    def test_allow_wildcards_still_match_any_type(self):
        for pattern in ("*", "re:.*"):
            for value in (None, True, 30, "text"):
                with self.subTest(pattern=pattern, value=value):
                    self.assertTrue(self._matches("allow", pattern, value))

    def test_deny_compares_text_in_both_directions(self):
        self.assertTrue(self._matches("deny", "True", True))
        self.assertTrue(self._matches("deny", True, "True"))
        self.assertTrue(self._matches("deny", None, None))

    def test_a_value_the_rules_file_cannot_hold_offers_no_saved_rule(self):
        tool = _create_mock_tool(ApprovalScope.whole_tool())
        self.assertIsNotNone(exact_allow_rule(tool, {"x": 1.5}))
        self.assertIsNone(exact_allow_rule(tool, {"x": float("inf")}))
