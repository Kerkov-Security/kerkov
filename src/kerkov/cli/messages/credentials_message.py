"""CLI credential status, entry, and removal commands."""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import Any, Optional

from rich.markup import escape

from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.config_manager import ConfigManager, get_config
from kerkov.core.credentials import (
    ANTHROPIC_API_KEY,
    DEEPSEEK_API_KEY,
    GEMINI_API_KEY,
    NVIDIA_API_KEY,
    OPENROUTER_API_KEY,
    TAVILY_API_KEY,
    ZAP_API_KEY,
    CredentialManager,
    CredentialSpec,
    credential_spec_from_name,
    credential_storage_description,
)
from kerkov.core.custom_endpoint import (
    CUSTOM_PROVIDER,
    custom_credential_spec,
    endpoint_host,
    environment_key_applies,
    is_custom_provider,
)
from kerkov.providers.codex import ChatGPTPlanProvider
from kerkov.providers.codex.auth import (
    CodexTokenManager,
    codex_auth_state_is_configured,
    normalize_codex_state_path,
)
from kerkov.providers.codex.plan_auth import (
    EMAIL,
    load_plan_state,
    plan_state_is_signed_in,
    resolve_plan_state_path,
)
from kerkov.providers.codex.sign_in import SIGN_IN_LABELS, CodexSignIn

DISPLAY_CREDENTIALS = [
    ("anthropic", ANTHROPIC_API_KEY),
    ("gemini", GEMINI_API_KEY),
    ("nvidia", NVIDIA_API_KEY),
    ("openrouter", OPENROUTER_API_KEY),
    ("deepseek", DEEPSEEK_API_KEY),
    ("tavily", TAVILY_API_KEY),
    ("zap", ZAP_API_KEY),
]


def active_custom_url(cli: Any) -> Optional[str]:
    """The URL of the active custom endpoint, or None if custom is not active."""

    if cli.current_provider_name() != CUSTOM_PROVIDER:
        return None
    base_url = getattr(cli.provder_manager.provider, "base_url", None)
    return base_url if isinstance(base_url, str) and base_url else None


class CredentialTargets:
    """Credential names resolved once against the custom endpoint in use.

    The active custom provider's URL wins over the configured one, which the
    environment can pin to a different endpoint than the one setup switched to.
    """

    def __init__(self, cli: Any) -> None:
        self.credentials: CredentialManager = cli.credentials
        self.config = get_config(reload=True)
        self.custom_url = active_custom_url(cli) or self.config.custom_base_url

    def custom_spec(self) -> Optional[CredentialSpec]:
        """The custom endpoint's key, or None if no endpoint is set up."""

        if not self.custom_url:
            return None
        try:
            return custom_credential_spec(self.custom_url)
        except ValueError:
            return None

    def display(self) -> list[tuple[str, CredentialSpec]]:
        """Every credential to list, with the custom endpoint's if it is set up."""

        custom = self.custom_spec()
        return DISPLAY_CREDENTIALS + ([(CUSTOM_PROVIDER, custom)] if custom else [])

    def find(self, name: str) -> Optional[CredentialSpec]:
        if is_custom_provider(name):
            return self.custom_spec()
        return credential_spec_from_name(name)

    def reads_environment(self, target: str) -> bool:
        """Whether `target`'s environment variable supplies its key.

        `CUSTOM_API_KEY` belongs only to the origin of its own `CUSTOM_BASE_URL`,
        so another endpoint does not count it.
        """

        if not is_custom_provider(target):
            return True
        return bool(self.custom_url) and environment_key_applies(
            self.custom_url, self.config
        )

    def source(self, target: str, spec: CredentialSpec) -> Optional[str]:
        """Where `target`'s key comes from, or None if it has none."""

        return self.credentials.source(spec, environment=self.reads_environment(target))

    def delete(self, target: str, spec: CredentialSpec) -> Optional[str]:
        """Remove `target`'s stored key, returning a warning if one remains."""

        return self.credentials.delete(spec, environment=self.reads_environment(target))

    def custom_label(self) -> str:
        """Name the custom endpoint by its host, so the operator sees which one."""

        host = endpoint_host(self.custom_url) if self.custom_url else None
        return f"Custom endpoint ({host})" if host else "Custom endpoint"


def canonical_credential_target(spec: CredentialSpec, fallback: str) -> str:
    """Return the provider/tool name used for active-provider comparisons."""

    if is_custom_provider(fallback):
        return CUSTOM_PROVIDER
    for target, known_spec in DISPLAY_CREDENTIALS:
        if spec == known_spec:
            return target
    return fallback


def codex_sign_in_paths(cli: Any) -> dict[CodexSignIn, Path]:
    """The saved file of each Codex sign-in that is signed in."""

    config = _current_config(cli)
    configured = getattr(config, "codex_state_path", None)
    if not configured:
        return {}
    files = {CodexSignIn.BROWSER: Path(configured)}
    with suppress(OSError, ValueError):
        files[CodexSignIn.PLAN] = resolve_plan_state_path(
            configured, getattr(config, "codex_plan_state_path", None)
        )
    active = active_codex_sign_in(cli)
    if active is not None:
        manager = getattr(cli.provder_manager.provider, "token_manager", None)
        if isinstance(manager, CodexTokenManager):
            files[active] = _file_in_use(files.get(active), manager)

    paths = {}
    for sign_in, path in files.items():
        # One unreadable file must not hide the other sign-in.
        with suppress(OSError, ValueError):
            if (
                plan_state_is_signed_in(load_plan_state(path))
                if sign_in is CodexSignIn.PLAN
                else codex_auth_state_is_configured(path)
            ):
                paths[sign_in] = path
    return paths


def _current_config(cli: Any) -> Any:
    """Settings as they are now; `cli.config` keeps the ones from startup."""

    config = getattr(cli, "config", None)
    if isinstance(config, ConfigManager):
        with suppress(OSError, ValueError):
            return get_config(reload=True)
    return config


def _file_in_use(configured: Optional[Path], manager: CodexTokenManager) -> Path:
    """The active provider's own file, which settings may no longer name."""

    if configured and normalize_codex_state_path(configured) == manager.state_path:
        return configured
    return manager.state_path


def active_codex_sign_in(cli: Any) -> Optional[CodexSignIn]:
    if cli.current_provider_name() != "codex":
        return None
    if isinstance(cli.provder_manager.provider, ChatGPTPlanProvider):
        return CodexSignIn.PLAN
    return CodexSignIn.BROWSER


async def disconnect_active_provider(
    cli: Any, target: str, sign_in: Optional[CodexSignIn] = None
) -> bool:
    """Disconnect an active provider after its local credential is removed.

    With `sign_in`, Codex stays connected if it uses the other sign-in.
    """

    if cli.current_provider_name() != target:
        return False
    if sign_in is not None and active_codex_sign_in(cli) is not sign_in:
        return False
    cli.provder_manager.clear_provider()
    await cli._reconfigure_context_for_provider()
    return True


class CredentialsMessage(UserMessage):
    """Manage credentials without accepting secret values in command text."""

    def __init__(
        self,
        action: str = "status",
        target: str = "",
        *,
        session_only: bool = False,
    ) -> None:
        self.action = action
        self.target = target
        self.session_only = session_only

    async def execute(self, cli) -> None:
        if self.action == "status":
            self._show_status(cli)
            return
        if self.action not in {"set", "remove"}:
            cli.console.print(
                "[bold red]Error:[/bold red] Use `/auth`, "
                "`/auth set <name> [--session]`, or `/auth remove <name>`. "
                "Never place an API key directly in the command."
            )
            cli.console.print()
            return

        targets = CredentialTargets(cli)
        spec = targets.find(self.target)
        if spec is None and is_custom_provider(self.target):
            cli.console.print(
                "[yellow]No custom endpoint is set up. Run `/provider custom` "
                "first.[/yellow]"
            )
            cli.console.print()
            return
        if spec is None:
            cli.console.print(
                f"[bold red]Error:[/bold red] Unknown credential target "
                f"'{self.target}'. Use anthropic, gemini, nvidia, openrouter, "
                "deepseek, custom, tavily, zap, or an uppercase profile variable "
                "such as HTB_API_TOKEN."
            )
            cli.console.print()
            return

        if self.action == "remove":
            target = canonical_credential_target(
                spec,
                self.target.strip().lower(),
            )
            warning = targets.delete(target, spec)
            disconnected = await disconnect_active_provider(cli, target)
            cli.console.print(f"[green]✓[/green] Cleared available {spec.label}.")
            if warning:
                cli.console.print(f"[yellow]{warning}[/yellow]")
            if disconnected:
                cli.console.print(
                    "[dim]The active provider was disconnected. Run /provider to "
                    "choose another provider or sign in again.[/dim]"
                )
            cli.console.print()
            return

        credential_input = await cli.prompt_for_credential(
            spec,
            persist=not self.session_only,
        )
        if credential_input is None:
            return

        result = cli.credentials.save(
            spec,
            credential_input.value,
            persist=credential_input.persist,
        )
        if result.warning:
            cli.console.print(f"[yellow]{result.warning}[/yellow]")
        elif result.persisted:
            cli.console.print(
                f"[green]✓[/green] {spec.label} saved in the "
                f"{credential_storage_description(result.storage)}."
            )
        else:
            cli.console.print(f"[green]✓[/green] {spec.label} stored for this session.")
        cli.console.print()

    @staticmethod
    def _show_status(cli) -> None:
        cli.console.print()
        cli.console.print("[bold]Credentials:[/bold]")
        targets = CredentialTargets(cli)
        for name, spec in targets.display():
            source = targets.source(name, spec)
            status = f"configured ({source})" if source else "not configured"
            cli.console.print(f"  - {name}: {status}")
        sign_ins = codex_sign_in_paths(cli)
        active = active_codex_sign_in(cli) if len(sign_ins) > 1 else None
        if not sign_ins:
            cli.console.print("  - codex: not configured")
        for sign_in, path in sign_ins.items():
            detail = SIGN_IN_LABELS[sign_in]
            if sign_in is CodexSignIn.PLAN:
                email = load_plan_state(path).get(EMAIL)
                detail += f", {escape(email)}" if email else ""
            suffix = " — in use" if sign_in is active else ""
            cli.console.print(f"  - codex: configured ({detail}){suffix}")
        cli.console.print()
