"""`/browser`: let Kerkov act in the operator's own Chrome or Edge."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.markup import escape

from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.browser.local_browser import LocalBrowserError
from kerkov.core.browser.local_browser_command import (
    BROWSER_APPROVE,
    BROWSER_CACHE_NOTE,
    BROWSER_NEEDS_MCP,
    BROWSER_NOT_CONNECTED,
    BROWSER_STARTING,
    BROWSER_USAGE,
    BrowserCommand,
    browser_status_lines,
    parse_browser_command,
)
from kerkov.core.cancellable_task import InterruptedByUser, run_interruptible

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI


class BrowserMessage(UserMessage):
    """Connect, inspect or disconnect the local browser."""

    def __init__(self, command: BrowserCommand) -> None:
        self.command = command

    @classmethod
    def parse(cls, raw_input: str) -> "BrowserMessage":
        return cls(parse_browser_command(raw_input))

    async def execute(self, cli: "KerkovCLI") -> None:
        action = self.command.action
        if action == "invalid":
            cli._record_one_shot_failure()
            cli.console.print(f"[bold red]Error:[/bold red] {escape(BROWSER_USAGE)}")
        elif action == "status":
            for line in browser_status_lines(cli.local_browser.status()):
                cli.console.print(escape(line))
        elif action == "off":
            await self._off(cli)
        else:
            await self._local(cli)
        cli.console.print()

    async def _local(self, cli: "KerkovCLI") -> None:
        if not cli.config.mcp_enabled:
            cli._record_one_shot_failure()
            cli.console.print(f"[yellow]{BROWSER_NEEDS_MCP}[/yellow]")
            return
        if cli._non_interactive:
            # A one-shot run approves every tool call, and nobody is at the browser.
            cli._record_one_shot_failure()
            cli.console.print(
                "[yellow]The local browser needs an interactive session.[/yellow]"
            )
            return
        cli.console.print(f"[dim]{escape(BROWSER_STARTING)}[/dim]")
        try:
            status = await run_interruptible(
                cli.local_browser.connect(
                    self.command.browser,
                    self.command.profile,
                    on_approval_needed=lambda: cli.console.print(
                        escape(BROWSER_APPROVE)
                    ),
                ),
                cli.input_manager,
            )
            if cli.input_manager.interrupt_requested.is_set():
                # The watcher polls, so approval can finish before it sees the key.
                await cli.local_browser.disconnect()
                raise InterruptedByUser()
        except InterruptedByUser:
            cli.console.print("[yellow]Cancelled. Nothing is connected.[/yellow]")
            return
        except LocalBrowserError as exc:
            cli.console.print(f"[red]{escape(str(exc))}[/red]")
            return
        finally:
            cli.input_manager.reset_interrupt()
            # A retry drops a failed connection, so its tools go even if this fails.
            cli.register_mcp_tools()
        cli.console.print("[green]✓[/green] Local browser connected")
        for line in browser_status_lines(status):
            cli.console.print(escape(line))
        cli.console.print(f"[dim]{BROWSER_CACHE_NOTE}[/dim]")

    async def _off(self, cli: "KerkovCLI") -> None:
        if not await cli.disconnect_local_browser():
            cli.console.print(f"[yellow]{BROWSER_NOT_CONNECTED}[/yellow]")
            return
        cli.console.print(f"[dim]{BROWSER_CACHE_NOTE}[/dim]")
