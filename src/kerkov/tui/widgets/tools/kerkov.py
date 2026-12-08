"""Renderers for Kerkov's own tools: http, recall, ledger, delegate, scanners,
compliance. Each reads only the call's parameters and the result metadata the
tool already returns."""

from __future__ import annotations

from typing import Any, Optional

from kerkov.tui.runtime.store import ToolRow
from kerkov.tui.widgets.tools.card import ToolCard
from kerkov.tui.widgets.tools.line import ToolLine, call_summary
from kerkov.tui.widgets.tools.registry import ToolRenderer, ToolWidget

SEVERITY_ORDER = ("critical", "high", "medium", "low", "negligible", "info", "unknown")
COMPLIANCE_ORDER = ("passed", "failed", "error", "skipped", "waived")


def _plural(count: int, noun: str, plural: Optional[str] = None) -> str:
    return f"{count} {noun if count == 1 else (plural or noun + 's')}"


def _counts_line(counts: Any, order: tuple[str, ...]) -> Optional[str]:
    if not isinstance(counts, dict) or not counts:
        return None
    rank = {name: index for index, name in enumerate(order)}
    items = sorted(
        ((str(k).lower(), v) for k, v in counts.items() if isinstance(v, int)),
        key=lambda item: rank.get(item[0], len(order)),
    )
    shown = [f"{count} {name}" for name, count in items if count]
    return " · ".join(shown) if shown else None


class HttpToolCard(ToolCard):
    """Method and URL in the header; the status code after the response."""

    def main_argument(self) -> str:
        params = self.row.params
        method = str(params.get("method") or "GET").upper()
        url = params.get("url") or params.get("profile") or ""
        return f"{method} {url}".strip()

    def footer_note(self) -> Optional[str]:
        metadata = self.row.metadata
        status = metadata.get("status")
        if status is None:
            return None
        note = f"→ {status}"
        content_type = metadata.get("content_type")
        if content_type:
            note += f" · {content_type}"
        return note


class ScannerToolCard(ToolCard):
    """`vulnerability_scan` / `sast_scan`: the target and severity counts.

    The body shows the counts and the report path; the full report stays in
    the workspace, where the tool wrote it.
    """

    def main_argument(self) -> str:
        target = self.row.params.get("target")
        return str(target) if target else call_summary(self.row)

    def body_text(self) -> str:
        return self.row.output if self.expanded else ""

    def footer_note(self) -> Optional[str]:
        metadata = self.row.metadata
        counts = _counts_line(metadata.get("counts_by_severity"), SEVERITY_ORDER)
        total = metadata.get("match_count", metadata.get("finding_count"))
        parts = []
        if isinstance(total, int):
            parts.append(_plural(total, "finding"))
        if counts:
            parts.append(counts)
        report = (metadata.get("artifacts") or {}).get("report")
        if report:
            parts.append(f"report {report}")
        if not parts and metadata.get("status"):
            parts.append(str(metadata["status"]))
        return " · ".join(parts) if parts else None


class ComplianceToolCard(ToolCard):
    """`compliance_*`: the host or profile, then pass/fail tallies."""

    def main_argument(self) -> str:
        params = self.row.params
        for key in ("host", "profile", "source", "path"):
            if params.get(key):
                return str(params[key])
        return call_summary(self.row)

    def body_text(self) -> str:
        return self.row.output if self.expanded else ""

    def footer_note(self) -> Optional[str]:
        metadata = self.row.metadata
        tallies = _counts_line(metadata.get("counts"), COMPLIANCE_ORDER)
        status = metadata.get("status")
        parts = [part for part in (tallies, str(status) if status else None) if part]
        return " · ".join(parts) if parts else None


class RecallLine(ToolLine):
    def result_note(self) -> Optional[str]:
        metadata = self.row.metadata
        if metadata.get("artifact_id") is not None:
            return f"artifact#{metadata['artifact_id']}"
        count = metadata.get("count", metadata.get("hits"))
        return _plural(count, "match", "matches") if isinstance(count, int) else None


class LedgerLine(ToolLine):
    def result_note(self) -> Optional[str]:
        metadata = self.row.metadata
        outcome = metadata.get("outcome")
        section = metadata.get("section")
        if outcome and section:
            return f"{outcome} {section}"
        count = metadata.get("count")
        if isinstance(count, int):
            return _plural(count, "entry", "entries")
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
    registry.register(("http",), _renderer(HttpToolCard))
    registry.register(("vulnerability_scan", "sast_scan"), _renderer(ScannerToolCard))
    registry.register(
        ("compliance_scan", "compliance_report", "compliance_profile"),
        _renderer(ComplianceToolCard),
    )
    registry.register(("recall",), _renderer(RecallLine))
    registry.register(("ledger",), _renderer(LedgerLine))
    registry.register(("delegate",), _renderer(DelegateLine))
