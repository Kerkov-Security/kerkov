"""A one-line text prompt, with a masked variant for secrets."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalGroup
from textual.widgets import Input, Static

from kerkov.tui.dialogs.stack import FormDialog


class TextPromptDialog(FormDialog[str]):
    """`enter` submits the text; `esc` cancels with None.

    With `password=True` the input is masked and the value is never echoed.
    """

    def __init__(
        self,
        title: str,
        prompt: str = "",
        *,
        default: str = "",
        placeholder: str = "",
        password: bool = False,
    ) -> None:
        super().__init__()
        self._title = title
        self._prompt = prompt
        self._default = default
        self._placeholder = placeholder
        self._password = password

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog-frame scrollable"):
            yield self.description(self._title, self._prompt)
            with VerticalGroup(classes="dialog-controls"):
                yield Input(
                    value=self._default,
                    placeholder=self._placeholder,
                    password=self._password,
                    id="text-prompt-input",
                )
                yield Static("enter submit · esc cancel", classes="dialog-hint")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value)
