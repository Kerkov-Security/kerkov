from typing import Optional

from rich.markup import escape

from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.session.continuation_command import run_continuation_command


class ContinuationMessage(UserMessage):
    """Show or change whether the assistant carries on without being told to."""

    def __init__(self, argument: Optional[str] = None):
        super().__init__()
        self.argument = argument

    async def execute(self, cli):
        console = cli.console
        try:
            reply = run_continuation_command(
                cli.continuation_manager,
                self.argument,
                one_shot=cli._non_interactive,
            )
        except ValueError as exc:
            cli._record_one_shot_failure()
            console.print(f"[bold red]Error:[/bold red] {escape(str(exc))}")
            console.print()
            return
        mark = "[green]✓[/green] " if reply.changed else ""
        console.print(f"{mark}[bold]{escape(reply.title)}[/bold]")
        console.print(f"[dim]{escape(reply.detail)}[/dim]")
        console.print()
