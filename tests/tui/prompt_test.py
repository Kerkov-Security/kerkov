"""The prompt: multi-line entry, pastes and the keys it passes on."""

import asyncio
import unittest
from typing import Any, AsyncIterator, Callable, Coroutine
from unittest.mock import MagicMock, patch

from textual import events
from textual.widget import Widget
from textual.widgets import Input

from kerkov.tui.app import KerkovTui
from kerkov.tui.dialogs.text_prompt import TextPromptDialog
from kerkov.tui.runtime.approval import DENY_WITH_MESSAGE
from kerkov.tui.runtime.store import ApprovalOption, ApprovalRequest
from kerkov.tui.status import StatusState
from kerkov.tui.widgets.prompt import PromptBox


def _create_mock_app(**kwargs: Any) -> KerkovTui:
    kwargs.setdefault("save_setting", MagicMock())
    kwargs.setdefault("show_launch_notice", False)
    return KerkovTui(StatusState(provider="anthropic", model="m-1"), **kwargs)


def _run(
    app: KerkovTui, body: Callable[[KerkovTui, Any], Coroutine[Any, Any, None]]
) -> None:
    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await body(app, pilot)

    asyncio.run(scenario())


class MultiLineTest(unittest.TestCase):
    def test_a_multi_line_paste_arrives_whole(self):
        async def body(app, pilot):
            # Delivered as the driver delivers a bracketed paste.
            app.post_message(events.Paste("GET / HTTP/1.1\r\nHost: target\r\n\r\nbody"))
            await pilot.pause()
            self.assertEqual(
                app.active_prompt.text, "GET / HTTP/1.1\nHost: target\n\nbody"
            )

        _run(_create_mock_app(), body)

    def test_ctrl_j_starts_a_line_and_enter_sends_every_line(self):
        sent: list[str] = []

        async def submit(text: str) -> None:
            sent.append(text)

        async def body(app, pilot):
            await pilot.press(*"first", "ctrl+j", *"second")
            self.assertEqual(app.active_prompt.text, "first\nsecond")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "")

        _run(_create_mock_app(submit_handler=submit), body)
        self.assertEqual(sent, ["first\nsecond"])

    def test_a_new_line_replaces_the_selection(self):
        async def body(app, pilot):
            await pilot.press(*"draft", "shift+left", "shift+left")
            field = app.active_prompt.input
            self.assertEqual(field.selected_text, "ft")
            await pilot.press("ctrl+j")
            self.assertEqual(app.active_prompt.text, "dra\n")
            self.assertEqual(field.selected_text, "")
            self.assertEqual(field.cursor_location, (1, 0))

        _run(_create_mock_app(), body)

    def test_ctrl_v_pastes_the_system_clipboard(self):
        async def body(app, pilot):
            await pilot.press("ctrl+v")
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "line a\nline b")

        with patch("kerkov.tui.app.paste_text", return_value="line a\r\nline b"):
            _run(_create_mock_app(), body)

    def test_ctrl_z_brings_back_a_cleared_draft(self):
        async def body(app, pilot):
            await pilot.press(*"draft", "ctrl+c")
            self.assertEqual(app.active_prompt.text, "")
            await pilot.press("ctrl+z")
            self.assertEqual(app.active_prompt.text, "draft")

        _run(_create_mock_app(), body)

    def test_clear_is_separate_from_a_preceding_deletion(self) -> None:
        async def body(app, pilot) -> None:
            await pilot.press(*"draft!", "backspace", "ctrl+c", "ctrl+z")
            self.assertEqual(app.active_prompt.text, "draft")
            await pilot.press("ctrl+z")
            self.assertEqual(app.active_prompt.text, "draft!")

        _run(_create_mock_app(), body)

    def test_queued_enter_does_not_overwrite_a_newer_draft(self) -> None:
        sent: list[str] = []

        async def submit(text: str) -> None:
            sent.append(text)

        async def body(app, pilot) -> None:
            prompt = app.active_prompt
            prompt.text = "earlier"
            prompt.post_message(PromptBox.Submitted(prompt, prompt.text))
            prompt.text = "updated draft"
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "updated draft")
            self.assertEqual(sent, [])
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "")

        _run(_create_mock_app(submit_handler=submit), body)
        self.assertEqual(sent, ["updated draft"])

    def test_input_queued_behind_enter_stays_in_the_draft(self) -> None:
        sent: list[str] = []

        async def submit(text: str) -> None:
            sent.append(text)

        async def body(app, pilot) -> None:
            for before, edit, after in (
                ("", events.Paste("draft only"), "draft only"),
                ("first", events.Key("b", "b"), "firstb"),
                ("/he", events.Paste("llo"), "/hello"),
            ):
                with self.subTest(before=before):
                    app.active_prompt.text = before
                    await pilot.pause()
                    # A single read from the terminal can deliver both events.
                    app.post_message(events.Key("enter", "\r"))
                    app.post_message(edit)
                    await pilot.pause()
                    self.assertEqual(sent, [])
                    self.assertEqual(app.active_prompt.text, after)

        _run(_create_mock_app(submit_handler=submit), body)


async def _right_click(app: KerkovTui, pilot: Any, widget: Widget) -> None:
    """Right-click as the driver reports it; `pilot.click` bypasses the app."""
    x, y = widget.region.offset
    for event_type in (events.MouseDown, events.MouseUp):
        app.post_message(event_type(None, x, y, 0, 0, 3, False, False, False))
    await pilot.pause()


class PasteTargetTest(unittest.TestCase):
    def setUp(self) -> None:
        for patcher in (
            patch("kerkov.tui.app.paste_text", return_value="one\r\ntwo"),
            patch.dict("os.environ", {"TERM_PROGRAM": ""}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_right_click_pastes_and_keeps_the_prompt_focused(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            await pilot.pause()
            prompt = app.active_prompt
            for widget in (prompt.input, app.session_view.transcript):
                with self.subTest(widget=type(widget).__name__):
                    prompt.text = "> "
                    await _right_click(app, pilot, widget)
                    self.assertEqual(prompt.text, "> one\ntwo")
                    self.assertIs(app.focused, prompt.input)

        _run(_create_mock_app(), body)

    def test_a_paste_reaches_the_prompt_from_the_transcript(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            await pilot.pause()
            prompt = app.active_prompt
            for event in (events.Key("ctrl+v", "\x16"), events.Paste("one\ntwo")):
                with self.subTest(event=type(event).__name__):
                    prompt.text = ""
                    app.screen.set_focus(app.session_view.transcript)
                    app.post_message(event)
                    await pilot.pause()
                    self.assertEqual(prompt.text, "one\ntwo")
                    self.assertIs(app.focused, prompt.input)

        _run(_create_mock_app(), body)

    def test_dialog_fields_take_the_first_line_of_the_clipboard(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            for paste in ("ctrl+v", "right-click"):
                with self.subTest(paste=paste):
                    await app.push_screen(TextPromptDialog("API key", password=True))
                    await pilot.pause()
                    if paste == "ctrl+v":
                        await pilot.press("ctrl+v")
                        await pilot.pause()
                    else:
                        await _right_click(app, pilot, app.screen)
                    self.assertEqual(app.screen.query_one(Input).value, "one")
                    await app.pop_screen()
                    self.assertEqual(app.active_prompt.text, "")

        _run(_create_mock_app(), body)

    def test_right_click_pastes_into_the_field_under_the_pointer(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            app.session_view.panel.show_ledger([])
            await pilot.pause()
            ledger_filter = app.session_view.panel.query_one("#ledger-filter", Input)
            app.active_prompt.focus_input()
            await pilot.pause()
            await _right_click(app, pilot, ledger_filter)
            self.assertEqual(ledger_filter.value, "one")
            self.assertEqual(app.active_prompt.text, "")

        _run(_create_mock_app(), body)

    def test_right_click_neither_answers_nor_types_behind_an_approval(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            request = ApprovalRequest(
                tool_name="exec",
                call="exec(command='id')",
                options=[ApprovalOption("allow", "Allow once")],
                future=MagicMock(done=MagicMock(return_value=False)),
                params={"command": "id"},
            )
            app.store.request_approval(request)
            await pilot.pause()
            await _right_click(app, pilot, app.session_view.approval.options)
            await pilot.press("ctrl+v")
            await pilot.pause()
            self.assertIs(app.store.pending_approval, request)
            request.future.set_result.assert_not_called()
            self.assertEqual(app.session_view.prompt.text, "")

        _run(_create_mock_app(), body)

    def test_only_the_denial_message_takes_a_paste_during_an_approval(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            app.session_view.panel.show_ledger([])
            await pilot.pause()
            ledger_filter = app.session_view.panel.query_one("#ledger-filter", Input)
            app.store.request_approval(
                ApprovalRequest(
                    tool_name="exec",
                    call="exec(command='id')",
                    options=[ApprovalOption(DENY_WITH_MESSAGE, "Deny with a message")],
                    future=MagicMock(done=MagicMock(return_value=False)),
                    params={"command": "id"},
                )
            )
            await pilot.pause()
            approval = app.session_view.approval

            async def paste_each_way() -> AsyncIterator[str]:
                for way in ("right-click", "ctrl+v", "bracketed"):
                    app.screen.set_focus(ledger_filter)
                    if way == "right-click":
                        await _right_click(app, pilot, ledger_filter)
                    elif way == "ctrl+v":
                        await pilot.press("ctrl+v")
                    else:
                        app.post_message(events.Paste("one\ntwo"))
                    await pilot.pause()
                    yield way

            async for way in paste_each_way():
                with self.subTest(way=way, denial_message="closed"):
                    self.assertEqual(ledger_filter.value, "")
                    self.assertIs(app.focused, ledger_filter)

            approval.options.focus()
            await pilot.press("enter")
            await pilot.pause()
            message = approval.query_one(Input)
            async for way in paste_each_way():
                with self.subTest(way=way, denial_message="open"):
                    self.assertEqual(ledger_filter.value, "")
                    self.assertEqual(message.value, "one")
                    self.assertIs(app.focused, message)
                message.value = ""

        _run(_create_mock_app(), body)

    def test_a_rebound_paste_key_replaces_ctrl_v_in_every_field(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.copy_to_clipboard("one\ntwo")
            prompt = app.active_prompt
            await pilot.press("ctrl+v")
            await pilot.pause()
            self.assertEqual(prompt.text, "")
            await pilot.press("f2")
            await pilot.pause()
            self.assertEqual(prompt.text, "one\ntwo")

            await app.push_screen(TextPromptDialog("API key", password=True))
            await pilot.pause()
            field = app.screen.query_one(Input)
            await pilot.press("ctrl+v")
            await pilot.pause()
            self.assertEqual(field.value, "")
            await pilot.press("f2")
            await pilot.pause()
            self.assertEqual(field.value, "one")

        _run(_create_mock_app(key_overrides='{"prompt.paste": "f2"}'), body)

    def test_vs_code_right_click_is_left_to_its_own_paste(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            app.show_view("session")
            await pilot.pause()
            await _right_click(app, pilot, app.session_view.transcript)
            app.post_message(events.Paste("one\ntwo"))
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "one\ntwo")

        with patch.dict("os.environ", {"TERM_PROGRAM": "vscode"}):
            _run(_create_mock_app(), body)


class PassedKeysTest(unittest.TestCase):
    def test_up_and_down_still_move_through_command_suggestions(self):
        async def body(app, pilot):
            prompt = app.active_prompt
            await pilot.press(*"/re")
            first = prompt.suggestion_names[0]
            await pilot.press("down", "tab")
            self.assertNotEqual(prompt.text.strip(), first)

        _run(_create_mock_app(), body)

    def test_page_keys_scroll_the_transcript_from_the_prompt(self):
        async def body(app, pilot):
            app.show_view("session")
            for n in range(120):
                app.store.add_notice(f"line {n}")
            await pilot.pause()
            transcript = app.session_view.transcript
            transcript.jump_to_latest()
            await pilot.pause()
            bottom = transcript.scroll_y
            self.assertIs(app.focused, app.active_prompt.input)
            await pilot.press("pageup")
            await pilot.pause()
            self.assertLess(transcript.scroll_y, bottom)

        _run(_create_mock_app(), body)
