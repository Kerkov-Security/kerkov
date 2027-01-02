"""Renderers for Kerkov's own tools: commands, requests, recall, ledger, delegate,
scanners and compliance. Each reads only the call's parameters and the result metadata the
tool already returns."""

from __future__ import annotations

from typing import Any, Optional

from kerkov.core.tool_call_display import plural
from kerkov.tui.runtime.store import ToolRow
from kerkov.tui.widgets.tools.card import ToolCard
from kerkov.tui.widgets.tools.line import ToolLine
from kerkov.tui.widgets.tools.registry import ToolRenderer, ToolWidget


class FindingsToolCard(ToolCard):
    """Scanners and `compliance_*`: the target, then counts of what was found.

    The output shows only on expansion; the full report stays in the workspace,
    where the tool wrote it.
    """

    def body_text(self) -> str:
        return self.row.output if self.expanded else ""


class RecallLine(ToolLine):
    def result_note(self) -> Optional[str]:
        metadata = self.row.metadata
        if metadata.get("artifact_id") is not None:
            return f"artifact#{metadata['artifact_id']}"
        count = metadata.get("count", metadata.get("hits"))
        return plural(count, "match", "matches") if isinstance(count, int) else None


class LedgerLine(ToolLine):
    def result_note(self) -> Optional[str]:
        metadata = self.row.metadata
        outcome = metadata.get("outcome")
        section = metadata.get("section")
        if outcome and section:
            return f"{outcome} {section}"
        count = metadata.get("count")
        if isinstance(count, int):
            return plural(count, "entry", "entries")
        return str(outcome) if outcome else None


class DelegateLine(ToolLine):
    """Names the agents a `delegate` call started; a click opens the first."""

    def on_click(self) -> None:
        agents = self.row.metadata.get("agents")
        if isinstance(agents, list) and agents and isinstance(agents[0], dict):
            agent_id = agents[0].get("id")
            if agent_id and hasattr(self.app, "show_agent_view"):
                self.app.show_agent_view(agent_id)
                return
        super().on_click()

    def result_note(self) -> Optional[str]:
        agents = self.row.metadata.get("agents")
        if not isinstance(agents, list) or not agents:
            return None
        names = [
            f"{agent.get('name', '?')} ({agent.get('id', '?')})"
            for agent in agents
            if isinstance(agent, dict)
        ]
        return ", ".join(names)


def _renderer(widget: type[ToolWidget]) -> ToolRenderer:
    class _Renderer(ToolRenderer):
        def create(self, row: ToolRow) -> ToolWidget:
            return widget(row)

    _Renderer.__name__ = f"{widget.__name__}Renderer"
    return _Renderer()


def register_kerkov_renderers(registry: Any) -> None:
    registry.register(("exec", "process", "http"), _renderer(ToolCard))
    registry.register(
        (
            "vulnerability_scan",
            "sast_scan",
            "compliance_scan",
            "compliance_report",
            "compliance_profile",
        ),
        _renderer(FindingsToolCard),
    )
    registry.register(("recall",), _renderer(RecallLine))
    registry.register(("ledger",), _renderer(LedgerLine))
    registry.register(("delegate",), _renderer(DelegateLine))
