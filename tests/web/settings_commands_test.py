"""The web console's /verbosity, /approval, /autonomy settings commands."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from kerkov.core.config_manager import USER_SETTINGS_FILE_ENV_VAR, ConfigManager
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import Message
from kerkov.providers.codex.daybreak import DaybreakChoice
from kerkov.providers.codex.provider import CodexProvider
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.session import WebKerkovSession, web_command


def _config(tmp_path: Path, **overrides) -> ConfigManager:
    return ConfigManager(
        **overrides,
        GOOGLE_API_KEY="test",
        EXECUTION_ENABLED=False,
        WORKSPACE_DIR=str(tmp_path / "workspaces"),
        USER_APPROVALS_PATH=str(tmp_path / "approvals.yaml"),
        HTTP_PROFILES_PATH=str(tmp_path / "missing-http-profiles.yaml"),
    )


def _session(tmp_path: Path, **overrides) -> WebKerkovSession:
    return WebKerkovSession(WebEventBus(), config=_config(tmp_path, **overrides))


def _last(bus: WebEventBus, event_type: str) -> dict:
    events = [e for e in bus.drain_nowait() if e["type"] == event_type]
    assert events, f"no {event_type} event emitted"
    return events[-1]["payload"]


@pytest.mark.parametrize(
    "command",
    [
        "/verbosity",
        "/verbosity silent",
        "/approval",
        "/approval strict",
        "/autonomy",
        "/autonomy aggressive",
        "/continuation",
        "/continuation step",
        "/effort",
        "/effort high",
        "/daybreak",
        "/daybreak on",
    ],
)
def test_settings_commands_are_local_not_stoppable(command: str) -> None:
    # Non-None classification keeps them off the stoppable engine path.
    assert web_command(command) is not None


@pytest.mark.asyncio
async def test_verbosity_change_updates_manager_and_emits(tmp_path: Path) -> None:
    session = _session(tmp_path)
    await session.handle_user_message("/verbosity silent")
    assert session.verbosity_manager.current.value == "quiet"
    payload = _last(session.bus, "settings.changed")
    assert payload["setting"] == "verbosity"
    assert "quiet" in payload["title"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
async def test_failed_verbosity_save_preserves_the_current_setting(
    tmp_path: Path, error: type[OSError]
) -> None:
    session = _session(tmp_path, VERBOSITY="normal")
    store = EngagementStore(tmp_path / "engagements")
    eid = store.start_engagement("Purple", "model", "normal", "normal")
    session.engagement_store = store
    session.conversation_history.append(Message(role="system", content="Original"))
    with patch.object(store, "_append_record", side_effect=error):
        await session.handle_user_message("/verbosity quiet")

    events = session.bus.drain_nowait()
    assert not any(e["type"] == "settings.changed" for e in events)
    assert any(
        e["type"] == "error" and "Could not save verbosity" in e["payload"]["detail"]
        for e in events
    )
    assert session.verbosity_manager.current.value == "normal"
    assert session.conversation_history[0].content == "Original"
    assert store.read_snapshot(eid).engagement.metadata.verbosity == "normal"

    await session.handle_user_message("/verbosity quiet")
    assert _last(session.bus, "settings.changed")["setting"] == "verbosity"
    assert session.verbosity_manager.current.value == "quiet"
    assert store.read_snapshot(eid).engagement.metadata.verbosity == "quiet"


@pytest.mark.asyncio
async def test_approval_change_updates_manager_and_carries_mode(tmp_path: Path) -> None:
    session = _session(tmp_path)
    await session.handle_user_message("/approval strict")
    assert session.approval_mode_manager.current.value == "strict"
    payload = _last(session.bus, "settings.changed")
    assert payload["setting"] == "approval"
    assert payload["approval_mode"] == "strict"


@pytest.mark.asyncio
async def test_autonomy_change_sets_both_axes(tmp_path: Path) -> None:
    session = _session(tmp_path)
    await session.handle_user_message("/autonomy aggressive")
    # A retired level still sets the two settings it stood for.
    assert session.approval_mode_manager.current.value == "permissive"
    assert session.verbosity_manager.current.value == "quiet"
    payload = _last(session.bus, "settings.changed")
    assert payload["setting"] == "autonomy"
    assert "retired" in payload["detail"]
    assert payload["approval_mode"] == session.approval_mode_manager.current.value


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/autonomy 1", "/approval strict"])
async def test_preference_save_failure_does_not_confirm_a_change(
    tmp_path: Path, command: str
) -> None:
    session = _session(tmp_path, APPROVAL_MODE="normal", VERBOSITY="normal")
    store = session.engagement_store
    eid = store.start_engagement("Purple", "model", "normal", "normal")
    path = store.store_dir / f"{eid}.jsonl"
    saved = path.read_bytes()
    path.unlink()
    await session.handle_user_message(command)

    events = session.bus.drain_nowait()
    assert not any(e["type"] == "settings.changed" for e in events)
    assert any(
        e["type"] == "error" and "Could not save" in e["payload"]["detail"]
        for e in events
    )
    assert not path.exists()
    assert session.approval_mode_manager.current.value == "normal"
    assert session.verbosity_manager.current.value == "normal"

    path.write_bytes(saved)
    await session.handle_user_message(command)
    assert _last(session.bus, "settings.changed")["approval_mode"] == "strict"
    assert len(path.read_bytes().splitlines()) == 2
    metadata = store.read_snapshot(eid).engagement.metadata
    assert metadata.approval_mode == "strict"
    assert metadata.verbosity == ("detailed" if command == "/autonomy 1" else "normal")


@pytest.mark.asyncio
async def test_continuation_change_applies_to_the_session(tmp_path: Path) -> None:
    session = _session(tmp_path)
    with patch(
        "kerkov.core.session.continuation_command.save_choice", return_value=""
    ) as save:
        await session.handle_user_message("/continuation step")
    save.assert_called_once()
    assert session.continuation_manager.current.value == "step"
    assert _last(session.bus, "settings.changed")["setting"] == "continuation"
    await session.handle_user_message("/continuation sometimes")
    assert "auto or step" in _last(session.bus, "error")["detail"]
    assert session.continuation_manager.current.value == "step"


@pytest.mark.asyncio
async def test_bare_settings_command_reports_current(tmp_path: Path) -> None:
    session = _session(tmp_path)
    await session.handle_user_message("/verbosity")
    payload = _last(session.bus, "settings.info")
    assert payload["setting"] == "verbosity"


@pytest.mark.asyncio
async def test_invalid_value_emits_error_and_leaves_setting(tmp_path: Path) -> None:
    session = _session(tmp_path)
    before = session.verbosity_manager.current
    await session.handle_user_message("/verbosity bogus")
    assert session.verbosity_manager.current is before
    assert _last(session.bus, "error")["detail"]


def test_set_approval_mode_allows_yolo_by_default(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.set_approval_mode("yolo")
    assert session.approval_mode_manager.current.value == "yolo"
    payload = _last(session.bus, "settings.changed")
    assert payload["approval_mode"] == "yolo"


def test_set_approval_mode_rejects_unknown_value(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.set_approval_mode("reckless")
    assert session.approval_mode_manager.current.value == "normal"
    assert _last(session.bus, "error")["detail"].startswith("Invalid approval mode")


@pytest.mark.asyncio
async def test_mistyped_command_is_reported_not_sent(tmp_path: Path) -> None:
    session = _session(tmp_path)
    await session.handle_user_message("/aproval strict")
    assert (
        "Did you mean /approval?" in _last(session.bus, "command.unsupported")["detail"]
    )
    assert session.conversation_history == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "event_type"),
    [
        ("/verbosity", "settings.info"),
        ("/approval strict", "settings.changed"),
        ("/autonomy aggressive", "settings.changed"),
        ("/verbosity bogus", "error"),
        ("/mode", "mode.info"),
        ("/mode crimson", "error"),
        ("/mcp", "mcp.result"),
        ("/aproval strict", "command.unsupported"),
    ],
)
async def test_a_typed_command_tags_its_reply(
    tmp_path: Path, command: str, event_type: str
) -> None:
    session = _session(tmp_path)
    await session.handle_user_message(command, message_id="m1")
    assert _last(session.bus, event_type)["reply_to"] == "m1"


def test_a_picker_approval_change_is_not_a_reply(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.set_approval_mode("strict")
    session.set_approval_mode("reckless")
    events = session.bus.drain_nowait()
    assert [event["type"] for event in events] == ["settings.changed", "error"]
    assert all("reply_to" not in event["payload"] for event in events)


@pytest.mark.asyncio
async def test_a_model_turn_error_is_not_a_reply(tmp_path: Path) -> None:
    session = _session(tmp_path)
    await session.handle_user_message("   ", message_id="m1")
    assert "reply_to" not in _last(session.bus, "error")


@pytest.mark.asyncio
async def test_effort_command_changes_saves_and_reports_the_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    monkeypatch.delenv("REASONING_EFFORT", raising=False)
    session = _session(tmp_path)
    await session.handle_user_message("/effort high")

    assert session.state.reasoning_effort_manager.current.value == "high"
    payload = _last(session.bus, "settings.changed")
    assert payload["setting"] == "effort"
    assert payload["reasoning_effort"] == "high"
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved == {"REASONING_EFFORT": "high"}
    assert session.conversation_history == []

    session._emit_ready(provider_ready=False)
    assert _last(session.bus, "session.ready")["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_unknown_effort_is_refused_with_the_valid_levels(tmp_path: Path) -> None:
    session = _session(tmp_path)
    before = session.state.reasoning_effort_manager.current
    await session.handle_user_message("/effort extreme")
    assert "low, medium, high, xhigh, max" in _last(session.bus, "error")["detail"]
    assert session.state.reasoning_effort_manager.current is before


@pytest.mark.asyncio
async def test_daybreak_command_sets_and_saves_the_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    session = _session(tmp_path)
    provider = CodexProvider(
        model="gpt-6-sol",
        base_url="https://chatgpt.com/backend-api",
        access_token="test-token",
        account_id="test-account",
    )
    session.provider_manager.set_provider(provider)

    await session.handle_user_message("/daybreak off")

    assert provider.daybreak is DaybreakChoice.OFF
    payload = _last(session.bus, "settings.changed")
    assert payload["setting"] == "daybreak"
    assert payload["title"] == "Daybreak: off"
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved == {"CODEX_DAYBREAK": "off"}


@pytest.mark.asyncio
async def test_daybreak_command_needs_the_codex_provider(tmp_path: Path) -> None:
    session = _session(tmp_path)
    await session.handle_user_message("/daybreak on")
    assert "Codex" in _last(session.bus, "error")["detail"]
    assert session.conversation_history == []
