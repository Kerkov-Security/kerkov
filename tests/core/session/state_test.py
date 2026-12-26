"""build_session_state assembles the managers both front ends share."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kerkov.core import config_manager
from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import get_credential_manager
from kerkov.core.session import SessionState, build_session_state
from kerkov.core.session.autonomy_presets import preset_for
from kerkov.core.session.mode_manager import ModeManager
from kerkov.core.session.modes import ModeType


def _state(**overrides) -> SessionState:
    config = ConfigManager(GOOGLE_API_KEY="test", **overrides)
    return build_session_state(config, get_credential_manager())


class BuildSessionStateTest(unittest.TestCase):

    def test_builds_every_shared_manager(self):
        state = _state()
        for name in (
            "provider_manager",
            "mode_manager",
            "verbosity_manager",
            "approval_mode_manager",
            "continuation_manager",
            "reasoning_effort_manager",
            "workspace_manager",
            "skill_manager",
            "agent_manager",
            "agent_registry",
            "engagement_store",
            "token_tracker",
        ):
            self.assertIsNotNone(getattr(state, name), name)

    def test_mode_defaults_to_audit_and_honors_override(self):
        self.assertEqual(
            _state().mode_manager.current_mode_type, ModeManager().current_mode_type
        )
        state = build_session_state(
            ConfigManager(GOOGLE_API_KEY="test"),
            get_credential_manager(),
            mode=ModeType.RED,
        )
        self.assertEqual(state.mode_manager.current_mode_type, ModeType.RED)

    def test_axes_default_to_the_autonomy_preset(self):
        state = _state(AUTONOMY_LEVEL=3)
        preset_verbosity, preset_approval = preset_for(3)
        self.assertEqual(state.verbosity_manager.current, preset_verbosity)
        self.assertEqual(state.approval_mode_manager.current, preset_approval)

    def test_explicit_axis_overrides_win_over_preset(self):
        state = _state(AUTONOMY_LEVEL=3, VERBOSITY="silent", APPROVAL_MODE="strict")
        self.assertEqual(state.verbosity_manager.current.value, "quiet")
        self.assertEqual(state.approval_mode_manager.current.value, "strict")

    def test_yolo_and_autonomous_startup_are_available_by_default(self):
        for settings in ({"APPROVAL_MODE": "yolo"}, {"AUTONOMY_LEVEL": 4}):
            with self.subTest(settings=settings):
                state = _state(**settings)
                self.assertEqual(state.approval_mode_manager.current.value, "yolo")

    def test_continuation_comes_from_config(self):
        self.assertEqual(_state().continuation_manager.current.value, "auto")
        state = _state(CONTINUATION="step")
        self.assertEqual(state.continuation_manager.current.value, "step")

    def test_skill_dirs_are_not_found_under_the_launch_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout, launch_dir = Path(tmp) / "kerkov", Path(tmp) / "target"
            for root in (checkout, launch_dir):
                skill = root / "extra" / f"{root.name}-skill"
                skill.mkdir(parents=True)
                (skill / "SKILL.md").write_text(
                    f"---\nname: {root.name}-skill\ndescription: From {root.name}\n"
                    "---\n\nBody.\n",
                    encoding="utf-8",
                )
            cwd = os.getcwd()
            os.chdir(launch_dir)
            try:
                with patch.object(
                    config_manager, "operator_data_dir", return_value=checkout
                ):
                    state = _state(SKILLS_EXTRA_DIRS="extra")
            finally:
                os.chdir(cwd)

            names = {entry.name for entry in state.skill_manager.list_skills()}
            self.assertIn("kerkov-skill", names)
            self.assertNotIn("target-skill", names)

    def test_global_skills_follow_the_setting(self):
        with tempfile.TemporaryDirectory() as shared:
            skill = Path(shared) / "shared-skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\nname: shared-skill\ndescription: Shared\n---\n\nBody.\n",
                encoding="utf-8",
            )
            with patch(
                "kerkov.context.skills.skill_manager.global_skill_dirs",
                return_value=[shared],
            ):
                on = _state()
                off = _state(GLOBAL_SKILLS_ENABLED="false")

            self.assertIsNotNone(on.skill_manager.get_skill("shared-skill"))
            self.assertIsNone(off.skill_manager.get_skill("shared-skill"))

    def test_agent_registry_reads_config_budgets(self):
        state = _state(AGENT_MAX_DEPTH=4, AGENT_MAX_TOTAL=7)
        self.assertEqual(state.agent_registry.max_depth, 4)
        self.assertEqual(state.agent_registry.max_total, 7)


if __name__ == "__main__":
    unittest.main()
