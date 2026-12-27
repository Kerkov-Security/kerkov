"""Tests for what a skill declares about where it works."""

import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from kerkov.context.skills.compatibility import (
    MAX_ALLOWED_TOOLS,
    MAX_COMPATIBILITY_CHARS,
    MAX_DESCRIPTION_CHARS,
    compatibility_notes,
    ineligibility_text,
    join_names,
    load_notes,
    parse_allowed_tools,
    plain_text,
    unavailable_tools,
)
from kerkov.context.skills.models import SkillEntry
from kerkov.context.skills.skill_manager import SkillManager


def _create_skill(frontmatter: str, description: str = "A skill") -> SkillEntry:
    with tempfile.TemporaryDirectory() as tmp:
        skill = Path(tmp) / "sample"
        skill.mkdir()
        (skill / "SKILL.md").write_text(
            f"---\nname: sample\ndescription: {description}\n{frontmatter}---\n\nBody.\n",
            encoding="utf-8",
        )
        entry: Optional[SkillEntry] = SkillManager(skills_dir=tmp).get_skill("sample")
    assert entry is not None
    return entry


class PlainTextTest(unittest.TestCase):
    def test_control_and_reordering_characters_are_dropped(self):
        self.assertEqual(
            plain_text("red\x1b[31m\u202etxt\x07\nnext", 100), "red[31mtxt next"
        )

    def test_long_text_is_cut_to_the_limit(self):
        self.assertEqual(plain_text("x" * 50, 10), "x" * 9 + "…")


class AllowedToolsTest(unittest.TestCase):
    def test_every_written_form_yields_the_tool_names(self):
        for value in (
            "Bash(git add *) Read",
            "Bash(git add *), Read",
            ["Bash(git add *)", "Read"],
            ["Bash(echo (a, b))", "Read", "Read", 3, None],
        ):
            with self.subTest(value=value):
                self.assertEqual(parse_allowed_tools(value), ["Bash", "Read"])

    def test_other_types_name_no_tools(self):
        for value in (None, 7, {"Bash": True}, ""):
            with self.subTest(value=value):
                self.assertEqual(parse_allowed_tools(value), [])

    def test_the_list_is_bounded(self):
        names = parse_allowed_tools(" ".join(f"Tool{i}" for i in range(500)))
        self.assertEqual(len(names), MAX_ALLOWED_TOOLS)

    def test_only_unregistered_tools_are_reported(self):
        entry = _create_skill("allowed-tools: Read Bash mcp__docs__* mcp__other__*\n")
        self.assertEqual(
            unavailable_tools(entry, {"read", "exec", "mcp__docs__find"}),
            ["Bash", "mcp__other__*"],
        )


class DeclaredFieldsTest(unittest.TestCase):
    def test_declared_fields_become_notes(self):
        entry = _create_skill(
            "compatibility: Requires Node.js 20\nlicense: MIT\nallowed-tools: Bash\n"
        )
        self.assertEqual(
            compatibility_notes(entry, {"exec"}),
            [
                "Compatibility: Requires Node.js 20",
                "License: MIT",
                "Tools Kerkov does not have: Bash",
            ],
        )

    def test_a_skill_that_declares_nothing_has_no_notes(self):
        self.assertEqual(compatibility_notes(_create_skill(""), {"exec"}), [])

    def test_values_that_are_not_text_are_ignored(self):
        entry = _create_skill("compatibility: [linux]\nlicense: {name: MIT}\n")
        self.assertIsNone(entry.compatibility)
        self.assertIsNone(entry.license)

    def test_metadata_is_bounded_and_on_one_line(self):
        entry = _create_skill(
            f"compatibility: {'c' * 5000}\nlicense: \"MIT\\n- fake: entry\"\n",
            description="d" * 5000,
        )
        self.assertEqual(len(entry.description), MAX_DESCRIPTION_CHARS)
        self.assertEqual(len(entry.compatibility or ""), MAX_COMPATIBILITY_CHARS)
        self.assertEqual(entry.license, "MIT - fake: entry")

    def test_long_name_lists_are_counted_not_printed(self):
        self.assertTrue(join_names([str(i) for i in range(30)]).endswith("and 20 more"))


class RequirementsTest(unittest.TestCase):
    def test_a_skill_without_requirements_is_not_verified(self):
        for frontmatter in (
            "",
            "metadata: {kerkov: {difficulty: easy}}\n",
            "metadata: {kerkov: {requires: {programs: [nmap]}}}\n",
        ):
            with self.subTest(frontmatter=frontmatter):
                entry = _create_skill(frontmatter)
                self.assertFalse(entry.requirements_declared)
                self.assertIn("not declared", load_notes(entry)[-1])

    def test_empty_requirements_declare_that_nothing_is_needed(self):
        entry = _create_skill("metadata: {kerkov: {requires: {}}}\n")
        self.assertTrue(entry.requirements_declared)
        self.assertEqual(load_notes(entry), [])

    def test_shipped_skills_declare_what_they_need(self):
        shipped = Path(__file__).parents[3] / "skills"
        for entry in SkillManager(skills_dir=str(shipped)).list_skills():
            with self.subTest(skill=entry.name):
                self.assertTrue(entry.requirements_declared)

    @patch(
        "kerkov.context.skills.skill_manager.is_process_elevated", return_value=False
    )
    @patch("kerkov.context.skills.skill_manager.shutil.which", return_value=None)
    def test_every_unmet_requirement_is_named(self, _which, _elevated):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SkillManager(skills_dir=tmp)
        entry = _create_skill(
            "metadata: {kerkov: {requires: {bins: [nmap], elevated: true}}}\n"
        )
        self.assertEqual(
            ineligibility_text(manager.check_eligibility(entry)),
            "missing: nmap; needs elevated privileges",
        )
