"""Home: the portrait beside a briefing, the prompt, and the loading screen."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from time import monotonic
from typing import TYPE_CHECKING, Callable, Optional

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Center, Horizontal, Vertical
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.session.modes import ModeType
from kerkov.tui.keymap import key_hint
from kerkov.tui.runtime.store import StoreEvent
from kerkov.tui.slots import HOME_FOOTER, Slot
from kerkov.tui.status import StatusState
from kerkov.tui.themes import mode_accent
from kerkov.tui.widgets.portrait import PORTRAIT_HEIGHT, PORTRAIT_WIDTH, Portrait
from kerkov.tui.widgets.prompt import APPROVAL_CHIP_STYLES, PromptBox
from kerkov.tui.workers import deferred

if TYPE_CHECKING:
    from kerkov.core.engagement.engagement_store import EngagementInfo

logger = get_logger("TuiHome")

LOGO = r"""
 _  __         _
| |/ /___ _ __| | _______   __
| ' // _ \ '__| |/ / _ \ \ / /
| . \  __/ |  |   < (_) \ V /
|_|\_\___|_|  |_|\_\___/ \_/
""".strip("\n")

WORDMARK = "K E R K O V"
TAGLINE = "AI for penetration testing, security research and CTFs"
RECENT_LIMIT = 5
RECENT_TITLE_WIDTH = 30

# Below these sizes the portrait gives way to the briefing, then the briefing
# trims to what the prompt needs; the prompt itself is always shown.
PORTRAIT_MIN_WIDTH = 100
PORTRAIT_MIN_HEIGHT = 30
SHORT_HEIGHT = 22
# Smaller still, the logo goes too, leaving room for startup notices.
TINY_HEIGHT = 18
TINY_WIDTH = 50
SPLASH_PORTRAIT_MIN_HEIGHT = 24

SPLASH_MIN_SECONDS = 0.9
SPLASH_POLL_SECONDS = 0.1
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def time_ago(iso_timestamp: str, now: Optional[datetime] = None) -> str:
    """A short relative time for an ISO 8601 UTC timestamp."""
    try:
        then = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    seconds = ((now or datetime.now(timezone.utc)) - then).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    if seconds < 2 * 86400:
        return "yesterday"
    if seconds < 30 * 86400:
        return f"{int(seconds // 86400)}d ago"
    return then.strftime("%Y-%m-%d")


def briefing_text(status: StatusState, *, cycle_key: str = "shift+tab") -> Text:
    """Mode, provider, approvals and any MCP servers, one labelled line each."""
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append("mode       ", style="dim")
    text.append("● ", style=mode_accent(status.mode))
    text.append(status.mode_label, style="bold")
    text.append("   /mode to switch\n", style="dim")
    text.append("provider   ", style="dim")
    provider = status.provider or "not set up"
    text.append(
        f"{provider} · {status.model_with_effort}" if status.model else provider
    )
    text.append("\napprovals  ", style="dim")
    text.append(
        status.approval_mode,
        style=APPROVAL_CHIP_STYLES.get(status.approval_mode, ""),
    )
    if cycle_key:
        text.append(f"   {cycle_key} to cycle", style="dim")
    mcp = dict(status.summary.services).get("mcp")
    if mcp is not None:
        text.append("\nmcp        ", style="dim")
        text.append(mcp)
    return text


def recent_label(info: "EngagementInfo", now: Optional[datetime] = None) -> Text:
    """One recent engagement: its first request, mode and age."""
    title = " ".join(info.summary.split()) or "(no messages)"
    label = Text(title, no_wrap=True, overflow="ellipsis")
    label.truncate(RECENT_TITLE_WIDTH, pad=True)
    label.append("  ")
    try:
        mode = ModeType[info.mode.upper()]
        label.append(f"{mode.name.lower():<7}", style=mode_accent(mode))
    except KeyError:
        label.append(f"{info.mode[:7]:<7}", style="dim")
    label.append(f"{time_ago(info.updated_at_utc, now):>11}", style="dim")
    return label


class Briefing(Static):
    DEFAULT_CSS = """
    Briefing {
        height: auto;
        margin-top: 1;
    }
    """

    def on_mount(self) -> None:
        self.watch(self.app, "status", self._show, init=True)

    def _show(self, status: StatusState) -> None:
        self.update(
            briefing_text(status, cycle_key=key_hint(self.app, "approval.cycle"))
        )


class RecentList(OptionList):
    """Saved conversations; enter resumes one, up from the top returns."""

    BINDINGS = [
        Binding("up", "up_or_leave", show=False),
        Binding("escape", "leave", show=False),
    ]

    DEFAULT_CSS = """
    RecentList {
        height: auto;
        max-height: 5;
        border: none;
        padding: 0;
        background: transparent;
    }
    RecentList:focus {
        border: none;
        background-tint: transparent;
    }
    """

    def on_focus(self) -> None:
        if self.option_count:
            self.highlighted = 0

    def on_blur(self) -> None:
        self.highlighted = None

    def action_up_or_leave(self) -> None:
        if not self.highlighted:
            self.action_leave()
        else:
            self.action_cursor_up()

    def action_leave(self) -> None:
        home = next((a for a in self.ancestors if isinstance(a, HomeView)), None)
        if home is not None:
            home.prompt.focus_input()


class RecentEngagements(Vertical):
    DEFAULT_CSS = """
    RecentEngagements {
        height: auto;
        margin-top: 1;
        display: none;
    }
    RecentEngagements.-loaded {
        display: block;
    }
    RecentEngagements .recent-title {
        color: $text-muted;
        height: 1;
    }
    """

    def compose(self) -> ComposeResult:
        title = Text("recent engagements", style="bold")
        title.append("   ↓ to pick, enter to resume", style="dim")
        yield Static(title, classes="recent-title")
        yield RecentList()

    @property
    def options(self) -> RecentList:
        return self.query_one(RecentList)

    def show(self, engagements: list["EngagementInfo"]) -> None:
        now = datetime.now(timezone.utc)
        options = self.options
        options.clear_options()
        options.add_options(
            [Option(recent_label(info, now), id=info.id) for info in engagements]
        )
        options.highlighted = None
        self.set_class(bool(engagements), "-loaded")


class Splash(Vertical):
    """Covers home while Kerkov starts; typing, esc or a click skips it."""

    DEFAULT_CSS = """
    Splash {
        layer: splash;
        dock: top;
        width: 100%;
        height: 100%;
        align: center middle;
        background: $background;
    }
    Splash .splash-wordmark {
        color: $mode-accent;
        text-style: bold;
        width: auto;
        margin-top: 1;
    }
    Splash .splash-tagline, Splash .splash-phase {
        color: $text-muted;
        width: auto;
    }
    Splash .splash-phase {
        margin-top: 1;
    }
    """

    def __init__(self, on_done: Callable[[], None], **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._on_done = on_done
        self._ticks = 0
        self._done = False

    def compose(self) -> ComposeResult:
        with Center():
            yield Portrait(id="splash-portrait")
        with Center():
            yield Static(WORDMARK, classes="splash-wordmark", markup=False)
        with Center():
            yield Static(TAGLINE, classes="splash-tagline", markup=False)
        with Center():
            yield Static("", classes="splash-phase", markup=False)

    def on_mount(self) -> None:
        self._started_at = monotonic()
        portrait = self.query_one(Portrait)
        portrait.display = self.app.size.height >= SPLASH_PORTRAIT_MIN_HEIGHT
        portrait.reveal()
        self._tick()
        self.set_interval(SPLASH_POLL_SECONDS, self._tick)

    def _tick(self) -> None:
        if self._done:
            return
        self._ticks += 1
        starting = getattr(self.app, "starting", False)
        elapsed = monotonic() - self._started_at
        if not starting and elapsed >= SPLASH_MIN_SECONDS:
            self.finish()
            return
        host = getattr(self.app, "host", None)
        if starting:
            spinner = SPINNER[self._ticks % len(SPINNER)]
            line = f"{spinner} {getattr(host, 'startup_phase', 'starting')}…"
        else:
            line = "ready"
        self.query_one(".splash-phase", Static).update(line)

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.finish()

    def finish(self) -> None:
        if self._done:
            return
        self._done = True
        self.remove()
        self._on_done()


class HomeView(Vertical):
    BINDINGS = [Binding("down", "pick_recent", show=False)]

    DEFAULT_CSS = f"""
    HomeView {{
        align: center middle;
        height: 1fr;
        overflow-y: auto;
        layers: base splash;
    }}
    HomeView #home-column {{
        width: {PORTRAIT_WIDTH + 4 + 60};
        max-width: 100%;
        height: auto;
    }}
    HomeView #home-hero {{
        height: auto;
        margin-bottom: 1;
    }}
    HomeView #home-portrait {{
        margin-right: 4;
    }}
    HomeView #home-info {{
        width: 1fr;
        height: auto;
        min-height: {PORTRAIT_HEIGHT};
    }}
    HomeView .home-logo {{
        color: $mode-accent;
        text-style: bold;
        width: auto;
    }}
    HomeView .home-tagline {{
        color: $text-muted;
    }}
    HomeView Slot {{
        margin-top: 1;
    }}
    HomeView #home-prompt .prompt-meta {{
        display: none;
    }}
    HomeView.-no-portrait #home-column {{
        width: 76;
    }}
    HomeView.-no-portrait #home-portrait {{
        display: none;
    }}
    HomeView.-no-portrait #home-info {{
        min-height: 0;
    }}
    HomeView.-short .home-tagline, HomeView.-short RecentEngagements {{
        display: none;
    }}
    HomeView.-tiny .home-logo, HomeView.-tiny .home-tagline {{
        display: none;
    }}
    HomeView.-tiny Briefing {{
        margin-top: 0;
    }}
    HomeView.-short Briefing {{
        height: 3;
    }}
    """

    def __init__(self, *, splash: bool = False, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._splash = splash
        self._unsubscribe: Optional[Callable[[], None]] = None

    def compose(self) -> ComposeResult:
        with Vertical(id="home-column"):
            with Horizontal(id="home-hero"):
                yield Portrait(id="home-portrait")
                with Vertical(id="home-info"):
                    yield Static(LOGO, classes="home-logo", markup=False)
                    yield Static(TAGLINE, classes="home-tagline", markup=False)
                    yield Briefing()
                    yield RecentEngagements()
            yield PromptBox(id="home-prompt")
            yield Slot(HOME_FOOTER)
        if self._splash:
            yield Splash(self._splash_finished)

    def on_mount(self) -> None:
        self._fit(self.app.size)
        # Suggestions, wrapped input and recent conversations can grow the
        # column without resizing the terminal.
        self.watch(self, "virtual_size", self._schedule_prompt_scroll)
        store = getattr(self.app, "store", None)
        if store is not None:
            self._unsubscribe = store.subscribe(self._on_store_event)
        self.load_recent()

    def on_unmount(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()

    def on_resize(self, event: events.Resize) -> None:
        self._fit(self.app.size)
        self._schedule_prompt_scroll()

    def _schedule_prompt_scroll(self) -> None:
        # Measure after layout so a queued scroll can't use pre-resize coordinates.
        self.call_after_refresh(self._reveal_prompt)

    def _reveal_prompt(self) -> None:
        if self.max_scroll_y and self.prompt.has_focus_within:
            prompt = self.prompt
            target = prompt if prompt.size.height <= self.size.height else prompt.input
            self.scroll_to_widget(target, animate=False, immediate=True)

    def on_show(self) -> None:
        self.load_recent()

    def _fit(self, size: object) -> None:
        width = getattr(size, "width", 0)
        height = getattr(size, "height", 0)
        self.set_class(
            width < PORTRAIT_MIN_WIDTH or height < PORTRAIT_MIN_HEIGHT, "-no-portrait"
        )
        if height < SHORT_HEIGHT and self.recent.options.has_focus:
            self.prompt.focus_input()
        self.set_class(height < SHORT_HEIGHT, "-short")
        self.set_class(height < TINY_HEIGHT or width < TINY_WIDTH, "-tiny")

    @property
    def prompt(self) -> PromptBox:
        return self.query_one(PromptBox)

    @property
    def recent(self) -> RecentEngagements:
        return self.query_one(RecentEngagements)

    # Loading screen -------------------------------------------------------

    @property
    def splash_visible(self) -> bool:
        return bool(self.query(Splash))

    def dismiss_splash(self) -> bool:
        """Skip the loading screen; True if it was showing."""
        splash = next(iter(self.query(Splash)), None)
        if splash is None:
            return False
        splash.finish()
        return True

    def on_prompt_box_changed(self, event: PromptBox.Changed) -> None:
        if event.text:
            self.dismiss_splash()
        self._schedule_prompt_scroll()

    def _splash_finished(self) -> None:
        # A resume may already have left home; focus follows the active view.
        focus = getattr(self.app, "focus_input_area", None)
        if focus is not None:
            focus()
        else:
            self.prompt.focus_input()
        on_finished = getattr(self.app, "splash_finished", None)
        if on_finished is not None:
            on_finished()

    # Recent engagements ---------------------------------------------------

    def _on_store_event(self, event: StoreEvent) -> None:
        if event.name == "transcript.cleared":
            self.load_recent()

    def load_recent(self) -> None:
        host = getattr(self.app, "host", None)
        if host is None:
            return
        self.run_worker(
            deferred(self._load_recent, host), group="home-recent", exclusive=True
        )

    async def _load_recent(self, host: object) -> None:
        store = getattr(host, "engagement_store", None)
        if store is None:
            return
        try:
            engagements = await asyncio.to_thread(
                store.list_engagements, RECENT_LIMIT + 1, "conversation"
            )
        except Exception as exc:
            logger.warning(f"Could not list recent engagements: {exc}")
            return
        current = store.engagement_id
        shown = [info for info in engagements if info.id != current]
        self.recent.show(shown[:RECENT_LIMIT])

    def action_pick_recent(self) -> None:
        options = self.recent.options
        if not self.recent.has_class("-loaded") or not self.recent.display:
            return
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if not isinstance(event.option_list, RecentList):
            return
        event.stop()
        engagement_id = event.option.id
        if engagement_id is None:
            return
        resume = getattr(self.app, "resume_engagement", None)
        if resume is not None:
            resume(engagement_id)
