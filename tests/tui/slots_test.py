"""Slot registration and failure containment."""

import asyncio
import unittest

from textual.widgets import Static

from kerkov.tui.app import KerkovTui
from kerkov.tui.keymap import CommandRegistry, builtin_commands
from kerkov.tui.slots import (
    HOME_FOOTER,
    SIDEBAR_SECTIONS,
    Slot,
    SlotError,
    SlotRegistry,
)
from kerkov.tui.status import StatusState


def _create_mock_app(slots: SlotRegistry) -> KerkovTui:
    return KerkovTui(
        StatusState(),
        commands=CommandRegistry(builtin_commands()),
        slots=slots,
        show_launch_notice=False,
    )


class SlotRegistryTest(unittest.TestCase):
    def test_unknown_slot_is_rejected(self):
        with self.assertRaises(ValueError):
            SlotRegistry().register("nowhere", lambda app: None)

    def test_entries_are_ordered(self):
        registry = SlotRegistry()
        registry.register(SIDEBAR_SECTIONS, lambda app: None, order=20, key="b")
        registry.register(SIDEBAR_SECTIONS, lambda app: None, order=10, key="a")
        self.assertEqual(
            [e.key for e in registry.entries(SIDEBAR_SECTIONS)], ["a", "b"]
        )


class SlotWidgetTest(unittest.TestCase):
    def test_a_failing_factory_is_contained_to_its_entry(self):
        registry = SlotRegistry()

        def broken(app):
            raise RuntimeError("boom")

        registry.register(SIDEBAR_SECTIONS, lambda app: Static("first"), order=1)
        registry.register(SIDEBAR_SECTIONS, broken, order=2, key="broken")
        registry.register(SIDEBAR_SECTIONS, lambda app: None, order=3)
        registry.register(SIDEBAR_SECTIONS, lambda app: Static("last"), order=4)

        async def scenario():
            app = _create_mock_app(registry)
            async with app.run_test(size=(140, 40)):
                slot = next(
                    s for s in app.query(Slot) if s.slot_name == SIDEBAR_SECTIONS
                )
                children = list(slot.children)
                self.assertEqual(len(children), 3)
                self.assertEqual(str(children[0].render()), "first")
                self.assertIsInstance(children[1], SlotError)
                self.assertIn("broken", str(children[1].render()))
                self.assertEqual(str(children[2].render()), "last")

        asyncio.run(scenario())

    def test_builtin_home_footer_shows_the_keys(self):
        async def scenario():
            app = KerkovTui(
                StatusState(provider="gemini", model="g-2"), show_launch_notice=False
            )
            async with app.run_test(size=(140, 40)):
                slot = next(s for s in app.query(Slot) if s.slot_name == HOME_FOOTER)
                text = str(slot.children[0].render())
                self.assertIn("ctrl+p commands", text)
                self.assertIn(f"{app.leader_key} leader", text)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
