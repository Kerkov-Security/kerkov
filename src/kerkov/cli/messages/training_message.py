"""Handle local ratings and export commands outside the model conversation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from rich.text import Text

from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.training.review import ACTIONS, FEEDBACK, ReviewError, run_action

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI


class TrainingMessage(UserMessage):
    def __init__(self, action: str, value: str = "") -> None:
        self.action = action
        self.value = value

    @classmethod
    def parse(cls, raw: str, *, feedback: bool) -> TrainingMessage:
        parts = raw.split(maxsplit=2)
        action = parts[1].lower() if len(parts) > 1 else ("" if feedback else "status")
        if action not in (FEEDBACK if feedback else ACTIONS - FEEDBACK):
            return cls("feedback-help" if feedback else "training-help")
        return cls(action, parts[2] if len(parts) > 2 else "")

    async def execute(self, cli: KerkovCLI) -> None:
        if getattr(cli, "agent_focus", None) and cli.agent_focus.agent_id is not None:
            cli.console.print(
                "Use /back to return to the main conversation before reviewing answers."
            )
            return
        if self.action == "feedback-help":
            cli.console.print(
                "Use /feedback good, bad, skip or correct <replacement answer>."
            )
            return
        if self.action == "training-help":
            cli.console.print(
                "Use /training status, review [page], approve <code>, revoke <code> or export."
            )
            return
        try:
            result = await asyncio.to_thread(
                run_action,
                cli.engagement_store,
                tuple(cli.conversation_history),
                self.action,
                self.value,
            )
        except ReviewError as error:
            cli.console.print(Text(str(error), style="yellow"))
            return
        cli.console.print(Text(result.message))
        if self.action in {"good", "correct"}:
            cli.console.print(
                f"Use /training review {result.page} to check the example."
            )
        for row in result.previews:
            status = "Approved" if row.approved else "Pending"
            label = "Correction" if row.corrected else "Answer"
            cli.console.print(Text(f"\n{status}  {row.code}", style="bold"))
            cli.console.print(Text(f"Question\n{row.prompt}\n{label}\n{row.answer}"))
            verb = "revoke" if row.approved else "approve"
            cli.console.print(Text(f"/training {verb} {row.code}", style="cyan"))
        if result.pages > 1:
            cli.console.print(
                f"Page {result.page} of {result.pages}. Use /training review <page>."
            )
