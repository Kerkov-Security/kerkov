"""Keys and commands, generated from the command registry."""

from __future__ import annotations

from itertools import groupby
from typing import Optional

from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, RenderResult
from rich.table import Table
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.keys import format_key
from textual.widgets import Static

from kerkov.tui.dialogs.stack import Dialog
from kerkov.tui.keymap import CommandRegistry, LeaderMap, key_hint


def key_label(key: Optional[str]) -> str:
    """A key as the footer and hints write it, such as `ctrl+p`."""
    return format_key(key) if key else ""


class _HelpTable(Table):
    """Stack keys and ids under titles when the fixed columns crowd them out."""

    def __init__(self) -> None:
        super().__init__(box=None, expand=True, header_style="bold")
        self.add_column("Command")
        self.add_column("Key", no_wrap=True)
        self.add_column("Leader", no_wrap=True)
        self.add_column("Id", no_wrap=True, style="dim")
        self.compact = Text(overflow="fold")
        self._key_width = cell_len("Key")
        self._leader_width = cell_len("Leader")
        self._id_width = cell_len("Id")

    def add_group(self, name: str) -> None:
        self.add_row(Text(name, style="bold"), "", "", "")
        self.compact.append(name + "\n", style="bold underline")

    def add_command(self, title: str, key: str, leader: str, command_id: str) -> None:
        self.add_row(Text(f"  {title}"), key, leader, command_id)
        self._key_width = max(self._key_width, cell_len(key))
        self._leader_width = max(self._leader_width, cell_len(leader))
        self._id_width = max(self._id_width, cell_len(command_id))
        self.compact.append(f"  {title}\n")
        if shortcuts := " · ".join(filter(None, (key, leader))):
            self.compact.append(f"  {shortcuts}\n", style="bold")
        self.compact.append(f"  {command_id}\n", style="dim")

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        # Four columns have two cells of padding each. Leave room for a title.
        fixed = self._key_width + self._leader_width + self._id_width + 8
        if options.max_width - fixed < 16:
            yield self.compact
        else:
            yield from super().__rich_console__(console, options)


def help_table(
    registry: CommandRegistry,
    leader_map: LeaderMap,
    leader_key: str,
    direct_keys: dict[str, list[str]],
) -> Table:
    """A grouped table of every command with its direct and leader keys."""
    table = _HelpTable()
    commands = sorted(registry, key=lambda c: c.group)
    for group, members in groupby(commands, key=lambda c: c.group):
        table.add_group(group)
        for command in members:
            leader = leader_map.key_for(command.id)
            keys = direct_keys.get(command.id)
            table.add_command(
                command.title,
                ", ".join(keys) if keys is not None else key_label(command.key),
                f"{leader_key} {key_label(leader)}" if leader_key and leader else "",
                command.id,
            )
    return table


class HelpDialog(Dialog[None]):
    DEFAULT_CSS = """
    HelpDialog > .dialog-frame {
        width: 84;
    }
    HelpDialog.-short > .dialog-frame {
        max-height: 100%;
        padding: 0 1;
    }
    HelpDialog.-short .dialog-title, HelpDialog.-short .dialog-hint {
        margin: 0;
    }
    """

    def __init__(self, table: Table) -> None:
        super().__init__()
        self._table = table

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.height < 14 or event.size.width < 32, "-short")

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog-frame scrollable"):
            yield Static("Keys and commands", classes="dialog-title")
            with VerticalScroll():
                yield Static(self._table)
            palette = key_hint(self.app, "palette.open")
            hint = f"{palette} searches every command · " if palette else ""
            yield Static(f"{hint}esc close", classes="dialog-hint", markup=False)
