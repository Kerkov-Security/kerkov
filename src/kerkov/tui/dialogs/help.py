"""Keys and commands, generated from the command registry."""

from __future__ import annotations

from itertools import groupby
from typing import Optional

from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from kerkov.tui.dialogs.stack import Dialog
from kerkov.tui.keymap import CommandRegistry, LeaderMap


def key_label(key: Optional[str]) -> str:
    """A key as the footer and hints write it, such as `ctrl+p`."""
    return key or ""


def help_table(
    registry: CommandRegistry,
    leader_map: LeaderMap,
    leader_key: str,
    direct_keys: dict[str, str],
) -> Table:
    """A grouped table of every command with its direct and leader keys."""
    table = Table(box=None, expand=True, show_header=True, header_style="bold")
    table.add_column("Command")
    table.add_column("Key", no_wrap=True)
    table.add_column("Leader", no_wrap=True)
    table.add_column("Id", no_wrap=True, style="dim")
    commands = sorted(registry, key=lambda c: c.group)
    for group, members in groupby(commands, key=lambda c: c.group):
        table.add_row(Text(group, style="bold"), "", "", "")
        for command in members:
            leader = leader_map.key_for(command.id)
            table.add_row(
                Text(f"  {command.title}"),
                key_label(direct_keys.get(command.id, command.key)),
                f"{key_label(leader_key)} {leader}" if leader else "",
                command.id,
            )
    return table


class HelpDialog(Dialog[None]):
    DEFAULT_CSS = """
    HelpDialog > .dialog-frame {
        width: 84;
        height: 36;
    }
    HelpDialog VerticalScroll {
        height: 1fr;
    }
    """

    def __init__(self, table: Table, palette_key: str) -> None:
        super().__init__()
        self._table = table
        self._palette_key = palette_key

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog-frame"):
            yield Static("Keys and commands", classes="dialog-title")
            with VerticalScroll():
                yield Static(self._table)
            yield Static(
                f"{self._palette_key} searches every command · esc close",
                classes="dialog-hint",
                markup=False,
            )
