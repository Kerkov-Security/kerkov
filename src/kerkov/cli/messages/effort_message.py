from typing import Optional

from rich.markup import escape

from kerkov.cli.messages.user_message import UserMessage


class EffortMessage(UserMessage):
    """Show or change how much the model reasons before it answers."""

    def __init__(self, argument: Optional[str] = None):
        super().__init__()
        self.argument = argument

    async def execute(self, cli):
        from kerkov.providers.effort_command import run_effort_command

        console = cli.console
        try:
            reply = await run_effort_command(
                cli.provder_manager, cli.reasoning_effort_manager, self.argument
            )
        except ValueError as exc:
            console.print(f"[bold red]Error:[/bold red] {escape(str(exc))}")
            console.print()
            return
        mark = "[green]✓[/green] " if reply.changed else ""
        console.print(f"{mark}[bold]{escape(reply.title)}[/bold]")
        console.print(f"[dim]{escape(reply.detail)}[/dim]")
        console.print()
