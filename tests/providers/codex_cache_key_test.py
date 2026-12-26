"""Codex requests carry the conversation's prompt cache key."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock, patch

from kerkov.core.config_manager import ConfigManager
from kerkov.core.conversation_engine import ConversationEngine
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import Message
from kerkov.providers import create_provider_from_name
from kerkov.providers.base_provider import BaseLLMProvider
from kerkov.tools.load_tools_tool import LoadToolsTool
from kerkov.tools.tool_groups import visible_tools
from kerkov.tools.tool_suite import ToolSuite


class _FakeStreamResponse:
    status_code = 200

    async def __aenter__(self) -> "_FakeStreamResponse":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def aiter_lines(self):
        completed = {"type": "response.completed", "response": {"output": []}}
        yield f"data: {json.dumps(completed)}"


def _create_mock_client() -> MagicMock:
    client = MagicMock()
    client.__aenter__.return_value = client
    client.stream.side_effect = lambda *args, **kwargs: _FakeStreamResponse()
    return client


def _codex(directory: str) -> BaseLLMProvider:
    config = ConfigManager(
        codex_access_token="test-token",
        codex_state_path=str(Path(directory) / "auth.json"),
    )
    provider = create_provider_from_name(config, "codex")
    assert provider is not None
    provider._ensure_auth = lambda **kwargs: None  # type: ignore[attr-defined]
    return provider


def _store(directory: str) -> EngagementStore:
    return EngagementStore(Path(directory) / "engagements")


def _start(store: EngagementStore) -> str:
    return store.start_engagement("purple", "model", "standard", "normal")


class CodexCacheKeyTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def _request(
        self,
        provider: BaseLLMProvider,
        store: Optional[EngagementStore],
        **complete: Any,
    ) -> tuple[Optional[str], Optional[str]]:
        """The (body key, header) one engine completion sends."""
        client = _create_mock_client()
        session = SimpleNamespace(provider=provider, engagement_store=store)
        with patch(
            "kerkov.providers.codex.provider.httpx.AsyncClient", return_value=client
        ):
            asyncio.run(
                ConversationEngine()._measured_complete(
                    session,  # type: ignore[arg-type]
                    messages=[Message(role="user", content="hi")],
                    **complete,
                )
            )
        sent = client.stream.call_args.kwargs
        self.sent_tools = sent["json"].get("tools")
        return sent["json"].get("prompt_cache_key"), sent["headers"].get("session_id")

    def test_key_is_the_conversation_id_across_provider_switches_and_resume(
        self,
    ) -> None:
        store = _store(self.directory)
        engagement_id = _start(store)
        expected = (engagement_id, engagement_id)

        self.assertEqual(self._request(_codex(self.directory), store), expected)
        switched = _codex(self.directory).fork("another-model")
        self.assertEqual(self._request(switched, store), expected)

        store.append_message(Message(role="user", content="hi"))
        resumed = _store(self.directory)
        self.assertIsNotNone(resumed.load_engagement(engagement_id))
        self.assertEqual(self._request(_codex(self.directory), resumed), expected)

    def test_loading_tools_keeps_the_key_and_extends_the_same_tool_list(self) -> None:
        store = _store(self.directory)
        engagement_id = _start(store)
        tools = ToolSuite.get_tools(
            {}, config=ConfigManager(EXECUTION_ENABLED=True), credentials=MagicMock()
        )
        tools.append(LoadToolsTool(lambda: tools, lambda: store))
        provider = _codex(self.directory)
        sent = []
        for loaded in ((), ("compliance",), ("compliance",)):
            key, _ = self._request(provider, store, tools=visible_tools(tools, loaded))
            self.assertEqual(key, engagement_id)
            sent.append(self.sent_tools)

        core, first, again = sent
        self.assertEqual(json.dumps(first[: len(core)]), json.dumps(core))
        self.assertEqual(json.dumps(first), json.dumps(again))
        self.assertEqual(
            {tool["name"] for tool in first[len(core) :]},
            {"compliance_scan", "compliance_profile", "compliance_report", "ansible"},
        )

    def test_resuming_by_path_or_renamed_file_keeps_the_recorded_id(self) -> None:
        store = _store(self.directory)
        engagement_id = _start(store)
        store.append_message(Message(role="user", content="hi"))
        transcript = store.store_dir / f"{engagement_id}.jsonl"
        renamed = store.store_dir / "résumé-ü.jsonl"
        renamed.write_bytes(transcript.read_bytes())
        expected = (engagement_id, engagement_id)

        for resumed_with in (
            engagement_id,
            str(transcript.with_suffix("")),
            renamed.stem,
        ):
            with self.subTest(resumed_with=resumed_with):
                resumed = _store(self.directory)
                self.assertIsNotNone(resumed.load_engagement(resumed_with))
                self.assertEqual(
                    self._request(_codex(self.directory), resumed), expected
                )

    def test_an_id_unfit_for_a_header_is_sent_as_an_ascii_digest(self) -> None:
        store = _store(self.directory)
        transcript = store.store_dir / "edited.jsonl"
        header = {
            "type": "metadata",
            "id": "résumé " + "x" * 100,
            "created_at": "2026-12-01T00:00:00+00:00",
            "updated_at": "2026-12-01T00:00:00+00:00",
            "mode": "purple",
            "model": "model",
            "verbosity": "standard",
            "approval_mode": "normal",
        }
        transcript.write_text(json.dumps(header) + "\n", encoding="utf-8")
        self.assertIsNotNone(store.load_engagement("edited"))

        key, header_value = self._request(_codex(self.directory), store)

        self.assertEqual(key, header_value)
        self.assertRegex(key or "", r"^[0-9a-f]{32}$")

    def test_each_conversation_and_agent_has_its_own_key(self) -> None:
        provider = _codex(self.directory)
        parent, child = _store(self.directory), _store(self.directory)
        _start(parent)
        _start(child)

        self.assertNotEqual(
            self._request(provider, parent), self._request(provider, child)
        )

    def test_no_conversation_sends_no_key(self) -> None:
        self.assertEqual(self._request(_codex(self.directory), None), (None, None))


if __name__ == "__main__":
    unittest.main()
