import asyncio
from typing import TYPE_CHECKING, Optional, cast

from prompt_toolkit.formatted_text import AnyFormattedText
from rich.markup import escape

from kerkov.cli.choice_styles import active_choice_label
from kerkov.cli.custom_endpoint_setup import TYPE_MODEL_ID, prompt_model_id
from kerkov.cli.messages.switch_model_message import SwitchModelMessage
from kerkov.cli.messages.user_message import UserMessage
from kerkov.providers.labels import active_provider_label
from kerkov.providers.model_catalog import ModelCatalogError
from kerkov.providers.openai_compatible import OpenAICompatibleProvider

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI

MODEL_LIST_TIMEOUT_SECONDS = 10


def _custom_catalog_error(exc: Exception) -> str:
    if isinstance(exc, ModelCatalogError):
        return escape(str(exc))
    if isinstance(exc, asyncio.TimeoutError):
        return f"Timed out listing models after {MODEL_LIST_TIMEOUT_SECONDS} seconds."
    return "Could not list models."


async def _checked_model_id(
    cli: "KerkovCLI", provider: OpenAICompatibleProvider
) -> Optional[str]:
    try:
        model = await prompt_model_id(cli.input_manager, cli.console)
    except (KeyboardInterrupt, EOFError):
        return None
    if model == provider.model:
        return model

    candidate = cast(OpenAICompatibleProvider, provider.fork(model))
    cli.console.print("[dim]Checking the model with a short request…[/dim]")
    try:
        await asyncio.to_thread(candidate.check_model)
    except ModelCatalogError as exc:
        cli.console.print(f"[yellow]{escape(str(exc))}[/yellow]")
        return None
    if candidate.model_selection_notice:
        cli.console.print(f"[yellow]{candidate.model_selection_notice}[/yellow]")
    return model


class ModelInfoMessage(UserMessage):

    async def execute(self, cli: "KerkovCLI") -> None:
        console = cli.console

        provider = cli.provder_manager.provider
        if not provider:
            console.print()
            console.print("[bold]Current Model:[/bold] Not configured")
            console.print("[dim]Select a provider first with `/provider <name>`.[/dim]")
            console.print()
            return

        provider_label = active_provider_label(provider)
        current_model = str(provider.get_model_info()["model"])
        routing_enabled = cli.provder_manager.agent_routing_enabled
        routing_mode = "auto (future delegates)" if routing_enabled else "manual"
        effort = cli.reasoning_effort_manager.current.value
        console.print(
            f"[bold]Main conversation model:[/bold] {escape(current_model)} "
            f"[dim]· {effort} effort[/dim]"
        )
        console.print(f"[dim]Agent model routing: {routing_mode}[/dim]")

        custom_provider = (
            provider
            if isinstance(provider, OpenAICompatibleProvider)
            and provider.unverified_endpoint
            else None
        )
        try:
            models = await asyncio.wait_for(
                asyncio.to_thread(provider.list_models),
                timeout=MODEL_LIST_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            if custom_provider is not None:
                console.print(
                    f"[yellow]{_custom_catalog_error(exc)} "
                    "You can still type a model ID.[/yellow]"
                )
                models = [current_model]
            elif isinstance(exc, asyncio.TimeoutError):
                console.print()
                console.print(
                    "[bold yellow]Timed out listing models after "
                    f"{MODEL_LIST_TIMEOUT_SECONDS} seconds.[/bold yellow]"
                )
                console.print(
                    "[dim]Try again later or switch directly with /model <name>.[/dim]"
                )
                console.print()
                return
            else:
                console.print()
                console.print(f"[bold red]Error listing models:[/bold red] {exc}")
                console.print()
                return

        if not models and custom_provider is None:
            console.print()
            console.print(
                "[dim]No models found or provider does not support listing.[/dim]"
            )
            console.print()
            return

        auto_label = "auto — route future delegates"
        auto_option = auto_label if "auto" in models else "auto"
        options: list[tuple[str, AnyFormattedText]] = [
            (
                auto_option,
                active_choice_label(auto_label) if routing_enabled else auto_label,
            ),
        ]
        options.extend(
            (
                model,
                active_choice_label(model) if model == current_model else model,
            )
            for model in models
        )
        if custom_provider is not None:
            options.append((TYPE_MODEL_ID, TYPE_MODEL_ID))
        selected_model = await cli.input_manager.choose(
            f"Select a model for {provider_label}",
            options,
            default=auto_option if routing_enabled else current_model,
        )
        if selected_model is None:
            return

        if selected_model == auto_option:
            await SwitchModelMessage("auto").execute(cli)
            return
        if custom_provider is not None and selected_model == TYPE_MODEL_ID:
            selected_model = await _checked_model_id(cli, custom_provider)
            if selected_model is None:
                return

        if selected_model != current_model or routing_enabled:
            await SwitchModelMessage(selected_model, literal=True).execute(cli)
            return

        console.print()
        console.print(f"[bold]Current Model:[/bold] {escape(current_model)}")
        console.print(f"[dim]Provider: {escape(provider_label)}[/dim]")
        console.print()
        console.print(
            "[dim]Use `/model <name>` to switch directly, or `/model` "
            "to open the picker again. `/model auto` enables routing for "
            "future delegates.[/dim]"
        )
        console.print()
