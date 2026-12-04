"""The Kerkov portrait in half-block characters, tinted by the active mode."""

from __future__ import annotations

from typing import Optional

from rich.color import Color, blend_rgb
from rich.style import Style
from rich.text import Text
from textual.widgets import Static

from kerkov.core.session.modes import ModeType
from kerkov.tui.portrait_data import PORTRAIT_PIXELS
from kerkov.tui.status import StatusState
from kerkov.tui.themes import MODE_ACCENTS

PORTRAIT_WIDTH = len(PORTRAIT_PIXELS[0])
PORTRAIT_HEIGHT = len(PORTRAIT_PIXELS) // 2

TRACE_MODES = {"R": ModeType.RED, "P": ModeType.PURPLE, "B": ModeType.BLUE}
FIGURE_COLOURS = {
    True: {"h": "#9aa6b1", "s": "#4a5d70"},
    False: {"h": "#7d8996", "s": "#43556a"},
}
# How much of an inactive mode's colour survives against the background.
INACTIVE_TRACE_STRENGTH = 0.3
REVEAL_STEP_SECONDS = 0.03


def portrait_text(
    mode: ModeType,
    *,
    dark: bool = True,
    background: str = "#0f1014",
    visible_rows: Optional[int] = None,
) -> Text:
    """The portrait as text; rows past `visible_rows` are left blank."""
    colours = _palette(mode, dark, background)
    shown = PORTRAIT_HEIGHT if visible_rows is None else visible_rows
    text = Text(no_wrap=True, overflow="crop")
    for row in range(PORTRAIT_HEIGHT):
        if row:
            text.append("\n")
        if row >= shown:
            text.append(" " * PORTRAIT_WIDTH)
            continue
        top, bottom = PORTRAIT_PIXELS[2 * row], PORTRAIT_PIXELS[2 * row + 1]
        for upper, lower in zip(top, bottom):
            text.append(*_cell(colours.get(upper), colours.get(lower)))
    return text


def _palette(mode: ModeType, dark: bool, background: str) -> dict[str, str]:
    base = Color.parse(background).get_truecolor()
    colours = dict(FIGURE_COLOURS[dark])
    for letter, trace_mode in TRACE_MODES.items():
        accent = Color.parse(MODE_ACCENTS[trace_mode]).get_truecolor()
        if trace_mode is not mode:
            accent = blend_rgb(base, accent, INACTIVE_TRACE_STRENGTH)
        colours[letter] = accent.hex
    return colours


def _cell(upper: Optional[str], lower: Optional[str]) -> tuple[str, Style]:
    if upper is None and lower is None:
        return " ", Style()
    if upper == lower or lower is None:
        return ("█" if upper == lower else "▀"), Style(color=upper)
    if upper is None:
        return "▄", Style(color=lower)
    return "▀", Style(color=upper, bgcolor=lower)


class Portrait(Static):
    """Redraws when the mode or theme changes; `reveal()` draws it in."""

    DEFAULT_CSS = f"""
    Portrait {{
        width: {PORTRAIT_WIDTH};
        height: {PORTRAIT_HEIGHT};
    }}
    """

    def __init__(self, **kwargs: object) -> None:
        super().__init__("", **kwargs)  # type: ignore[arg-type]
        self._visible_rows: Optional[int] = None
        self.drawn_mode: Optional[ModeType] = None

    def on_mount(self) -> None:
        self.watch(self.app, "status", self._on_status, init=False)
        self.watch(self.app, "theme", self._on_theme, init=False)
        self.redraw()

    def _on_status(self, old: StatusState, new: StatusState) -> None:
        if old.mode != new.mode:
            self.redraw()

    def _on_theme(self, theme: str) -> None:
        self.redraw()

    @property
    def revealing(self) -> bool:
        return self._visible_rows is not None

    def reveal(self) -> None:
        """Draw the portrait in from the top, one row at a time."""
        self._visible_rows = 0
        self.redraw()
        self.set_interval(
            REVEAL_STEP_SECONDS, self._reveal_step, repeat=PORTRAIT_HEIGHT
        )

    def _reveal_step(self) -> None:
        if self._visible_rows is None:
            return
        self._visible_rows += 1
        if self._visible_rows >= PORTRAIT_HEIGHT:
            self._visible_rows = None
        self.redraw()

    def redraw(self) -> None:
        mode = getattr(self.app.status, "mode", ModeType.PURPLE)
        theme = self.app.current_theme
        self.drawn_mode = mode
        self.update(
            portrait_text(
                mode,
                dark=theme.dark,
                background=theme.background or "#0f1014",
                visible_rows=self._visible_rows,
            )
        )
