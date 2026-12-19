import asyncio

from rich.markup import escape

from kerkov.cli.choice_styles import active_choice_label
from kerkov.cli.messages.user_message import UserMessage
from kerkov.providers.labels import active_provider_label

MODEL_LIST_TIMEOUT_SECONDS = 10


class ModelInfoMessage(UserMessage):

    async def execute(self, cli):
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
        console.print(f"[bold]Main conversation model:[/bold] {current_model}")
        console.print(f"[dim]Agent model routing: {routing_mode}[/dim]")

        try:
            models = await asyncio.wait_for(
                asyncio.to_thread(provider.list_models),
                timeout=MODEL_LIST_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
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
        except Exception as exc:
            console.print()
            console.print(f"[bold red]Error listing models:[/bold red] {exc}")
            console.print()
            return

        if not models:
            console.print()
            console.print(
                "[dim]No models found or provider does not support listing.[/dim]"
            )
            console.print()
            return

        auto_label = "auto — route future delegates"
        options = [
            (
                "auto",
                active_choice_label(auto_label) if routing_enabled else auto_label,
            ),
        ] + [
            (
                model,
                active_choice_label(model) if model == current_model else model,
            )
            for model in models
        ]
        selected_model = await cli.input_manager.choose(
            f"Select a model for {provider_label}",
            options,
            default="auto" if routing_enabled else current_model,
        )
        if selected_model is None:
            return

        if selected_model != current_model or routing_enabled:
            from kerkov.cli.messages.switch_model_message import SwitchModelMessage

            await SwitchModelMessage(selected_model).execute(cli)
            return

        console.print()
        console.print(f"[bold]Current Model:[/bold] {current_model}")
        console.print(f"[dim]Provider: {escape(provider_label)}[/dim]")
        console.print()
        console.print(
            "[dim]Use `/model <name>` to switch directly, or `/model` "
            "to open the picker again. `/model auto` enables routing for "
            "future delegates.[/dim]"
        )
        console.print()
