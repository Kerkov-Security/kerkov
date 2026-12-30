"""`exec` and `process`: the command in the header, its output in the body."""

from __future__ import annotations

from typing import Optional

from kerkov.tui.runtime.store import ToolRow
from kerkov.tui.widgets.tools.card import ToolCard
from kerkov.tui.widgets.tools.line import call_summary
from kerkov.tui.widgets.tools.registry import ToolRenderer, ToolWidget

COMMAND_KEYS = ("command", "cmd")
EXIT_CODE_KEYS = ("exit_code", "returncode", "exit_status")


class ExecToolCard(ToolCard):
    def main_argument(self) -> str:
        params = self.row.params
        for key in COMMAND_KEYS:
            value = params.get(key)
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())
        if self.row.name == "process":
            action = params.get("action")
            session = params.get("session_id")
            command = params.get("text") if action == "run" else None
            parts = [str(part) for part in (action, session, command) if part]
            if parts:
                return " ".join(" ".join(parts).split())
        return call_summary(self.row)

    def footer_note(self) -> Optional[str]:
        metadata = self.row.metadata
        for key in EXIT_CODE_KEYS:
            if key in metadata and metadata[key] not in (None, 0):
                return f"exit {metadata[key]}"
        return None


class ExecRenderer(ToolRenderer):
    def create(self, row: ToolRow) -> ToolWidget:
        return ExecToolCard(row)
