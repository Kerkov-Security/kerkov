#!/usr/bin/env python3
"""
Kerkov - Security-focused conversational AI CLI
Main entry point for the command-line interface
"""

import argparse
import asyncio
import io
import os
import shutil
import sys
from contextlib import AsyncExitStack
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from rich.console import Console
from rich.markup import escape

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI

console = Console()


def _verbosity_name(value: str) -> str:
    """Accept the former level names; anything else is left for `choices`."""
    from kerkov.core.session.verbosity_manager import VerbosityManager

    parsed = VerbosityManager.parse(value)
    return parsed.value if parsed is not None else value


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser without reading process arguments."""
    parser = argparse.ArgumentParser(
        description="Kerkov - Security-focused conversational AI CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Operational Modes (security-team roles):
  red        - Red team: deep exploitation, attack chaining, and evasion
  purple     - Purple team: find, confirm, and report with remediation (default)
  blue       - Blue team: harden, detect, fix and verify; no exploitation

Examples:
  uv run kerkov                    # Start in default Purple mode
  uv run kerkov --sudo             # Run the entire terminal session as root
  uv run kerkov --mode red         # Start in Red mode
  uv run kerkov --mode blue        # Start in Blue mode
  uv run kerkov --continue         # Resume the most recent engagement
  uv run kerkov --resume abc123    # Resume a specific engagement
  uv run kerkov --interface web    # Launch the browser web console
  uv run kerkov --interface tui    # Full-screen terminal interface (experimental)
  uv run kerkov setup opengrep     # Explicitly install optional OpenGrep tooling
  kerkov update                    # Update an installed build to the latest release
        """,
    )

    parser.add_argument(
        "--version", action="version", version=f"kerkov {version('kerkov')}"
    )
    parser.add_argument(
        "--sudo",
        action="store_true",
        help="Run the entire interactive terminal agent and its tools as root via sudo",
    )

    subparsers = parser.add_subparsers(dest="command")
    setup_parser = subparsers.add_parser(
        "setup",
        help="Install or verify an optional local tool",
    )
    setup_parser.add_argument(
        "component",
        choices=["opengrep", "ansible"],
        help="Optional tool to install or verify",
    )
    setup_parser.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        metavar="SECONDS",
        help="Maximum setup time in seconds (default: 600)",
    )
    subparsers.add_parser(
        "update",
        help="Update an installed Kerkov to the latest stable release",
    )

    parser.add_argument(
        "--mode",
        type=str,
        choices=["red", "purple", "blue"],
        default=None,
        help="Startup mode for the CLI or an explicit --interface tui (default: purple)",
    )

    engagement = parser.add_mutually_exclusive_group()
    engagement.add_argument(
        "--continue",
        dest="continue_engagement",
        action="store_true",
        help="Resume the most recent engagement",
    )

    engagement.add_argument(
        "--resume",
        type=str,
        metavar="ENGAGEMENT_ID",
        help="Resume a specific engagement by ID",
    )

    parser.add_argument(
        "--message",
        action="append",
        default=[],
        help="Process a message non-interactively; may be passed multiple times",
    )

    parser.add_argument(
        "--no-welcome",
        action="store_true",
        help="Suppress the welcome panel during non-interactive execution",
    )

    parser.add_argument(
        "--yolo",
        action="store_true",
        help="Skip all tool approval prompts for this run (sugar for --approval yolo)",
    )

    parser.add_argument(
        "--verbosity",
        type=_verbosity_name,
        choices=["quiet", "normal", "detailed"],
        default=None,
        help="How much Kerkov explains while it works (overrides VERBOSITY)",
    )

    parser.add_argument(
        "--approval",
        type=str,
        choices=["strict", "normal", "permissive", "yolo"],
        default=None,
        help="Approval gating (overrides APPROVAL_MODE)",
    )

    parser.add_argument(
        "--interface",
        type=str,
        choices=["cli", "tui", "web"],
        default=None,
        help="Start the terminal CLI, the experimental full-screen TUI, or the "
        "browser web console (overrides the saved preference)",
    )

    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.resume is not None and not args.resume.strip():
        parser.error("--resume requires a nonblank engagement ID")
    if args.sudo:
        # argparse accepts unique prefixes. Elevation must be explicit.
        if "--sudo" not in (sys.argv[1:] if argv is None else argv):
            parser.error("spell out --sudo to request root privileges")
        if args.command or args.message or args.interface == "web":
            parser.error("--sudo is only available for interactive terminal sessions")
        # Never start an elevated server from a saved interface preference.
        args.interface = args.interface or "cli"
    return args


def _ensure_root() -> None:
    """Re-enter the current installation through sudo before loading user state."""
    if os.name != "posix":
        sys.exit("kerkov: --sudo requires a Unix system or WSL")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("kerkov: --sudo requires an interactive terminal")
    if os.geteuid() == 0:
        # Keep configuration discovery out of the caller's working directory.
        try:
            os.chdir(Path.home())
        except OSError as exc:
            sys.exit(f"kerkov: cannot enter root's home directory: {exc}")
        return

    sudo = shutil.which("sudo", path=os.defpath)
    if not sudo:
        sys.exit("kerkov: --sudo requires sudo on the system path")

    # Reuse uv's interpreter without running uv or importing from the current
    # directory as root. Keep --sudo so the elevated process selects the CLI.
    command = [
        sudo,
        "-H",
        "-u",
        "root",
        "--preserve-env=LLM_PROVIDER,DEFAULT_OLLAMA_MODEL,OLLAMA_BASE,"
        "OLLAMA_NUM_CTX,UPDATE_CHECK",
        "--",
        sys.executable,
        "-I",
        "-B",
        "-m",
        "kerkov.cli.main",
        *sys.argv[1:],
    ]
    try:
        os.execv(sudo, command)
    except OSError as exc:
        sys.exit(f"kerkov: could not start sudo: {exc}")


def collect_non_interactive_inputs(args: argparse.Namespace) -> list[str]:
    """Collect one-shot inputs from flags or piped stdin."""
    messages = list(args.message)
    if messages:
        return messages

    if sys.stdin.isatty():
        return []

    return [line.strip() for line in sys.stdin.read().splitlines() if line.strip()]


def _launch_web_console(args: argparse.Namespace) -> int:
    """Start the web console carrying the startup overrides it can honor."""
    from kerkov.cli.interface_selector import (
        launch_web_console,
        web_startup_environment,
    )
    from kerkov.core.session.approval_mode_manager import ApprovalMode

    environment = web_startup_environment(args.approval, args.verbosity, args.yolo)
    if args.message:
        environment["UPDATE_CHECK"] = "false"
    approval = environment.get("APPROVAL_MODE")
    if approval == ApprovalMode.YOLO.value:
        console.print(
            "[bold red]⚠ YOLO mode — tool approvals disabled for this run[/bold red]"
        )

    return launch_web_console(console, environment=environment)


def _launch_tui(args: argparse.Namespace) -> int:
    """Start the experimental full-screen interface."""
    from kerkov.core.session.mode_manager import ModeManager
    from kerkov.tui.launch import TuiLaunchOptions, run_tui

    mode = ModeManager.parse_mode_string(args.mode or "purple")
    if mode is None:
        console.print(f"[bold red]Error:[/bold red] Invalid mode '{args.mode}'")
        return 1
    approval = "yolo" if args.yolo else args.approval
    return run_tui(
        TuiLaunchOptions(
            mode=mode,
            approval_mode=approval,
            verbosity=args.verbosity,
            resume=args.resume,
            continue_latest=args.continue_engagement,
        )
    )


async def _run_cli(
    cli: "KerkovCLI",
    engagement_id: Optional[str] = None,
    non_interactive_inputs: Optional[list[str]] = None,
    show_welcome: bool = True,
) -> None:
    """Bootstrap any resumed engagement and start the interactive loop."""
    cli.warn_ignored_env_settings()
    await cli._initialize_provider()
    async with AsyncExitStack() as cleanup:
        # Unwind in reverse order once the session has settled its agents.
        cleanup.push_async_callback(asyncio.to_thread, cli.close_knowledge_base)
        cleanup.push_async_callback(cli.shutdown_mcp)
        cleanup.push_async_callback(cli.shutdown_processes)
        await _run_session(cli, engagement_id, non_interactive_inputs, show_welcome)


async def _run_session(
    cli: "KerkovCLI",
    engagement_id: Optional[str],
    non_interactive_inputs: Optional[list[str]],
    show_welcome: bool,
) -> None:
    from kerkov.cli.agent_transcript import show_agent_run_if_agent
    from kerkov.core.engagement.engagement_restore import EngagementRestoreError
    from kerkov.core.run_workspace import get_current_workspace
    from kerkov.core.update_check import start_update_check

    if engagement_id:
        if show_agent_run_if_agent(console, cli.engagement_store, engagement_id):
            if non_interactive_inputs:
                sys.exit(1)
            return

        try:
            engagement = await cli.restore_engagement(
                engagement_id, one_shot=bool(non_interactive_inputs)
            )
        except EngagementRestoreError as e:
            console.print(f"[red]Could not resume:[/red] {escape(str(e))}")
            sys.exit(1)
        if engagement is None:
            console.print(f"[red]Engagement '{escape(engagement_id)}' not found.[/red]")
            sys.exit(1)

        console.print(
            f"[green]✓[/green] Resumed engagement [cyan]{escape(engagement_id)}[/cyan] "
            f"({len(engagement.messages)} messages)"
        )
        console.print(f"[dim]Workspace: {escape(str(get_current_workspace()))}[/dim]")

    await cli.start_mcp()
    if not non_interactive_inputs:
        await cli.prompt_missing_mcp_keys()
    if non_interactive_inputs:
        exit_status = await cli.run_non_interactive(
            non_interactive_inputs, show_welcome=show_welcome
        )
        if exit_status:
            sys.exit(exit_status)
    else:
        check = start_update_check(
            cli.config.update_check,
            lambda text: cli.console.print(
                text,
                style="bold yellow",
                markup=False,
                highlight=False,
                soft_wrap=True,
            ),
        )
        try:
            await cli.run()
        finally:
            if check is not None:
                check.cancel()


def _write_captured_output_as_utf8() -> None:
    """Windows gives captured output a legacy code page that cannot encode `→`."""
    if sys.platform != "win32" or os.environ.get("PYTHONIOENCODING"):
        return
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding="utf-8")


def main() -> None:
    """Main entry point for the CLI."""
    _write_captured_output_as_utf8()
    cli: Optional["KerkovCLI"] = None
    try:
        args = parse_args()
        if args.sudo:
            _ensure_root()
            console.print(
                "[bold yellow]Running Kerkov and its tools as root.[/bold yellow]"
            )

        if getattr(args, "command", None) == "setup":
            from kerkov.cli.tool_setup import run_tool_setup

            exit_code = asyncio.run(
                run_tool_setup(
                    args.component,
                    console,
                    timeout_seconds=args.timeout,
                )
            )
            if exit_code:
                sys.exit(exit_code)
            return

        if getattr(args, "command", None) == "update":
            from kerkov.cli.update_command import run_update

            sys.exit(run_update(console))

        non_interactive_inputs = collect_non_interactive_inputs(args)

        from kerkov.cli.interface_selector import (
            prompt_for_interface,
            resolve_interface,
            tui_unavailable_reason,
        )
        from kerkov.core.config_manager import load_user_setting

        wants_cli_session = bool(
            non_interactive_inputs
            or args.continue_engagement
            or args.resume is not None
            or args.mode is not None
        )
        interface = resolve_interface(
            args.interface,
            load_user_setting("INTERFACE"),
            wants_cli_session,
        )
        interactive_terminal = sys.stdin.isatty() and sys.stdout.isatty()
        if interface is None:
            if interactive_terminal:
                try:
                    interface = prompt_for_interface(console)
                except EOFError:
                    console.print("\n[dim]Goodbye![/dim]")
                    return
            else:
                interface = "cli"

        if interface == "web":
            if wants_cli_session:
                console.print(
                    "[bold red]Error:[/bold red] --interface web cannot accept "
                    "--mode, --resume, --continue, --message or piped prompts. "
                    "Use --interface cli or select the conversation and mode in the browser."
                )
                sys.exit(1)
            sys.exit(_launch_web_console(args))

        if interface == "tui":
            reason = tui_unavailable_reason(
                one_shot=bool(non_interactive_inputs),
                interactive_terminal=interactive_terminal,
            )
            if reason is None:
                sys.exit(_launch_tui(args))
            console.print(f"[yellow]{reason}[/yellow]")

        from kerkov.cli.kerkov_cli import KerkovCLI
        from kerkov.core.session.mode_manager import ModeManager

        mode_name = args.mode or "purple"
        mode_type = ModeManager.parse_mode_string(mode_name)
        if mode_type is None:
            console.print(
                f"[bold red]Error:[/bold red] Invalid mode '{mode_name}'",
                style="bold red",
            )
            sys.exit(1)

        cli = KerkovCLI(mode=mode_type)

        from kerkov.core.session.approval_mode_manager import ApprovalMode
        from kerkov.core.session.verbosity_manager import Verbosity

        if args.verbosity:
            cli.verbosity_manager.set(Verbosity(args.verbosity))

        if args.approval:
            try:
                cli.approval_mode_manager.set(ApprovalMode(args.approval))
            except ValueError as e:
                console.print(f"[bold red]Error:[/bold red] {e}", style="bold red")
                sys.exit(1)

        if args.yolo:
            try:
                cli.approval_mode_manager.set(ApprovalMode.YOLO)
                console.print(
                    "[bold red]⚠ YOLO mode — tool approvals disabled for this run[/bold red]"
                )
            except ValueError as e:
                console.print(f"[bold red]Error:[/bold red] {e}", style="bold red")
                sys.exit(1)

        # Handle --continue / --resume flags
        engagement_id = None
        if args.continue_engagement:
            engagement_id = cli.engagement_store.get_latest_engagement_id()
            if not engagement_id:
                console.print("[yellow]No previous engagements found.[/yellow]")
        elif args.resume:
            engagement_id = args.resume

        asyncio.run(
            _run_cli(
                cli,
                engagement_id,
                non_interactive_inputs=non_interactive_inputs,
                show_welcome=not args.no_welcome,
            )
        )
    except KeyboardInterrupt:
        console.print("\n[dim]Goodbye![/dim]")
        if cli is not None:
            cli.print_resume_command()


if __name__ == "__main__":
    main()
