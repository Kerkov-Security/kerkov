"""Start the experimental TUI from the `kerkov` entry point."""

from __future__ import annotations

import asyncio
import gc
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from rich.console import Console
from rich.text import Text

from kerkov.core.config_manager import get_config, load_user_setting
from kerkov.core.session.modes import ModeType
from kerkov.tui.keymap import KEYBINDINGS_SETTING

if TYPE_CHECKING:
    from kerkov.tui.runtime.host import TuiHost


@dataclass(frozen=True)
class TuiLaunchOptions:
    mode: ModeType = ModeType.PURPLE
    approval_mode: Optional[str] = None
    verbosity: Optional[str] = None
    resume: Optional[str] = None
    continue_latest: bool = False


def build_host(options: TuiLaunchOptions) -> "TuiHost":
    """The session host, with the startup overrides the CLI would apply."""
    from kerkov.core.session.approval_mode_manager import ApprovalMode
    from kerkov.core.session.verbosity_manager import Verbosity
    from kerkov.tui.runtime.host import TuiHost

    host = TuiHost(mode=options.mode)
    if options.verbosity:
        host.verbosity_manager.set(Verbosity(options.verbosity))
    if options.approval_mode:
        host.approval_mode_manager.set(ApprovalMode(options.approval_mode))
    if options.continue_latest:
        host.startup_engagement_id = host.engagement_store.get_latest_engagement_id()
        if host.startup_engagement_id is None:
            host.console.print("[yellow]No previous engagements found.[/yellow]")
    elif options.resume:
        host.startup_engagement_id = options.resume
    return host


def _exempt_startup_objects_from_gc() -> None:
    """Shorten full collections, which freeze the interface while they run.

    Imported modules live until exit, so scanning them again never frees anything.
    """
    gc.collect()
    gc.freeze()


def run_tui(options: TuiLaunchOptions, console: Optional[Console] = None) -> int:
    """Run the app until it exits; returns the process exit code."""
    from kerkov.core.process.supervisor import get_process_supervisor
    from kerkov.tui.app import SIDEBAR_SETTING, KerkovTui
    from kerkov.tui.themes import THEME_SETTING

    console = console or Console()
    try:
        host = build_host(options)
    except ValueError as exc:
        console.print(f"[bold red]Error:[/bold red] {exc}")
        return 1
    config = get_config()
    app = KerkovTui(
        key_overrides=load_user_setting(KEYBINDINGS_SETTING),
        sidebar_preference=load_user_setting(SIDEBAR_SETTING),
        theme=load_user_setting(THEME_SETTING),
        splash=True,
        host=host,
    )
    _exempt_startup_objects_from_gc()
    try:
        result = app.run(mouse=config.tui_mouse)
    finally:
        # Quitting stops processes on the app's loop (`TuiHost.shutdown`); this
        # catches an exit that skipped it, including the delayed force-kill.
        try:
            asyncio.run(get_process_supervisor().shutdown())
        finally:
            # The sidebar can read the ledger until the app loop has ended.
            host.close_knowledge_base()
    for notice in host.exit_notices():
        console.print(notice)
    console.print(Text(host.get_resume_command_message(), style="dim"), soft_wrap=True)
    return result or 0
