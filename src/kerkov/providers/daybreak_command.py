"""The `/daybreak` command, shared by the terminal and web front ends."""

import asyncio
import os
from dataclasses import dataclass
from typing import Optional

from kerkov.core.config_manager import load_user_setting, save_user_setting
from kerkov.core.logging.logger_factory import get_logger
from kerkov.providers.codex.daybreak import (
    DaybreakChoice,
    parse_daybreak_choice,
    program_label,
)
from kerkov.providers.codex.provider import CodexProvider
from kerkov.providers.provider_manager import ProviderManager
from kerkov.providers.workers import run_provider_worker

CATALOG_TIMEOUT_SECONDS = 15
DAYBREAK_SETTING = "CODEX_DAYBREAK"

logger = get_logger("DaybreakCommand")


@dataclass(frozen=True)
class DaybreakReply:
    title: str
    detail: str
    changed: bool


async def run_daybreak_command(
    manager: ProviderManager, argument: Optional[str]
) -> DaybreakReply:
    """Report or change the setting, raising `ValueError` with a displayable cause."""
    provider = manager.provider
    if not isinstance(provider, CodexProvider):
        raise ValueError(
            "Daybreak works only with the Codex provider. Select Codex first."
        )
    choice = parse_daybreak_choice(argument) if argument else None

    catalog_loaded = None
    if choice in (None, DaybreakChoice.ON):
        # Always reloaded: approval can arrive while Kerkov is running.
        catalog_loaded = await _load_catalog(provider)
        if manager.provider is not provider:
            raise ValueError("The provider changed meanwhile. Run /daybreak again.")
    if choice is DaybreakChoice.ON:
        if not catalog_loaded:
            raise ValueError(
                "Could not load the Codex model list, so Daybreak access is "
                "unconfirmed. The setting is unchanged; try again."
            )
        if provider.offered_daybreak_program() is None:
            raise ValueError(
                f"{provider.daybreak_unavailable_detail()} The setting is unchanged."
            )
    if choice is not None:
        manager.set_daybreak(choice)

    parts = [_describe(provider, catalog_loaded)]
    if choice is None:
        parts.append(_override_notice())
    else:
        parts.append("Applies to new requests; running agents keep their setting.")
        parts.append(_save_choice(choice))
    return DaybreakReply(
        title=f"Daybreak: {provider.daybreak.value}",
        detail=" ".join(part for part in parts if part),
        changed=choice is not None,
    )


def _save_choice(choice: DaybreakChoice) -> str:
    """Remember the choice for later sessions and say whether it will be used."""
    try:
        save_user_setting(DAYBREAK_SETTING, choice.value)
    except (OSError, ValueError) as exc:
        logger.warning("Could not save the Daybreak setting (%s)", type(exc).__name__)
        return "The setting could not be saved, so it lasts for this session only."
    return _override_notice() or "Saved for future sessions."


def _override_notice() -> str:
    """Explain an environment value that will replace the saved one at startup."""
    saved = load_user_setting(DAYBREAK_SETTING)
    override = os.environ.get(DAYBREAK_SETTING)
    if saved is None or override is None:
        return ""
    # An empty value still overrides the saved setting, and means `auto`.
    override = override.strip().lower() or DaybreakChoice.AUTO.value
    if override == saved.strip().lower():
        return ""
    return (
        f"{DAYBREAK_SETTING}={override} in the environment or .env overrides the "
        f"saved setting ({saved}) when Kerkov starts. Remove it to use the saved one."
    )


async def _load_catalog(provider: CodexProvider) -> bool:
    try:
        await asyncio.wait_for(
            run_provider_worker(provider.list_models), timeout=CATALOG_TIMEOUT_SECONDS
        )
    except Exception as exc:
        provider.logger.warning(
            "Could not load the Codex catalog for /daybreak (%s)", type(exc).__name__
        )
        return False
    return True


def _describe(provider: CodexProvider, catalog_loaded: Optional[bool]) -> str:
    if provider.daybreak is DaybreakChoice.OFF:
        parts = ["Requests require standard safeguards."]
        if catalog_loaded and not provider.offers_standard_program():
            parts.append(
                f"Requests are blocked because the catalog does not list standard "
                f"safeguards for {provider.model}."
            )
    elif provider.daybreak is DaybreakChoice.AUTO:
        parts = ["OpenAI applies its default because no access program is requested."]
    else:
        parts = []
    if catalog_loaded is False:
        parts.append("The Codex model list could not be loaded to check access.")
    elif catalog_loaded and provider.daybreak is not DaybreakChoice.OFF:
        offered = provider.offered_daybreak_program()
        if offered is not None:
            verb = "Requesting" if provider.daybreak is DaybreakChoice.ON else "Offered"
            parts.append(f"{verb}: {program_label(offered)} for {provider.model}.")
        else:
            parts.append(provider.daybreak_unavailable_detail())
    if provider.reported_access_program is not None:
        parts.append(
            "OpenAI reported "
            f"{program_label(provider.reported_access_program)} on the last response."
        )
    return " ".join(parts)
