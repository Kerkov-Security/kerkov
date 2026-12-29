"""The app shell: views, sidebar, leader key, help, palette and mode accents."""

import asyncio
import unittest
from typing import Any, Callable, Coroutine
from unittest.mock import MagicMock, call, patch

from rich.cells import cell_len
from textual.css import stylesheet
from textual.events import Resize
from textual.geometry import Size
from textual.selection import Selection
from textual.widgets import ContentSwitcher

from kerkov.core.session.modes import ModeType
from kerkov.tools.base_tool import ToolResult
from kerkov.tui.app import HIDE_CURSOR, SIDEBAR_SETTING, KerkovTui
from kerkov.tui.dialogs.confirm import ConfirmDialog
from kerkov.tui.dialogs.help import HelpDialog, help_table
from kerkov.tui.dialogs.leader import LeaderDialog, leader_hint
from kerkov.tui.features.prompt_status import PromptStatusLine
from kerkov.tui.features.status import HomeStatusLine
from kerkov.tui.keymap import CommandRegistry, LeaderMap, builtin_commands
from kerkov.tui.runtime.output import TuiOutputSink
from kerkov.tui.runtime.summary import EngagementSummary
from kerkov.tui.status import StatusState
from kerkov.tui.themes import mode_accent
from kerkov.tui.views import session
from kerkov.tui.views.home import Briefing
from kerkov.tui.widgets.prompt import PromptBox
from kerkov.tui.widgets.tools.group import ToolGroupHeader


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

    def test_early_cancellation_does_not_create_a_submission(self) -> None:
        handled = []

        async def submit(text: str) -> None:
            handled.append(text)

        # Submit handlers can be synchronous factories returning an awaitable.
        factory = MagicMock(side_effect=submit)

        async def body(app: KerkovTui, pilot: Any) -> None:
            app.submit_text("cancel")
            self.assertTrue(app.workers.cancel_group(app, "turn"))
            await pilot.pause()
            factory.assert_not_called()
            app.submit_text("keep")
            await pilot.pause()
            factory.assert_called_once_with("keep")
            self.assertEqual(handled, ["keep"])

        _run(_create_mock_app(submit_handler=factory), body)

    def test_switching_views_keeps_unsent_text_and_selection(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await pilot.press(*"half", "ctrl+j", *"way", "shift+left")
            selection = app.active_prompt.input.selection
            app.show_view("session")
            await pilot.pause()
            self.assertEqual(app.query_one(ContentSwitcher).current, "session")
            self.assertEqual(app.active_prompt.text, "half\nway")
            self.assertEqual(app.active_prompt.input.selection, selection)
            await pilot.press("s")
            self.assertEqual(app.active_prompt.text, "half\nwas")
            app.show_view("home")
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "half\nwas")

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


class JumpToLatestTest(unittest.TestCase):
    def test_resize_that_reveals_the_end_restores_following(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            for index in range(25):
                app.store.add_notice(f"line {index}")
            await pilot.pause()
            transcript = app.session_view.transcript
            hint = app.query_one(session.JumpToLatest)
            transcript.scroll_home(animate=False)
            await pilot.pause()
            await pilot.resize_terminal(90, 30)
            await pilot.pause()
            self.assertEqual(transcript.scroll_y, 0)
            self.assertFalse(transcript.is_following)
            self.assertTrue(hint.display)

            await pilot.resize_terminal(90, 70)
            await pilot.pause()
            self.assertEqual(transcript.max_scroll_y, 0)
            self.assertFalse(hint.display)
            for index in range(25):
                app.store.add_notice(f"more {index}")
            await pilot.pause()
            self.assertGreater(transcript.max_scroll_y, 0)
            self.assertTrue(transcript.is_following)
            self.assertFalse(hint.display)

        _run(_create_mock_app(), body, size=(90, 22))

    def test_opening_a_group_that_hides_the_end_offers_the_way_back(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            sink = TuiOutputSink(app.store)
            for index in range(6):
                sink.tool_start("exec", {"command": str(index)})
                sink.tool_succeeded("exec", ToolResult(success=True, output="up"))
            for index in range(8):
                app.store.add_notice(f"line {index}", level="warning")
            hint = app.query_one(session.JumpToLatest)
            transcript = app.session_view.transcript

            async def settle(done: Callable[[], bool]) -> None:
                for _ in range(100):
                    await pilot.pause(0.02)
                    if done():
                        return
                self.fail("the transcript did not settle")

            await settle(lambda: len(transcript.children) == 9)
            await pilot.pause(0.2)
            header = app.query_one(ToolGroupHeader)
            self.assertFalse(hint.display)
            for shown in (True, False):
                self.assertTrue(await pilot.click(header))
                await settle(lambda: hint.display == shown)
                self.assertEqual(transcript.is_following, not shown)

        _run(_create_mock_app(), body, size=(90, 22))

    async def _scroll_up(self, app: KerkovTui, pilot: Any) -> None:
        app.show_view("session")
        for i in range(50):
            app.store.add_notice(f"line {i}")
        await pilot.pause()
        await pilot.press(*"draft", "shift+left", "shift+left", "pageup")
        await pilot.pause()
        self.assertFalse(app.session_view.transcript.is_following)
        self.assertEqual(app.active_prompt.input.selected_text, "ft")

    def test_click_reaches_the_label_with_and_without_a_sidebar(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await self._scroll_up(app, pilot)
            hint = app.query_one(session.JumpToLatest)
            pane = app.query_one("#transcript-pane")
            self.assertTrue(hint.display)
            self.assertTrue(pane.region.contains_region(hint.region))
            await pilot.click(hint, offset=(hint.region.width - 4, 0))
            await pilot.pause()
            self.assertTrue(app.session_view.transcript.is_following)
            self.assertFalse(hint.display)
            self.assertEqual(app.active_prompt.input.selected_text, "ft")

        for size in ((80, 25), (120, 40)):
            with self.subTest(size=size):
                _run(_create_mock_app(), body, size=size)

    def test_palette_jump_keeps_the_draft_selection(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await self._scroll_up(app, pilot)
            jump = next(
                command
                for command in app.get_system_commands(app.screen)
                if command.title == "Jump to latest"
            )
            await jump.callback()
            await pilot.pause()
            self.assertTrue(app.session_view.transcript.is_following)
            self.assertEqual(app.active_prompt.input.selected_text, "ft")

        _run(_create_mock_app(), body)

    def test_end_edits_a_draft_and_jumps_from_an_empty_prompt(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await self._scroll_up(app, pilot)
            await pilot.press("end")
            self.assertFalse(app.session_view.transcript.is_following)
            self.assertEqual(app.active_prompt.input.cursor_location, (0, 5))
            app.active_prompt.clear()
            await pilot.press("end")
            await pilot.pause()
            self.assertTrue(app.session_view.transcript.is_following)

        _run(_create_mock_app(), body)

    def test_rebound_jump_keeps_the_draft_selection(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await self._scroll_up(app, pilot)
            await pilot.press("f6")
            await pilot.pause()
            self.assertTrue(app.session_view.transcript.is_following)
            self.assertEqual(app.active_prompt.input.selected_text, "ft")

        _run(_create_mock_app(key_overrides='{"transcript.latest":"end,f6"}'), body)

    def test_end_reassigned_to_help_still_opens_help(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await pilot.press(*"draft", "shift+left", "end")
            await pilot.pause()
            self.assertIsInstance(app.screen, HelpDialog)
            await pilot.press("escape")
            self.assertEqual(app.active_prompt.input.selected_text, "t")

        _run(_create_mock_app(key_overrides='{"help.show":"end"}'), body)


class TerminalCursorTest(unittest.TestCase):
    def test_every_resize_hides_the_terminal_cursor_again(self):
        async def body(app, pilot):
            with patch.object(app._driver, "write") as write:
                for width in (100, 120):
                    write.reset_mock()
                    await pilot.resize_terminal(width, 30)
                    await pilot.pause()
                    self.assertIn(call(HIDE_CURSOR), write.mock_calls, width)

        _run(_create_mock_app(), body)


class SidebarTest(unittest.TestCase):
    def test_early_resize_leaves_the_initial_sidebar_to_the_mounted_view(self) -> None:
        app = _create_mock_app()
        size = Size(88, 30)
        app.on_resize(Resize(size, size))

        async def body(app, pilot):
            app.show_view("session")
            self.assertTrue(app.session_view.sidebar.display)

        _run(app, body, size=(140, 40))

    def test_late_resize_after_session_teardown_is_ignored(self) -> None:
        app = _create_mock_app()

        async def body(app, pilot):
            app.show_view("session")
            await pilot.resize_terminal(90, 30)
            await pilot.pause()
            self.assertFalse(app.session_view.sidebar.display)

        _run(app, body)
        size = Size(140, 40)
        app.on_resize(Resize(size, size))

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

    def test_failed_sidebar_save_warns_and_keeps_the_change_for_this_session(self):
        async def body(app, pilot):
            app.show_view("session")
            with patch.object(app, "notify") as notify:
                await app.action_toggle_sidebar()
                self.assertFalse(app.session_view.sidebar.display)
                self.assertIn("sidebar", notify.call_args.args[0])
                self.assertIn("this session only", notify.call_args.args[0])
                self.assertEqual(notify.call_args.kwargs["severity"], "warning")

        _run(
            _create_mock_app(save_setting=MagicMock(side_effect=OSError("busy"))), body
        )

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

    def test_sidebar_follows_a_resize_while_help_is_open(self) -> None:
        async def body(app, pilot):
            app.show_view("session")
            sidebar = app.session_view.sidebar
            for width, expected in ((90, False), (140, True)):
                await pilot.press("f1")
                await pilot.pause()
                self.assertIsInstance(app.screen, HelpDialog)
                await pilot.resize_terminal(width, 30)
                await pilot.pause()
                await pilot.press("escape")
                await pilot.pause()
                self.assertNotIsInstance(app.screen, HelpDialog)
                self.assertEqual(sidebar.display, expected)

        _run(_create_mock_app(), body)

    def test_auto_follows_each_resize_not_the_one_before(self):
        async def body(app, pilot):
            app.show_view("session")
            for width, expected in ((80, False), (50, False), (130, True), (90, False)):
                await pilot.resize_terminal(width, 30)
                await pilot.pause()
                self.assertEqual(app.session_view.sidebar.display, expected, width)

        _run(_create_mock_app(), body)

    def test_toggle_flips_what_is_on_screen(self):
        save = MagicMock()

        async def body(app, pilot):
            app.show_view("session")
            await pilot.resize_terminal(90, 30)
            await pilot.pause()
            await app.action_toggle_sidebar()
            await pilot.pause()
            self.assertTrue(app.session_view.sidebar.display)

        _run(_create_mock_app(save_setting=save), body)
        save.assert_called_once_with(SIDEBAR_SETTING, "show")


class KeysTest(unittest.TestCase):
    def test_replacing_a_pending_leader_opens_only_one_dialog(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            with patch.object(app, "_leader") as leader:
                app.action_leader()
                app.action_leader()
                await pilot.pause()
                leader.assert_called_once_with()
                leader.assert_awaited_once_with()

        _run(_create_mock_app(), body)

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

    def test_ctrl_c_copies_a_prompt_selection_and_keeps_the_text(self):
        copy = MagicMock()

        async def body(app, pilot):
            await pilot.press(*"draft", "f7", "ctrl+c")
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "draft")
            self.assertTrue(app.is_running)

        with patch("kerkov.tui.app.copy_text", copy):
            _run(_create_mock_app(), body)
        self.assertEqual(copy.call_args.args[1], "draft")

    def test_ctrl_c_copies_a_transcript_selection_instead_of_quitting(self):
        copy = MagicMock()

        async def body(app, pilot):
            app.show_view("session")
            app.store.add_notice("open ports: 22, 80")
            await pilot.pause()
            row = app.session_view.transcript.children[-1]
            app.screen.selections = {row: Selection(None, None)}
            await pilot.press("ctrl+c")
            await pilot.pause()
            self.assertTrue(app.is_running)
            self.assertFalse(app.screen.selections)

        with patch("kerkov.tui.app.copy_text", copy):
            _run(_create_mock_app(), body)
        self.assertIn("open ports: 22, 80", copy.call_args.args[1])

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

    def test_custom_chord_displaces_a_default_in_the_menu_and_on_keypress(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await pilot.press("ctrl+x")
            hint = app.screen.query_one(".dialog-frame > Static").render().plain
            self.assertIn("b keys and commands", hint)
            self.assertNotIn("toggle sidebar", hint)
            await pilot.press("b")
            self.assertIsInstance(app.screen, HelpDialog)

        _run(_create_mock_app(key_overrides='{"help.show":"<leader> b"}'), body)

    def test_leader_punctuation_displays_and_opens_the_same_command(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.active_prompt.text = "draft"
            await pilot.press("ctrl+x")
            hint = app.screen.query_one(".dialog-frame > Static").render().plain
            self.assertIn("? keys and commands", hint)
            self.assertIn("/ toggle sidebar", hint)
            await pilot.press("question_mark")
            self.assertIsInstance(app.screen, HelpDialog)
            self.assertIn("ctrl+x ?", app.screen._table.columns[2]._cells)
            self.assertIn("ctrl+x /", app.screen._table.columns[2]._cells)
            await pilot.press("escape")
            self.assertEqual(app.active_prompt.text, "draft")

        keys = '{"help.show":"<leader> ?", "sidebar.toggle":"<leader> slash"}'
        _run(_create_mock_app(key_overrides=keys), body)

    def test_global_shortcuts_cannot_be_advertised_as_leader_keys(self) -> None:
        keys = '{"sidebar.toggle":"<leader> f1", "help.show":"<leader> ctrl+q"}'
        app = _create_mock_app(key_overrides=keys)
        self.assertEqual(len(app._key_override_errors), 2)
        self.assertEqual(app.leader_map.key_for("sidebar.toggle"), "b")
        self.assertEqual(app.leader_map.key_for("help.show"), "h")

    def test_leader_respects_the_rebound_global_keys(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            self.assertEqual(len(app._key_override_errors), 1)
            self.assertIn("f2", app._key_override_errors[0])
            self.assertEqual(app.leader_map.key_for("app.quit"), "q")
            app.show_view("session")
            await pilot.press("ctrl+x", "f1")
            self.assertEqual(app.sidebar_preference, "hide")
            await pilot.press("f2")
            self.assertIsInstance(app.screen, HelpDialog)

        keys = (
            '{"help.show":"f2", "sidebar.toggle":"<leader> f1", '
            '"app.quit":"<leader> f2"}'
        )
        _run(_create_mock_app(key_overrides=keys), body)

    def test_direct_binding_can_also_displace_a_default_chord(self) -> None:
        app = _create_mock_app(key_overrides='{"help.show":"b"}')
        self.assertIsNone(app.leader_map.key_for("sidebar.toggle"))

    def test_duplicate_chord_warns_and_cannot_quit_the_app(self) -> None:
        overrides = '{"help.show":"<leader> q", "sidebar.toggle":"<leader> q"}'
        app = _create_mock_app(key_overrides=overrides)
        notify = MagicMock()
        app.notify = notify  # type: ignore[method-assign]

        async def body(app: KerkovTui, pilot: Any) -> None:
            self.assertIn("<leader> q", notify.call_args.args[0])
            await pilot.press("ctrl+x", "q")
            self.assertTrue(app.is_running)
            self.assertEqual(len(app.screen_stack), 1)

        _run(app, body)

    def test_bad_overrides_are_reported_not_fatal(self):
        app = _create_mock_app(key_overrides='{"nope": "f5"}')
        notify = MagicMock()

        async def body(app, pilot):
            pass

        app.notify = notify  # type: ignore[method-assign]
        _run(app, body)
        self.assertIn("nope: no such command.", notify.call_args.args[0])

    def test_bad_unicode_in_a_shortcut_does_not_prevent_startup(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            self.assertEqual(len(app._key_override_errors), 1)
            await pilot.press("ctrl+x", "h")
            self.assertIsInstance(app.screen, HelpDialog)

        keys = r'{"help.show":"<leader> \ud800"}'
        _run(_create_mock_app(key_overrides=keys), body)

    def test_shortcut_hints_follow_the_active_keys(self) -> None:
        overrides = (
            '{"palette.open":"f4", "help.show":"f2", "approval.cycle":"f6", '
            '"leader":"ctrl+g", "prompt.clear_or_quit":"f7", "turn.interrupt":"f8"}'
        )

        async def body(app: KerkovTui, pilot: Any) -> None:
            self.assertEqual(
                str(app.query_one(HomeStatusLine).render()),
                "f4 commands · ctrl+g leader · f2 help · f7 quit",
            )
            self.assertIn("f6 to cycle", str(app.query_one(Briefing).render()))
            await pilot.press("f2")
            self.assertIsInstance(app.screen, HelpDialog)
            self.assertIn(
                "f4 searches", str(app.screen.query_one(".dialog-hint").render())
            )
            await pilot.press("escape", "f4")
            self.assertEqual(len(app.screen_stack), 2)
            await pilot.press("escape")
            app.show_view("session")
            app.status = app.status.with_changes(busy=True)
            await pilot.pause()
            self.assertIn("f4 commands", str(app.query_one(".status-right").render()))
            self.assertIn("f8 interrupt", str(app.query_one(".status-left").render()))
            app.status = app.status.with_changes(interrupt_armed=True)
            await pilot.pause()
            self.assertIn("f8 again", str(app.query_one(".status-left").render()))

        _run(_create_mock_app(key_overrides=overrides), body)

    def test_first_session_frame_has_a_clickable_status_hint(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await pilot.pause()
            app.show_view("session")
            line = app.query_one(PromptStatusLine)
            counts = line.query_one(".status-right")
            self.assertTrue(counts.display)
            self.assertIn("f4 commands", str(counts.render()))
            await pilot.pause()
            self.assertGreater(counts.size.width, 0)
            await pilot.click(".status-right")
            await pilot.pause()
            self.assertTrue(app.session_view.drawer.is_open)

        _run(_create_mock_app(key_overrides='{"palette.open":"f4"}'), body)

    def test_resize_does_not_replay_an_older_status(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            await pilot.pause()
            line = app.query_one(PromptStatusLine)
            line.on_resize()
            app.status = app.status.with_changes(workspace="~/newest")
            await pilot.pause()
            self.assertEqual(str(line.query_one(".status-left").render()), "~/newest")

        _run(_create_mock_app(), body)

    def test_a_busy_spinner_repaints_without_a_layout(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            app.status = app.status.with_changes(busy=True)
            await pilot.pause(0.3)
            left = app.query_one(".status-left")
            layouts: list[object] = []
            app.screen.screen_layout_refresh_signal.subscribe(
                app.screen, layouts.append
            )
            frames = set()
            for _ in range(5):
                await pilot.pause(0.1)
                frames.add(str(left.render()))
            self.assertGreater(len(frames), 1)
            self.assertEqual(layouts, [])

        _run(_create_mock_app(), body)

    def test_busy_status_keeps_the_shortcut_visible_as_counts_change(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            app.status = app.status.with_changes(
                busy=True,
                interrupt_armed=True,
                agents_running=2,
                processes_running=3,
                context_tokens=850,
                context_limit=1000,
                summary=EngagementSummary(cost="$12.34 spent"),
            )
            for width in (80, 110, 40, 140):
                await pilot.resize_terminal(width, 24)
                await pilot.pause()
                left = app.query_one(".status-left")
                right = app.query_one(".status-right")
                hint = str(left.render())
                self.assertIn("ctrl+g again to interrupt", hint)
                self.assertLessEqual(cell_len(hint), left.size.width)
                self.assertLessEqual(right.region.right, left.parent.region.right)
            self.assertIn("$12.34", str(right.render()))
            self.assertIn("ctrl+p commands", str(right.render()))
            await pilot.resize_terminal(20, 24)
            await pilot.pause()
            self.assertEqual(str(left.render()), "ctrl+g again")
            self.assertFalse(right.display)
            app.status = StatusState(workspace="~/目录/子目录/folder")
            await pilot.pause()
            self.assertTrue(str(left.render()).endswith("/folder"))
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            self.assertTrue(right.display)
            self.assertEqual(str(left.render()), "~/目录/子目录/folder")

        _run(_create_mock_app(key_overrides='{"turn.interrupt":"ctrl+g"}'), body)

    def test_reassigned_key_no_longer_advertises_the_displaced_command(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            footer = str(app.query_one(HomeStatusLine).render())
            self.assertIn("ctrl+p help", footer)
            self.assertNotIn("ctrl+p commands", footer)
            await pilot.press("ctrl+p")
            self.assertIsInstance(app.screen, HelpDialog)
            self.assertEqual(
                str(app.screen.query_one(".dialog-hint").render()), "esc close"
            )

        _run(_create_mock_app(key_overrides='{"help.show":"ctrl+p"}'), body)

    def test_multiple_shortcuts_are_formatted_like_the_keys_you_press(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            footer = str(app.query_one(HomeStatusLine).render())
            self.assertIn("? help", footer)
            self.assertIn("ctrl+g leader", footer)
            await pilot.press("question_mark")
            self.assertIsInstance(app.screen, HelpDialog)
            table = app.screen._table
            self.assertIn("?, f9", table.columns[1]._cells)
            self.assertIn("ctrl+g h", table.columns[2]._cells)
            await pilot.press("escape", "f9")
            self.assertIsInstance(app.screen, HelpDialog)
            await pilot.press("escape", "ctrl+x", "h")
            self.assertIsInstance(app.screen, HelpDialog)

        keys = '{"help.show":"question_mark, f9", "leader":"ctrl+g, ctrl+x"}'
        _run(_create_mock_app(key_overrides=keys), body)


class DialogStylesTest(unittest.TestCase):
    def test_a_new_dialog_parses_only_styles_not_seen_before(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            # More sources than Textual's own cache holds, as in a long session.
            for index in range(64):
                app.stylesheet.add_source(
                    f".pad-{index} {{ color: red; }}", read_from=("pad", str(index))
                )
            app.stylesheet.parse()
            with patch("textual.css.stylesheet.parse", wraps=stylesheet.parse) as parse:
                await app.push_screen(ConfirmDialog("Sure?"))
                await pilot.pause()
            parsed = [call_args.args[1] for call_args in parse.call_args_list]
            self.assertIn(ConfirmDialog.DEFAULT_CSS, parsed)
            self.assertEqual([css for css in parsed if css.startswith(".pad-")], [])

        _run(_create_mock_app(), body)


class DialogBackdropTest(unittest.TestCase):
    def test_dialogs_dim_what_is_behind_them_instead_of_hiding_it(self):
        async def body(app, pilot):
            await pilot.press("ctrl+x")
            await pilot.pause()
            self.assertEqual(app.screen.styles.background.a, 0)
            await pilot.press("escape", "f1")
            await pilot.pause()
            self.assertIsInstance(app.screen, HelpDialog)
            self.assertAlmostEqual(app.screen.styles.background.a, 0.6, places=2)

        _run(_create_mock_app(), body)


class LeaderHintTest(unittest.TestCase):
    def test_scrollbar_keeps_each_chord_on_one_rendered_line(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await pilot.press("ctrl+x")
            for width, height in ((80, 8), (80, 5), (32, 10), (32, 12), (61, 5)):
                with self.subTest(size=(width, height)):
                    await pilot.resize_terminal(width, height)
                    await pilot.pause()
                    frame = app.screen.query_one(".dialog-frame")
                    self.assertEqual(frame.max_scroll_x, 0)
                    hint = frame.query_one("Static")
                    lines = [
                        hint.render_line(row).text for row in range(hint.size.height)
                    ]
                    for key, command in app.leader_map.entries():
                        label = f"{key} {command.title.lower()}"
                        self.assertTrue(any(label in line for line in lines), label)

        _run(_create_mock_app(), body, size=(80, 8))

    def test_short_menu_pages_to_last_command_without_typing(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.active_prompt.text = "draft"
            await pilot.press("ctrl+x")
            frame = app.screen.query_one(".dialog-frame")
            self.assertGreater(frame.max_scroll_y, 0)
            await pilot.press("pagedown")
            await pilot.pause()
            self.assertIsInstance(app.screen, LeaderDialog)
            self.assertEqual(frame.scroll_y, frame.max_scroll_y)
            await pilot.press("pageup")
            await pilot.pause()
            self.assertEqual(frame.scroll_y, 0)
            await pilot.press("pagedown", "escape")
            self.assertEqual(app.active_prompt.text, "draft")
            self.assertIs(app.focused, app.active_prompt.input)

        _run(_create_mock_app(), body, size=(32, 10))

    def test_assigned_page_key_still_selects_a_command(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await pilot.press("ctrl+x", "pagedown")
            self.assertIsInstance(app.screen, HelpDialog)

        app = _create_mock_app(key_overrides='{"help.show":"<leader> pagedown"}')
        _run(app, body, size=(32, 10))

    def test_footer_displays_only_whole_shortcuts_as_width_changes(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            line = app.query_one(HomeStatusLine)
            for width in (54, 40, 28, 20, 10, 80):
                await pilot.resize_terminal(width, 20)
                await pilot.pause()
                labels = str(line.render())
                self.assertLessEqual(cell_len(labels), line.size.width)
                self.assertIn("f2 help", labels)
                for label in labels.split(" · "):
                    self.assertIn(
                        label,
                        ("ctrl+p commands", "ctrl+x leader", "f2 help", "ctrl+c quit"),
                    )
            self.assertEqual(
                labels, "ctrl+p commands · ctrl+x leader · f2 help · ctrl+c quit"
            )

        _run(_create_mock_app(key_overrides='{"help.show":"f2"}'), body)

    def test_long_help_key_leaves_room_for_other_hints(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await pilot.pause()
            footer = str(app.query_one(HomeStatusLine).render())
            self.assertEqual(footer, "ctrl+p commands")

        app = _create_mock_app(key_overrides='{"help.show":"ctrl+shift+f12"}')
        _run(app, body, size=(16, 18))

    def test_chords_reflow_when_the_terminal_resizes(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            await pilot.press("ctrl+x")
            for width, height in [(80, 24), (40, 13), (32, 13), (120, 30)]:
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                frame = app.screen.query_one(".dialog-frame")
                self.assertEqual(frame.max_scroll_x, 0)
                self.assertEqual(frame.max_scroll_y, 0)
                text = frame.query_one("Static").render().plain
                for key, command in app.leader_map.entries():
                    self.assertIn(f"{key} {command.title.lower()}", text)
            await pilot.press("h")
            self.assertIsInstance(app.screen, HelpDialog)

        _run(_create_mock_app(), body)

    def test_chords_take_priority_over_the_heading_in_short_terminals(self) -> None:
        entries = [("a", "one"), ("b", "two"), ("c", "end")]
        compact = leader_hint("ctrl+x", entries, width=13, height=2).plain
        self.assertEqual(compact.splitlines(), ["a one   b two", "c end"])
        roomy = leader_hint("ctrl+x", entries, width=13, height=3).plain
        self.assertEqual(roomy, f"ctrl+x\n{compact}")

    def test_leader_columns_allow_for_wide_characters(self) -> None:
        entries = [("a", "打开"), ("b", "关闭")]
        hint = leader_hint("ctrl+x", entries, width=13)
        self.assertTrue(all(cell_len(line) <= 13 for line in hint.plain.splitlines()))

    def test_every_chord_is_listed_within_the_width(self):
        entries = [("r", "resume a conversation"), ("a", "agents"), ("t", "theme")]
        hint = leader_hint("ctrl+x", entries, width=30).plain
        lines = hint.split("\n")
        self.assertEqual(lines[0], "ctrl+x")
        self.assertTrue(all(len(line) <= 30 for line in lines))
        for key, title in entries:
            self.assertIn(f"{key} {title}", hint)

    def test_the_real_leader_map_fits_an_80_column_terminal(self):
        async def body(app, pilot):
            await pilot.press("ctrl+x")
            await pilot.pause()
            frame = app.screen.query_one(".dialog-frame")
            text = app.screen.query_one(".dialog-frame > Static").render().plain
            self.assertLessEqual(frame.size.width, 80)
            for key, command in app.leader_map.entries():
                self.assertIn(f"{key} {command.title.lower()}", text)

        _run(_create_mock_app(), body, size=(80, 24))

    def test_it_stays_clear_of_the_corner_toasts_stack_in(self):
        # Toasts dock at the bottom right (headless runs show none to measure).
        async def body(app, pilot):
            await pilot.press("ctrl+x")
            await pilot.pause()
            frame = app.screen.query_one(".dialog-frame").region
            above = frame.y
            below = app.size.height - frame.bottom
            self.assertLessEqual(abs(above - below), 1)

        _run(_create_mock_app(), body, size=(120, 40))


class PaletteTest(unittest.TestCase):
    def test_palette_lists_registry_commands(self):
        async def body(app, pilot):
            titles = [c.title for c in app.get_system_commands(app.screen)]
            self.assertIn("Toggle sidebar", titles)
            self.assertIn("Keys and commands", titles)
            self.assertNotIn("Command palette", titles)

        _run(_create_mock_app(), body)

    def test_a_command_without_help_does_not_show_its_group(self):
        async def body(app, pilot):
            helps = {c.title: c.help for c in app.get_system_commands(app.screen)}
            self.assertNotIn(helps["Change theme"], ("View", ""))
            self.assertNotEqual(helps["Copy last response"], "Copy")

        _run(_create_mock_app(), body)

    def test_help_writes_keys_as_the_footer_does(self):
        table = help_table(
            CommandRegistry(builtin_commands()),
            LeaderMap(CommandRegistry(builtin_commands())),
            "ctrl+x",
            {},
        )
        cells = [cell for column in table.columns for cell in column._cells]
        self.assertIn("ctrl+p", cells)
        self.assertIn("ctrl+x h", cells)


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
