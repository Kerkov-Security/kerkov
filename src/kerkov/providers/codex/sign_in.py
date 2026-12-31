"""Which of the two Codex sign-ins is in use, and whether it is signed in."""

import os
from enum import StrEnum
from typing import Optional

from kerkov.core.config_manager import (
    ConfigManager,
    load_user_setting,
    save_user_setting,
)
from kerkov.core.logging.logger_factory import get_logger
from kerkov.providers.codex.plan_auth import plan_is_signed_in

SIGN_IN_SETTING = "CODEX_SIGN_IN"

logger = get_logger("CodexSignIn")


class CodexSignIn(StrEnum):
    BROWSER = "browser"  # the default, through the Codex CLI's client
    PLAN = "plan"  # OpenAI's documented flow for locally hosted apps


SIGN_IN_LABELS: dict[str, str] = {
    CodexSignIn.BROWSER: "browser sign-in",
    CodexSignIn.PLAN: "ChatGPT plan sign-in",
}


def split_sign_in(name: str) -> tuple[str, Optional[CodexSignIn]]:
    """Read `codex plan` as the provider and its sign-in; other names are unchanged."""
    provider, _, choice = name.strip().lower().partition(" ")
    if provider in {"codex", "openai-codex"} and choice.strip() in list(CodexSignIn):
        return "codex", CodexSignIn(choice.strip())
    return name, None


def codex_is_signed_in(config: ConfigManager, sign_in: CodexSignIn) -> bool:
    if sign_in is CodexSignIn.PLAN:
        return plan_is_signed_in(config)
    return bool(config.codex_access_token or config.codex_oauth_refresh_token)


def startup_sign_in() -> str:
    """The sign-in a new session would use; an override can name an invalid one."""
    choice = os.environ.get(SIGN_IN_SETTING)
    if choice is None:
        choice = load_user_setting(SIGN_IN_SETTING) or ""
    return choice.strip().lower() or CodexSignIn.BROWSER.value


def remember_sign_in(sign_in: CodexSignIn) -> str:
    """Save the sign-in to start with; returns a warning if a restart won't use it."""
    if (load_user_setting(SIGN_IN_SETTING) or CodexSignIn.BROWSER) != sign_in:
        try:
            save_user_setting(SIGN_IN_SETTING, sign_in.value)
        except (OSError, ValueError) as exc:
            logger.warning("Could not save the Codex sign-in (%s)", type(exc).__name__)
            return "The sign-in choice could not be saved, so it lasts for this session only."
    override = os.environ.get(SIGN_IN_SETTING)
    if override is not None and startup_sign_in() != sign_in:
        return (
            f"{SIGN_IN_SETTING}={override} in the environment or .env overrides this "
            "sign-in when Kerkov starts. Remove it to keep this one."
        )
    return ""
