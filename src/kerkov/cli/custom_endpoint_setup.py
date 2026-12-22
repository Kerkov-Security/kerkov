"""Interactive setup for an operator-supplied OpenAI-compatible endpoint."""

import asyncio
from dataclasses import dataclass, field
from html import escape as escape_html
from typing import List, Mapping, Optional, Tuple

from prompt_toolkit.formatted_text import AnyFormattedText
from rich.console import Console
from rich.markup import escape as escape_rich_markup

from kerkov.cli.input_manager import InputManager
from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import CredentialManager
from kerkov.core.custom_endpoint import (
    CUSTOM_PROVIDER,
    custom_credential_spec,
    custom_endpoint_key,
    endpoint_origin,
    normalize_custom_base_url,
)
from kerkov.providers.model_catalog import ModelCatalogError
from kerkov.providers.openai_compatible import (
    CATALOG_MISSING_STATUSES,
    OpenAICompatibleProvider,
)

TYPE_MODEL_ID = "Type a model ID…"


@dataclass(frozen=True)
class CustomEndpoint:
    """A checked endpoint. `api_key` is set only when the operator entered one."""

    base_url: str
    model: str
    context_tokens: int
    caches_prompt_prefix: bool = False
    api_key: Optional[str] = None
    # The catalog's per-model windows, so a later `/model` switch keeps its limit.
    context_windows: Mapping[str, int] = field(default_factory=dict, compare=False)

    @property
    def settings(self) -> dict[str, str]:
        """The non-secret values saved for later sessions."""
        return {
            "CUSTOM_BASE_URL": self.base_url,
            "DEFAULT_CUSTOM_MODEL": self.model,
            "CUSTOM_CONTEXT_TOKENS": str(self.context_tokens),
            "CUSTOM_CACHES_PROMPT_PREFIX": str(self.caches_prompt_prefix).lower(),
        }

    @property
    def config_overrides(self) -> dict[str, object]:
        return {
            "custom_base_url": self.base_url,
            "default_custom_model": self.model,
            "custom_context_tokens": self.context_tokens,
            "custom_caches_prompt_prefix": self.caches_prompt_prefix,
        }


def parse_token_count(value: str) -> Optional[int]:
    """Parse a positive token count, allowing `128,000` and `128_000`."""
    digits = value.strip().replace(",", "").replace("_", "")
    if not (digits.isascii() and digits.isdigit()):
        return None
    return int(digits) or None


async def prompt_model_id(
    input_manager: InputManager, console: Console, *, default: str = ""
) -> str:
    """Read a model ID for an endpoint with a missing or incomplete catalog."""
    while True:
        value = await input_manager.get_text("<b>Model ID:</b> ", default=default)
        model = value.strip()
        if model and model.isprintable() and not any(c.isspace() for c in model):
            return model
        console.print("[yellow]Enter a model ID without spaces.[/yellow]")


class CustomEndpointSetup:
    """Ask for an endpoint and check it, starting over with the URL on failure."""

    def __init__(
        self,
        input_manager: InputManager,
        console: Console,
        credentials: CredentialManager,
        config: ConfigManager,
    ) -> None:
        self._input = input_manager
        self._console = console
        self._credentials = credentials
        self._config = config
        self._entered_keys: dict[str, str] = {}

    async def run(self) -> CustomEndpoint:
        """Return a checked endpoint; Ctrl-C and Ctrl-D propagate to cancel."""
        self._console.print()
        self._console.print(
            "[bold cyan]Custom OpenAI-compatible endpoint[/bold cyan]\n"
            "[dim]Conversations, findings and captured credentials are sent to "
            "this server. The API key is masked and kept out of chat and logs.[/dim]"
        )
        suggested_url = self._config.custom_base_url or ""
        while True:
            base_url = await self._ask_base_url(suggested_url)
            suggested_url = base_url
            endpoint = await self._check(base_url)
            if endpoint is not None:
                return endpoint

    async def _check(self, base_url: str) -> Optional[CustomEndpoint]:
        origin = endpoint_origin(base_url)
        key = await self._ask_key(base_url, origin)
        provider = OpenAICompatibleProvider(
            api_key=key or "",
            base_url=base_url,
            model="",
            timeout_seconds=self._config.max_timeout_seconds,
            provider_name=CUSTOM_PROVIDER,
            unverified_endpoint=True,
        )
        try:
            models = await asyncio.to_thread(provider.load_catalog)
        except ModelCatalogError as exc:
            if exc.status_code not in CATALOG_MISSING_STATUSES:
                self._report_failure(exc)
                return None
            models = []
            self._console.print(
                "[yellow]This URL has no readable model list, so enter the model ID "
                "yourself. If the URL is wrong, it usually needs to end in "
                "/v1.[/yellow]"
            )
        is_saved_url = base_url == self._config.custom_base_url
        saved_model = self._config.default_custom_model if is_saved_url else None
        provider.set_model(await self._ask_model(models, saved_model))
        self._console.print("[dim]Checking the model with a short request…[/dim]")
        try:
            await asyncio.to_thread(provider.check_model)
        except ModelCatalogError as exc:
            self._report_failure(exc)
            return None
        suggested_window = provider.reported_context_tokens()
        if provider.model == saved_model and self._config.custom_context_tokens:
            suggested_window = self._config.custom_context_tokens
        context_tokens = await self._ask_context_tokens(suggested_window)
        provider.context_tokens = context_tokens
        caches_prompt_prefix = await self._ask_prompt_caching(
            is_saved_url and self._config.custom_caches_prompt_prefix
        )
        if provider.model_selection_notice:
            self._console.print(f"[yellow]{provider.model_selection_notice}[/yellow]")
        return CustomEndpoint(
            base_url=base_url,
            model=provider.model,
            context_tokens=context_tokens,
            caches_prompt_prefix=caches_prompt_prefix,
            api_key=self._entered_keys.get(origin),
            context_windows=provider.reported_context_windows,
        )

    async def _ask_base_url(self, suggested: str) -> str:
        while True:
            value = await self._input.get_text(
                "<b>Endpoint URL</b> (for example https://api.example.com/v1): ",
                default=suggested,
            )
            try:
                return normalize_custom_base_url(value)
            except ValueError as exc:
                self._console.print(f"[yellow]{exc}[/yellow]")
                suggested = value.strip() or suggested

    async def _ask_key(self, base_url: str, origin: str) -> Optional[str]:
        spec = custom_credential_spec(base_url)
        known = self._entered_keys.get(origin) or custom_endpoint_key(
            base_url, self._config, self._credentials
        )
        hint = "Enter keeps the current key" if known else "Enter if none is needed"
        value = await self._input.get_secret(
            f"<b>{escape_html(spec.label)}</b> ({hint}): "
        )
        if value.strip():
            self._entered_keys[origin] = value.strip()
            return value.strip()
        return known

    async def _ask_model(self, models: List[str], saved: Optional[str]) -> str:
        if models:
            options: List[Tuple[str, AnyFormattedText]] = [
                *((model, model) for model in models),
                (TYPE_MODEL_ID, TYPE_MODEL_ID),
            ]
            selected = await self._input.choose(
                "Select a model",
                options,
                default=saved if saved in models else models[0],
            )
            if selected is None:
                raise KeyboardInterrupt
            if selected != TYPE_MODEL_ID:
                return selected
        return await prompt_model_id(self._input, self._console, default=saved or "")

    async def _ask_context_tokens(self, suggested: Optional[int]) -> int:
        self._console.print(
            "[dim]Kerkov compacts the conversation before it fills the context "
            "window. Enter the model's limit, or less to cap cost.[/dim]"
        )
        while True:
            value = await self._input.get_text(
                "<b>Context window in tokens:</b> ",
                default=str(suggested) if suggested else "",
            )
            tokens = parse_token_count(value)
            if tokens is not None:
                return tokens
            self._console.print(
                "[yellow]Enter a whole number of tokens, such as 128000.[/yellow]"
            )

    async def _ask_prompt_caching(self, saved: bool) -> bool:
        self._console.print(
            "[dim]If the service caches a repeated prompt prefix, Kerkov sends the "
            "changing findings ledger last so later turns read from the cache. "
            "Otherwise the ledger stays near the top, where the model weighs it "
            "most.[/dim]"
        )
        selected = await self._input.choose(
            "Does this service cache prompts?",
            [("no", "No, or not sure"), ("yes", "Yes")],
            default="yes" if saved else "no",
        )
        if selected is None:
            raise KeyboardInterrupt
        return selected == "yes"

    def _report_failure(self, exc: ModelCatalogError) -> None:
        self._console.print(f"[yellow]{escape_rich_markup(str(exc))}[/yellow]")
        if exc.status_code in (401, 403):
            self._console.print("[yellow]Check the API key.[/yellow]")
        elif exc.status_code == 404:
            self._console.print(
                "[yellow]Check the model ID and that the URL ends where the API "
                "starts, usually /v1.[/yellow]"
            )
        self._console.print("[dim]Try again, or press Ctrl-C to cancel.[/dim]")
