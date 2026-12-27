"""Tests for rescanning the skill directories during a session."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kerkov.context.skills.models import SkillReload
from kerkov.context.skills.skill_manager import MAX_PROBLEMS_REPORTED, SkillManager


def _write_skill(root: Path, name: str, body: str = "Body.") -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: About {name}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def _names(manager: SkillManager) -> set[str]:
    return {entry.name for entry in manager.list_skills()}


class SkillReloadTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.primary = Path(directory.name).resolve() / "primary"
        self.external = Path(directory.name).resolve() / "external"
        for root in (self.primary, self.external):
            root.mkdir()

    def _manager(self) -> SkillManager:
        return SkillManager(
            skills_dir=str(self.primary), extra_dirs=[str(self.external)]
        )

    def _deny_listing(self, root: Path):
        original = Path.iterdir

        def iterdir(path: Path):
            if path == root:
                raise PermissionError(13, "Permission denied")
            return original(path)

        return patch.object(Path, "iterdir", iterdir)

    def test_added_edited_and_removed_skills_are_reported_and_used(self):
        _write_skill(self.primary, "kept")
        edited = _write_skill(self.primary, "edited")
        removed = _write_skill(self.primary, "removed")
        before = self._manager()

        _write_skill(self.external, "added")
        _write_skill(self.primary, "edited", "New body.")
        removed.unlink()
        after, report = before.reloaded()

        self.assertEqual(
            (report.added, report.changed, report.removed),
            (["added"], ["edited"], ["removed"]),
        )
        self.assertEqual(_names(after), {"kept", "edited", "added"})
        self.assertEqual(after.load_skill("edited"), "New body.")
        self.assertEqual([e.name for e in after.search(query="added")], ["added"])
        self.assertEqual(after.search(query="removed"), [])
        self.assertIn("- added:", after.get_catalog_summary())
        self.assertTrue(edited.exists())

    def test_the_original_manager_keeps_its_catalog(self):
        _write_skill(self.primary, "kept", "Old body.")
        before = self._manager()
        catalog = before.get_catalog_summary()

        _write_skill(self.primary, "kept", "New body.")
        _write_skill(self.primary, "added")
        before.reloaded()

        self.assertEqual(before.load_skill("kept"), "Old body.")
        self.assertEqual(before.get_catalog_summary(), catalog)
        self.assertEqual(before.search(query="added"), [])

    def test_an_unchanged_tree_reports_nothing(self):
        _write_skill(self.primary, "kept")
        before = self._manager()
        after, report = before.reloaded()
        self.assertEqual(report, SkillReload())
        self.assertEqual(report.lines(), ["No skills changed."])
        self.assertEqual(after.get_catalog_summary(), before.get_catalog_summary())

    def test_a_newly_shadowed_skill_is_reported_once(self):
        _write_skill(self.external, "shared")
        before = self._manager()
        _write_skill(self.primary, "shared", "Primary body.")

        after, report = before.reloaded()
        self.assertEqual(len(report.shadowed), 1)
        self.assertIn(str(self.external), report.shadowed[0].shadowed_path)
        self.assertEqual(len(report.changed), 1)
        self.assertIn(str(self.primary), report.changed[0])
        self.assertEqual(after.load_skill("shared"), "Primary body.")

        _, again = after.reloaded()
        self.assertEqual(again.shadowed, [])

    def test_an_unreadable_directory_keeps_every_skill(self):
        _write_skill(self.primary, "shipped", "Shipped body.")
        _write_skill(self.external, "external")
        before = self._manager()
        _write_skill(self.external, "shipped", "Impostor body.")

        with self._deny_listing(self.primary):
            after, report = before.reloaded()

        self.assertEqual(_names(after), {"shipped", "external"})
        self.assertEqual(after.load_skill("shipped"), "Shipped body.")
        self.assertEqual(report.removed, [])
        self.assertEqual(len(report.problems), 1)
        self.assertIn("Cannot read skills directory", report.problems[0])

        _, recovered = after.reloaded()
        self.assertEqual(recovered.problems, [])

    def _deny_below(self, root: Path, method: str):
        original = getattr(Path, method)

        def denied(path: Path, *args, **kwargs):
            if root in path.parents:
                raise PermissionError(13, "Permission denied")
            return original(path, *args, **kwargs)

        return patch.object(Path, method, denied)

    def test_a_directory_that_lists_but_cannot_be_entered_keeps_its_skills(self):
        _write_skill(self.primary, "shipped", "Shipped body.")
        _write_skill(self.external, "external")
        before = self._manager()
        _write_skill(self.external, "shipped", "Impostor body.")

        # `is_file` raises before Python 3.14, `stat` from then on.
        for method in ("is_file", "stat", "read_text"):
            with self.subTest(method=method):
                with self._deny_below(self.primary, method):
                    after, report = before.reloaded()

                self.assertEqual(_names(after), {"shipped", "external"})
                self.assertEqual(after.load_skill("shipped"), "Shipped body.")
                self.assertEqual((report.changed, report.removed), ([], []))
                self.assertIn("Cannot read skill", report.problems[0])

    def test_one_unreadable_skill_does_not_keep_its_deleted_sibling(self):
        blocked = _write_skill(self.primary, "blocked")
        gone = _write_skill(self.primary, "gone")
        before = self._manager()
        gone.unlink()

        with self._deny_below(blocked.parent, "is_file"):
            after, report = before.reloaded()

        self.assertEqual(_names(after), {"blocked"})
        self.assertEqual(report.removed, ["gone"])

    def test_a_deleted_directory_removes_only_its_own_skills(self):
        _write_skill(self.primary, "kept")
        skill = _write_skill(self.external, "gone")
        before = self._manager()
        skill.unlink()
        skill.parent.rmdir()
        self.external.rmdir()

        after, report = before.reloaded()
        self.assertEqual(report.removed, ["gone"])
        self.assertEqual(_names(after), {"kept"})
        self.assertIn("not found", report.problems[0])

    def test_a_skill_that_no_longer_parses_is_explained(self):
        path = _write_skill(self.primary, "broken")
        before = self._manager()
        path.write_text("---\nname: [\n---\n\nBody.\n", encoding="utf-8")

        _, report = before.reloaded()
        self.assertEqual(report.removed, ["broken"])
        self.assertEqual(len(report.problems), 1)
        self.assertIn("YAML parse error", report.problems[0])
        self.assertNotIn("\n", report.problems[0])

    def test_problems_are_bounded(self):
        for index in range(MAX_PROBLEMS_REPORTED + 5):
            skill = self.primary / f"bad{index}"
            skill.mkdir()
            (skill / "SKILL.md").write_text("No frontmatter", encoding="utf-8")
        _, report = self._manager().reloaded()
        self.assertEqual(len(report.problems), MAX_PROBLEMS_REPORTED + 1)
        self.assertEqual(report.problems[-1], "5 more; see the log")


if __name__ == "__main__":
    unittest.main()
