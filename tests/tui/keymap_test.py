"""The command registry, key overrides and leader map."""

import unittest

from kerkov.tui.keymap import (
    DEFAULT_LEADER_KEY,
    LEADER_COMMAND_ID,
    CommandRegistry,
    LeaderMap,
    TuiCommand,
    builtin_commands,
    parse_key_overrides,
)


def _create_mock_registry() -> CommandRegistry:
    return CommandRegistry(builtin_commands())


class CommandRegistryTest(unittest.TestCase):
    def test_duplicate_ids_are_rejected(self):
        registry = _create_mock_registry()
        with self.assertRaises(ValueError):
            registry.register(
                TuiCommand(id="help.show", title="x", group="g", action="a")
            )

    def test_unknown_layer_is_rejected(self):
        with self.assertRaises(ValueError):
            CommandRegistry(
                [TuiCommand(id="x", title="x", group="g", action="a", layer="bogus")]
            )

    def test_bindings_carry_command_ids_and_the_leader(self):
        bindings = {b.id: b for b in _create_mock_registry().bindings()}
        self.assertEqual(bindings[LEADER_COMMAND_ID].key, DEFAULT_LEADER_KEY)
        self.assertEqual(bindings["help.show"].key, "f1")
        self.assertTrue(bindings["prompt.clear_or_quit"].priority)
        # Leader-only commands are not direct bindings.
        self.assertNotIn("sidebar.toggle", bindings)

    def test_palette_hides_disabled_and_non_palette_commands(self):
        registry = _create_mock_registry()
        registry.register(
            TuiCommand(
                id="off", title="Off", group="g", action="a", enabled=lambda app: False
            )
        )
        ids = [c.id for c in registry.palette_commands(app=None)]  # type: ignore[arg-type]
        self.assertNotIn("off", ids)
        self.assertNotIn("palette.open", ids)
        self.assertIn("sidebar.toggle", ids)

    def test_every_palette_command_is_reachable_by_a_key(self):
        registry = _create_mock_registry()
        leader = LeaderMap(registry)
        for command in registry:
            with self.subTest(command=command.id):
                self.assertTrue(
                    command.key or leader.key_for(command.id),
                    f"{command.id} has no key binding",
                )


class KeyOverridesTest(unittest.TestCase):
    def test_empty_or_missing_settings_change_nothing(self):
        for raw in (None, "", "   "):
            overrides = parse_key_overrides(raw, _create_mock_registry())
            self.assertEqual((overrides.direct, overrides.leader), ({}, {}))

    def test_direct_leader_and_leader_chord_overrides(self):
        overrides = parse_key_overrides(
            '{"help.show": "f2", "sidebar.toggle": "<leader> s", "leader": "ctrl+g"}',
            _create_mock_registry(),
        )
        self.assertEqual(overrides.direct, {"help.show": "f2", "leader": "ctrl+g"})
        self.assertEqual(overrides.leader, {"sidebar.toggle": "s"})
        self.assertEqual(overrides.errors, [])

    def test_invalid_entries_are_reported(self):
        overrides = parse_key_overrides(
            '{"nope": "f5", "sidebar.toggle": "ctrl+b", "app.quit": "<leader>",'
            ' "help.show": 3, "leader": "<leader> x"}',
            _create_mock_registry(),
        )
        self.assertEqual(overrides.direct, {})
        self.assertEqual(len(overrides.errors), 5)

    def test_malformed_json_and_non_objects_are_reported(self):
        for raw in ("{", "[1]"):
            overrides = parse_key_overrides(raw, _create_mock_registry())
            self.assertEqual(len(overrides.errors), 1)

    def test_nonprintable_keys_leave_defaults_and_valid_overrides_intact(self) -> None:
        registry = _create_mock_registry()
        for key in (r"<leader> \u0001", r"<leader> \ud800", r"f1,\u0000", r"\udfff"):
            with self.subTest(key=key):
                overrides = parse_key_overrides(
                    '{"help.show":"' + key + '","sidebar.toggle":"<leader> s"}',
                    registry,
                )
                self.assertEqual(len(overrides.errors), 1)
                self.assertIn("help.show", overrides.errors[0])
                self.assertTrue(overrides.errors[0].isprintable())
                self.assertEqual(overrides.direct, {})
                self.assertEqual(overrides.leader, {"sidebar.toggle": "s"})
                leader = LeaderMap(registry, overrides.leader)
                self.assertEqual(leader.key_for("help.show"), "h")

    def test_invalid_command_ids_are_escaped_in_warnings(self) -> None:
        overrides = parse_key_overrides(r'{"\udfff":"f2"}', _create_mock_registry())
        self.assertEqual(len(overrides.errors), 1)
        self.assertIn(r"\udfff", overrides.errors[0])
        self.assertTrue(overrides.errors[0].isprintable())

    def test_escape_stays_available_to_close_the_leader_menu(self) -> None:
        registry = _create_mock_registry()
        overrides = parse_key_overrides('{"help.show":"<leader> escape"}', registry)
        self.assertEqual(len(overrides.errors), 1)
        self.assertEqual(
            LeaderMap(registry, overrides.leader).key_for("help.show"), "h"
        )

    def test_leader_takes_one_key_even_when_the_key_is_a_comma(self) -> None:
        registry = _create_mock_registry()
        overrides = parse_key_overrides(
            '{"sidebar.toggle":"<leader> ,", "help.show":"<leader> f2, f3"}',
            registry,
        )
        self.assertEqual(len(overrides.errors), 1)
        leader = LeaderMap(registry, overrides.leader)
        self.assertEqual(leader.resolve("comma").id, "sidebar.toggle")
        self.assertEqual(leader.key_for("help.show"), "h")


class LeaderMapTest(unittest.TestCase):
    def test_punctuation_and_its_event_name_conflict(self) -> None:
        leader = LeaderMap(
            _create_mock_registry(),
            {"help.show": "?", "sidebar.toggle": "question_mark"},
        )
        self.assertEqual(len(leader.errors), 1)
        self.assertIn("<leader> ?", leader.errors[0])
        self.assertIsNone(leader.resolve("question_mark"))
        self.assertEqual(leader.key_for("help.show"), "h")
        self.assertEqual(leader.key_for("sidebar.toggle"), "b")

    def test_defaults_and_overrides_resolve(self):
        registry = _create_mock_registry()
        leader = LeaderMap(registry, {"sidebar.toggle": "s"})
        self.assertEqual(leader.resolve("s").id, "sidebar.toggle")
        self.assertIsNone(leader.resolve("b"))
        self.assertEqual(leader.resolve("h").id, "help.show")
        self.assertEqual(leader.key_for("app.quit"), "q")

    def test_entries_follow_registry_order(self):
        registry = _create_mock_registry()
        ids = [command.id for _, command in LeaderMap(registry).entries()]
        order = [c.id for c in registry if c.id in ids]
        self.assertEqual(ids, order)

    def test_explicit_chord_wins_over_default_in_either_order(self) -> None:
        for commands in (builtin_commands(), reversed(builtin_commands())):
            leader = LeaderMap(CommandRegistry(commands), {"help.show": "q"})
            self.assertEqual(leader.resolve("q").id, "help.show")
            self.assertIsNone(leader.resolve("h"))
            self.assertIsNone(leader.key_for("app.quit"))

    def test_ambiguous_chord_cannot_trigger_a_default_or_either_override(self) -> None:
        bindings = {"sidebar.toggle": "q", "help.show": "q", "palette.open": "z"}
        for order in (bindings, dict(reversed(bindings.items()))):
            leader = LeaderMap(_create_mock_registry(), order)
            self.assertIsNone(leader.resolve("q"))
            self.assertIsNone(leader.key_for("app.quit"))
            self.assertEqual(leader.key_for("palette.open"), "z")
            self.assertEqual(leader.key_for("help.show"), "h")
            self.assertEqual(leader.key_for("sidebar.toggle"), "b")
            self.assertEqual(len(leader.errors), 1)
            self.assertIn("help.show", leader.errors[0])
            self.assertIn("sidebar.toggle", leader.errors[0])

    def test_swapping_chords_keeps_both_commands(self) -> None:
        leader = LeaderMap(
            _create_mock_registry(), {"help.show": "b", "sidebar.toggle": "h"}
        )
        self.assertEqual(leader.resolve("b").id, "help.show")
        self.assertEqual(leader.resolve("h").id, "sidebar.toggle")


if __name__ == "__main__":
    unittest.main()
