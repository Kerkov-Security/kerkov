from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.session.autonomy_presets import (
    describe_applied_level,
    parse_autonomy_level,
    preset_for,
)
from kerkov.core.session.verbosity_prompts import apply_verbosity_to_system_prompt


class SwitchAutonomyMessage(UserMessage):
    """Apply a retired autonomy level to the two settings it stood for."""

    def __init__(self, level_str: str):
        super().__init__()
        self.level_str = level_str

    async def execute(self, cli):
        console = cli.console
        level = parse_autonomy_level(self.level_str)
        if level is None:
            console.print(
                f"[bold red]Error:[/bold red] Invalid autonomy level '{self.level_str}'",
                style="bold red",
            )
            console.print(
                "[dim]Valid levels: 1-4 or guided, standard, aggressive, autonomous[/dim]"
            )
            console.print()
            return

        verbosity, approval_mode = preset_for(level)
        cli.verbosity_manager.set(verbosity)
        cli.approval_mode_manager.set(approval_mode)
        console.print()
        console.print(describe_applied_level(level))
        console.print()

        apply_verbosity_to_system_prompt(cli.conversation_history, verbosity)
        cli.engagement_store.update_verbosity(verbosity.value)
        cli.engagement_store.update_approval_mode(approval_mode.value)
