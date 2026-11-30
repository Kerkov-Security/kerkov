"""The framed prompt: input, a metadata line, and the mode-accent bar."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import Input, Static

from kerkov.tui.status import StatusState

PROMPT_PLACEHOLDER = "ask, or / for commands"


class PromptInput(Input):
    """The text field; `enter` submits through the enclosing `PromptBox`."""


class PromptBox(Vertical):
    """Posts `PromptBox.Submitted` with the text and clears itself."""

    DEFAULT_CSS = """
    PromptBox {
        height: auto;
        background: $surface;
        border-left: thick $mode-accent;
        padding: 0 1;
    }
    PromptBox PromptInput {
        border: none;
        background: $surface;
        padding: 0;
        height: 1;
    }
    PromptBox PromptInput:focus {
        border: none;
    }
    PromptBox .prompt-meta {
        color: $text-muted;
        height: 1;
    }
    """

    class Submitted(Message):
        def __init__(self, prompt: "PromptBox", text: str) -> None:
            super().__init__()
            self.prompt = prompt
            self.text = text

        @property
        def control(self) -> "PromptBox":
            return self.prompt

    def compose(self) -> ComposeResult:
        yield PromptInput(placeholder=PROMPT_PLACEHOLDER)
        yield Static("", classes="prompt-meta", markup=False)

    def on_mount(self) -> None:
        self.watch(self.app, "status", self._show_status, init=True)

    def _show_status(self, status: StatusState) -> None:
        self.query_one(".prompt-meta", Static).update(meta_line(status))

    @property
    def input(self) -> PromptInput:
        return self.query_one(PromptInput)

    @property
    def text(self) -> str:
        return self.input.value

    @text.setter
    def text(self, value: str) -> None:
        self.input.value = value
        self.input.cursor_position = len(value)

    def clear(self) -> None:
        self.input.value = ""

    def focus_input(self) -> None:
        self.input.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        text = event.value
        if not text.strip():
            return
        self.clear()
        self.post_message(self.Submitted(self, text))


def meta_line(status: StatusState) -> str:
    """mode · approval mode · provider and model."""
    return (
        f"{status.mode_label} · {status.approval_mode} approvals · "
        f"{status.model_label}"
    )
