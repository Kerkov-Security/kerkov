"""Start the experimental TUI from the `kerkov` entry point."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from kerkov.core.config_manager import ConfigManager, get_config, load_user_setting
from kerkov.core.session.modes import ModeType
from kerkov.tui.keymap import KEYBINDINGS_SETTING
from kerkov.tui.status import StatusState


@dataclass(frozen=True)
class TuiLaunchOptions:
    mode: ModeType = ModeType.PURPLE
    approval_mode: Optional[str] = None
    verbosity: Optional[str] = None


def startup_status(config: ConfigManager, options: TuiLaunchOptions) -> StatusState:
    """What the status lines show before a provider has been initialized."""
    provider = config.llm_provider or None
    model = getattr(config, f"default_{provider}_model", None) if provider else None
    return StatusState(
        mode=options.mode,
        approval_mode=options.approval_mode or config.approval_mode or "normal",
        provider=provider,
        model=model if isinstance(model, str) and model else None,
    )


def run_tui(options: TuiLaunchOptions) -> int:
    """Run the app until it exits; returns the process exit code."""
    from kerkov.tui.app import SIDEBAR_SETTING, KerkovTui

    config = get_config()
    app = KerkovTui(
        startup_status(config, options),
        key_overrides=load_user_setting(KEYBINDINGS_SETTING),
        sidebar_preference=load_user_setting(SIDEBAR_SETTING),
    )
    result = app.run(mouse=config.tui_mouse)
    return result or 0
