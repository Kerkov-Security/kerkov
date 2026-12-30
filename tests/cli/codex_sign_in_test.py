"""Choosing, showing and removing the two Codex sign-ins in the CLI."""

import asyncio
import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from prompt_toolkit.formatted_text import to_formatted_text
from prompt_toolkit.formatted_text.utils import fragment_list_to_text
from rich.console import Console

from kerkov.cli import provider_setup_extension
from kerkov.cli.input_parser import InputParser
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.cli.messages import logout_message
from kerkov.cli.messages.credentials_message import CredentialsMessage
from kerkov.cli.messages.logout_message import LogoutMessage
from kerkov.core.config_manager import (
    USER_SETTINGS_FILE_ENV_VAR,
    ConfigManager,
    load_user_setting,
    save_user_setting,
)
from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.providers.codex.auth import load_codex_state, persist_codex_state
from kerkov.providers.codex.plan_auth import (
    CLIENT_ID,
    REFRESH_TOKEN,
    load_plan_state,
    plan_state_path,
)
from kerkov.providers.codex.plan_provider import ChatGPTPlanProvider
from kerkov.providers.codex.provider import CodexProvider
from tests.providers.codex_plan_support import save_signed_in


@pytest.fixture
def config(tmp_path, monkeypatch) -> ConfigManager:
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.delenv("CODEX_SIGN_IN", raising=False)
    config = ConfigManager(codex_state_path=str(tmp_path / "auth.json"))

    def current(reload: bool = False) -> ConfigManager:
        saved = load_user_setting("CODEX_SIGN_IN") or "browser"
        return config.model_copy(update={"codex_sign_in": saved})

    monkeypatch.setattr(provider_setup_extension, "get_config", current)
    return config


def _save_browser_sign_in(config: ConfigManager) -> Path:
    path = Path(config.codex_state_path)
    persist_codex_state(path, {"CODEX_ACCESS_TOKEN": "browser-access"})
    return path


def _browser_provider() -> CodexProvider:
    return CodexProvider("gpt-6.1-sol", "https://chatgpt.com/backend-api", "t", "a")


def _create_mock_cli(config: ConfigManager, provider=None) -> KerkovCLI:
    cli = KerkovCLI.__new__(KerkovCLI)
    cli.config = config
    cli.credentials = CredentialManager(
        environment={}, persistent_store=MemorySecretStore()
    )
    cli.console = Console(file=StringIO(), color_system=None, width=200)
    cli.input_manager = SimpleNamespace(
        is_watching_for_interrupt=False, choose=AsyncMock(return_value=None)
    )
    manager = MagicMock(provider=provider)
    manager.set_provider.side_effect = lambda value: setattr(manager, "provider", value)
    manager.clear_provider.side_effect = lambda: setattr(manager, "provider", None)
    cli.provder_manager = manager
    cli._reconfigure_context_for_provider = AsyncMock()
    cli._codex_auth_is_configured = MagicMock(return_value=False)
    cli.prompt_for_codex_login = AsyncMock(return_value=True)
    cli.prompt_for_plan_login = AsyncMock(return_value=True)
    return cli


def _candidate(valid: bool = True) -> MagicMock:
    candidate = MagicMock(model_selection_notice=None)
    candidate.validate_connection.return_value = valid
    candidate.get_model_info.return_value = {"provider": "CodexProvider", "model": "m"}
    return candidate


def _output(cli) -> str:
    return cli.console.file.getvalue()


def _options(cli) -> dict[str, str]:
    return {
        value: fragment_list_to_text(to_formatted_text(label))
        for value, label in cli.input_manager.choose.await_args.args[1]
    }


@pytest.mark.parametrize("name", ["codex plan", "openai-codex PLAN"])
def test_choosing_the_plan_signs_in_and_is_remembered(config, name):
    cli = _create_mock_cli(config)
    cli.provder_manager.build_provider.return_value = _candidate()

    assert asyncio.run(cli.activate_provider_interactive(name))

    cli.prompt_for_plan_login.assert_awaited_once_with()
    cli.prompt_for_codex_login.assert_not_awaited()
    cli.provder_manager.build_provider.assert_called_once_with(
        "codex", config_overrides={"codex_sign_in": "plan"}
    )
    assert load_user_setting("CODEX_SIGN_IN") == "plan"


def test_the_remembered_sign_in_is_used_until_the_other_is_chosen(config):
    save_user_setting("CODEX_SIGN_IN", "plan")
    save_signed_in(config)
    cli = _create_mock_cli(config)
    cli.provder_manager.build_provider.return_value = _candidate()

    assert asyncio.run(cli.activate_provider_interactive("codex"))
    cli.prompt_for_plan_login.assert_not_awaited()
    assert load_user_setting("CODEX_SIGN_IN") == "plan"

    assert asyncio.run(cli.activate_provider_interactive("codex browser"))
    cli.prompt_for_codex_login.assert_awaited_once_with()
    assert load_user_setting("CODEX_SIGN_IN") == "browser"


def test_an_unusable_plan_sign_in_repeats_the_plan_login(config):
    save_signed_in(config)
    cli = _create_mock_cli(config)
    cli.provder_manager.build_provider.side_effect = [_candidate(False), _candidate()]

    assert asyncio.run(cli.activate_provider_interactive("codex plan"))
    cli.prompt_for_plan_login.assert_awaited_once_with()
    cli.prompt_for_codex_login.assert_not_awaited()


def test_a_cancelled_plan_login_changes_nothing(config):
    cli = _create_mock_cli(config, provider=_browser_provider())
    active = cli.provder_manager.provider
    cli.prompt_for_plan_login.return_value = False

    assert not asyncio.run(cli.activate_provider_interactive("codex plan"))
    assert cli.provder_manager.provider is active
    assert load_user_setting("CODEX_SIGN_IN") is None


def test_an_environment_override_is_reported(config, monkeypatch):
    save_signed_in(config)
    monkeypatch.setenv("CODEX_SIGN_IN", "browser")
    cli = _create_mock_cli(config)
    cli.provder_manager.build_provider.return_value = _candidate()

    assert asyncio.run(cli.activate_provider_interactive("codex plan"))
    assert "CODEX_SIGN_IN=browser" in _output(cli)


def _pick(cli, selected: str) -> Optional[str]:
    cli.input_manager.choose.return_value = selected
    return asyncio.run(cli.select_provider_interactive())


def test_the_picker_offers_both_sign_ins(config):
    cli = _create_mock_cli(config)
    assert _pick(cli, "codex plan") == "codex plan"
    assert "Continue with ChatGPT" in _options(cli)["codex plan"]

    save_signed_in(config)
    assert _pick(cli, "codex") == "codex"
    assert "signed in" in _options(cli)["codex plan"]


def test_the_picker_marks_the_active_sign_in(config):
    save_signed_in(config)
    save_user_setting("CODEX_SIGN_IN", "plan")
    cli = _create_mock_cli(config, provider=ChatGPTPlanProvider(config))

    # Picking the active row shows its details instead of activating it again.
    assert _pick(cli, "codex plan") == "codex"
    assert "Codex (ChatGPT plan) — " in _options(cli)["codex plan"]
    assert "ChatGPT plan" not in _options(cli)["codex"]
    assert cli.input_manager.choose.await_args.kwargs["default"] == "codex plan"
    assert _pick(cli, "codex") == "codex browser"


def test_credentials_name_each_sign_in_without_tokens(config):
    _save_browser_sign_in(config)
    save_signed_in(config)
    cli = _create_mock_cli(config, provider=ChatGPTPlanProvider(config))

    asyncio.run(CredentialsMessage().execute(cli))

    assert "codex: configured (browser sign-in)\n" in _output(cli)
    assert (
        "codex: configured (ChatGPT plan sign-in, user@example.com) — in use\n"
        in _output(cli)
    )
    assert "browser-access" not in _output(cli)
    assert "access-1" not in _output(cli)


@pytest.mark.parametrize("confirmed", [True, False])
def test_plan_logout_revokes_and_leaves_the_browser_sign_in(
    config, monkeypatch, confirmed
):
    browser = _save_browser_sign_in(config)
    path = save_signed_in(config)
    monkeypatch.setattr(
        "kerkov.providers.codex.plan_auth._revoke", lambda *args: confirmed
    )
    cli = _create_mock_cli(config, provider=ChatGPTPlanProvider(config))
    cli.input_manager.choose.side_effect = ["plan", "remove"]

    asyncio.run(LogoutMessage("codex").execute(cli))

    state = load_plan_state(path)
    assert REFRESH_TOKEN not in state
    assert state[CLIENT_ID]
    assert load_codex_state(browser)
    assert cli.provder_manager.provider is None
    assert ("did not confirm" in _output(cli)) is not confirmed


def test_removing_one_sign_in_keeps_the_other_connected(config, monkeypatch):
    browser = _save_browser_sign_in(config)
    path = save_signed_in(config)
    revoke = MagicMock()
    monkeypatch.setattr(logout_message, "sign_out_of_plan", revoke)
    cli = _create_mock_cli(config, provider=ChatGPTPlanProvider(config))
    cli.input_manager.choose.return_value = "remove"

    asyncio.run(LogoutMessage("codex browser").execute(cli))

    assert not browser.exists()
    assert load_plan_state(path)[REFRESH_TOKEN]
    revoke.assert_not_called()
    assert isinstance(cli.provder_manager.provider, ChatGPTPlanProvider)


def test_logout_of_a_missing_plan_sign_in_says_so(config):
    _save_browser_sign_in(config)
    cli = _create_mock_cli(config)

    asyncio.run(LogoutMessage("codex plan").execute(cli))

    assert "ChatGPT plan has no locally available credential" in _output(cli)
    cli.input_manager.choose.assert_not_awaited()


def test_an_unreadable_plan_file_does_not_break_status(config):
    plan_state_path(config).write_text(json.dumps(["not", "a", "sign-in"]))
    cli = _create_mock_cli(config)
    asyncio.run(CredentialsMessage().execute(cli))
    assert "codex: not configured" in _output(cli)


@pytest.mark.parametrize(
    "command, attribute, expected",
    [
        ("/provider codex plan", "new_provider_name", "codex plan"),
        ("/logout codex plan", "target", "codex plan"),
    ],
)
def test_commands_accept_a_sign_in(command, attribute, expected):
    message = InputParser.parse_for_message_type(command)
    assert getattr(message, attribute) == expected
