from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.session.autonomy_presets import AUTONOMY_RETIRED


class AutonomyInfoMessage(UserMessage):
    """Point to the settings that replaced the autonomy levels."""

    async def execute(self, cli):
        console = cli.console
        continuation = cli.continuation_manager.effective(cli._non_interactive)
        console.print()
        console.print(AUTONOMY_RETIRED)
        console.print(
            f"[dim]Now: approval {cli.approval_mode_manager.current.value}, "
            f"continuation {continuation.value}, "
            f"verbosity {cli.verbosity_manager.current.value}[/dim]"
        )
        console.print()
