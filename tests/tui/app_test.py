"""The app shell: views, sidebar, leader key, help, palette and mode accents."""

import asyncio
import unittest
from typing import Any, Callable, Coroutine
from unittest.mock import MagicMock

from textual.widgets import ContentSwitcher

from kerkov.core.session.modes import ModeType
from kerkov.tui.app import SIDEBAR_SETTING, KerkovTui
from kerkov.tui.dialogs.help import HelpDialog
from kerkov.tui.dialogs.leader import LeaderDialog
from kerkov.tui.status import StatusState
from kerkov.tui.themes import mode_accent
from kerkov.tui.widgets.prompt import PromptBox


def _create_mock_app(**kwargs: Any) -> KerkovTui:
    kwargs.setdefault("save_setting", MagicMock())
    kwargs.setdefault("show_launch_notice", False)
    return KerkovTui(StatusState(provider="anthropic", model="m-1"), **kwargs)


def _run(
    app: KerkovTui,
    body: Callable[[KerkovTui, Any], Coroutine[Any, Any, None]],
    size: tuple[int, int] = (140, 40),
) -> None:
    async def scenario() -> None:
        async with app.run_test(size=size) as pilot:
            await body(app, pilot)

    asyncio.run(scenario())


class ViewTest(unittest.TestCase):
    def test_starts_on_home_with_the_prompt_focused(self):
        async def body(app, pilot):
            self.assertEqual(app.current_view, "home")
            self.assertIs(app.focused, app.active_prompt.input)

        _run(_create_mock_app(), body)

    def test_submitting_moves_to_the_session_view(self):
        handler = MagicMock()

        async def submit(text: str) -> None:
            handler(text)

        async def body(app, pilot):
            await pilot.press(*"scan it", "enter")
            await pilot.pause()
            self.assertEqual(app.current_view, "session")
            self.assertIs(app.focused, app.active_prompt.input)

        _run(_create_mock_app(submit_handler=submit), body)
        handler.assert_called_once_with("scan it")

    def test_blank_input_is_not_submitted(self):
        handler = MagicMock()

        async def submit(text: str) -> None:
            handler(text)

        async def body(app, pilot):
            await pilot.press("space", "enter")
            await pilot.pause()
            self.assertEqual(app.current_view, "home")

        _run(_create_mock_app(submit_handler=submit), body)
        handler.assert_not_called()

    def test_switching_views_keeps_unsent_text(self):
        async def body(app, pilot):
            await pilot.press(*"half")
            app.show_view("session")
            self.assertEqual(app.query_one(ContentSwitcher).current, "session")
            self.assertEqual(app.active_prompt.text, "half")

        _run(_create_mock_app(), body)

    def test_meta_line_shows_mode_approvals_and_model(self):
        async def body(app, pilot):
            meta = app.active_prompt.query_one(".prompt-meta")
            self.assertEqual(
                str(meta.render()), "PURPLE · normal approvals · anthropic m-1"
            )
            app.status = app.status.with_changes(approval_mode="strict")
            await pilot.pause()
            self.assertIn("strict approvals", str(meta.render()))

        _run(_create_mock_app(), body)


class SidebarTest(unittest.TestCase):
    def test_auto_shows_on_wide_and_hides_on_narrow_terminals(self):
        async def wide(app, pilot):
            app.show_view("session")
            self.assertTrue(app.session_view.sidebar.display)

        async def narrow(app, pilot):
            app.show_view("session")
            self.assertFalse(app.session_view.sidebar.display)

        _run(_create_mock_app(), wide, size=(140, 40))
        _run(_create_mock_app(), narrow, size=(90, 40))

    def test_leader_b_toggles_and_persists_the_choice(self):
        save = MagicMock()

        async def body(app, pilot):
            app.show_view("session")
            await pilot.press("ctrl+x")
            await pilot.pause()
            self.assertIsInstance(app.screen, LeaderDialog)
            await pilot.press("b")
            await pilot.pause()
            self.assertFalse(app.session_view.sidebar.display)
            self.assertEqual(app.sidebar_preference, "hide")
            self.assertEqual(app.active_prompt.text, "")

        _run(_create_mock_app(save_setting=save), body)
        save.assert_called_once_with(SIDEBAR_SETTING, "hide")

    def test_saved_preference_overrides_the_width_rule(self):
        async def body(app, pilot):
            app.show_view("session")
            self.assertTrue(app.session_view.sidebar.display)

        _run(_create_mock_app(sidebar_preference="show"), body, size=(90, 40))

    def test_unknown_saved_preference_falls_back_to_auto(self):
        self.assertEqual(
            _create_mock_app(sidebar_preference="sideways").sidebar_preference,
            "auto",
        )


class KeysTest(unittest.TestCase):
    def test_unmapped_leader_key_closes_the_chord_without_typing(self):
        async def body(app, pilot):
            await pilot.press("ctrl+x", "z")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, LeaderDialog)
            self.assertEqual(app.active_prompt.text, "")

        _run(_create_mock_app(), body)

    def test_f1_opens_help_and_escape_closes_it(self):
        async def body(app, pilot):
            await pilot.press("f1")
            await pilot.pause()
            self.assertIsInstance(app.screen, HelpDialog)
            await pilot.press("escape")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, HelpDialog)

        _run(_create_mock_app(), body)

    def test_ctrl_c_clears_text_then_quits(self):
        async def body(app, pilot):
            await pilot.press(*"draft")
            await pilot.press("ctrl+c")
            self.assertEqual(app.active_prompt.text, "")
            await pilot.press("ctrl+c")
            await pilot.pause()

        app = _create_mock_app()
        _run(app, body)
        self.assertEqual(app.return_code, 0)

    def test_ctrl_c_closes_an_open_dialog_first(self):
        async def body(app, pilot):
            await pilot.press("f1")
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, HelpDialog)
            self.assertTrue(app.is_running)

        _run(_create_mock_app(), body)

    def test_a_second_leader_chord_closes_the_first(self):
        async def body(app, pilot):
            await pilot.press("ctrl+x")
            await pilot.pause()
            await pilot.press("ctrl+x")
            await pilot.pause()
            self.assertEqual(len(app.screen_stack), 1)

        _run(_create_mock_app(), body)

    def test_ctrl_c_closes_the_palette_without_quitting(self):
        async def body(app, pilot):
            await pilot.press("ctrl+p")
            await pilot.pause()
            self.assertEqual(len(app.screen_stack), 2)
            await pilot.press("ctrl+c")
            await pilot.pause()
            self.assertEqual(len(app.screen_stack), 1)
            self.assertTrue(app.is_running)

        _run(_create_mock_app(), body)

    def test_key_overrides_rebind_direct_and_leader_keys(self):
        overrides = '{"help.show": "f2", "sidebar.toggle": "<leader> s"}'

        async def body(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            self.assertIsInstance(app.screen, HelpDialog)
            await pilot.press("escape")
            app.show_view("session")
            await pilot.press("ctrl+x", "s")
            await pilot.pause()
            self.assertEqual(app.sidebar_preference, "hide")

        _run(_create_mock_app(key_overrides=overrides), body)

    def test_bad_overrides_are_reported_not_fatal(self):
        app = _create_mock_app(key_overrides='{"nope": "f5"}')
        notify = MagicMock()

        async def body(app, pilot):
            pass

        app.notify = notify  # type: ignore[method-assign]
        _run(app, body)
        self.assertIn("nope: no such command.", notify.call_args.args[0])


class PaletteTest(unittest.TestCase):
    def test_palette_lists_registry_commands(self):
        async def body(app, pilot):
            titles = [c.title for c in app.get_system_commands(app.screen)]
            self.assertIn("Toggle sidebar", titles)
            self.assertIn("Keys and commands", titles)
            self.assertNotIn("Command palette", titles)

        _run(_create_mock_app(), body)


class ModeAccentTest(unittest.TestCase):
    def test_mode_change_swaps_the_accent_variable(self):
        async def body(app, pilot):
            self.assertEqual(
                app.get_css_variables()["mode-accent"], mode_accent(ModeType.PURPLE)
            )
            app.status = app.status.with_changes(mode=ModeType.RED)
            await pilot.pause()
            self.assertEqual(
                app.get_css_variables()["mode-accent"], mode_accent(ModeType.RED)
            )
            prompt = app.query_one("#home-prompt", PromptBox)
            self.assertEqual(
                prompt.styles.border_left[1].hex.lower(), mode_accent(ModeType.RED)
            )

        _run(_create_mock_app(), body)


if __name__ == "__main__":
    unittest.main()
