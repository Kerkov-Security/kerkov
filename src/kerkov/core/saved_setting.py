"""Remember an operator's choice for later sessions and explain any override."""

import os

from kerkov.core.config_manager import load_user_setting, save_user_setting
from kerkov.core.logging.logger_factory import get_logger

logger = get_logger("SavedSetting")


def save_choice(setting: str, value: str, *, default: str) -> str:
    """Save the choice and say whether later sessions will use it."""
    try:
        save_user_setting(setting, value)
    except (OSError, ValueError) as exc:
        logger.warning("Could not save %s (%s)", setting, type(exc).__name__)
        return "The setting could not be saved, so it lasts for this session only."
    return override_notice(setting, default=default) or "Saved for future sessions."


def override_notice(setting: str, *, default: str) -> str:
    """Explain an environment value that will replace the saved one at startup.

    An empty value still overrides the saved setting, and means `default`.
    """
    saved = load_user_setting(setting)
    override = os.environ.get(setting)
    if saved is None or override is None:
        return ""
    override = override.strip().lower() or default
    if override == saved.strip().lower():
        return ""
    return (
        f"{setting}={override} in the environment or .env overrides the "
        f"saved setting ({saved}) when Kerkov starts. Remove it to use the saved one."
    )
