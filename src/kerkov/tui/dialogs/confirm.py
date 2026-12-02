"""A yes/no confirmation."""

from __future__ import annotations

from typing import Optional

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Static

from kerkov.tui.dialogs.stack import Dialog


class ConfirmDialog(Dialog[bool]):
    """`y` or the confirm button confirms; `n`, `esc` or cancel declines."""

    BINDINGS = [
        Binding("y", "answer(True)", show=False),
        Binding("n", "answer(False)", show=False),
        Binding("left,right", "app.focus_next", show=False),
    ]

    DEFAULT_CSS = """
    ConfirmDialog .dialog-buttons {
        height: auto;
        margin-top: 1;
    }
    ConfirmDialog Button {
        margin-right: 2;
    }
    ConfirmDialog.danger > .dialog-frame {
        border-left: thick $error;
    }
    """

    def __init__(
        self,
        title: str,
        message: str = "",
        *,
        confirm_label: str = "Confirm",
        cancel_label: str = "Cancel",
        danger: bool = False,
    ) -> None:
        super().__init__(classes="danger" if danger else "")
        self._title = title
        self._message = message
        self._confirm_label = confirm_label
        self._cancel_label = cancel_label
        self._danger = danger

    def cancel_value(self) -> Optional[bool]:
        return False

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog-frame"):
            yield Static(self._title, classes="dialog-title", markup=False)
            if self._message:
                yield Static(self._message, markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button(
                    self._confirm_label,
                    id="confirm",
                    variant="error" if self._danger else "primary",
                )
                yield Button(self._cancel_label, id="cancel")
            yield Static("y confirm · n / esc cancel", classes="dialog-hint")

    def on_mount(self) -> None:
        # A dangerous confirmation starts on Cancel so a stray enter declines.
        self.query_one("#cancel" if self._danger else "#confirm", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "confirm")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)
