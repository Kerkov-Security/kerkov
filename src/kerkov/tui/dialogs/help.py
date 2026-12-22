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
from kerkov.tui.keymap import CommandRegistry, LeaderMap, key_hint


def key_label(key: Optional[str]) -> str:
    """A key as the footer and hints write it, such as `ctrl+p`."""
    return key or ""


def help_table(
    registry: CommandRegistry,
    leader_map: LeaderMap,
    leader_key: str,
    direct_keys: dict[str, list[str]],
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
            keys = direct_keys.get(command.id)
            table.add_row(
                Text(f"  {command.title}"),
                ", ".join(keys) if keys is not None else key_label(command.key),
                f"{leader_key} {leader}" if leader_key and leader else "",
                command.id,
            )
    return table


class HelpDialog(Dialog[None]):
    DEFAULT_CSS = """
    HelpDialog > .dialog-frame {
        width: 84;
    }
    HelpDialog VerticalScroll {
        height: auto;
        max-height: 30;
    }
    """

    def __init__(self, table: Table) -> None:
        super().__init__()
        self._table = table

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog-frame"):
            yield Static("Keys and commands", classes="dialog-title")
            with VerticalScroll():
                yield Static(self._table)
            palette = key_hint(self.app, "palette.open")
            hint = f"{palette} searches every command · " if palette else ""
            yield Static(f"{hint}esc close", classes="dialog-hint", markup=False)
