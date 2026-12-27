"""
Skill slash command message types:
/skill, /skill <id>, /skill <id> <args>, /skill search <query>
"""

import asyncio

from rich.table import Table
from rich.text import Text

from kerkov.cli.messages.user_message import UserMessage
from kerkov.context.skills.compatibility import (
    UNDECLARED_REQUIREMENTS,
    compatibility_notes,
    ineligibility_text,
    join_names,
    load_notes,
)
from kerkov.context.skills.listing import source_label
from kerkov.context.skills.models import IneligibilityReason
from kerkov.context.skills.skill_manager import PRIMARY_ROOT_LABEL


def _tool_names(cli) -> set[str]:
    return {tool.name for tool in cli.tools}


class SkillListMessage(UserMessage):
    """Displays all loaded skills in a Rich table."""

    async def execute(self, cli):
        console = cli.console
        skills = cli.skill_manager.list_skills()

        if not skills:
            console.print("[dim]No skills loaded.[/dim]")
            console.print()
            return

        # Only worth a column when a skill came from outside the main root.
        show_source = any(entry.source != PRIMARY_ROOT_LABEL for entry in skills)

        table = Table(title="Available Skills", border_style="cyan")
        table.add_column("Name", style="bold cyan")
        table.add_column("Description")
        table.add_column("Difficulty", style="dim")
        table.add_column("Category", style="dim")
        table.add_column("Status", style="dim")
        if show_source:
            table.add_column("Source", style="dim")

        for entry in skills:
            difficulty = ""
            category = ""
            if entry.kerkov:
                difficulty = entry.kerkov.difficulty or ""
                category = entry.kerkov.category or ""

            unmet = ineligibility_text(cli.skill_manager.check_eligibility(entry))
            if not entry.requirements_declared:
                status = Text(UNDECLARED_REQUIREMENTS, style="dim")
            elif unmet:
                status = Text(unmet, style="yellow")
            else:
                status = Text("ready", style="green")

            # Frontmatter values are the skill author's text, not Rich markup.
            row = [
                entry.name,
                Text.assemble(
                    entry.description,
                    *(
                        (f"\n{note}", "dim")
                        for note in compatibility_notes(entry, _tool_names(cli))
                    ),
                ),
                Text(difficulty),
                Text(category),
                status,
            ]
            if show_source:
                row.append(await asyncio.to_thread(source_label, entry))
            table.add_row(*row)

        console.print()
        console.print(table)
        console.print()

        for collision in cli.skill_manager.collisions():
            # `escape()` would drop the separator in a Windows path like `C:\[x]`.
            console.print(Text.assemble(("Shadowed: ", "yellow"), collision.describe()))
        if cli.skill_manager.collisions():
            console.print()

        console.print(
            "[dim]Use /skill <name> [args] to load a skill, /skill search <query> to "
            "search, /skill reload to pick up changes[/dim]"
        )
        console.print()


class SkillReloadMessage(UserMessage):
    """Rescans the skill directories and reports what changed."""

    async def execute(self, cli):
        report = await cli.reload_skills()
        for line in report.lines():
            style = "yellow" if line.startswith(("Problem", "Shadowed")) else ""
            cli.console.print(Text(line, style=style))
        cli.console.print()


class SkillLoadMessage(UserMessage):
    """Loads a skill and sends its content to the LLM."""

    def __init__(self, skill_id: str, skill_args: str | None = None):
        self.skill_id = skill_id
        self.skill_args = skill_args

    async def execute(self, cli):
        console = cli.console
        entry = cli.skill_manager.get_skill(self.skill_id)

        if not entry:
            console.print(f"[red]Skill '{self.skill_id}' not found.[/red]")
            console.print()
            return

        if not entry.user_invocable:
            console.print(
                f"[yellow]Skill '{self.skill_id}' is not user-invocable.[/yellow]"
            )
            console.print()
            return

        required_credentials = (
            entry.kerkov.requires.credentials
            if entry.kerkov
            and entry.kerkov.requires
            and entry.kerkov.requires.credentials
            else []
        )
        if required_credentials:
            ensured = await cli.credentials.ensure_environment_credentials(
                required_credentials,
                cli.prompt_for_credential,
                context=f"skill '{entry.name}'",
            )
            if not ensured.ready:
                assert ensured.missing is not None
                console.print(
                    f"[yellow]Skill loading cancelled: "
                    f"{ensured.missing.env_var} is required.[/yellow]"
                )
                console.print()
                return
            for _, save_result in ensured.saved:
                if save_result.warning:
                    console.print(f"[yellow]{save_result.warning}[/yellow]")

        eligibility = cli.skill_manager.check_eligibility(entry)
        if eligibility.missing_bins:
            missing = join_names(eligibility.missing_bins)
            console.print(
                Text(f"Warning: Missing required binaries: {missing}", style="yellow")
            )
        if IneligibilityReason.NEEDS_ELEVATION in eligibility.reasons:
            console.print(Text("Warning: needs elevated privileges", style="yellow"))
        notes = load_notes(entry, _tool_names(cli))
        for note in notes:
            console.print(Text(note, style="dim"))

        loaded_msg = f"[dim]Loaded skill: {entry.name}"
        if self.skill_args:
            loaded_msg += f" | args: {self.skill_args}"
        loaded_msg += "[/dim]"
        console.print(loaded_msg)

        prompt = (
            f"I've loaded the skill '{entry.name}': {entry.description}\n\n"
            f"Skill directory: `{entry.skill_dir}`\n\n"
            + "".join(f"- {note}\n" for note in notes)
            + ("\n" if notes else "")
            + f"Skill instructions:\n\n{cli.skill_manager.load_skill(entry.name)}"
        )
        if self.skill_args:
            prompt += (
                "\n\n"
                f"User-provided skill input:\n\n{self.skill_args}\n\n"
                "Apply the skill to that input."
            )
        await cli.get_response(prompt)


class SkillSearchMessage(UserMessage):
    """Searches skills by keyword and displays results."""

    def __init__(self, query: str):
        self.query = query

    async def execute(self, cli):
        console = cli.console
        results = cli.skill_manager.search(query=self.query)

        if not results:
            console.print(f"[dim]No skills matched '{self.query}'[/dim]")
            console.print()
            return

        console.print(f"[bold]Skills matching '{self.query}':[/bold]")
        for entry in results:
            difficulty = ""
            if entry.kerkov and entry.kerkov.difficulty:
                difficulty = f" [{entry.kerkov.difficulty}]"
            console.print(
                Text.assemble(
                    "  ",
                    (entry.name, "cyan"),
                    f": {entry.description}{difficulty}",
                    *(
                        (f"\n    {note}", "dim")
                        for note in compatibility_notes(entry, _tool_names(cli))
                    ),
                )
            )

        console.print()
        console.print("[dim]Use /skill <name> [args] to load a skill[/dim]")
        console.print()
