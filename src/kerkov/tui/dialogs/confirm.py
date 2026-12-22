"""A yes/no confirmation."""

from __future__ import annotations

from typing import Optional

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalGroup
from textual.widgets import Button, Static

from kerkov.tui.dialogs.stack import FormDialog


class ConfirmDialog(FormDialog[bool]):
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
    ConfirmDialog #confirm {
        margin-right: 2;
    }
    ConfirmDialog.-short .dialog-buttons {
        margin: 0;
    }
    ConfirmDialog.-narrow .dialog-buttons {
        layout: vertical;
    }
    ConfirmDialog.-narrow Button {
        width: 100%;
        min-width: 0;
    }
    ConfirmDialog.-narrow #confirm {
        margin: 0;
    }
    ConfirmDialog.-short Button, ConfirmDialog.-narrow Button {
        border: none !important;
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
        with Vertical(classes="dialog-frame scrollable"):
            yield self.description(self._title, self._message)
            with VerticalGroup(classes="dialog-controls"):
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
