from typing import TYPE_CHECKING, Optional

from prompt_toolkit.formatted_text import AnyFormattedText
from rich.markup import escape

from kerkov.cli.choice_styles import active_choice_label
from kerkov.cli.messages.user_message import UserMessage
from kerkov.models.reasoning_effort import (
    REASONING_EFFORT_DESCRIPTIONS,
    ReasoningEffort,
)

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI


class EffortMessage(UserMessage):
    """Pick, set or show how much the model reasons before it answers."""

    def __init__(self, argument: Optional[str] = None):
        super().__init__()
        self.argument = argument

    async def execute(self, cli: "KerkovCLI") -> None:
        from kerkov.providers.effort_command import run_effort_command

        console = cli.console
        argument = self.argument
        if argument is None and not cli._non_interactive:
            # Cancelling leaves no argument, which reports the level unchanged.
            argument = await self._choose(cli)
        try:
            reply = await run_effort_command(
                cli.provder_manager, cli.reasoning_effort_manager, argument
            )
        except ValueError as exc:
            console.print(f"[bold red]Error:[/bold red] {escape(str(exc))}")
            console.print()
            return
        mark = "[green]✓[/green] " if reply.changed else ""
        console.print(f"{mark}[bold]{escape(reply.title)}[/bold]")
        console.print(f"[dim]{escape(reply.detail)}[/dim]")
        console.print()

    @staticmethod
    async def _choose(cli: "KerkovCLI") -> Optional[str]:
        current = cli.reasoning_effort_manager.current
        width = max(len(effort.value) for effort in ReasoningEffort)
        options: list[tuple[str, AnyFormattedText]] = []
        for effort, description in REASONING_EFFORT_DESCRIPTIONS.items():
            label = f"{effort.value:<{width}}  {description}"
            options.append(
                (
                    effort.value,
                    active_choice_label(label) if effort is current else label,
                )
            )
        return await cli.input_manager.choose(
            "Select a reasoning effort", options, default=current.value
        )
