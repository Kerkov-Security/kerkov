"""Choosing between the two Codex sign-ins in the CLI."""

import asyncio
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from prompt_toolkit.formatted_text import to_formatted_text
from prompt_toolkit.formatted_text.utils import fragment_list_to_text

from kerkov.cli import provider_setup_extension
from kerkov.cli.input_parser import InputParser
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.cli.messages.provider_info_message import ProviderInfoMessage
from kerkov.core.config_manager import (
    USER_SETTINGS_FILE_ENV_VAR,
    ConfigManager,
    load_user_setting,
    save_user_setting,
)
from kerkov.providers import provider_manager
from kerkov.providers.codex.plan_auth import plan_state_path, save_declined_grant
from kerkov.providers.codex.plan_provider import ChatGPTPlanProvider
from kerkov.providers.codex.provider import CodexProvider
from kerkov.providers.provider_manager import ProviderManager
from tests.cli.codex_sign_out_test import _browser_provider
from tests.cli.codex_sign_out_test import _create_mock_cli as create_cli
from tests.cli.codex_sign_out_test import _output, _save_browser_sign_in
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


def _create_mock_cli(config: ConfigManager, provider=None) -> KerkovCLI:
    cli = create_cli(config, provider)
    cli._codex_auth_is_configured = MagicMock(return_value=False)
    cli.prompt_for_codex_login = AsyncMock(return_value=True)
    cli.prompt_for_plan_login = AsyncMock(return_value=True)
    return cli


def _candidate(valid: bool = True) -> MagicMock:
    candidate = MagicMock(model_selection_notice=None)
    candidate.validate_connection.return_value = valid
    candidate.get_model_info.return_value = {"provider": "CodexProvider", "model": "m"}
    return candidate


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
    assert _pick(cli, "codex") == "codex browser"
    assert "signed in" in _options(cli)["codex plan"]


def test_the_active_browser_row_is_not_activated_again(config):
    cli = _create_mock_cli(config, provider=_browser_provider())
    assert _pick(cli, "codex") == "codex"


def test_the_picked_sign_in_survives_a_change_saved_meanwhile(config):
    """Another session's choice must not change which account pays."""
    save_signed_in(config)
    cli = _create_mock_cli(config)
    cli._codex_auth_is_configured.return_value = True
    cli.provder_manager.build_provider.side_effect = [_candidate(False), _candidate()]

    async def choose(*args, **kwargs):
        save_user_setting("CODEX_SIGN_IN", "plan")
        return "codex"

    cli.input_manager.choose = choose

    async def pick_and_activate() -> bool:
        selected = await cli.select_provider_interactive(allow_setup_later=True)
        return await cli.activate_provider_interactive(selected)

    assert asyncio.run(pick_and_activate())
    cli.prompt_for_plan_login.assert_not_awaited()
    assert [
        call.kwargs["config_overrides"]
        for call in cli.provder_manager.build_provider.call_args_list
    ] == [{"codex_sign_in": "browser"}] * 2
    assert load_user_setting("CODEX_SIGN_IN") == "browser"


def test_the_saved_sign_in_is_kept_if_it_changes_during_a_login(config):
    save_user_setting("CODEX_SIGN_IN", "plan")
    cli = _create_mock_cli(config)
    cli.provder_manager.build_provider.return_value = _candidate()

    async def login() -> bool:
        save_user_setting("CODEX_SIGN_IN", "browser")
        return True

    cli.prompt_for_plan_login = login

    assert asyncio.run(cli.activate_provider_interactive("codex"))
    cli.provder_manager.build_provider.assert_called_once_with(
        "codex", config_overrides={"codex_sign_in": "plan"}
    )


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


def test_picking_an_active_plan_that_ended_signs_in_again(config):
    """The error asks for a new sign-in, so the picker must not only show details."""
    path = save_signed_in(config)
    cli = _create_mock_cli(config, provider=ChatGPTPlanProvider(config))
    cli.provder_manager.build_provider.return_value = _candidate()
    save_declined_grant(path, {})
    cli.input_manager.choose.return_value = "codex plan"

    asyncio.run(ProviderInfoMessage().execute(cli))

    cli.prompt_for_plan_login.assert_awaited_once_with()
    cli.prompt_for_codex_login.assert_not_awaited()


def test_picking_an_active_browser_sign_in_that_ended_signs_in_again(config):
    path = _save_browser_sign_in(config)
    provider = CodexProvider("m", "https://chatgpt.com", "t", "a", config=config)
    cli = _create_mock_cli(config, provider=provider)
    cli.provder_manager.build_provider.return_value = _candidate()
    path.unlink()
    cli.input_manager.choose.return_value = "codex"

    asyncio.run(ProviderInfoMessage().execute(cli))

    cli.prompt_for_codex_login.assert_awaited_once_with()
    cli.prompt_for_plan_login.assert_not_awaited()


def test_provider_accepts_a_sign_in():
    message = InputParser.parse_for_message_type("/provider codex plan")
    assert message.new_provider_name == "codex plan"


def _use_real_builder(
    cli, monkeypatch, settings: Callable[[], ConfigManager], valid: bool = True
) -> list[Path]:
    """Build providers from `settings`; returns the state files they contacted."""
    active = cli.provder_manager.provider
    cli.provder_manager = ProviderManager(settings(), cli.credentials)
    if active is not None:
        cli.provder_manager.set_provider(active)
    monkeypatch.setattr(provider_manager, "get_config", lambda reload=False: settings())
    contacted: list[Path] = []

    def validate(provider: CodexProvider) -> bool:
        contacted.append(provider.token_manager.state_path)
        return valid

    monkeypatch.setattr(CodexProvider, "validate_connection", validate)
    return contacted


@pytest.mark.parametrize("build", ["first", "retry"])
def test_an_account_swapped_during_a_login_is_never_used(
    config, monkeypatch, tmp_path, build
):
    path = plan_state_path(config)
    other = config.model_copy(
        update={"codex_plan_state_path": str(tmp_path / "other-plan.json")}
    )
    save_signed_in(other)
    current = {"settings": config}
    monkeypatch.setattr(
        provider_setup_extension, "get_config", lambda reload=False: current["settings"]
    )
    active = _browser_provider()
    cli = _create_mock_cli(config, provider=active)
    contacted = _use_real_builder(
        cli, monkeypatch, lambda: current["settings"], valid=False
    )
    if build == "retry":
        save_signed_in(config)

    async def login() -> bool:
        save_signed_in(config)
        current["settings"] = other
        return True

    cli.prompt_for_plan_login = login

    assert not asyncio.run(cli.activate_provider_interactive("codex plan"))
    assert contacted == ([path] if build == "retry" else [])
    assert "settings changed during setup" in _output(cli)
    assert cli.provder_manager.provider is active
    assert load_user_setting("CODEX_SIGN_IN") is None


@pytest.mark.parametrize("before, after", [("plan", "browser"), ("browser", "plan")])
def test_a_preference_changed_as_the_provider_is_built_is_not_used(
    config, monkeypatch, before, after
):
    save_signed_in(config)
    _save_browser_sign_in(config)
    save_user_setting("CODEX_SIGN_IN", before)
    cli = _create_mock_cli(config)
    cli._codex_auth_is_configured.return_value = True
    contacted = _use_real_builder(
        cli,
        monkeypatch,
        lambda: config.model_copy(
            update={"codex_sign_in": after, "codex_access_token": "browser-access"}
        ),
    )

    assert not asyncio.run(cli.activate_provider_interactive("codex"))
    assert contacted == []
    assert "settings changed during setup" in _output(cli)
    assert cli.provder_manager.provider is None
    assert load_user_setting("CODEX_SIGN_IN") == before


def test_an_active_plan_signed_out_elsewhere_can_be_replaced(config, monkeypatch):
    """`/provider` must switch, not show details of the signed-out plan."""
    path = save_signed_in(config)
    _save_browser_sign_in(config)
    cli = _create_mock_cli(config, provider=ChatGPTPlanProvider(config))
    cli._codex_auth_is_configured.return_value = True
    _use_real_builder(
        cli,
        monkeypatch,
        lambda: config.model_copy(update={"codex_access_token": "browser-access"}),
    )
    save_declined_grant(path, {})
    save_user_setting("CODEX_SIGN_IN", "browser")
    cli.input_manager.choose.return_value = "codex"

    asyncio.run(ProviderInfoMessage().execute(cli))

    assert type(cli.provder_manager.provider) is CodexProvider
    assert "Switched provider to Codex" in _output(cli)
