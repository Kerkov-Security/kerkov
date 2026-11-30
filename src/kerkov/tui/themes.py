"""Kerkov's Textual themes and the per-mode accent colours."""

from __future__ import annotations

from textual.theme import Theme

from kerkov.core.session.modes import ModeType

DEFAULT_THEME = "kerkov-dark"
THEME_SETTING = "TUI_THEME"
# Offered by the theme picker; Textual's own pair is a high-contrast fallback.
THEME_CHOICES = ("kerkov-dark", "kerkov-light", "textual-dark", "textual-light")

# One accent per security-team role, used for the prompt bar, the user-message
# bar and the mode chip, so the active mode reads at a glance.
MODE_ACCENTS: dict[ModeType, str] = {
    ModeType.RED: "#e5484d",
    ModeType.PURPLE: "#a875e6",
    ModeType.BLUE: "#4c8dff",
}

# Finding severities share one scale wherever the TUI shows them.
SEVERITY_COLOURS: dict[str, str] = {
    "critical": "#ff4d6d",
    "high": "#ff8a3d",
    "medium": "#f5c542",
    "low": "#5cc8ff",
    "info": "#8b949e",
}

KERKOV_THEMES: tuple[Theme, ...] = (
    Theme(
        name="kerkov-dark",
        primary="#a875e6",
        secondary="#4c8dff",
        accent="#f5c542",
        warning="#f5c542",
        error="#ff5c6c",
        success="#3ccf91",
        foreground="#e3e3e8",
        background="#0f1014",
        surface="#17181d",
        panel="#1f2027",
        dark=True,
    ),
    Theme(
        name="kerkov-light",
        primary="#7a3fc2",
        secondary="#2b5fd9",
        accent="#b8860b",
        warning="#b8860b",
        error="#c62f3e",
        success="#16855a",
        foreground="#1d1e24",
        background="#f7f7f9",
        surface="#ececf1",
        panel="#e1e1e8",
        dark=False,
    ),
)


def mode_accent(mode: ModeType) -> str:
    """The accent colour for an operational mode."""
    return MODE_ACCENTS[mode]
