"""The framed prompt: input, `/` completions, a metadata line and the mode bar."""

from __future__ import annotations

from rich.text import Text
from textual.actions import SkipAction
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from kerkov.tui.runtime.commands import SlashCommand, find_command, suggest
from kerkov.tui.status import StatusState

PROMPT_PLACEHOLDER = "ask, or / for commands"


class PromptInput(Input):
    """The text field; `enter` submits through the enclosing `PromptBox`."""


class CommandSuggestions(OptionList):
    DEFAULT_CSS = """
    CommandSuggestions {
        height: auto;
        max-height: 8;
        border: none;
        background: $surface;
        padding: 0;
        display: none;
    }
    CommandSuggestions.visible {
        display: block;
    }
    """

    can_focus = False


class PromptBox(Vertical):
    """Posts `PromptBox.Submitted` with the text and clears itself."""

    BINDINGS = [
        Binding("tab", "complete", "Complete", show=False),
        Binding("down", "suggestion(1)", show=False),
        Binding("up", "suggestion(-1)", show=False),
        Binding("escape", "hide_suggestions", show=False),
    ]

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

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._suggestions: list[SlashCommand] = []
        # The value a completion just wrote; its change event must not reopen
        # the list it closed.
        self._filled: str | None = None

    def compose(self) -> ComposeResult:
        yield CommandSuggestions()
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

    # Suggestions ----------------------------------------------------------

    @property
    def suggestions_visible(self) -> bool:
        return bool(self._suggestions)

    @property
    def suggestion_names(self) -> list[str]:
        return [command.name for command in self._suggestions]

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        if self._filled is not None and event.value == self._filled:
            self._filled = None
            return
        self._filled = None
        self._show_suggestions(suggest(event.value))

    def _show_suggestions(self, commands: list[SlashCommand]) -> None:
        self._suggestions = commands
        options = self.query_one(CommandSuggestions)
        options.clear_options()
        options.add_options([Option(_suggestion_label(c)) for c in commands])
        options.set_class(bool(commands), "visible")
        if commands:
            options.highlighted = 0

    def _highlighted(self) -> SlashCommand | None:
        index = self.query_one(CommandSuggestions).highlighted
        if index is None or not 0 <= index < len(self._suggestions):
            return None
        return self._suggestions[index]

    def action_suggestion(self, delta: int) -> None:
        if not self._suggestions:
            raise SkipAction()
        options = self.query_one(CommandSuggestions)
        current = options.highlighted or 0
        options.highlighted = (current + delta) % len(self._suggestions)

    def action_complete(self) -> None:
        command = self._highlighted()
        if command is None:
            raise SkipAction()
        self._fill(command)

    def action_hide_suggestions(self) -> None:
        if not self._suggestions:
            raise SkipAction()
        self._show_suggestions([])

    def _fill(self, command: SlashCommand) -> None:
        value = command.name if command.runs_bare else f"{command.name} "
        self._filled = value
        self.text = value
        self._show_suggestions([])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if 0 <= event.option_index < len(self._suggestions):
            self._fill(self._suggestions[event.option_index])
            self.focus_input()

    # Submit ---------------------------------------------------------------

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        text = event.value
        command = self._highlighted()
        if command is not None and find_command(text.strip()) is None:
            # Only an exact name or alias runs. Anything else, a typo included,
            # completes to the suggestion and waits for another enter.
            self._fill(command)
            return
        if not text.strip():
            return
        self._show_suggestions([])
        self.clear()
        self.post_message(self.Submitted(self, text))


def _suggestion_label(command: SlashCommand) -> Text:
    label = Text(command.name, style="bold")
    label.append(f"  {command.summary}", style="dim")
    return label


APPROVAL_CHIP_STYLES = {
    "strict": "bold blue",
    "normal": "green",
    "permissive": "yellow",
    "yolo": "bold red",
}


def meta_line(status: StatusState) -> Text:
    """mode · approval mode (coloured) · provider and model."""
    line = Text(f"{status.mode_label} · ")
    line.append(
        f"{status.approval_mode} approvals",
        style=APPROVAL_CHIP_STYLES.get(status.approval_mode, ""),
    )
    line.append(f" · {status.model_label}")
    return line
