"""Provider onboarding and runtime credential support for the interactive CLI."""

import asyncio
import contextlib
import os
import sys
from abc import ABC, abstractmethod
from html import escape as escape_html
from typing import Callable, Iterator, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from prompt_toolkit.formatted_text import AnyFormattedText
from rich.console import Console
from rich.markup import escape as escape_rich_markup

from kerkov.cli.buffering_sink import BufferingSink
from kerkov.cli.choice_styles import active_choice_label
from kerkov.cli.custom_endpoint_setup import CustomEndpoint, CustomEndpointSetup
from kerkov.cli.input_manager import InputManager
from kerkov.core.config_manager import (
    ConfigManager,
    get_config,
    save_user_setting,
    save_user_settings,
)
from kerkov.core.credentials import (
    CredentialInput,
    CredentialManager,
    CredentialSpec,
    credential_storage_description,
    provider_credential_spec,
)
from kerkov.core.custom_endpoint import (
    CUSTOM_PROVIDER,
    custom_credential_spec,
    is_custom_provider,
)
from kerkov.core.logging.logger_factory import get_logger
from kerkov.providers import (
    CustomEndpointConfigError,
    MissingCodexAuthError,
    MissingCredentialError,
    list_providers,
)
from kerkov.providers.base_provider import BaseLLMProvider
from kerkov.providers.base_provider import provider_name as get_provider_name
from kerkov.providers.codex import (
    ChatGPTPlanProvider,
    run_codex_oauth_browser_login,
    run_plan_browser_login,
)
from kerkov.providers.codex.oauth import CodexLoginFlow
from kerkov.providers.codex.plan_oauth import ChatGPTPlanLoginFlow
from kerkov.providers.codex.provider import CodexProvider
from kerkov.providers.codex.sign_in import (
    CodexSignIn,
    codex_is_signed_in,
    remember_sign_in,
    split_sign_in,
)
from kerkov.providers.labels import (
    active_provider_label,
    configured_provider_id,
    provider_label,
)
from kerkov.providers.openai_compatible import OpenAICompatibleProvider
from kerkov.providers.provider_manager import ProviderManager

logger = get_logger("KerkovCLI")

SETUP_LATER_PROVIDER = "__setup_later__"
CODEX_PLAN_CHOICE = "codex plan"
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"


def _normalize_ollama_base_url(value: str) -> str:
    """Validate and normalize an Ollama API origin."""

    entered = value.strip()
    try:
        parsed = urlsplit(entered)
        parsed.port
    except ValueError as exc:
        raise ValueError("Enter a valid Ollama server URL.") from exc

    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Ollama server URL must start with http:// or https://.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Ollama server URL must not contain a username or password.")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(
            "Ollama server URL must be an origin without a path, query, or fragment."
        )

    return parsed._replace(scheme=parsed.scheme.lower(), path="").geturl()


def _uses_sign_in(
    provider: BaseLLMProvider, config: ConfigManager, sign_in: CodexSignIn
) -> bool:
    """Whether a Codex provider has the sign-in and state file `config` names."""
    if not isinstance(provider, CodexProvider) or provider.token_manager is None:
        return True
    plan = sign_in is CodexSignIn.PLAN
    flow = ChatGPTPlanLoginFlow if plan else CodexLoginFlow
    if isinstance(provider, ChatGPTPlanProvider) != plan:
        return False
    return provider.token_manager.state_path == flow.configured_state_path(config)


def _sign_in_ended(provider: Optional[BaseLLMProvider]) -> bool:
    """Whether a Codex provider is active but its saved sign-in is gone."""
    return (
        isinstance(provider, CodexProvider)
        and provider.token_manager is not None
        and provider.token_manager.signed_out()
    )


class ProviderSetupExtension(ABC):
    """Add provider selection and credential onboarding to a CLI host."""

    config: ConfigManager
    credentials: CredentialManager
    provder_manager: ProviderManager
    input_manager: InputManager
    console: Console
    output_sink: BufferingSink

    async def prompt_for_credential(
        self,
        spec: CredentialSpec,
        persist: bool = True,
    ) -> Optional[CredentialInput]:
        """Collect a credential outside chat using password-style input."""

        output_sink = getattr(self, "output_sink", None)
        status_suspension = (
            output_sink.suspend_status()
            if output_sink is not None
            else contextlib.nullcontext()
        )
        with status_suspension:
            was_watching = self.input_manager.is_watching_for_interrupt
            if was_watching:
                self.input_manager.stop_watching_for_interrupt()

            self.console.print()
            self.console.print(
                f"[bold cyan]{escape_rich_markup(spec.label)} required[/bold cyan]\n"
                "[dim]Input is masked and will not be added to chat history or logs.[/dim]"
            )
            try:
                value = await self.input_manager.get_secret(
                    f"<b>{escape_html(spec.label)}:</b> ",
                )
            except (KeyboardInterrupt, EOFError):
                self.console.print("[yellow]Credential entry cancelled.[/yellow]")
                return None
            finally:
                if was_watching:
                    self.input_manager.reset_interrupt()
                    self.input_manager.start_watching_for_interrupt()

            value = value.strip()
            if not value:
                self.console.print(
                    "[yellow]Credential was empty; nothing changed.[/yellow]"
                )
                return None
            return CredentialInput(value=value, persist=persist)

    async def prompt_for_ollama_base_url(self) -> Optional[str]:
        """Collect an Ollama API endpoint outside normal chat history."""

        output_sink = getattr(self, "output_sink", None)
        status_suspension = (
            output_sink.suspend_status()
            if output_sink is not None
            else contextlib.nullcontext()
        )
        with status_suspension:
            was_watching = self.input_manager.is_watching_for_interrupt
            if was_watching:
                self.input_manager.stop_watching_for_interrupt()

            configured = get_config(reload=True).ollama_base
            default_url = configured or DEFAULT_OLLAMA_BASE_URL
            self.console.print()
            self.console.print(
                "[bold cyan]Ollama server URL required[/bold cyan]\n"
                "[dim]Enter the Ollama API endpoint. For a local server, keep "
                f"{DEFAULT_OLLAMA_BASE_URL}.[/dim]"
            )
            try:
                while True:
                    try:
                        value = await self.input_manager.get_text(
                            "<b>Ollama server URL:</b> ",
                            default=default_url,
                        )
                    except (KeyboardInterrupt, EOFError):
                        self.console.print(
                            "[yellow]Ollama server entry cancelled.[/yellow]"
                        )
                        return None

                    try:
                        return _normalize_ollama_base_url(value or default_url)
                    except ValueError as exc:
                        self.console.print(f"[yellow]{exc}[/yellow]")
                        default_url = value.strip() or default_url
            finally:
                if was_watching:
                    self.input_manager.reset_interrupt()
                    self.input_manager.start_watching_for_interrupt()

    async def prompt_for_custom_endpoint(self) -> Optional[CustomEndpoint]:
        """Collect and check an OpenAI-compatible endpoint outside chat history."""

        setup = CustomEndpointSetup(
            self.input_manager,
            self.console,
            self.credentials,
            get_config(reload=True),
        )
        with self._setup_prompts():
            try:
                return await setup.run()
            except (KeyboardInterrupt, EOFError):
                self.console.print("[yellow]Endpoint setup cancelled.[/yellow]")
                self.console.print()
                return None

    @contextlib.contextmanager
    def _setup_prompts(self) -> Iterator[None]:
        """Pause the status line and interrupt watcher while prompting."""

        output_sink = getattr(self, "output_sink", None)
        with (
            output_sink.suspend_status()
            if output_sink is not None
            else contextlib.nullcontext()
        ):
            was_watching = self.input_manager.is_watching_for_interrupt
            if was_watching:
                self.input_manager.stop_watching_for_interrupt()
            try:
                yield
            finally:
                if was_watching:
                    self.input_manager.reset_interrupt()
                    self.input_manager.start_watching_for_interrupt()

    def _codex_auth_is_configured(self) -> bool:
        """Return whether fresh runtime configuration contains Codex auth."""

        config = get_config(reload=True)
        return bool(config.codex_access_token or config.codex_oauth_refresh_token)

    def _signed_in_to_codex(self, sign_in: CodexSignIn) -> bool:
        if sign_in is CodexSignIn.PLAN:
            return codex_is_signed_in(get_config(reload=True), sign_in)
        return self._codex_auth_is_configured()

    async def prompt_for_codex_login(self) -> bool:
        """Run browser OAuth as part of interactive Codex provider setup."""

        return await self._run_codex_login(
            run_codex_oauth_browser_login,
            "Sign in to Codex with your browser",
            "Codex sign-in",
        )

    async def prompt_for_plan_login(self) -> bool:
        """Sign in to Codex with the documented ChatGPT plan flow."""

        return await self._run_codex_login(
            run_plan_browser_login,
            "Continue with ChatGPT",
            "ChatGPT plan sign-in",
        )

    async def _run_codex_login(
        self,
        login: Callable[[ConfigManager], Tuple[bool, str]],
        action: str,
        name: str,
    ) -> bool:
        output_sink = getattr(self, "output_sink", None)
        status_suspension = (
            output_sink.suspend_status()
            if output_sink is not None
            else contextlib.nullcontext()
        )
        with status_suspension:
            was_watching = self.input_manager.is_watching_for_interrupt
            if was_watching:
                self.input_manager.stop_watching_for_interrupt()

            self.console.print()
            self.console.print(f"[bold cyan]{action}[/bold cyan]")
            self.console.print(
                "[dim]Complete sign-in in the browser, then return here. "
                "Kerkov will activate Codex automatically.[/dim]"
            )
            self.console.print()

            try:
                config = get_config(reload=True)
                success, message = await asyncio.to_thread(
                    login,
                    config,
                )
            except (KeyboardInterrupt, EOFError):
                self.console.print(f"[yellow]{name} cancelled.[/yellow]")
                self.console.print()
                return False
            except Exception as exc:
                logger.error("Codex browser sign-in failed: %s", exc)
                self.console.print(f"[bold red]{name} failed:[/bold red] {exc}")
                self.console.print()
                return False
            finally:
                if was_watching:
                    self.input_manager.reset_interrupt()
                    self.input_manager.start_watching_for_interrupt()

        if not success:
            self.console.print(f"[bold red]{name} failed:[/bold red] {message}")
            self.console.print()
            return False

        self.console.print(f"[green]✓ {message}[/green]")
        self.console.print()
        return True

    async def activate_provider_interactive(
        self,
        provider_name: str,
        *,
        validate_existing: bool = False,
    ) -> bool:
        """Prompt for a missing key, validate it, and activate the provider."""

        provider_name, chosen_sign_in = split_sign_in(provider_name)
        normalized_provider = provider_name.strip().lower()
        is_codex = normalized_provider in {"codex", "openai-codex"}
        codex_login_performed = False
        sign_in = chosen_sign_in or CodexSignIn.BROWSER
        codex_login = self.prompt_for_codex_login
        codex_config: Optional[ConfigManager] = None
        if is_codex:
            codex_config = get_config(reload=True)
            if chosen_sign_in is None:
                sign_in = CodexSignIn(codex_config.codex_sign_in)
            if sign_in is CodexSignIn.PLAN:
                codex_login = self.prompt_for_plan_login
            if not self._signed_in_to_codex(sign_in):
                if not await codex_login():
                    return False
                codex_login_performed = True

        def build_candidate() -> BaseLLMProvider:
            if codex_config is None or (
                chosen_sign_in is None
                and get_config(reload=True).codex_sign_in == sign_in
            ):
                candidate = self.provder_manager.build_provider(provider_name)
            else:
                candidate = self.provder_manager.build_provider(
                    provider_name, config_overrides={"codex_sign_in": sign_in.value}
                )
            # The builder reloads settings, which another session can change at any
            # time; the new ones may name a different account to charge.
            if codex_config and not _uses_sign_in(candidate, codex_config, sign_in):
                raise ValueError(
                    "Codex sign-in settings changed during setup, so the provider "
                    "was not switched. Select Codex again to use the new settings."
                )
            return candidate

        ollama_base: Optional[str] = None
        if normalized_provider == "ollama":
            ollama_base = await self.prompt_for_ollama_base_url()
            if ollama_base is None:
                return False

        spec = provider_credential_spec(provider_name)
        prompted: Optional[CredentialInput] = None
        custom: Optional[CustomEndpoint] = None
        if is_custom_provider(provider_name):
            custom = await self.prompt_for_custom_endpoint()
            if custom is None:
                return False
            if custom.api_key:
                spec = custom_credential_spec(custom.base_url)
                prompted = CredentialInput(custom.api_key, persist=True)
                self.credentials.set_session(spec, prompted.value)
        elif spec is not None and not self.credentials.get(spec):
            prompted = await self.prompt_for_credential(spec, True)
            if prompted is None:
                return False
            self.credentials.set_session(spec, prompted.value)

        try:
            if ollama_base is not None:
                candidate = self.provder_manager.build_provider(
                    provider_name,
                    config_overrides={"ollama_base": ollama_base},
                )
            elif custom is not None:
                candidate = self.provder_manager.build_provider(
                    provider_name,
                    config_overrides=custom.config_overrides,
                )
                if isinstance(candidate, OpenAICompatibleProvider):
                    candidate.remember_context_windows(custom.context_windows)
            else:
                candidate = build_candidate()
        except Exception as exc:
            if prompted is not None and spec is not None:
                self.credentials.forget_session(spec)
            self.console.print(f"[bold red]Error:[/bold red] {exc}")
            self.console.print()
            return False

        # Custom endpoint setup has already checked the URL, key and model.
        if custom is None and (
            prompted is not None
            or validate_existing
            or ollama_base is not None
            or is_codex
        ):
            try:
                valid = await asyncio.to_thread(candidate.validate_connection)
            except Exception:
                valid = False

            # Token presence is not proof of usable authentication. A stale
            # access token or revoked refresh token can build a candidate but
            # fail catalog validation. Recover through the same browser-login
            # path once, then rebuild so it reads the freshly persisted state.
            if not valid and is_codex and not codex_login_performed:
                self.console.print(
                    "[yellow]Stored Codex sign-in could not be validated. "
                    "Starting browser sign-in again.[/yellow]"
                )
                if not await codex_login():
                    return False
                codex_login_performed = True

                try:
                    candidate = build_candidate()
                except Exception as exc:
                    self.console.print(f"[bold red]Error:[/bold red] {exc}")
                    self.console.print()
                    return False

                try:
                    valid = await asyncio.to_thread(candidate.validate_connection)
                except Exception:
                    valid = False

            if not valid:
                if prompted is not None and spec is not None:
                    self.credentials.forget_session(spec)
                self.console.print(
                    f"[bold red]Error:[/bold red] {provider_label(provider_name)} "
                    "could not be validated."
                )
                self.console.print()
                return False

        if prompted is not None and spec is not None:
            save_result = self.credentials.save(
                spec,
                prompted.value,
                persist=prompted.persist,
            )
            if save_result.warning:
                self.console.print(f"[yellow]{save_result.warning}[/yellow]")
            elif save_result.persisted:
                self.console.print(
                    "[dim]Credential saved in the "
                    f"{credential_storage_description(save_result.storage)}.[/dim]"
                )

        if ollama_base is not None:
            try:
                settings_path = save_user_setting("OLLAMA_BASE", ollama_base)
            except Exception:
                self.console.print(
                    "[yellow]The Ollama server URL could not be saved; it will "
                    "remain active for this session only.[/yellow]"
                )
            else:
                self.console.print(
                    f"[dim]Ollama server URL saved in {settings_path}.[/dim]"
                )

        if custom is not None:
            self._save_custom_endpoint(custom.settings)

        self.provder_manager.set_provider(candidate)
        await self._reconfigure_context_for_provider()
        model_selection_notice = getattr(candidate, "model_selection_notice", None)
        if isinstance(model_selection_notice, str) and model_selection_notice:
            self.console.print(f"[yellow]{model_selection_notice}[/yellow]")
        if is_codex:
            sign_in_warning = remember_sign_in(sign_in)
            if sign_in_warning:
                self.console.print(f"[yellow]{sign_in_warning}[/yellow]")
        selected_provider = get_provider_name(candidate)
        try:
            save_user_setting("LLM_PROVIDER", selected_provider)
        except Exception:
            self.console.print(
                "[yellow]The provider preference could not be saved; this "
                "selection is active for this session only.[/yellow]"
            )
        else:
            override = os.getenv("LLM_PROVIDER")
            if (
                override is not None
                and configured_provider_id(override) != selected_provider
            ):
                self.console.print(
                    "[yellow]LLM_PROVIDER in the environment or .env overrides this "
                    "saved selection on restart. Remove that override to use the "
                    "remembered provider.[/yellow]"
                )
        self.console.print(
            "[green]✓[/green] Switched provider to "
            f"{escape_rich_markup(active_provider_label(candidate))}"
        )
        self.console.print()
        return True

    def _save_custom_endpoint(self, settings: Mapping[str, str]) -> None:
        try:
            settings_path = save_user_settings(settings)
        except Exception:
            self.console.print(
                "[yellow]The endpoint could not be saved; it will remain active "
                "for this session only.[/yellow]"
            )
            return
        self.console.print(f"[dim]Endpoint saved in {settings_path}.[/dim]")
        overriding = sorted(
            name
            for name, value in settings.items()
            if os.environ.get(name) not in (None, value)
        )
        if overriding:
            self.console.print(
                f"[yellow]{', '.join(overriding)} in the environment or .env "
                "overrides this setup on restart.[/yellow]"
            )

    async def _initialize_provider(self) -> None:
        """Initialize the LLM provider based on configuration."""

        try:
            self.provder_manager.initialize_provider()
            provider = self.provder_manager.provider

            if not provider:
                configured = self.config.llm_provider
                self.console.print(
                    "[bold yellow]Warning:[/bold yellow] No LLM provider "
                    f"initialized (configured: {configured})."
                )
                self.console.print(
                    "[dim]Use /provider to choose a provider. Selecting Codex "
                    "starts browser sign-in when needed.[/dim]"
                )
                return

            if not await asyncio.to_thread(provider.validate_connection):
                if get_provider_name(provider) == CUSTOM_PROVIDER:
                    detail = (
                        f"{escape_rich_markup(active_provider_label(provider))} could "
                        "not be reached. Start the server and restart Kerkov, or use "
                        "/provider to choose another."
                    )
                else:
                    detail = "The configured LLM provider could not be reached."
                self.console.print(
                    f"[bold yellow]Provider unavailable:[/bold yellow] {detail}"
                )
                self.provder_manager.clear_provider()
                return

            model_selection_notice = getattr(
                provider,
                "model_selection_notice",
                None,
            )
            if isinstance(model_selection_notice, str) and model_selection_notice:
                self.console.print(f"[yellow]{model_selection_notice}[/yellow]")

            self.console.print(
                f"[green]✓[/green] Connected to {provider.model}",
                style="dim",
            )

        except (MissingCredentialError, MissingCodexAuthError) as exc:
            logger.info(
                "Configured provider is waiting for interactive credential setup "
                "(provider=%s)",
                exc.provider_name,
            )
            return
        except CustomEndpointConfigError as exc:
            self.console.print(f"[bold yellow]Provider setup:[/bold yellow] {exc}")
            return
        except Exception as exc:
            configured = self.config.llm_provider
            self.console.print(
                f"[bold red]Error:[/bold red] {str(exc)}", style="bold red"
            )
            if configured_provider_id(configured) == "codex":
                self.console.print(
                    "[dim]Starting without a provider. Select Codex from the "
                    "provider picker to sign in.[/dim]"
                )
                return
            logger.error(
                "Exception occurred in KerkovCLI._initialize_provider: %s", exc
            )
            sys.exit(1)

    def current_provider_name(self) -> Optional[str]:
        """Return the canonical name of the active provider, if configured."""

        provider = self.provder_manager.provider
        if provider is None:
            return None
        return get_provider_name(provider)

    async def select_provider_interactive(
        self,
        *,
        allow_setup_later: bool = False,
    ) -> Optional[str]:
        """Choose a provider, highlighting the active one when present.

        Codex has a row per sign-in. The active one is returned as `codex`, unless
        it has ended and needs a new login; the others name their sign-in where
        both could apply.
        """

        provider = self.provder_manager.provider
        plan_active = isinstance(provider, ChatGPTPlanProvider)
        config = get_config(reload=True)
        plan_selected = plan_active or (
            provider is None and config.codex_sign_in == CodexSignIn.PLAN
        )
        current_provider = self.current_provider_name()
        current_model = None
        if current_provider is not None and provider is not None:
            current_model = str(provider.get_model_info()["model"])
        options: list[tuple[str, AnyFormattedText]] = []
        for provider_name in list_providers():
            label: AnyFormattedText
            is_active = provider_name == current_provider and not plan_active
            if is_active and provider is not None:
                label = active_choice_label(
                    f"{active_provider_label(provider)} — {current_model}"
                )
            elif provider_name == CUSTOM_PROVIDER:
                base_url = config.custom_base_url
                status = "configured" if base_url else "any OpenAI-compatible URL"
                label = f"{provider_label(provider_name, base_url)} — {status}"
            else:
                spec = provider_credential_spec(provider_name)
                if spec is not None:
                    status = (
                        "credential configured"
                        if self.credentials.get(spec)
                        else "API key required"
                    )
                elif provider_name == "ollama":
                    status = "server URL required; no API key"
                elif provider_name == "codex":
                    status = "browser sign-in"
                else:
                    status = "no API key"
                label = f"{provider_label(provider_name)} — {status}"
            options.append((provider_name, label))
            if provider_name == "codex":
                options.append(
                    (CODEX_PLAN_CHOICE, self._plan_choice_label(config, current_model))
                )

        if allow_setup_later:
            options.append(
                (
                    SETUP_LATER_PROVIDER,
                    "Continue without a provider — setup mode",
                )
            )
        default = current_provider or configured_provider_id(self.config.llm_provider)
        selected = await self.input_manager.choose(
            "Select an LLM provider",
            options,
            default=(
                CODEX_PLAN_CHOICE if default == "codex" and plan_selected else default
            ),
        )
        if selected in {None, SETUP_LATER_PROVIDER}:
            return None
        if selected == CODEX_PLAN_CHOICE and plan_active:
            return selected if _sign_in_ended(provider) else current_provider
        if selected == "codex" and (plan_active or _sign_in_ended(provider)):
            return f"codex {CodexSignIn.BROWSER.value}"
        if selected == "codex" and current_provider != "codex":
            # Another session can have saved the plan while the picker was open.
            latest = get_config(reload=True)
            if latest.codex_sign_in == CodexSignIn.PLAN or codex_is_signed_in(
                latest, CodexSignIn.PLAN
            ):
                return f"codex {CodexSignIn.BROWSER.value}"
        return selected

    def _plan_choice_label(
        self, config: ConfigManager, current_model: Optional[str]
    ) -> AnyFormattedText:
        provider = self.provder_manager.provider
        if isinstance(provider, ChatGPTPlanProvider):
            return active_choice_label(
                f"{active_provider_label(provider)} — {current_model}"
            )
        status = (
            "signed in"
            if codex_is_signed_in(config, CodexSignIn.PLAN)
            else "Continue with ChatGPT"
        )
        return f"Codex (ChatGPT plan, preview) — {status}"

    async def _select_startup_provider(self) -> Optional[str]:
        """Offer provider onboarding when startup has no usable default."""

        return await self.select_provider_interactive(allow_setup_later=True)

    def _display_provider_setup_guidance(self) -> None:
        """Explain the usable CLI state after default-provider setup is skipped."""

        self.console.print()
        self.console.print(
            "[bold yellow]No LLM provider is active; Kerkov is in setup mode.[/bold yellow]"
        )
        self.console.print(
            "[dim]Use `/provider` to open the provider picker, or "
            "`/provider <name>` to select one directly. Commands such as "
            "`/help`, `/auth`, and `/q` remain available.[/dim]"
        )
        self.console.print()

    @abstractmethod
    async def _reconfigure_context_for_provider(self) -> None:
        """Reconfigure provider-specific context after activation."""

        raise NotImplementedError
