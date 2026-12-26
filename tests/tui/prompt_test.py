"""The prompt: multi-line entry, pastes and the keys it passes on."""

import asyncio
import unittest
from typing import Any, Callable, Coroutine
from unittest.mock import MagicMock, patch

from textual import events

from kerkov.tui.app import KerkovTui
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

        with patch(
            "kerkov.tui.widgets.prompt.paste_text", return_value="line a\r\nline b"
        ):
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
