"""Interactive local credential removal."""

from __future__ import annotations

import asyncio
from typing import Optional

from kerkov.cli.messages.credentials_message import (
    CredentialTargets,
    canonical_credential_target,
    codex_sign_in_paths,
    disconnect_active_provider,
)
from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.credentials import CredentialSpec
from kerkov.core.custom_endpoint import CUSTOM_PROVIDER
from kerkov.providers.codex.auth import clear_codex_auth_state
from kerkov.providers.codex.plan_auth import sign_out_of_plan
from kerkov.providers.codex.sign_in import (
    SIGN_IN_LABELS,
    CodexSignIn,
    split_sign_in,
)
from kerkov.providers.labels import PROVIDER_LABELS

CREDENTIAL_DISPLAY_NAMES = {
    **PROVIDER_LABELS,
    "tavily": "Tavily",
}


class LogoutMessage(UserMessage):
    """Choose and remove a locally available credential after confirmation."""

    def __init__(self, target: str = "") -> None:
        self.target = target.strip()

    async def execute(self, cli) -> None:
        provider, sign_in = split_sign_in(self.target)
        if provider.lower() in {"codex", "openai-codex"}:
            await self._sign_out_of_codex(cli, sign_in)
            return
        target = self.target.lower()
        targets = CredentialTargets(cli)
        spec: Optional[CredentialSpec] = None
        source: Optional[str] = None

        if target:
            spec = targets.find(self.target)
            if spec is None:
                self._print_unknown_target(cli)
                return
            target = canonical_credential_target(spec, target)
            source = targets.source(target, spec)
        else:
            selected = await self._choose_credential(cli, targets)
            if selected is None:
                return
            target = selected
            if target in {"codex", "codex plan"}:
                chosen = split_sign_in(target)[1] or CodexSignIn.BROWSER
                await self._sign_out_of_codex(cli, chosen)
                return
            spec = targets.find(target)
            if spec is not None:
                source = targets.source(target, spec)

        if not source:
            label = self._display_name(targets, target, spec)
            cli.console.print()
            cli.console.print(
                f"[yellow]{label} has no locally available credential.[/yellow]"
            )
            cli.console.print()
            return

        label = self._display_name(targets, target, spec)
        if not await self._confirm(cli, label):
            return

        assert spec is not None
        try:
            warning = targets.delete(target, spec)
        except OSError as exc:
            self._print_failure(cli, label, exc)
            return

        disconnected = await disconnect_active_provider(cli, target)
        self._print_removed(cli, label, warning, disconnected)

    async def _sign_out_of_codex(self, cli, sign_in: Optional[CodexSignIn]) -> None:
        paths = codex_sign_in_paths(cli)
        if sign_in is None and len(paths) > 1:
            selected = await cli.input_manager.choose(
                "Which Codex sign-in do you want to remove?",
                [(choice.value, SIGN_IN_LABELS[choice]) for choice in paths],
            )
            if selected is None:
                return
            sign_in = CodexSignIn(selected)
        sign_in = sign_in or next(iter(paths), CodexSignIn.BROWSER)
        label = "ChatGPT plan" if sign_in is CodexSignIn.PLAN else "Codex"
        if sign_in not in paths:
            cli.console.print()
            cli.console.print(
                f"[yellow]{label} has no locally available credential.[/yellow]"
            )
            cli.console.print()
            return
        if not await self._confirm(cli, label, sign_in is CodexSignIn.PLAN):
            return

        warning = None
        try:
            if sign_in is CodexSignIn.BROWSER:
                clear_codex_auth_state(paths[sign_in])
            elif not await asyncio.to_thread(sign_out_of_plan, paths[sign_in]):
                warning = (
                    "OpenAI did not confirm that the sign-in was revoked. You can "
                    "disconnect Kerkov in your ChatGPT settings."
                )
        except (OSError, ValueError) as exc:
            self._print_failure(cli, label, exc)
            return
        disconnected = await disconnect_active_provider(cli, "codex", sign_in)
        self._print_removed(cli, label, warning, disconnected)

    @staticmethod
    async def _confirm(cli, label: str, revokes: bool = False) -> bool:
        question = f"Remove local {label} credential?"
        action = f"Remove {label} credential"
        if revokes:
            question = (
                f"Remove local {label} credential and revoke it at OpenAI? "
                "Copies of this sign-in on other machines stop working too."
            )
            action = f"Remove and revoke {label} credential"
        confirmed = await cli.input_manager.choose(
            question,
            [
                ("remove", action),
                ("cancel", "Cancel"),
            ],
            default="cancel",
        )
        return confirmed == "remove"

    @staticmethod
    def _print_failure(cli, label: str, exc: Exception) -> None:
        cli.console.print()
        cli.console.print(
            f"[bold red]Could not remove {label} credential:[/bold red] {exc}"
        )
        cli.console.print()

    @staticmethod
    def _print_removed(
        cli, label: str, warning: Optional[str], disconnected: bool
    ) -> None:
        cli.console.print()
        cli.console.print(f"[green]✓[/green] Cleared managed local {label} credential.")
        if warning:
            cli.console.print(f"[yellow]{warning}[/yellow]")
        if disconnected:
            cli.console.print(
                "[dim]The active provider was disconnected. Run /provider to "
                "choose another provider or sign in again.[/dim]"
            )
        cli.console.print()

    async def _choose_credential(
        self, cli, targets: CredentialTargets
    ) -> Optional[str]:
        options: list[tuple[str, str]] = []
        for target, spec in targets.display():
            source = targets.source(target, spec)
            if source:
                options.append(
                    (
                        target,
                        f"{self._display_name(targets, target, spec)} — {source}",
                    )
                )

        for sign_in in codex_sign_in_paths(cli):
            name = "codex plan" if sign_in is CodexSignIn.PLAN else "codex"
            options.append((name, f"Codex — {SIGN_IN_LABELS[sign_in]}"))

        if not options:
            cli.console.print()
            cli.console.print("[dim]No locally available credentials to remove.[/dim]")
            cli.console.print(
                "[dim]Credentials supplied by custom HTTP profiles can be removed "
                "with /auth remove <PROFILE_ENV_VAR>.[/dim]"
            )
            cli.console.print()
            return None

        return await cli.input_manager.choose(
            "Select a credential to remove",
            options,
        )

    @staticmethod
    def _display_name(
        targets: CredentialTargets, target: str, spec: Optional[CredentialSpec]
    ) -> str:
        if target == CUSTOM_PROVIDER:
            return targets.custom_label()
        if target in CREDENTIAL_DISPLAY_NAMES:
            return CREDENTIAL_DISPLAY_NAMES[target]
        if spec is not None:
            return spec.label
        return target

    @staticmethod
    def _print_unknown_target(cli) -> None:
        cli.console.print()
        cli.console.print(
            "[bold red]Unknown credential target.[/bold red] Use anthropic, "
            "gemini, nvidia, openrouter, deepseek, custom (once set up), tavily, zap, "
            "codex, or an uppercase profile variable such as HTB_API_TOKEN."
        )
        cli.console.print()
