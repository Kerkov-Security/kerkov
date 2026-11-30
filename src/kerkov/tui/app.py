"""KerkovTui: the full-screen terminal interface (experimental)."""

from __future__ import annotations

from functools import partial
from typing import Awaitable, Callable, Iterable, Optional

from textual.app import App, ComposeResult, SystemCommand
from textual.binding import BindingsMap
from textual.reactive import reactive
from textual.screen import Screen
from textual.widgets import ContentSwitcher

from kerkov.core.config_manager import save_user_setting
from kerkov.core.logging.logger_factory import get_logger
from kerkov.tui.dialogs.help import HelpDialog, help_table
from kerkov.tui.dialogs.leader import LeaderDialog
from kerkov.tui.dialogs.stack import DialogStack
from kerkov.tui.features import register_builtin_features
from kerkov.tui.keymap import (
    DEFAULT_LEADER_KEY,
    LEADER_COMMAND_ID,
    CommandRegistry,
    LeaderMap,
    builtin_commands,
    parse_key_overrides,
)
from kerkov.tui.slots import SlotRegistry
from kerkov.tui.status import StatusState
from kerkov.tui.themes import DEFAULT_THEME, KERKOV_THEMES, mode_accent
from kerkov.tui.views.home import HomeView
from kerkov.tui.views.session import SessionView
from kerkov.tui.widgets.prompt import PromptBox
from kerkov.tui.widgets.sidebar import sidebar_visible

logger = get_logger("KerkovTui")

SIDEBAR_SETTING = "TUI_SIDEBAR"
SIDEBAR_PREFERENCES = ("auto", "show", "hide")
LAUNCH_NOTICE = (
    "The terminal interface is experimental. "
    "Start with --interface cli to use the classic CLI."
)

SubmitHandler = Callable[[str], Awaitable[None]]
SettingSaver = Callable[[str, str], object]


class KerkovTui(App[int]):
    """Views, overlays and global bindings; the conversation plugs in later."""

    TITLE = "Kerkov"

    CSS = """
    Screen {
        background: $background;
    }
    #views {
        height: 1fr;
    }
    """

    status: reactive[StatusState] = reactive(StatusState)

    def __init__(
        self,
        status: Optional[StatusState] = None,
        *,
        commands: Optional[CommandRegistry] = None,
        slots: Optional[SlotRegistry] = None,
        key_overrides: Optional[str] = None,
        sidebar_preference: Optional[str] = None,
        save_setting: SettingSaver = save_user_setting,
        submit_handler: Optional[SubmitHandler] = None,
        show_launch_notice: bool = True,
    ) -> None:
        self.commands = commands or CommandRegistry(builtin_commands())
        self.slots = slots or SlotRegistry()
        if commands is None and slots is None:
            register_builtin_features(self.slots, self.commands)
        super().__init__()
        # Registry commands are added per instance so features can contribute
        # commands; Textual's keymap then applies user overrides by binding id.
        self._bindings = BindingsMap.merge(
            [self._bindings, BindingsMap(self.commands.bindings())]
        )
        overrides = parse_key_overrides(key_overrides, self.commands)
        self._key_override_errors = overrides.errors
        self._direct_keys = dict(overrides.direct)
        if overrides.direct:
            self.set_keymap(overrides.direct)
        self.leader_key = overrides.direct.get(LEADER_COMMAND_ID, DEFAULT_LEADER_KEY)
        self.leader_map = LeaderMap(self.commands, overrides.leader)
        self.dialogs = DialogStack(self)
        for theme in KERKOV_THEMES:
            self.register_theme(theme)
        self.theme = DEFAULT_THEME
        self.set_reactive(KerkovTui.status, status or StatusState())
        self.sidebar_preference = (
            sidebar_preference if sidebar_preference in SIDEBAR_PREFERENCES else "auto"
        )
        self._save_setting = save_setting
        self._submit_handler = submit_handler
        self._show_launch_notice = show_launch_notice

    # Layout ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        with ContentSwitcher(initial="home", id="views"):
            yield HomeView(id="home")
            yield SessionView(id="session")

    def on_mount(self) -> None:
        if self._show_launch_notice:
            self.notify(LAUNCH_NOTICE, title="Experimental", timeout=8)
        for error in self._key_override_errors:
            self.notify(error, title="Key bindings", severity="warning", timeout=10)
        self._apply_sidebar()
        self.active_prompt.focus_input()

    def on_resize(self) -> None:
        self._apply_sidebar()

    def get_css_variables(self) -> dict[str, str]:
        return {
            **super().get_css_variables(),
            "mode-accent": mode_accent(self.status.mode),
        }

    def watch_status(self, old: StatusState, new: StatusState) -> None:
        if old.mode != new.mode:
            self.refresh_css()

    @property
    def current_view(self) -> str:
        return self.query_one("#views", ContentSwitcher).current or "home"

    @property
    def session_view(self) -> SessionView:
        return self.query_one(SessionView)

    @property
    def active_prompt(self) -> PromptBox:
        if self.current_view == "home":
            return self.query_one(HomeView).prompt
        return self.session_view.prompt

    def show_view(self, name: str) -> None:
        """Switch between `home` and `session`, keeping unsent prompt text."""
        if name == self.current_view:
            return
        pending = self.active_prompt.text
        self.query_one("#views", ContentSwitcher).current = name
        self.active_prompt.text = pending
        self.active_prompt.focus_input()
        self._apply_sidebar()

    def _apply_sidebar(self) -> None:
        if not self.is_mounted:
            return
        visible = sidebar_visible(self.sidebar_preference, self.size.width)
        self.session_view.show_sidebar(visible)

    # Prompt ---------------------------------------------------------------

    async def on_prompt_box_submitted(self, event: PromptBox.Submitted) -> None:
        self.show_view("session")
        if self._submit_handler is None:
            self.notify(
                "Conversations are not available in this build of the "
                "experimental interface yet.",
                severity="warning",
            )
            return
        await self._submit_handler(event.text)

    # Commands -------------------------------------------------------------

    def get_system_commands(self, screen: Screen) -> Iterable[SystemCommand]:
        for command in self.commands.palette_commands(self):
            yield SystemCommand(
                command.title,
                command.help or command.group,
                partial(self.run_action, command.action),
            )

    def action_leader(self) -> None:
        if isinstance(self.screen, LeaderDialog):
            # A second chord closes the first rather than stacking another.
            self.screen.action_cancel()
            return
        self.run_worker(self._leader(), group="leader", exclusive=True)

    async def _leader(self) -> None:
        command_id = await self.dialogs.open(
            LeaderDialog(self.leader_map, self.leader_key)
        )
        command = self.commands.get(command_id) if command_id else None
        if command is not None and command.is_enabled(self):
            await self.run_action(command.action)

    def action_show_help(self) -> None:
        table = help_table(
            self.commands, self.leader_map, self.leader_key, self._direct_keys
        )
        self.push_screen(HelpDialog(table))

    def action_toggle_sidebar(self) -> None:
        visible = sidebar_visible(self.sidebar_preference, self.size.width)
        self.sidebar_preference = "hide" if visible else "show"
        self._apply_sidebar()
        try:
            self._save_setting(SIDEBAR_SETTING, self.sidebar_preference)
        except (OSError, ValueError) as exc:
            logger.warning(f"Could not save the sidebar preference: {exc}")

    async def action_clear_or_quit(self) -> None:
        if self.dismiss_top_screen():
            return
        prompt = self.active_prompt
        if prompt.text:
            prompt.clear()
            return
        await self.action_quit()

    def dismiss_top_screen(self) -> bool:
        """Close a dialog or the palette, if one is open; True when one was."""
        dialog = self.dialogs.top
        if dialog is not None:
            dialog.action_cancel()
            return True
        if len(self.screen_stack) > 1:
            self.pop_screen()
            return True
        return False

    async def action_quit(self) -> None:
        self.exit(0)
