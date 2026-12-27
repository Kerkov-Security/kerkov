"""`/skill install`, `/skill update` and `/skill remove`: reviewed by the operator."""

from __future__ import annotations

import asyncio
import contextlib
from typing import (
    TYPE_CHECKING,
    AsyncIterator,
    Callable,
    List,
    Optional,
    TypeVar,
)

from rich.text import Text

from kerkov.cli.messages.user_message import UserMessage
from kerkov.context.skills.compatibility import load_notes, plain_text, visible_text
from kerkov.context.skills.install_record import (
    InstallRecord,
    edited_files,
    hash_files,
)
from kerkov.context.skills.skill_installer import (
    SkillChange,
    SkillInstaller,
    SkillInstallError,
    SkillSource,
)
from kerkov.core.cancellable_task import InterruptedByUser, run_interruptible
from kerkov.core.tool_output import format_bytes

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI

T = TypeVar("T")

INSTALL_USAGE = (
    "Use /skill install <owner/repo | GitHub URL> [skill] [--ref <branch|tag|commit>], "
    "/skill update <name> [--ref <branch|tag|commit>] or /skill remove <name>."
)
MAX_SCRIPTS_IN_QUESTION = 12


def _say(cli: KerkovCLI, line: str, style: str = "") -> None:
    # Everything here may quote a repository, so none of it is Rich markup.
    cli.console.print(Text(line, style=style))


@contextlib.asynccontextmanager
async def _interruptible(
    cli: KerkovCLI, staging: contextlib.AbstractAsyncContextManager[T]
) -> AsyncIterator[T]:
    """Enter `staging`, letting the operator stop the download it starts with."""
    change = await run_interruptible(staging.__aenter__(), cli.input_manager)
    try:
        # A stop can land just as the download ends; it still wins.
        if cli.input_manager.interrupt_requested.is_set():
            raise InterruptedByUser()
        yield change
    finally:
        await staging.__aexit__(None, None, None)


class SkillInstallMessage(UserMessage):
    """One install, update or removal, from the operator's typed command."""

    def __init__(self, action: str, arguments: List[str]) -> None:
        self.action = action
        self.arguments = arguments

    @classmethod
    def handles(cls, parts: List[str]) -> bool:
        return len(parts) > 1 and parts[1].lower() in ("install", "update", "remove")

    async def execute(self, cli: KerkovCLI) -> None:
        if cli._non_interactive:
            # The review is the point; a one-shot run has nobody to give it.
            _say(cli, f"/skill {self.action} needs an interactive session.", "red")
            cli._record_one_shot_failure()
            return
        try:
            names, ref = self._parse()
            installer = SkillInstaller()
            if await installer.settle():
                _say(cli, "Restored a skill that an interrupted update set aside.")
                await cli.reload_skills()
            if self.action == "install":
                await self._install(cli, installer, names, ref)
            elif self.action == "update":
                await self._update(cli, installer, names[0], ref)
            else:
                await self._remove(cli, installer, names[0])
        except InterruptedByUser:
            cli.input_manager.reset_interrupt()
            _say(cli, "Stopped. Nothing was changed.", "yellow")
        except (SkillInstallError, OSError) as exc:
            for line in str(exc).splitlines():
                _say(cli, line, "red")
        cli.console.print()

    def _parse(self) -> tuple[List[str], Optional[str]]:
        names, ref = list(self.arguments), None
        if "--ref" in names and self.action != "remove":
            at = names.index("--ref")
            if at + 1 >= len(names):
                raise SkillInstallError(INSTALL_USAGE)
            ref = names[at + 1]
            del names[at : at + 2]
        most = 2 if self.action == "install" else 1
        if not 1 <= len(names) <= most or any(n.startswith("-") for n in names):
            raise SkillInstallError(INSTALL_USAGE)
        return names, ref

    async def _install(
        self,
        cli: KerkovCLI,
        installer: SkillInstaller,
        names: List[str],
        ref: Optional[str],
    ) -> None:
        source = SkillSource.parse(names[0])
        wanted = names[1] if len(names) > 1 else None
        _say(cli, "Downloading for review; nothing is installed yet.", "dim")
        async with _interruptible(
            cli, installer.install(source, wanted, ref, cli.skill_manager)
        ) as change:
            self._show_source(cli, change)
            hidden = cli.skill_manager.get_skill(change.record.name)
            if hidden is not None:
                _say(cli, f"This will hide {hidden.file_path}.", "yellow")
            self._show_files(cli, change)
            if await self._confirmed(cli, change, "Install"):
                await installer.apply(change)
                await self._finished(cli, f"Installed {change.record.name}")

    async def _update(
        self, cli: KerkovCLI, installer: SkillInstaller, name: str, ref: Optional[str]
    ) -> None:
        _say(cli, "Checking for a newer version.", "dim")
        async with _interruptible(cli, installer.update(name, ref)) as change:
            if change is None:
                _say(cli, f"{name} is already at that commit; nothing to update.")
                return
            assert change.previous is not None
            self._show_source(cli, change)
            _say(cli, f"Installed now: {change.previous.commit}")
            _say(cli, f"Compare: {change.compare_url}")
            for line in change.diff or ["The skill's own files did not change."]:
                style = {"+": "green", "-": "red", "@": "cyan"}.get(line[:1], "")
                _say(cli, line, style)
            self._show_files(cli, change)
            self._warn_edits(cli, change.edits)
            if await self._confirmed(cli, change, "Update"):
                await installer.apply(change)
                await self._finished(cli, f"Updated {name}")

    async def _remove(
        self, cli: KerkovCLI, installer: SkillInstaller, name: str
    ) -> None:
        record: InstallRecord = installer.record(name)
        directory = installer.root / name
        files = await asyncio.to_thread(hash_files, directory)
        self._warn_edits(cli, edited_files(files, record))
        chosen = await cli.input_manager.choose(
            f"Remove {name} ({record.label}) from {directory}?",
            [("remove", f"Remove {name}"), ("cancel", "Cancel")],
            default="cancel",
        )
        if chosen != "remove":
            _say(cli, "Nothing was removed.")
            return
        await installer.remove(name, record, files)
        await self._finished(cli, f"Removed {name}")

    def _show_source(self, cli: KerkovCLI, change: SkillChange) -> None:
        record, entry = change.record, change.entry
        say: Callable[[str], None] = lambda line: _say(cli, visible_text(line))
        say(f"{entry.name}: {entry.description}")
        say(f"Source: {record.url} ({record.ref or 'default branch'})")
        say(f"Commit: {record.commit}")
        say(f"Review: {record.tree_url}")
        for note in load_notes(entry, {tool.name for tool in cli.tools}):
            say(note)

    def _show_files(self, cli: KerkovCLI, change: SkillChange) -> None:
        total = format_bytes(sum(change.sizes.values()))
        _say(cli, f"Files: {len(change.sizes)}, {total}")
        for name, size in sorted(change.sizes.items()):
            script = name in change.scripts
            label = "script  " if script else "        "
            line = visible_text(f"  {label}{name} ({format_bytes(size)})")
            _say(cli, line, "yellow" if script else "dim")
        _say(
            cli,
            "Installing runs none of these files and installs no dependencies. The "
            "model may ask to run scripts later, under your approval rules.",
            "dim",
        )

    def _warn_edits(self, cli: KerkovCLI, edits: List[str]) -> None:
        if edits:
            listed = plain_text(", ".join(edits), 500)
            _say(cli, f"Local edits will be lost: {listed}", "yellow")

    async def _confirmed(self, cli: KerkovCLI, change: SkillChange, verb: str) -> bool:
        """Ask, repeating what matters: a dialog may cover the review above."""
        shown = change.scripts[:MAX_SCRIPTS_IN_QUESTION]
        hidden = len(change.scripts) - len(shown)
        scripts = ", ".join(shown) + (f" and {hidden} more" if hidden else "")
        question = visible_text(
            f"{verb} {change.record.name} from {change.record.label}? "
            f"{len(change.sizes)} files; scripts: {scripts or 'none'}"
        )
        chosen = await cli.input_manager.choose(
            question,
            [("yes", f"{verb} {change.record.name}"), ("cancel", "Cancel")],
            default="cancel",
        )
        if chosen != "yes":
            _say(cli, "Nothing was changed.")
        return chosen == "yes"

    async def _finished(self, cli: KerkovCLI, outcome: str) -> None:
        _say(cli, f"✓ {outcome}", "green")
        report = await cli.reload_skills()
        for line in report.lines():
            _say(cli, line, "dim")
