"""Inline follow-ups and keyboard controls for messages awaiting delivery."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Optional, cast

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from kerkov.core.session.message_queue import MessageQueue, QueuedMessage
from kerkov.tui.keymap import key_hint
from kerkov.tui.status import StatusState

if TYPE_CHECKING:
    from kerkov.tui.app import KerkovTui
    from kerkov.tui.widgets.transcript import Transcript

ALREADY_SENT = "That message was already sent."


class QueueList(OptionList):
    """`↓` past the last entry and `esc` return to the prompt."""

    BINDINGS = [
        Binding("e", "select", "Edit", show=False),
        Binding("t", "move_to_top", "Move to top", show=False),
        Binding("s", "send_now", "Send now", show=False),
        Binding("x,delete", "remove", "Remove", show=False),
        Binding("escape", "leave", "Back to the prompt", show=False),
    ]

    @property
    def _panel(self) -> "QueuePanel":
        return self.query_ancestor(QueuePanel)

    def action_cursor_up(self) -> None:
        if self.highlighted:
            super().action_cursor_up()

    def action_cursor_down(self) -> None:
        if self.highlighted == self.option_count - 1:
            self.action_leave()
        else:
            super().action_cursor_down()

    def action_move_to_top(self) -> None:
        self._panel.move_to_top()

    def action_send_now(self) -> None:
        self._panel.send_now()

    def action_remove(self) -> None:
        self._panel.remove_entry()

    def action_leave(self) -> None:
        self._panel.leave()


class QueuePanel(Vertical):
    DEFAULT_CSS = """
    QueuePanel {
        height: auto;
        background: $panel;
        padding: 0 1;
        display: none;
    }
    QueuePanel.open {
        display: block;
    }
    QueuePanel .queue-head {
        height: 1;
        color: $text-muted;
    }
    QueuePanel.held .queue-head {
        color: $warning;
    }
    QueuePanel QueueList, QueuePanel QueueList:focus {
        height: auto;
        max-height: 5;
        border: none;
        background: $panel;
        padding: 0;
    }
    """

    def __init__(self, transcript: Transcript, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._transcript = transcript
        self._ids: list[str] = []
        self._drafting = False

    def compose(self) -> ComposeResult:
        yield Static("", classes="queue-head", markup=False)
        yield QueueList()

    def on_mount(self) -> None:
        self.watch(self.app, "status", self._show_head, init=False)
        self.refresh_entries()

    @property
    def _tui(self) -> "KerkovTui":
        return cast("KerkovTui", self.app)

    @property
    def _queue(self) -> Optional[MessageQueue]:
        host = self._tui.host
        return host.queue if host is not None else None

    @property
    def list(self) -> QueueList:
        return self.query_one(QueueList)

    @property
    def has_entries(self) -> bool:
        return bool(self._ids)

    @property
    def drafting(self) -> bool:
        """Whether the prompt holds text, which send now would send first."""
        return self._drafting

    @drafting.setter
    def drafting(self, value: bool) -> None:
        if value != self._drafting:
            self._drafting = value
            self._show_head()

    @property
    def _draft_hidden(self) -> bool:
        """An approval has replaced the prompt, whose draft can still be sent now."""
        return self._drafting and self._tui.store.pending_approval is not None

    def refresh_entries(self) -> None:
        queue = self._queue
        entries = queue.entries if queue is not None else ()
        options = self.list
        # Follow the entry, not the row: a delivery must not retarget an action.
        selected = self._selected_id()
        position = options.highlighted
        had_focus = options.has_focus
        self._ids = [entry.id for entry in entries]
        options.clear_options()
        options.add_options([Option(entry_label(e), id=e.id) for e in entries])
        if selected in self._ids:
            options.highlighted = self._ids.index(selected)
        elif entries:
            options.highlighted = min(position or 0, len(entries) - 1)
        self._show_messages(selecting=had_focus and bool(entries))
        self.set_class(queue is not None and queue.held, "held")
        self._show_head()
        if had_focus and not entries:
            self.leave()

    def select_last(self) -> None:
        options = self.list
        self._show_messages(selecting=True)
        options.highlighted = len(self._ids) - 1
        options.focus()

    def leave(self) -> None:
        self._tui.focus_input_area()

    def on_descendant_focus(self) -> None:
        self._show_head()

    def on_descendant_blur(self) -> None:
        self._show_messages(selecting=False)
        self._show_head()

    def _show_messages(self, *, selecting: bool) -> None:
        self.list.display = selecting
        queue = self._queue
        text = Text()
        if not selecting and queue is not None:
            for entry in queue.entries:
                if text:
                    text.append("\n\n")
                text.append(entry.text)
                label = "On hold" if queue.held else "Waiting"
                if entry.is_command:
                    label += " · command"
                text.append(f"  {label}", style="dim")
        self._transcript.show_waiting(text)

    def _show_head(self, _status: object = None) -> None:
        queue = self._queue
        visible = queue is not None and (bool(len(queue)) or self._draft_hidden)
        self.set_class(visible, "open")
        if queue is None or not visible:
            return
        status: StatusState = self._tui.status
        key = (
            key_hint(self.app, "queue.send_now")
            if queue.held or self._tui.store.pending_approval is not None
            else ""
        )
        self.query_one(".queue-head", Static).update(
            Text(
                queue_head(
                    len(queue),
                    held=queue.held,
                    selecting=self.list.has_focus,
                    draft=self._draft_hidden,
                    send_now=status.send_now,
                    send_now_key=(
                        "" if self._drafting and not self._draft_hidden else key
                    ),
                ),
                no_wrap=True,
                overflow="ellipsis",
            )
        )

    # Actions --------------------------------------------------------------

    def _selected_id(self) -> Optional[str]:
        index = self.list.highlighted
        if index is None or not 0 <= index < len(self._ids):
            return None
        return self._ids[index]

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        # The highlight may have moved to another entry since the keypress.
        self.edit_entry(event.option_id)

    def edit_entry(self, entry_id: Optional[str]) -> None:
        """Take the entry back into the prompt, ahead of any draft."""
        entry = self._take_back(entry_id)
        if entry is None:
            return
        prompt = self._tui.active_prompt
        draft = prompt.text
        prompt.replace_draft(f"{entry.text}\n{draft}" if draft.strip() else entry.text)
        self.leave()

    def remove_entry(self) -> None:
        self._take_back(self._selected_id())

    def move_to_top(self) -> None:
        self._act(self._selected_id(), MessageQueue.move_to_top)

    def send_now(self) -> None:
        entry_id = self._selected_id()
        if entry_id is not None:
            self._tui.send_queued_now(entry_id)

    def _take_back(self, entry_id: Optional[str]) -> Optional[QueuedMessage]:
        taken: list[QueuedMessage] = []

        def take(queue: MessageQueue, entry_id: str) -> bool:
            entry = queue.remove(entry_id)
            if entry is not None:
                taken.append(entry)
            return entry is not None

        self._act(entry_id, take)
        return taken[0] if taken else None

    def _act(
        self, entry_id: Optional[str], action: Callable[[MessageQueue, str], bool]
    ) -> None:
        queue = self._queue
        if queue is None or entry_id is None:
            return
        if not action(queue, entry_id):
            self.app.notify(ALREADY_SENT, timeout=3)


def entry_label(entry: QueuedMessage) -> Text:
    """One line per entry, however long its text."""
    return Text(
        " ".join(entry.text.split()),
        style="bold" if entry.is_command else "",
        no_wrap=True,
        overflow="ellipsis",
    )


def queue_head(
    count: int,
    *,
    held: bool,
    selecting: bool,
    draft: bool,
    send_now: str,
    send_now_key: str,
) -> str:
    parts = []
    if count:
        parts.append(
            f"{count} waiting" + (", on hold until you send again" if held else "")
        )
    if selecting:
        parts += ["e edit", "t top"]
        if send_now:
            parts.append(f"s {send_now}")
        parts += ["x remove", "esc back"]
    else:
        if count and not draft:
            parts.append("↑ manage")
        if send_now and send_now_key:
            parts.append(f"{'draft: ' if draft else ''}{send_now_key} {send_now}")
    return " · ".join(parts)
