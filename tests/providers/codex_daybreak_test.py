"""OpenAI Daybreak access on the Codex provider and the `/daybreak` command."""

import asyncio
import io
import json
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console

from kerkov.cli.input_parser import InputParser
from kerkov.cli.messages.daybreak_message import DaybreakMessage
from kerkov.core.config_manager import (
    USER_SETTINGS_FILE_ENV_VAR,
    ConfigManager,
    load_config,
)
from kerkov.providers import create_provider_from_name
from kerkov.providers.base_provider import describe_provider_failure
from kerkov.providers.codex import CodexAccessError, CodexProvider
from kerkov.providers.codex.daybreak import DaybreakChoice
from kerkov.providers.daybreak_command import run_daybreak_command
from kerkov.providers.provider_manager import ProviderManager

GENERAL = "gpt-6-sol"
CYBER = "gpt-6-cyber"
STANDARD_ONLY = "gpt-6.1-sol"
CATALOG = {
    GENERAL: ["standard", "daybreak_blue", "daybreak_red"],
    CYBER: ["daybreak_red"],
    STANDARD_ONLY: ["standard"],
    "gpt-5.5": None,
}


@pytest.fixture(autouse=True)
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(path))
    monkeypatch.delenv("CODEX_DAYBREAK", raising=False)
    return path


def _create_catalog(programs=CATALOG, availability="available"):
    models = []
    for slug, offered in programs.items():
        entry = {"slug": slug}
        if offered is not None:
            entry["available_access_programs"] = {
                "cyber": offered,
                "daybreak_availability": availability,
            }
        models.append(entry)
    return {"models": models}


def _create_provider(model=GENERAL, daybreak=DaybreakChoice.AUTO) -> CodexProvider:
    return CodexProvider(
        model=model,
        base_url="https://chatgpt.com/backend-api",
        access_token="test-token",
        account_id="test-account",
        daybreak=daybreak,
    )


def _create_manager(provider) -> ProviderManager:
    manager = ProviderManager(ConfigManager(), MagicMock())
    manager.set_provider(provider)
    return manager


class _Response:
    def __init__(self, events=(), status_code=200, body=None):
        self.status_code = status_code
        self._events = events
        self._body = json.dumps(body).encode()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_lines(self):
        for event in self._events:
            yield f"data: {json.dumps(event)}"

    async def aread(self):
        return self._body


class _Backend:
    """Serves the catalog and one scripted completion, recording the payloads."""

    def __init__(self, response=None, catalog=None, catalog_status=200):
        completed = {"type": "response.completed", "response": {"output": []}}
        self.response = response or _Response([completed])
        self.payloads = []
        self.headers = []
        self.catalog = MagicMock(status_code=catalog_status, content=b"{}")
        self.catalog.json.return_value = catalog or _create_catalog()

    def __enter__(self):
        sync_client = MagicMock()
        sync_client.__enter__.return_value.get.return_value = self.catalog
        self.catalog_get = sync_client.__enter__.return_value.get
        module = "kerkov.providers.codex.provider.httpx"
        self._patches = [
            patch(f"{module}.Client", return_value=sync_client),
            patch(f"{module}.AsyncClient", return_value=self),
        ]
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *exc):
        for item in self._patches:
            item.stop()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, headers, json):
        self.payloads.append(json)
        self.headers.append(headers)
        return self.response


@pytest.mark.parametrize(
    ("model", "choice", "program"),
    [
        (GENERAL, DaybreakChoice.ON, "daybreak_blue"),
        (CYBER, DaybreakChoice.ON, "daybreak_red"),
        (GENERAL, DaybreakChoice.OFF, "standard"),
        (STANDARD_ONLY, DaybreakChoice.OFF, "standard"),
    ],
)
def test_request_carries_the_program_the_catalog_lists(model, choice, program):
    provider = _create_provider(model, choice)
    with _Backend() as backend:
        asyncio.run(provider.complete([]))
        asyncio.run(provider.complete([]))

    expected = {"cyber": program}
    assert [p.get("access_programs") for p in backend.payloads] == [expected] * 2
    backend.catalog_get.assert_called_once()


def test_auto_sends_nothing_and_does_not_load_the_catalog():
    with _Backend() as backend:
        asyncio.run(_create_provider().complete([]))

    assert "access_programs" not in backend.payloads[0]
    backend.catalog_get.assert_not_called()


@pytest.mark.parametrize("model", [STANDARD_ONLY, "gpt-5.5"])
def test_on_fails_before_sending_when_the_model_has_no_tier(model):
    with _Backend() as backend:
        with pytest.raises(CodexAccessError) as caught:
            asyncio.run(_create_provider(model, DaybreakChoice.ON).complete([]))

    assert backend.payloads == []
    assert f"{GENERAL} (Daybreak Blue)" in str(caught.value)
    assert f"{CYBER} (Daybreak Red)" in str(caught.value)
    assert caught.value.summary == str(caught.value)
    assert caught.value.failure_reason == "access"


@pytest.mark.parametrize("choice", [DaybreakChoice.ON, DaybreakChoice.OFF])
def test_unreadable_catalog_blocks_explicit_choices(choice):
    with _Backend(catalog_status=500) as backend:
        with pytest.raises(CodexAccessError, match="could not be loaded") as caught:
            asyncio.run(_create_provider(daybreak=choice).complete([]))
        assert caught.value.failure_reason == "access"
        assert backend.payloads == []


@pytest.mark.parametrize("model", [CYBER, "gpt-5.5", "unlisted"])
def test_off_stays_selected_and_blocks_sending_without_standard(model):
    provider = _create_provider(model)
    manager = _create_manager(provider)
    with _Backend() as backend:
        asyncio.run(run_daybreak_command(manager, "off"))
        backend.catalog_get.assert_not_called()
        with pytest.raises(CodexAccessError, match="standard safeguards"):
            asyncio.run(provider.complete([]))
        assert backend.payloads == []
        assert provider.daybreak is DaybreakChoice.OFF
        status = asyncio.run(run_daybreak_command(manager, None))
        assert "blocked" in status.detail


@pytest.mark.parametrize(
    ("choice", "code", "hint"),
    [
        (DaybreakChoice.ON, "access_program_not_enabled", "not enabled for this"),
        (DaybreakChoice.ON, "unsupported_access_program", "does not support"),
        (DaybreakChoice.ON, "invalid_access_program", "different access program"),
        (DaybreakChoice.ON, "cyber_policy", "with Daybreak on"),
        (DaybreakChoice.AUTO, "cyber_policy", "run `/daybreak on`"),
    ],
)
@pytest.mark.parametrize("streamed", [True, False])
def test_access_refusals_keep_the_cause_and_add_a_next_step(
    choice, code, hint, streamed
):
    error = {"error": {"code": code, "message": "Refused by OpenAI."}}
    response = (
        _Response([{"type": "response.failed", "response": error}])
        if streamed
        else _Response(status_code=403, body=error)
    )
    with _Backend(response):
        with pytest.raises(CodexAccessError) as caught:
            asyncio.run(_create_provider(daybreak=choice).complete([]))

    assert "Refused by OpenAI." in str(caught.value)
    assert hint in str(caught.value)
    assert caught.value.summary.startswith("OpenAI refused the request. ")
    assert hint in caught.value.summary
    assert "Refused by OpenAI." not in caught.value.summary
    assert describe_provider_failure(caught.value) == str(caught.value)
    expected = "policy_refusal" if code == "cyber_policy" else "access"
    assert caught.value.failure_reason == expected


def test_other_backend_errors_are_not_access_errors():
    body = {"error": {"code": "server_error", "message": "Down."}}
    with _Backend(_Response(status_code=500, body=body)):
        with pytest.raises(ValueError, match="500: Down") as caught:
            asyncio.run(_create_provider().complete([]))
    assert not isinstance(caught.value, CodexAccessError)


@pytest.mark.parametrize(
    ("echo", "reported"),
    [
        ({"access_programs": {"cyber": "daybreak_blue"}}, "daybreak_blue"),
        ({"access_programs": {"cyber": "standard"}}, "standard"),
        ({"access_programs": None}, "standard"),
        ({"access_programs": {}}, None),
        ({"access_programs": []}, None),
        ({"access_programs": {"cyber": 123}}, None),
        ({"access_programs": {"cyber": " "}}, None),
        ({}, None),
    ],
)
def test_the_applied_program_is_recorded_only_when_reported(echo, reported):
    event = {"type": "response.completed", "response": {"output": [], **echo}}
    provider = _create_provider(daybreak=DaybreakChoice.ON)
    with _Backend(_Response([event])):
        asyncio.run(provider.complete([]))
    assert provider.reported_access_program == reported


def test_agents_inherit_the_setting_and_keep_it():
    provider = _create_provider(daybreak=DaybreakChoice.ON)
    with _Backend() as backend:
        provider.list_models()
        fork = provider.fork(CYBER)
        provider.set_daybreak(DaybreakChoice.AUTO)
        asyncio.run(fork.complete([]))
    assert backend.payloads[0]["access_programs"] == {"cyber": "daybreak_red"}


def test_requests_identify_kerkov():
    with _Backend() as backend:
        asyncio.run(_create_provider().complete([]))
    assert backend.headers[0]["originator"] == "kerkov"
    assert backend.headers[0]["User-Agent"].startswith("kerkov (")


def test_factory_reads_the_startup_setting():
    config = ConfigManager(
        codex_access_token="test-token",
        codex_account_id="test-account",
        CODEX_DAYBREAK="on",
    )
    provider = create_provider_from_name(config, "codex")
    assert provider.daybreak is DaybreakChoice.ON


def test_command_turns_on_the_offered_tier_and_survives_a_provider_switch():
    manager = _create_manager(_create_provider())
    with _Backend():
        reply = asyncio.run(run_daybreak_command(manager, "ON"))
    assert reply.changed
    assert "Requesting: Daybreak Blue for gpt-6-sol." in reply.detail

    manager.set_provider(MagicMock())
    replacement = _create_provider(CYBER)
    manager.set_provider(replacement)
    assert replacement.daybreak is DaybreakChoice.ON


@pytest.mark.parametrize("choice", ["on", "off", "auto"])
def test_choice_is_saved_for_the_next_session(
    choice, settings_path, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    settings_path.write_text('{"LLM_PROVIDER": "codex"}', encoding="utf-8")
    with _Backend():
        reply = asyncio.run(
            run_daybreak_command(_create_manager(_create_provider()), choice)
        )
    assert "Saved for future sessions." in reply.detail
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {
        "LLM_PROVIDER": "codex",
        "CODEX_DAYBREAK": choice,
    }
    config = load_config(env_file=str(tmp_path / "missing.env"))
    assert config.codex_daybreak == choice


@pytest.mark.parametrize(
    ("override", "shown"), [("on", "=on"), ("", "=auto"), (" OFF ", None)]
)
def test_command_reports_an_environment_override(override, shown, monkeypatch):
    monkeypatch.setenv("CODEX_DAYBREAK", override)
    provider = _create_provider()
    manager = _create_manager(provider)
    with _Backend():
        changed = asyncio.run(run_daybreak_command(manager, "off"))
        status = asyncio.run(run_daybreak_command(manager, None))
    assert provider.daybreak is DaybreakChoice.OFF
    for reply in (changed, status):
        if shown is None:
            assert "overrides" not in reply.detail
        else:
            assert f"CODEX_DAYBREAK{shown} in the environment" in reply.detail
            assert "saved setting (off)" in reply.detail


def test_unsaved_choice_still_applies_to_the_session(settings_path):
    settings_path.write_text("{broken", encoding="utf-8")
    provider = _create_provider()
    reply = asyncio.run(run_daybreak_command(_create_manager(provider), "off"))
    assert reply.changed
    assert provider.daybreak is DaybreakChoice.OFF
    assert "this session only" in reply.detail
    assert settings_path.read_text(encoding="utf-8") == "{broken"


def test_bare_command_reports_without_changing(settings_path):
    provider = _create_provider(STANDARD_ONLY)
    with _Backend():
        reply = asyncio.run(run_daybreak_command(_create_manager(provider), None))
    assert not reply.changed
    assert reply.title == "Daybreak: auto"
    assert f"not offered for {STANDARD_ONLY}" in reply.detail
    assert not settings_path.exists()


def test_failed_status_refresh_does_not_report_a_cached_offer():
    provider = _create_provider()
    with _Backend():
        assert provider.validate_connection()
    with _Backend(catalog_status=500):
        reply = asyncio.run(run_daybreak_command(_create_manager(provider), None))
    assert "could not be loaded" in reply.detail
    assert "Offered" not in reply.detail


def test_switch_to_auto_makes_no_claim_about_an_unchecked_catalog():
    manager = _create_manager(_create_provider(daybreak=DaybreakChoice.OFF))
    with _Backend() as backend:
        reply = asyncio.run(run_daybreak_command(manager, "auto"))
    backend.catalog_get.assert_not_called()
    assert "OpenAI applies its default" in reply.detail
    assert "offered" not in reply.detail.lower()
    assert "could not be loaded" not in reply.detail


@pytest.mark.parametrize(
    ("backend", "message"),
    [
        (_Backend(catalog=_create_catalog({GENERAL: ["standard"]})), "not offered"),
        (
            _Backend(
                catalog=_create_catalog(
                    {GENERAL: ["standard"]}, availability="enrollment_required"
                )
            ),
            "not enrolled",
        ),
        (_Backend(catalog_status=500), "unconfirmed"),
    ],
)
def test_command_leaves_the_setting_when_access_is_unconfirmed(
    backend, message, settings_path
):
    provider = _create_provider()
    with backend:
        with pytest.raises(ValueError, match=message):
            asyncio.run(run_daybreak_command(_create_manager(provider), "on"))
    assert provider.daybreak is DaybreakChoice.AUTO
    assert not settings_path.exists()


@pytest.mark.parametrize(
    ("provider", "argument", "message"),
    [
        (MagicMock(), "on", "only with the Codex provider"),
        (_create_provider(), "red", "Use on, off or auto"),
    ],
)
def test_command_rejects_other_providers_and_values(provider, argument, message):
    with pytest.raises(ValueError, match=message):
        asyncio.run(run_daybreak_command(_create_manager(provider), argument))


def test_cli_message_prints_the_result_and_errors():
    output = io.StringIO()
    cli = MagicMock(console=Console(file=output, width=200))
    cli.provder_manager = _create_manager(_create_provider())
    asyncio.run(DaybreakMessage("off").execute(cli))
    asyncio.run(DaybreakMessage("[red]").execute(cli))
    assert "Daybreak: off" in output.getvalue()
    assert "Unknown Daybreak setting '[red]'" in output.getvalue()


@pytest.mark.parametrize(
    ("line", "argument"),
    [("/daybreak", None), ("/daybreak on", "on"), ("/daybreak on now", "on now")],
)
def test_parser_builds_the_message(line, argument):
    message = InputParser.parse_for_message_type(line)
    assert isinstance(message, DaybreakMessage)
    assert message.argument == argument
