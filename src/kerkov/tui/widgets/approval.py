"""The approval prompt: replaces the input in place while a call waits.

Asking in place, rather than in a popup, keeps the transcript that explains
the call visible above it.
"""

from __future__ import annotations

from typing import Optional

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from kerkov.core.session.approval_rules import escape_display_controls
from kerkov.tui.runtime.approval import DENY, DENY_WITH_MESSAGE
from kerkov.tui.runtime.store import ApprovalAnswer, ApprovalRequest, TranscriptStore


class ApprovalOptions(OptionList):
    """Digits pick an option directly; `esc` denies."""

    BINDINGS = [Binding("escape", "deny", "Deny", show=False)]

    def on_key(self, event: events.Key) -> None:
        if event.character and event.character.isdigit() and event.character != "0":
            index = int(event.character) - 1
            if index < self.option_count:
                event.stop()
                self.highlighted = index
                self.action_select()

    def action_deny(self) -> None:
        self.post_message(ApprovalPrompt.Answered(ApprovalAnswer(DENY)))


class ApprovalPrompt(Vertical):
    DEFAULT_CSS = """
    ApprovalPrompt {
        height: auto;
        background: $surface;
        border-left: thick $warning;
        padding: 0 1;
        display: none;
    }
    ApprovalPrompt.active {
        display: block;
    }
    ApprovalPrompt .approval-title {
        color: $warning;
        text-style: bold;
    }
    ApprovalPrompt .approval-call {
        padding-left: 2;
        margin-bottom: 1;
    }
    ApprovalPrompt ApprovalOptions, ApprovalPrompt ApprovalOptions:focus {
        height: auto;
        max-height: 10;
        border: none;
        background: $surface;
        padding-left: 1;
    }
    ApprovalPrompt Input {
        border: none;
        background: $boost;
        height: 1;
        padding: 0 1;
        margin-left: 2;
        display: none;
    }
    ApprovalPrompt.with-message Input {
        display: block;
    }
    ApprovalPrompt .approval-hint {
        color: $text-muted;
    }
    """

    class Answered(Message):
        def __init__(self, answer: ApprovalAnswer) -> None:
            super().__init__()
            self.answer = answer

    def __init__(self, store: TranscriptStore, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._store = store
        self.request: Optional[ApprovalRequest] = None

    def compose(self) -> ComposeResult:
        yield Static("", classes="approval-title", markup=False)
        yield Static("", classes="approval-call", markup=False)
        yield ApprovalOptions()
        yield Input(placeholder="tell the model why, then enter", id="deny-message")
        yield Static(
            "↑/↓ choose · enter confirm · 1-9 pick · esc deny",
            classes="approval-hint",
            markup=False,
        )

    @property
    def options(self) -> ApprovalOptions:
        return self.query_one(ApprovalOptions)

    def show(self, request: ApprovalRequest) -> None:
        self.request = request
        title = "⚠ Approval required"
        if request.requester:
            title += f" · {request.requester}"
        self.query_one(".approval-title", Static).update(title)
        call = Text(no_wrap=True, overflow="ellipsis")
        call.append(escape_display_controls(request.tool_name), style="bold")
        call.append("  " + escape_display_controls(_arguments(request)))
        self.query_one(".approval-call", Static).update(call)
        options = self.options
        options.clear_options()
        options.add_options([Option(_option_label(o)) for o in request.options])
        options.highlighted = 0
        self.remove_class("with-message")
        self.query_one(Input).value = ""
        # Focus is the app's call: the view holding this prompt may be hidden.
        self.add_class("active")

    def hide(self) -> None:
        self.request = None
        self.remove_class("active", "with-message")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        request = self.request
        if request is None:
            return
        key = request.options[event.option_index].key
        if key == DENY_WITH_MESSAGE:
            self.add_class("with-message")
            self.query_one(Input).focus()
            return
        self.post_message(self.Answered(ApprovalAnswer(key)))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        message = event.value.strip()
        self.post_message(self.Answered(ApprovalAnswer(DENY, message or None)))

    def on_approval_prompt_answered(self, event: "ApprovalPrompt.Answered") -> None:
        event.stop()
        if self.request is not None:
            self._store.resolve_approval(event.answer)

    def on_key(self, event: events.Key) -> None:
        # `esc` in the message field goes back to the options, not to deny.
        if event.key == "escape" and self.has_class("with-message"):
            event.stop()
            self.remove_class("with-message")
            self.options.focus()


def _arguments(request: ApprovalRequest) -> str:
    call = request.call
    prefix = f"{request.tool_name}("
    if call.startswith(prefix) and call.endswith(")"):
        return call[len(prefix) : -1]
    return call


def _option_label(option) -> Text:
    label = Text(option.label)
    if option.detail:
        label.append(f"   ({option.detail})", style="dim")
    return label
