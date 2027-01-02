"""Showing and removing the two Codex sign-ins in the CLI."""

import asyncio
import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from rich.console import Console

from kerkov.cli.input_parser import InputParser
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.cli.messages import credentials_message, logout_message
from kerkov.cli.messages.credentials_message import CredentialsMessage
from kerkov.cli.messages.logout_message import LogoutMessage
from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.providers.codex.auth import load_codex_state, persist_codex_state
from kerkov.providers.codex.plan_auth import (
    CLIENT_ID,
    EMAIL,
    REFRESH_TOKEN,
    load_plan_state,
    plan_state_path,
)
from kerkov.providers.codex.plan_provider import ChatGPTPlanProvider
from kerkov.providers.codex.provider import CodexProvider
from tests.providers.codex_plan_support import save_signed_in


@pytest.fixture
def config(tmp_path, monkeypatch) -> ConfigManager:
    config = ConfigManager(codex_state_path=str(tmp_path / "auth.json"))
    _use_settings(monkeypatch, config)
    return config


def _use_settings(monkeypatch, config: ConfigManager) -> None:
    """Make `config` what a settings reload returns."""
    monkeypatch.setattr(credentials_message, "get_config", lambda reload=False: config)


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
    return cli


def _output(cli) -> str:
    return cli.console.file.getvalue()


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


def test_logout_of_the_only_sign_in_removes_the_plan(config, monkeypatch):
    path = save_signed_in(config)
    monkeypatch.setattr("kerkov.providers.codex.plan_auth._revoke", lambda *args: True)
    cli = _create_mock_cli(config, provider=ChatGPTPlanProvider(config))
    cli.input_manager.choose.return_value = "remove"

    asyncio.run(LogoutMessage("codex").execute(cli))

    assert "ChatGPT plan" in cli.input_manager.choose.await_args.args[0]
    assert REFRESH_TOKEN not in load_plan_state(path)
    assert load_plan_state(path)[CLIENT_ID]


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


def test_the_active_plan_is_shown_and_revoked_after_its_path_changed(
    config, monkeypatch, tmp_path
):
    started_with = save_signed_in(config)
    moved = config.model_copy(
        update={"codex_plan_state_path": str(tmp_path / "second.json")}
    )
    in_use = save_signed_in(
        moved, **{REFRESH_TOKEN: "second-refresh", EMAIL: "second@example.com"}
    )
    _use_settings(monkeypatch, moved)
    revoked = []
    monkeypatch.setattr(
        "kerkov.providers.codex.plan_auth._revoke",
        lambda token, client_id: revoked.append(token) or True,
    )
    cli = _create_mock_cli(config, provider=ChatGPTPlanProvider(moved))
    cli.input_manager.choose.return_value = "remove"

    asyncio.run(CredentialsMessage().execute(cli))
    assert "second@example.com" in _output(cli)
    assert "user@example.com" not in _output(cli)
    # Settings can name the first file again while the second is still in use.
    _use_settings(monkeypatch, config)
    asyncio.run(LogoutMessage("codex plan").execute(cli))

    assert revoked == ["second-refresh"]
    assert REFRESH_TOKEN not in load_plan_state(in_use)
    assert load_plan_state(started_with)[REFRESH_TOKEN] == "refresh-1"


def test_an_inactive_sign_in_follows_current_settings(config, monkeypatch, tmp_path):
    moved = config.model_copy(
        update={"codex_plan_state_path": str(tmp_path / "second.json")}
    )
    save_signed_in(moved, **{EMAIL: "second@example.com"})
    _use_settings(monkeypatch, moved)
    cli = _create_mock_cli(config)

    asyncio.run(CredentialsMessage().execute(cli))

    assert "second@example.com" in _output(cli)


def test_a_damaged_browser_file_does_not_block_plan_sign_out(config, monkeypatch):
    browser = Path(config.codex_state_path)
    browser.write_bytes(b"\xff\xfe not utf-8")
    path = save_signed_in(config)
    revoke = MagicMock(return_value=True)
    monkeypatch.setattr("kerkov.providers.codex.plan_auth._revoke", revoke)
    cli = _create_mock_cli(config)
    cli.input_manager.choose.return_value = "remove"

    asyncio.run(CredentialsMessage().execute(cli))
    assert "configured (ChatGPT plan sign-in" in _output(cli)
    asyncio.run(LogoutMessage("codex plan").execute(cli))

    revoke.assert_called_once()
    assert REFRESH_TOKEN not in load_plan_state(path)
    assert browser.read_bytes() == b"\xff\xfe not utf-8"


def test_plan_sign_out_names_the_revocation_and_can_be_cancelled(config, monkeypatch):
    path = save_signed_in(config)
    before = path.read_bytes()
    revoke = MagicMock()
    monkeypatch.setattr("kerkov.providers.codex.plan_auth._revoke", revoke)
    cli = _create_mock_cli(config)
    cli.input_manager.choose.return_value = "cancel"

    asyncio.run(LogoutMessage("codex plan").execute(cli))

    question, options = cli.input_manager.choose.await_args.args
    assert "revoke it at OpenAI" in question
    assert "revoke" in dict(options)["remove"]
    assert path.read_bytes() == before
    revoke.assert_not_called()


def test_browser_sign_out_stays_local(config):
    _save_browser_sign_in(config)
    cli = _create_mock_cli(config)

    asyncio.run(LogoutMessage("codex").execute(cli))

    assert cli.input_manager.choose.await_args.args[0] == (
        "Remove local Codex credential?"
    )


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


def test_logout_accepts_a_sign_in():
    message = InputParser.parse_for_message_type("/logout codex plan")
    assert message.target == "codex plan"
