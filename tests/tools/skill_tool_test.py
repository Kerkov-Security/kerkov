"""Tests for SkillTool."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from kerkov.context.skills.models import EligibilityResult
from kerkov.context.skills.skill_manager import SkillManager
from kerkov.core.credentials import (
    CredentialInput,
    CredentialManager,
    MemorySecretStore,
    credential_spec_for_env_var,
)
from kerkov.tools.skill_tool import SKILL_PAGE_CHARS, SkillTool, SkillToolParams

LONG_SKILL_MD = (
    """\
---
name: long-skill
description: "Longer than one page"
metadata: {kerkov: {requires: {}}}
---

"""
    + "".join(f"{n}. Étape {n} — vérifier 🔍 le résultat.\n" for n in range(1, 1200))
    + "Final step: confirm."
)

VALID_SKILL_MD = """\
---
name: test-skill
description: "A test skill"
metadata:
  kerkov:
    category: recon/local
    tactic: discovery
    mitre: [T1046]
    difficulty: beginner
    tags: [recon, test]
    products: [nginx]
    cves: [CVE-2024-9999]
    lab_sources: [vulhub]
    requires:
      bins: [nmap]
---

# Test Skill

Instructions here.
"""

MODEL_DISABLED_SKILL_MD = """\
---
name: hidden-skill
description: "Model cannot load this"
disable-model-invocation: true
---

Hidden content.
"""

EXTERNAL_SKILL_MD = """\
---
name: external-skill
description: "Fill in PDF forms"
license: Apache-2.0
compatibility: Requires Python 3.10 and pdfplumber
allowed-tools: Read, Bash(python *)
---

External instructions.
"""

SECOND_SKILL_MD = """\
---
name: second-skill
description: "Another skill for searching"
metadata:
  kerkov:
    category: web/injection
    difficulty: intermediate
    tags: [web, sqli]
---

# Second Skill

More instructions.
"""

AUTH_SKILL_MD = """\
---
name: auth-skill
description: "A skill requiring an API token"
metadata:
  kerkov:
    requires:
      credentials: [HTB_API_TOKEN]
---

Authenticated instructions.
"""


def _create_skill_dir(base_dir: str, dir_name: str, content: str) -> None:
    skill_dir = os.path.join(base_dir, dir_name)
    os.makedirs(skill_dir, exist_ok=True)
    with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(content)


def _build_tool_with_skills(*skill_specs: tuple[str, str]) -> SkillTool:
    """Create a SkillTool backed by a temp dir with the given skills."""
    tmp = tempfile.mkdtemp()
    for dir_name, content in skill_specs:
        _create_skill_dir(tmp, dir_name, content)
    mgr = SkillManager(skills_dir=tmp)
    return SkillTool(mgr)


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------
class SkillToolMetadataTest(unittest.TestCase):

    def test_name(self):
        tool = _build_tool_with_skills()
        assert tool.name == "skill_lookup"

    def test_params_class(self):
        tool = _build_tool_with_skills()
        assert tool.get_params_class() is SkillToolParams


# ---------------------------------------------------------------------------
# Param validation
# ---------------------------------------------------------------------------
class SkillToolParamValidationTest(unittest.TestCase):

    def setUp(self):
        self.tool = _build_tool_with_skills()

    def test_valid_list(self):
        params = SkillToolParams(action="list")
        assert self.tool.validate_params(params) is None

    def test_valid_load(self):
        params = SkillToolParams(action="load", skill_id="test")
        assert self.tool.validate_params(params) is None

    def test_valid_search_query(self):
        params = SkillToolParams(action="search", query="recon")
        assert self.tool.validate_params(params) is None

    def test_valid_search_tags(self):
        params = SkillToolParams(action="search", tags=["web"])
        assert self.tool.validate_params(params) is None

    def test_valid_search_category(self):
        params = SkillToolParams(action="search", category="recon")
        assert self.tool.validate_params(params) is None

    def test_invalid_action(self):
        params = SkillToolParams(action="delete")
        error = self.tool.validate_params(params)
        assert error is not None
        assert "Invalid action" in error

    def test_load_without_skill_id(self):
        params = SkillToolParams(action="load")
        error = self.tool.validate_params(params)
        assert error is not None
        assert "skill_id" in error

    def test_search_without_any_filter(self):
        params = SkillToolParams(action="search")
        error = self.tool.validate_params(params)
        assert error is not None
        assert "query" in error.lower() or "tags" in error.lower()


# ---------------------------------------------------------------------------
# List action
# ---------------------------------------------------------------------------
class SkillToolListTest(unittest.TestCase):

    def test_list_empty(self):
        tool = _build_tool_with_skills()
        params = SkillToolParams(action="list")
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "No skills" in result.output

    @patch("kerkov.context.skills.skill_manager.shutil.which", return_value=None)
    def test_list_with_skills(self, mock_which):
        tool = _build_tool_with_skills(("test-skill", VALID_SKILL_MD))
        params = SkillToolParams(action="list")
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "test-skill" in result.output
        assert result.metadata["count"] == 1


# ---------------------------------------------------------------------------
# Load action
# ---------------------------------------------------------------------------
class SkillToolLoadTest(unittest.TestCase):

    def test_load_existing_skill(self):
        tool = _build_tool_with_skills(("test-skill", VALID_SKILL_MD))
        params = SkillToolParams(action="load", skill_id="test-skill")
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "# Test Skill" in result.output
        assert result.metadata["skill_id"] == "test-skill"

    def test_load_handles_skill_disappearing_after_lookup(self):
        tool = _build_tool_with_skills(("test-skill", VALID_SKILL_MD))
        with patch.object(tool._skill_manager, "load_skill", return_value=None):
            result = asyncio.run(
                tool.run(SkillToolParams(action="load", skill_id="test-skill"))
            )
        assert not result.success
        assert "no longer available" in result.error

    def test_load_nonexistent_skill(self):
        tool = _build_tool_with_skills(("test-skill", VALID_SKILL_MD))
        params = SkillToolParams(action="load", skill_id="nonexistent")
        result = asyncio.run(tool.run(params))

        assert result.success is False
        assert "not found" in result.error

    def test_load_model_disabled_skill_blocked(self):
        tool = _build_tool_with_skills(("hidden", MODEL_DISABLED_SKILL_MD))
        params = SkillToolParams(action="load", skill_id="hidden-skill")
        result = asyncio.run(tool.run(params))

        assert result.success is False
        assert "model invocation disabled" in result.error

    @patch("kerkov.context.skills.skill_manager.shutil.which", return_value=None)
    def test_load_shows_missing_bins_warning(self, mock_which):
        tool = _build_tool_with_skills(("test-skill", VALID_SKILL_MD))
        params = SkillToolParams(action="load", skill_id="test-skill")
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "Missing required binaries" in result.output
        assert result.metadata["eligible"] is False

    def test_load_includes_skill_location_header(self):
        tool = _build_tool_with_skills(("test-skill", VALID_SKILL_MD))
        entry = tool._skill_manager.get_skill("test-skill")
        assert entry is not None

        params = SkillToolParams(action="load", skill_id="test-skill")
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "**Location:**" in result.output
        assert entry.skill_dir in result.output
        assert "scripts/" in result.output

    def test_load_prompts_for_declared_credential_and_persists_it(self):
        tmp = tempfile.mkdtemp()
        _create_skill_dir(tmp, "auth-skill", AUTH_SKILL_MD)
        manager = SkillManager(skills_dir=tmp)
        persistent = MemorySecretStore()
        credentials = CredentialManager(
            environment={},
            persistent_store=persistent,
        )
        prompt = AsyncMock(return_value=CredentialInput("htb-secret", persist=True))
        tool = SkillTool(
            manager,
            credentials=credentials,
            credential_prompt=prompt,
        )

        result = asyncio.run(
            tool.run(SkillToolParams(action="load", skill_id="auth-skill"))
        )

        assert result.success is True
        prompt.assert_awaited_once()
        spec = credential_spec_for_env_var("HTB_API_TOKEN")
        assert persistent.get(spec.key) == "htb-secret"
        assert "htb-secret" not in str(result)

    def test_load_reports_declared_credential_when_client_cannot_prompt(self):
        tmp = tempfile.mkdtemp()
        _create_skill_dir(tmp, "auth-skill", AUTH_SKILL_MD)
        manager = SkillManager(skills_dir=tmp)
        credentials = CredentialManager(
            environment={},
            persistent_store=MemorySecretStore(),
        )
        tool = SkillTool(manager, credentials=credentials)

        result = asyncio.run(
            tool.run(SkillToolParams(action="load", skill_id="auth-skill"))
        )

        assert result.success is False
        assert "/auth set HTB_API_TOKEN" in (result.error or "")


# ---------------------------------------------------------------------------
# Long skills
# ---------------------------------------------------------------------------
def _read_all_pages(tool: SkillTool) -> tuple[str, list]:
    """Follow every continuation the way a model does; return the rejoined body."""
    offset, body, pages = 0, "", []
    while offset is not None:
        result = asyncio.run(
            tool.execute({"action": "load", "skill_id": "long-skill", "offset": offset})
        )
        assert result.success, result.error
        pages.append(result)
        text = result.output.split("against this directory.\n\n", 1)[1]
        if offset:
            text = text.split(f"Continued from offset {offset}.\n\n", 1)[1]
        body += text.split("\n\n[Skill incomplete:", 1)[0]
        offset = (result.metadata or {}).get("next_offset")
    return body, pages


class SkillToolPagingTest(unittest.TestCase):

    def setUp(self):
        self.tool = _build_tool_with_skills(("long", LONG_SKILL_MD))
        self.body = self.tool._skill_manager.load_skill("long-skill")

    def test_the_pages_join_into_the_whole_skill(self):
        body, pages = _read_all_pages(self.tool)

        self.assertGreater(len(pages), 2)
        self.assertEqual(body, self.body)
        self.assertTrue(all("# Skill: long-skill" in p.output for p in pages))
        self.assertTrue(all(len(p.output) < SKILL_PAGE_CHARS + 1_000 for p in pages))

    def test_an_unfinished_page_says_so_and_how_to_continue(self):
        _, pages = _read_all_pages(self.tool)

        for page in pages[:-1]:
            next_offset = page.metadata["next_offset"]
            self.assertIn(f"offset={next_offset})", page.output)
            self.assertEqual(self.body[next_offset - 1], "\n")
        self.assertNotIn("Skill incomplete", pages[-1].output)

    def test_offsets_are_stable_after_an_interrupted_load(self):
        _, pages = _read_all_pages(self.tool)
        fresh = SkillTool(self.tool._skill_manager)
        params = {
            "action": "load",
            "skill_id": "long-skill",
            "offset": pages[0].metadata["next_offset"],
        }

        self.assertEqual(asyncio.run(fresh.execute(params)).output, pages[1].output)

    def test_a_single_long_line_still_advances(self):
        text = (
            "---\nname: long-skill\ndescription: d\n"
            "metadata: {kerkov: {requires: {}}}\n---\n" + "é" * 40_000
        )
        body, pages = _read_all_pages(_build_tool_with_skills(("long", text)))

        self.assertEqual(body, "é" * 40_000)
        self.assertEqual(len(pages), 3)

    def test_offsets_outside_the_skill_are_refused(self):
        for offset in (-1, len(self.body), 10**9):
            with self.subTest(offset=offset):
                result = asyncio.run(
                    self.tool.execute(
                        {"action": "load", "skill_id": "long-skill", "offset": offset}
                    )
                )
                self.assertFalse(result.success)
                self.assertIn("offset", result.error)

    def test_every_bundled_skill_loads_in_one_page(self):
        root = Path(__file__).resolve().parents[2] / "skills"
        manager = SkillManager(skills_dir=str(root))
        manager.check_eligibility = lambda entry: EligibilityResult(eligible=True)
        manager.load_skill = lambda name: manager.get_skill(name).content
        credentials = MagicMock()
        credentials.ensure_environment_credentials = AsyncMock(
            return_value=MagicMock(ready=True)
        )
        tool = SkillTool(manager, credentials=credentials)

        self.assertTrue(manager.list_skills())
        for entry in manager.list_skills():
            with self.subTest(skill=entry.name):
                result = asyncio.run(tool._handle_load(entry.name))
                self.assertTrue(result.output.endswith(entry.content))


# ---------------------------------------------------------------------------
# Search action
# ---------------------------------------------------------------------------
class SkillToolSearchTest(unittest.TestCase):

    def test_search_with_match(self):
        tool = _build_tool_with_skills(
            ("test-skill", VALID_SKILL_MD),
            ("second", SECOND_SKILL_MD),
        )
        params = SkillToolParams(action="search", query="recon")
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "test-skill" in result.output

    def test_search_no_match(self):
        tool = _build_tool_with_skills(("test-skill", VALID_SKILL_MD))
        params = SkillToolParams(action="search", query="zzzznotfound")
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "No skills matched" in result.output

    def test_search_by_tags(self):
        tool = _build_tool_with_skills(
            ("test-skill", VALID_SKILL_MD),
            ("second", SECOND_SKILL_MD),
        )
        params = SkillToolParams(action="search", tags=["sqli"])
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "second-skill" in result.output

    def test_search_by_category(self):
        tool = _build_tool_with_skills(
            ("test-skill", VALID_SKILL_MD),
            ("second", SECOND_SKILL_MD),
        )
        params = SkillToolParams(action="search", category="web")
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "second-skill" in result.output

    def test_list_names_a_shadowed_skill_without_counting_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary = os.path.join(tmp, "main")
            external = os.path.join(tmp, "installed")
            _create_skill_dir(primary, "second", SECOND_SKILL_MD)
            _create_skill_dir(external, "second", SECOND_SKILL_MD)
            mgr = SkillManager(skills_dir=primary, extra_dirs=[external])
            (collision,) = mgr.collisions()

            result = asyncio.run(SkillTool(mgr).run(SkillToolParams(action="list")))

            shadowed = [
                line for line in result.output.splitlines() if "Shadowed:" in line
            ]
            assert len(shadowed) == 1
            assert collision.shadowed_path in shadowed[0]
            assert collision.selected_path in shadowed[0]
            assert result.metadata["count"] == 1

    def test_declared_compatibility_is_shown_by_every_action(self):
        built = _build_tool_with_skills(("external", EXTERNAL_SKILL_MD))
        tool = SkillTool(built._skill_manager, tool_names=lambda: {"read", "exec"})
        for params in (
            SkillToolParams(action="list"),
            SkillToolParams(action="search", query="pdf"),
            SkillToolParams(action="load", skill_id="external-skill"),
        ):
            with self.subTest(action=params.action):
                output = asyncio.run(tool.run(params)).output
                self.assertIn(
                    "Compatibility: Requires Python 3.10 and pdfplumber", output
                )
                self.assertIn("License: Apache-2.0", output)
                self.assertIn("Tools Kerkov does not have: Bash\n", output + "\n")
                self.assertIn("not declared", output)

    @patch(
        "kerkov.context.skills.skill_manager.shutil.which", return_value="/usr/bin/nmap"
    )
    def test_a_checked_skill_carries_no_caution(self, mock_which):
        tool = _build_tool_with_skills(("test-skill", VALID_SKILL_MD))
        listed = asyncio.run(tool.run(SkillToolParams(action="list")))
        loaded = asyncio.run(
            tool.run(SkillToolParams(action="load", skill_id="test-skill"))
        )
        self.assertEqual(listed.output, "- test-skill: A test skill [beginner]")
        self.assertNotIn("not declared", loaded.output)
        self.assertEqual(loaded.metadata, {"skill_id": "test-skill", "eligible": True})

    def test_search_by_extended_metadata_via_query(self):
        tool = _build_tool_with_skills(("test-skill", VALID_SKILL_MD))
        params = SkillToolParams(action="search", query="CVE-2024-9999")
        result = asyncio.run(tool.run(params))

        assert result.success is True
        assert "test-skill" in result.output


if __name__ == "__main__":
    unittest.main()
