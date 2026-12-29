"""Home: the portrait, the briefing, recent engagements and the loading screen."""

import asyncio
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Coroutine, Optional
from unittest.mock import MagicMock, patch

from rich.color import Color
from textual.widget import Widget
from textual.widgets import ContentSwitcher

from kerkov.core.engagement.engagement_store import EngagementInfo, EngagementStore
from kerkov.core.session.modes import ModeType
from kerkov.models.basic_models import Message
from kerkov.tui.app import KerkovTui
from kerkov.tui.runtime.native import conversation_option
from kerkov.tui.runtime.summary import EngagementSummary
from kerkov.tui.status import StatusState
from kerkov.tui.themes import mode_accent
from kerkov.tui.views.home import (
    SPLASH_MIN_SECONDS,
    Briefing,
    HomeView,
    RecentList,
    Splash,
    briefing_text,
    recent_label,
    time_ago,
)
from kerkov.tui.widgets.portrait import (
    PORTRAIT_HEIGHT,
    PORTRAIT_WIDTH,
    Portrait,
    portrait_text,
)
from tests.tui.host_test import _create_mock_host, _isolated, _wait_idle

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _create_mock_info(
    engagement_id: str = "e1",
    summary: str = "Review the staging app",
    mode: str = "purple",
    updated_at: str = "2026-12-01T09:00:00+00:00",
) -> EngagementInfo:
    return EngagementInfo(
        id=engagement_id,
        created_at=updated_at,
        updated_at=updated_at,
        mode=mode,
        model="m",
        verbosity="standard",
        approval_mode="normal",
        summary=summary,
        message_count=2,
    )


def _run_app(
    body: Callable[[KerkovTui, Any], Coroutine[Any, Any, None]],
    size: tuple[int, int] = (140, 40),
    **kwargs: Any,
) -> None:
    kwargs.setdefault("save_setting", MagicMock())
    kwargs.setdefault("show_launch_notice", False)

    async def scenario() -> None:
        app = KerkovTui(StatusState(provider="anthropic", model="m-1"), **kwargs)
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await body(app, pilot)

    asyncio.run(scenario())


def _trace_colours(text) -> set[str]:
    return {
        span.style.color.get_truecolor().hex
        for span in text.spans
        if span.style.color is not None
    }


class PortraitTextTest(unittest.TestCase):
    def test_fills_its_fixed_size(self):
        lines = portrait_text(ModeType.PURPLE).plain.split("\n")
        self.assertEqual(len(lines), PORTRAIT_HEIGHT)
        self.assertTrue(all(len(line) == PORTRAIT_WIDTH for line in lines))

    def test_only_the_active_mode_line_has_its_full_colour(self):
        for mode in ModeType:
            with self.subTest(mode=mode):
                colours = _trace_colours(portrait_text(mode))
                self.assertIn(mode_accent(mode), colours)
                for other in ModeType:
                    if other is not mode:
                        self.assertNotIn(mode_accent(other), colours)

    def test_inactive_lines_are_dimmed_toward_the_background(self):
        text = portrait_text(ModeType.RED, background="#000000")
        blue = Color.parse(mode_accent(ModeType.BLUE)).get_truecolor()
        dimmed = {
            Color.parse(colour).get_truecolor() for colour in _trace_colours(text)
        }
        self.assertTrue(
            any(
                colour.blue < blue.blue and colour.blue > 0 and colour.red < 30
                for colour in dimmed
            )
        )

    def test_unrevealed_rows_are_blank(self):
        lines = portrait_text(ModeType.PURPLE, visible_rows=3).plain.split("\n")
        self.assertTrue(any(line.strip() for line in lines[:3]))
        self.assertTrue(all(not line.strip() for line in lines[3:]))


class BriefingTextTest(unittest.TestCase):
    def test_time_ago(self):
        cases = {
            "2026-12-01T11:59:30+00:00": "just now",
            "2026-12-01T11:15:00+00:00": "45m ago",
            "2026-12-01T09:00:00": "3h ago",
            "2026-11-30T09:00:00+00:00": "yesterday",
            "2026-11-26T12:00:00+00:00": "5d ago",
            "2026-09-01T12:00:00+00:00": "2026-09-01",
            "not a date": "",
        }
        for stamp, expected in cases.items():
            with self.subTest(stamp=stamp):
                self.assertEqual(time_ago(stamp, NOW), expected)

    def test_recent_and_picker_agree_across_a_utc_date_boundary(self) -> None:
        info = _create_mock_info(updated_at="2026-05-01T19:30:00-05:00")
        self.assertIn("2026-05-02", recent_label(info, NOW).plain)
        self.assertIn("2026-05-02 00:30:00", conversation_option(info).description)

    def test_briefing_shows_mode_provider_and_approvals(self):
        text = briefing_text(
            StatusState(
                mode=ModeType.BLUE,
                provider="anthropic",
                model="m-1",
                approval_mode="strict",
            )
        ).plain
        self.assertIn("BLUE", text)
        self.assertIn("anthropic · m-1", text)
        self.assertIn("strict", text)

    def test_briefing_without_a_provider_says_so(self):
        self.assertIn("not set up", briefing_text(StatusState()).plain)

    def test_briefing_lists_mcp_servers_only_when_configured(self):
        self.assertNotIn("mcp", briefing_text(StatusState()).plain)
        status = StatusState(
            summary=EngagementSummary(services=(("mcp", "1/1 connected · 25 tools"),))
        )
        last_line = briefing_text(status).plain.split("\n")[-1]
        self.assertEqual(last_line, "mcp        1/1 connected · 25 tools")

    def test_recent_label_truncates_long_requests_and_colours_the_mode(self):
        label = recent_label(_create_mock_info(summary="word " * 30, mode="red"), NOW)
        self.assertIn("…", label.plain)
        self.assertIn("red", label.plain)
        self.assertIn("3h ago", label.plain)
        self.assertIn(
            mode_accent(ModeType.RED),
            {str(span.style) for span in label.spans},
        )

    def test_recent_label_pads_and_truncates_by_terminal_cells(self) -> None:
        ordinary = recent_label(_create_mock_info(), NOW)
        wide = recent_label(_create_mock_info(summary="週報" * 12), NOW)
        self.assertEqual(wide.cell_len, ordinary.cell_len)
        self.assertIn("…", wide.plain)
        for title in ("週" * 15, "e\u0301" * 25):
            with self.subTest(title=title):
                label = recent_label(_create_mock_info(summary=title), NOW)
                self.assertEqual(label.cell_len, ordinary.cell_len)
                self.assertTrue(label.plain.startswith(title))

    def test_recent_label_tolerates_an_unknown_mode(self):
        label = recent_label(_create_mock_info(summary="", mode="agent"), NOW)
        self.assertIn("(no messages)", label.plain)
        self.assertIn("agent", label.plain)


class HomeLayoutTest(unittest.TestCase):
    def _classes(self, size: tuple[int, int]) -> tuple[bool, bool, bool]:
        seen: dict[str, bool] = {}

        async def body(app, pilot):
            home = app.query_one(HomeView)
            seen["portrait"] = app.query_one("#home-portrait", Portrait).display
            seen["no_portrait"] = home.has_class("-no-portrait")
            seen["short"] = home.has_class("-short")

        _run_app(body, size=size)
        return seen["portrait"], seen["no_portrait"], seen["short"]

    def test_wide_terminals_show_the_portrait_beside_the_briefing(self):
        self.assertEqual(self._classes((140, 40)), (True, False, False))

    def test_narrow_terminals_drop_the_portrait(self):
        self.assertEqual(self._classes((90, 40)), (False, True, False))

    def test_short_terminals_also_trim_the_briefing(self):
        self.assertEqual(self._classes((90, 20)), (False, True, True))

    def test_wide_recent_titles_fit_five_rows_beside_the_portrait(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            recent = app.query_one(HomeView).recent
            recent.show([_create_mock_info(str(i), "週報" * 12) for i in range(5)])
            await pilot.pause()
            options = recent.options
            self.assertEqual(options.virtual_size.height, 5)
            for row in range(5):
                self.assertIn("purple", options.render_line(row).text)

        _run_app(body, size=(100, 30))

    def test_the_prompt_stays_on_screen_when_small(self):
        async def body(app, pilot):
            prompt = app.active_prompt.input
            self.assertTrue(prompt.region.height > 0)
            self.assertLessEqual(prompt.region.bottom, app.size.height)

        _run_app(body, size=(60, 16))

    async def _assert_visible(
        self, pilot: Any, home: HomeView, target: Widget, *, with_recent: bool = False
    ) -> None:
        # Textual lays out the recent list and paints the scroll in separate frames.
        for _ in range(10):
            await pilot.pause()
            if with_recent and not (
                home.recent.options.region.height and home.scroll_y
            ):
                continue
            if target.region.height and target.region in home.region:
                return
        self.fail(f"{target.region} in {home.region}, scroll offset {home.scroll_y}")

    def test_slash_suggestions_keep_the_input_visible_with_recent_conversations(
        self,
    ) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            home = app.query_one(HomeView)
            home.recent.show([_create_mock_info(f"e{i}") for i in range(5)])
            await pilot.pause()
            await pilot.press("/")
            await self._assert_visible(pilot, home, home.prompt, with_recent=True)
            self.assertTrue(home.prompt.suggestions_visible)
            await pilot.resize_terminal(80, 10)
            await self._assert_visible(pilot, home, home.prompt)
            await pilot.resize_terminal(80, 8)
            await self._assert_visible(pilot, home, home.prompt.input)
            await pilot.press("down", "tab")
            await self._assert_visible(pilot, home, home.prompt.input)
            self.assertFalse(home.prompt.suggestions_visible)

        _run_app(body, size=(80, 24))

    def test_multiline_draft_stays_visible_when_recent_conversations_arrive(
        self,
    ) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            home = app.query_one(HomeView)
            draft = "\n".join(f"line {i}" for i in range(10))
            home.prompt.text = draft
            await pilot.pause()
            home.recent.show([_create_mock_info(f"e{i}") for i in range(5)])
            await self._assert_visible(pilot, home, home.prompt.input, with_recent=True)
            await pilot.press("down")
            self.assertIs(app.focused, home.recent.options)
            await pilot.resize_terminal(80, 18)
            await self._assert_visible(pilot, home, home.prompt.input)
            self.assertIs(app.focused, home.prompt.input)
            await pilot.press("x")
            self.assertEqual(home.prompt.text, draft + "x")

        _run_app(body, size=(80, 24))

    def test_short_terminals_keep_the_briefing_to_three_lines(self):
        heights: dict[tuple[int, int], int] = {}
        summary = EngagementSummary(services=(("mcp", "1/1 connected · 2 tools"),))
        for size in ((140, 40), (90, 20)):

            async def body(app, pilot, size=size):
                app.status = app.status.with_changes(summary=summary)
                await pilot.pause()
                heights[size] = app.query_one(Briefing).region.height

            _run_app(body, size=size)
        self.assertEqual(heights, {(140, 40): 4, (90, 20): 3})

    def test_tiny_terminals_drop_the_logo_too(self):
        for size in ((80, 10), (40, 12)):
            with self.subTest(size=size):

                async def body(app, pilot):
                    home = app.query_one(HomeView)
                    self.assertTrue(home.has_class("-tiny"))
                    self.assertFalse(home.query_one(".home-logo").display)
                    prompt = app.active_prompt.input
                    self.assertTrue(prompt.region.height > 0)
                    self.assertLessEqual(prompt.region.bottom, app.size.height)

                _run_app(body, size=size)

    def test_a_stalled_event_loop_does_not_stop_the_reveal(self):
        async def body(app, pilot):
            portrait = app.query_one("#home-portrait", Portrait)
            portrait.reveal()
            await pilot.pause(0.07)
            # Startup shares the loop; a blocking step skips timer ticks.
            time.sleep(0.25)
            await pilot.pause(1.0)
            self.assertFalse(portrait.revealing)

        _run_app(body)

    def test_mode_changes_redraw_the_portrait(self):
        async def body(app, pilot):
            portrait = app.query_one("#home-portrait", Portrait)
            self.assertIs(portrait.drawn_mode, ModeType.PURPLE)
            app.status = app.status.with_changes(mode=ModeType.RED)
            await pilot.pause()
            self.assertIs(portrait.drawn_mode, ModeType.RED)

        _run_app(body)


class SplashTest(unittest.TestCase):
    def setUp(self) -> None:
        # A loaded runner can spend the entire splash interval reaching the test.
        # Only freeze the splash clock, leaving Textual's timer loop running.
        self.clock = self.enterContext(
            patch("kerkov.tui.views.home.monotonic", return_value=100.0)
        )

    async def _wait_for_close(self, home: HomeView, pilot: Any) -> None:
        async with asyncio.timeout(5):
            while home.splash_visible:
                await pilot.pause()

    def test_late_poll_closes_a_ready_splash_by_elapsed_time(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            home = app.query_one(HomeView)
            self.clock.return_value += SPLASH_MIN_SECONDS - 0.01
            app.query_one(Splash)._tick()
            await pilot.pause()
            self.assertTrue(home.splash_visible)
            self.clock.return_value += 0.02
            app.query_one(Splash)._tick()
            await pilot.pause()
            self.assertFalse(home.splash_visible)

        with patch.object(Splash, "set_interval"):
            _run_app(body, splash=True)

    def test_without_a_host_it_closes_by_itself(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            home = app.query_one(HomeView)
            self.assertTrue(home.splash_visible)
            self.clock.return_value += SPLASH_MIN_SECONDS + 0.01
            await self._wait_for_close(home, pilot)
            self.assertIs(app.focused, app.active_prompt.input)

        _run_app(body, splash=True)

    def test_typing_skips_it_and_keeps_the_text(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            self.assertTrue(app.query_one(HomeView).splash_visible)
            await pilot.press(*"scan")
            await pilot.pause()
            self.assertFalse(app.query_one(HomeView).splash_visible)
            self.assertEqual(app.active_prompt.text, "scan")

        _run_app(body, splash=True)

    def test_escape_skips_it(self) -> None:
        async def body(app: KerkovTui, pilot: Any) -> None:
            self.assertTrue(app.query_one(HomeView).splash_visible)
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.query_one(HomeView).splash_visible)

        _run_app(body, splash=True)

    def test_a_resume_behind_it_closes_it_and_focuses_the_session(self):
        async def body(app, pilot):
            home = app.query_one(HomeView)
            app.show_view("session")
            await pilot.pause()
            self.assertFalse(home.splash_visible)
            self.assertIs(app.focused, app.session_view.prompt.input)
            await pilot.press(*"abc")
            self.assertEqual(app.session_view.prompt.text, "abc")
            self.assertEqual(home.prompt.text, "")

        _run_app(body, splash=True)

    def test_closing_while_another_view_shows_leaves_focus_there(self):
        async def body(app, pilot):
            app.query_one("#views", ContentSwitcher).current = "session"
            app.query_one(HomeView).dismiss_splash()
            await pilot.pause()
            self.assertIs(app.focused, app.session_view.prompt.input)

        _run_app(body, splash=True)

    def test_launch_notice_waits_for_it_to_close(self):
        async def body(app, pilot):
            self.assertEqual(len(app._notifications), 0)
            app.query_one(HomeView).dismiss_splash()
            await pilot.pause()
            self.assertEqual(len(app._notifications), 1)

        _run_app(body, splash=True, show_launch_notice=True)

    def test_it_stays_while_startup_runs_and_shows_the_phase(self) -> None:
        started = asyncio.Event()
        gate = asyncio.Event()
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            host = _create_mock_host(Path(tmp), [])

            async def slow_start_mcp() -> None:
                started.set()
                await gate.wait()

            host.start_mcp = slow_start_mcp

            async def scenario() -> None:
                app = KerkovTui(
                    host=host,
                    save_setting=MagicMock(),
                    show_launch_notice=False,
                    splash=True,
                )
                async with app.run_test(size=(140, 40)) as pilot:
                    await asyncio.wait_for(started.wait(), timeout=5)
                    self.clock.return_value += SPLASH_MIN_SECONDS + 1
                    home = app.query_one(HomeView)
                    app.query_one(Splash)._tick()
                    await pilot.pause()
                    self.assertTrue(home.splash_visible)
                    phase = str(
                        app.query_one(Splash).query_one(".splash-phase").render()
                    )
                    self.assertIn("starting MCP servers", phase)
                    gate.set()
                    await _wait_idle(app, pilot)
                    await self._wait_for_close(home, pilot)

            asyncio.run(scenario())

    def test_startup_resume_keeps_typing_in_the_session(self) -> None:
        started = asyncio.Event()
        gate = asyncio.Event()
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            store = EngagementStore()
            engagement_id = store.start_engagement(
                mode="purple", model="m", verbosity="standard", approval_mode="normal"
            )
            store.append_message(Message(role="user", content="earlier"))
            host = _create_mock_host(Path(tmp), [])
            host.startup_engagement_id = engagement_id

            async def slow_start_mcp() -> None:
                started.set()
                await gate.wait()

            host.start_mcp = slow_start_mcp

            async def scenario() -> None:
                app = KerkovTui(
                    host=host,
                    save_setting=MagicMock(),
                    show_launch_notice=False,
                    splash=True,
                )
                async with app.run_test(size=(140, 40)) as pilot:
                    await asyncio.wait_for(started.wait(), timeout=5)
                    self.assertEqual(app.current_view, "session")
                    gate.set()
                    await _wait_idle(app, pilot)
                    self.assertFalse(app.query_one(HomeView).splash_visible)
                    await pilot.press(*"next")
                    self.assertEqual(app.session_view.prompt.text, "next")
                    self.assertEqual(app.query_one(HomeView).prompt.text, "")

            asyncio.run(scenario())


class RecentEngagementsTest(unittest.TestCase):
    def _record(self, summary: str, mode: str = "red") -> str:
        store = EngagementStore()
        engagement_id = store.start_engagement(
            mode=mode, model="m", verbosity="standard", approval_mode="normal"
        )
        store.append_message(Message(role="user", content=summary))
        store.append_message(Message(role="assistant", content="on it"))
        return engagement_id

    def _run(
        self,
        body: Callable[[KerkovTui, Any, Any], Coroutine[Any, Any, None]],
        record: Optional[Callable[[], None]] = None,
    ) -> None:
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            if record is not None:
                record()
            host = _create_mock_host(Path(tmp), [])

            async def scenario() -> None:
                app = KerkovTui(
                    host=host, save_setting=MagicMock(), show_launch_notice=False
                )
                async with app.run_test(size=(140, 40)) as pilot:
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    await body(app, host, pilot)

            asyncio.run(scenario())

    def test_superseded_home_refresh_never_starts_a_read(self) -> None:
        async def body(app: KerkovTui, host: Any, pilot: Any) -> None:
            home = app.query_one(HomeView)
            with patch.object(home, "_load_recent") as load:
                home.load_recent()
                home.load_recent()
                await pilot.pause()
                load.assert_called_once_with(host)
                load.assert_awaited_once_with(host)

        self._run(body)

    def test_lists_saved_conversations_and_down_then_enter_resumes_one(self):
        ids: list[str] = []

        def record() -> None:
            ids.append(self._record("HTB Forest: get domain admin"))

        async def body(app, host, pilot):
            recent = app.query_one(HomeView).recent
            self.assertTrue(recent.display)
            self.assertEqual(recent.options.option_count, 1)
            self.assertIn(
                "HTB Forest", str(recent.options.get_option_at_index(0).prompt)
            )
            await pilot.press("down")
            self.assertIsInstance(app.focused, RecentList)
            await pilot.press("enter")
            await _wait_idle(app, pilot)
            self.assertEqual(host.engagement_store.engagement_id, ids[0])
            self.assertEqual(app.current_view, "session")

        self._run(body, record)

    def test_up_from_the_top_returns_to_the_prompt(self):
        async def body(app, host, pilot):
            await pilot.press("down")
            self.assertIsInstance(app.focused, RecentList)
            await pilot.press("up")
            self.assertIs(app.focused, app.active_prompt.input)

        self._run(body, lambda: self._record("one"))

    def test_hidden_when_there_is_nothing_to_resume(self):
        async def body(app, host, pilot):
            recent = app.query_one(HomeView).recent
            self.assertFalse(recent.display)
            await pilot.press("down")
            self.assertIs(app.focused, app.active_prompt.input)

        self._run(body)


if __name__ == "__main__":
    unittest.main()
