"""The approval prompt: replaces the input in place while a call waits.

Asking in place, rather than in a popup, keeps the transcript that explains
the call visible above it.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from rich.text import Text
from textual import events
from textual.actions import SkipAction
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from kerkov.core.session.approval_rules import escape_display_controls
from kerkov.tui.runtime.approval import DENY, DENY_WITH_MESSAGE
from kerkov.tui.runtime.store import (
    ApprovalAnswer,
    ApprovalOption,
    ApprovalRequest,
    TranscriptStore,
)


class ApprovalOptions(OptionList):
    """Digits pick an option directly; `esc` denies; page keys scroll the call."""

    BINDINGS = [
        Binding("escape", "deny", "Deny", show=False),
        Binding("pageup", "scroll_call(-1)", show=False),
        Binding("pagedown", "scroll_call(1)", show=False),
    ]

    # Typing meant for the hidden prompt says once why nothing appears.
    hinted = False

    def on_key(self, event: events.Key) -> None:
        char = event.character
        if char and len(char) == 1 and "1" <= char <= "9":
            index = int(char) - 1
            if index < self.option_count:
                event.stop()
                self.highlighted = index
                self.action_select()
        elif event.is_printable and not self.hinted:
            self.hinted = True
            self.app.notify(
                "A tool call is waiting for approval: pick an option "
                "(1-9 or enter) or press esc to deny. Then type again.",
                severity="warning",
                timeout=5,
            )

    def action_deny(self) -> None:
        self.post_message(ApprovalPrompt.Answered(ApprovalAnswer(DENY)))

    def action_scroll_call(self, direction: int) -> None:
        details = self.query_ancestor(ApprovalPrompt).call_details
        if details.max_scroll_y == 0:
            # Nothing hidden: let the page keys reach the transcript.
            raise SkipAction()
        if direction < 0:
            details.scroll_page_up(animate=False)
        else:
            details.scroll_page_down(animate=False)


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
    ApprovalPrompt .approval-call-details {
        height: auto;
        max-height: 8;
        overflow-x: hidden;
        margin-bottom: 1;
        scrollbar-size-vertical: 1;
    }
    ApprovalPrompt .approval-call {
        padding-left: 2;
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
        with VerticalScroll(classes="approval-call-details"):
            yield Static("", classes="approval-call", markup=False)
        yield ApprovalOptions()
        yield Input(placeholder="tell the model why, then enter", id="deny-message")
        yield Static(
            "↑/↓ choose · enter confirm · 1-9 pick · pgup/pgdn scroll call · esc deny",
            classes="approval-hint",
            markup=False,
        )

    @property
    def options(self) -> ApprovalOptions:
        return self.query_one(ApprovalOptions)

    @property
    def message_input(self) -> Optional[Input]:
        """The denial message field while it is open."""
        return self.query_one(Input) if self.has_class("with-message") else None

    @property
    def call_details(self) -> VerticalScroll:
        return self.query_one(".approval-call-details", VerticalScroll)

    def show(self, request: ApprovalRequest) -> None:
        self.request = request
        title = "⚠ Approval required"
        if request.requester:
            title += f" · {request.requester}"
        self.query_one(".approval-title", Static).update(title)
        # Wrapped in full: the details scroll, so a long argument stays readable
        # without pushing the choices off screen.
        self.query_one(".approval-call", Static).update(call_text(request))
        self.call_details.scroll_home(animate=False)
        options = self.options
        options.hinted = False
        options.clear_options()
        options.add_options(
            Option(_option_label(option, position))
            for position, option in enumerate(request.options, start=1)
        )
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


def call_text(request: ApprovalRequest) -> Text:
    """The tool, then one `name value` line per argument.

    `write` keeps its summary line, which leaves the payload out; so does any
    request without its arguments.
    """
    text = Text()
    text.append(escape_display_controls(request.tool_name), style="bold")
    params = request.params
    if not params or request.tool_name == "write":
        text.append("  " + escape_display_controls(_arguments(request)))
        return text
    width = max(len(name) for name in params)
    for name in sorted(params):
        text.append("\n")
        text.append(f"{escape_display_controls(name):<{width}}  ", style="dim")
        first, *rest = _value_lines(params[name])
        text.append(first)
        for line in rest:
            text.append("\n" + " " * (width + 2) + line)
    return text


def _value_lines(value: Any) -> list[str]:
    """Display lines for one argument: its JSON, every control character escaped.

    Strings are quoted so `"true"` reads differently from `true`, and JSON's
    own escaping keeps them on one line with backslashes doubled, so a newline
    in a command shows as `\\n` and a literal `\\n` as `\\\\n`. Nested values
    are indented.
    """
    indent = 2 if isinstance(value, (dict, list)) else None
    rendered = json.dumps(value, ensure_ascii=False, indent=indent, default=str)
    return [escape_display_controls(line) for line in rendered.split("\n")]


def _arguments(request: ApprovalRequest) -> str:
    call = request.call
    prefix = f"{request.tool_name}("
    if call.startswith(prefix) and call.endswith(")"):
        return call[len(prefix) : -1]
    return call


def _option_label(option: ApprovalOption, position: int) -> Text:
    prefix = f"{position}. " if 1 <= position <= 9 else "   "
    label = Text(prefix + option.label)
    if option.detail:
        label.append(f"   ({option.detail})", style="dim")
    return label
