"""The fallback card: tool name, key parameters and output."""

from __future__ import annotations

from kerkov.tui.runtime.store import ToolRow
from kerkov.tui.widgets.tools.card import ToolCard
from kerkov.tui.widgets.tools.line import call_summary
from kerkov.tui.widgets.tools.registry import ToolRenderer, ToolWidget


class GenericToolCard(ToolCard):
    def main_argument(self) -> str:
        return call_summary(self.row)


class GenericCardRenderer(ToolRenderer):
    def create(self, row: ToolRow) -> ToolWidget:
        return GenericToolCard(row)
