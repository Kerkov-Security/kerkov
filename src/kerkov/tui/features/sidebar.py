"""Sidebar sections: engagement, context and cost, ledger, services, workspace."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Callable, Optional

from rich.console import Group
from rich.text import Text
from textual.widgets import Static

from kerkov.context.token_tracker import format_session_tokens
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.tui.features.prompt_status import short_path
from kerkov.tui.runtime.summary import EngagementSummary
from kerkov.tui.slots import SIDEBAR_FOOTER, SIDEBAR_SECTIONS, SlotRegistry
from kerkov.tui.status import StatusState
from kerkov.tui.themes import SEVERITY_COLOURS
from kerkov.tui.widgets.sidebar import SIDEBAR_CONTENT_WIDTH

if TYPE_CHECKING:
    from textual.app import App
    from textual.visual import VisualType

    _SectionBuilder = Callable[[StatusState], Optional[VisualType]]


def plural(count: int, noun: str, plural_noun: Optional[str] = None) -> str:
    return f"{count} {noun if count == 1 else (plural_noun or noun + 's')}"


def heading(title: str) -> Text:
    return Text(title, style="bold")


def engagement_section(status: StatusState) -> Text:
    text = Text()
    engagement = status.engagement_id or "new conversation"
    text.append(engagement, style="bold")
    text.append(f"  {status.mode_label}")
    text.append(f"\n{status.model_label}", style="dim")
    return text


def context_section(status: StatusState) -> Group:
    lines = [heading("Context")]
    if status.context_tokens:
        line = f" {status.context_tokens:,}"
        pct = status.context_pct
        if pct is not None:
            line += f" · {pct}%"
        lines.append(Text(line))
    elif status.session_tokens or not status.usage_complete:
        lines.append(Text(" unknown", style="dim"))
    else:
        lines.append(Text(" no usage yet", style="dim"))
    lines.append(heading("Session total (main only)"))
    total = format_session_tokens(status.session_tokens, status.usage_complete)
    lines.append(Text(f" {total}"))
    if status.summary.cost is not None:
        lines.append(Text(f" {status.summary.cost} (including agents)"))
    return Group(*lines)


def _present(
    summary: EngagementSummary, *nouns: tuple[LedgerSection, str]
) -> list[Text]:
    """One line of the given sections' counts, leaving out empty sections."""
    parts = [
        plural(count, noun)
        for section, noun in nouns
        if (count := summary.count(section))
    ]
    return [Text(f" {' · '.join(parts)}")] if parts else []


def ledger_section(status: StatusState) -> Optional[Group]:
    summary = status.summary
    if not summary.ledger_available:
        return None
    hosts = summary.count(LedgerSection.HOSTS)
    services = summary.count(LedgerSection.SERVICES)
    findings = summary.count(LedgerSection.FINDINGS)
    credentials = summary.count(LedgerSection.CREDENTIALS)
    flags = summary.count(LedgerSection.FLAGS)
    lines = [
        heading("Ledger"),
        *_present(
            summary, (LedgerSection.TARGETS, "target"), (LedgerSection.ASSETS, "asset")
        ),
        *_present(
            summary,
            (LedgerSection.CONNECTIONS, "connection"),
            (LedgerSection.CONTAINERS, "container"),
        ),
        Text(f" {plural(hosts, 'host')} · {plural(services, 'service')}"),
    ]
    finding_line = Text(f" {plural(findings, 'finding')}")
    if summary.finding_severities:
        finding_line.append(" (")
        for index, (severity, count) in enumerate(summary.finding_severities):
            if index:
                finding_line.append(", ")
            finding_line.append(
                f"{count} {severity}", style=SEVERITY_COLOURS.get(severity, "")
            )
        finding_line.append(")")
    lines.append(finding_line)
    lines.append(
        Text(f" {plural(credentials, 'cred')} · {plural(flags, 'flag')}", style="dim")
    )
    lines += _present(summary, (LedgerSection.NEXT_STEPS, "next step"))
    return Group(*lines)


def services_section(status: StatusState) -> Optional[Group]:
    services = status.summary.services
    if not services:
        return None
    lines = [heading("Services")]
    for name, state in services:
        lines.append(Text(f" {name}: {state}", overflow="ellipsis", no_wrap=True))
    return Group(*lines)


def path_lines(path: str, width: int) -> str:
    """`path` broken after its separators, so no name is split if it fits."""
    lines: list[str] = []
    line = ""
    for part in re.split(r"(?<=[\\/])", path):
        if line and len(line) + len(part) > width:
            lines.append(line)
            line = ""
        line += part
    lines.append(line)
    return "\n".join(lines)


def workspace_footer(status: StatusState) -> Text:
    if not status.workspace:
        return Text("workspace created on first message", style="dim")
    path = path_lines(short_path(status.workspace), SIDEBAR_CONTENT_WIDTH)
    return Text(path, style="dim", overflow="fold")


class SidebarSection(Static):
    """A section redrawn from the app's status; hidden when it has nothing."""

    DEFAULT_CSS = """
    SidebarSection {
        height: auto;
        margin-bottom: 1;
    }
    """

    def __init__(self, build: _SectionBuilder, key: str) -> None:
        super().__init__("", classes=f"sidebar-{key}")
        self._build = build

    def on_mount(self) -> None:
        self.watch(self.app, "status", self._show, init=True)

    def _show(self, status: StatusState) -> None:
        content = self._build(status)
        self.display = content is not None
        if content is not None:
            self.update(content)


def _section(
    build: _SectionBuilder, key: str
) -> Callable[["App[Any]"], SidebarSection]:
    def factory(app: "App[Any]") -> SidebarSection:
        return SidebarSection(build, key)

    factory.__name__ = f"sidebar_{key}"
    return factory


def register(slots: SlotRegistry) -> None:
    slots.register(
        SIDEBAR_SECTIONS, _section(engagement_section, "engagement"), order=10
    )
    slots.register(SIDEBAR_SECTIONS, _section(context_section, "context"), order=20)
    slots.register(SIDEBAR_SECTIONS, _section(ledger_section, "ledger"), order=30)
    slots.register(SIDEBAR_SECTIONS, _section(services_section, "services"), order=50)
    slots.register(SIDEBAR_FOOTER, _section(workspace_footer, "workspace"), order=10)
