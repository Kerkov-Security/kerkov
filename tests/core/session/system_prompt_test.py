"""The assembled system prompt: what it must say, and what gating takes out."""

import unittest

from kerkov.core.session.mode_manager import ModeManager
from kerkov.core.session.modes import ModeType
from kerkov.core.session.system_prompt import build_system_prompt, sync_mode_prompt
from kerkov.core.session.verbosity_manager import Verbosity
from kerkov.core.session.verbosity_prompts import (
    VERBOSITY_PROMPTS,
    apply_verbosity_to_system_prompt,
)
from kerkov.models.basic_models import Message

ALL_TOOLS = {
    "read",
    "write",
    "exec",
    "process",
    "http",
    "ledger",
    "recall",
    "web_search",
    "cve_lookup",
}


def _build(mode: ModeType, tools: set[str]) -> str:
    return build_system_prompt(
        ModeManager().get_mode(mode),
        tools,
        "SKILLS CATALOG:",
        "AGENT PROFILES:",
        Verbosity.NORMAL,
    )


class SystemPromptTest(unittest.TestCase):
    def test_every_mode_keeps_the_rules_correct_use_depends_on(self) -> None:
        for mode in ModeType:
            prompt = _build(mode, ALL_TOOLS)
            for rule in (
                "Execute each command only ONCE",
                "Ask before major system modifications",
                "Take CVE facts from `cve_lookup`",
                "`container-operator`",
                "published ports do not prove access",
                "never invent host-key trust",
                "Complete exactly what the user asked for",
            ):
                with self.subTest(mode=mode, rule=rule):
                    self.assertIn(rule, prompt)

    def test_source_review_does_not_depend_on_scanners_or_execution(self) -> None:
        for mode in ModeType:
            for tools in (ALL_TOOLS, ALL_TOOLS - {"exec", "process", "write"}):
                prompt = _build(mode, tools)
                for rule in (
                    "when scanners fail, keep reading",
                    "call the rest not assessed, never clean",
                    "rules out scanners, not opening or searching files",
                ):
                    with self.subTest(mode=mode, rule=rule, tools=len(tools)):
                        self.assertIn(rule, prompt)

    def test_a_scan_request_names_the_scanner_the_model_must_load(self) -> None:
        # `sast_scan` is deferred, so without this the review rule wins and the
        # model never loads it.
        for mode in ModeType:
            with self.subTest(mode=mode):
                self.assertIn(
                    "asked to scan source code, start with `sast_scan`",
                    _build(mode, ALL_TOOLS),
                )

    def test_boundaries_of_each_role_survive(self) -> None:
        for mode, rule in (
            (ModeType.RED, "Skip remediation advice unless asked"),
            (ModeType.PURPLE, "Confirm before running potentially disruptive commands"),
            (ModeType.BLUE, "Do NOT exploit vulnerabilities"),
            (ModeType.BLUE, "apply only after the operator approves"),
        ):
            with self.subTest(mode=mode, rule=rule):
                self.assertIn(rule, _build(mode, ALL_TOOLS))

    def test_tools_that_are_not_offered_are_not_mentioned(self) -> None:
        for missing, absent in (
            ({"ledger", "recall"}, ["`ledger`", "kind='ssh'"]),
            (
                {"exec", "process"},
                ["WRITE and RUN", "`exec`", "`compliance_scan`", "`sast_scan`"],
            ),
            ({"write"}, ["`write`"]),
        ):
            for mode in ModeType:
                prompt = _build(mode, ALL_TOOLS - missing)
                for text in absent:
                    with self.subTest(mode=mode, missing=missing, text=text):
                        self.assertNotIn(text, prompt)

    def test_resume_replaces_the_prompt_an_older_release_saved(self) -> None:
        mode = ModeManager().get_mode(ModeType.PURPLE)
        history = [
            Message(role="system", content="You are Kerkov. Older wording."),
            Message(role="user", content="hello"),
        ]
        sync_mode_prompt(history, mode, ALL_TOOLS, "SKILLS", "AGENTS", Verbosity.QUIET)
        self.assertTrue(history[0].content.startswith(mode.prompt_for(ALL_TOOLS)))
        self.assertIn(VERBOSITY_PROMPTS[Verbosity.QUIET], history[0].content)
        self.assertEqual(history[1].content, "hello")

    def test_mode_and_verbosity_switches_are_byte_stable_when_reversed(self) -> None:
        modes = ModeManager()
        original = _build(ModeType.PURPLE, ALL_TOOLS)
        history = [Message(role="system", content=original)]
        for mode in (ModeType.BLUE, ModeType.PURPLE):
            sync_mode_prompt(
                history,
                modes.get_mode(mode),
                ALL_TOOLS,
                "SKILLS CATALOG:",
                "AGENT PROFILES:",
                Verbosity.NORMAL,
            )
        apply_verbosity_to_system_prompt(history, Verbosity.DETAILED)
        self.assertNotEqual(history[0].content, original)
        apply_verbosity_to_system_prompt(history, Verbosity.NORMAL)
        self.assertEqual(history[0].content, original)


if __name__ == "__main__":
    unittest.main()
