"""Requests to Claude models that reject sampling params or bind thinking blocks."""

import asyncio
import types
import unittest
from typing import Any, List
from unittest.mock import MagicMock

import anthropic
import httpx

from kerkov.models.basic_models import Message
from kerkov.providers.anthrophic_provider import (
    THINKING_BINDING_BETA,
    AnthropicProvider,
    accepts_sampling_params,
)

_MISMATCH = (
    "messages.5.content.0: Invalid `signature` in `thinking` block. The block is "
    "bound to a different conversation."
)


def _bad_request(message: str) -> anthropic.BadRequestError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(400, request=request)
    return anthropic.BadRequestError(message, response=response, body=None)


class _FakeStream:
    def __init__(self, outcome: Any) -> None:
        self._outcome = outcome
        self.text_stream = self._chunks()

    async def _chunks(self):
        yield "ok"

    async def __aenter__(self):
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_final_message(self):
        return types.SimpleNamespace(
            content=[types.SimpleNamespace(type="text", text="ok")],
            stop_reason="end_turn",
            usage=types.SimpleNamespace(input_tokens=10, output_tokens=2),
        )


def _create_mock_provider(model: str, outcomes: List[Any]) -> AnthropicProvider:
    provider = AnthropicProvider(api_key="test-key", model=model)
    provider.client = MagicMock()
    provider.client.messages.stream = MagicMock(
        side_effect=[_FakeStream(outcome) for outcome in outcomes]
    )
    return provider


def _complete(provider: AnthropicProvider, temperature=None):
    return asyncio.run(
        provider.complete([Message(role="user", content="hi")], temperature=temperature)
    )


def _sent(provider: AnthropicProvider, call: int) -> dict:
    return provider.client.messages.stream.call_args_list[call].kwargs


class SamplingParamsTest(unittest.TestCase):
    def test_models_that_reject_sampling_params(self):
        for model in (
            "claude-opus-5-5",
            "claude-opus-4-7",
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-fable-5-2",
        ):
            self.assertFalse(accepts_sampling_params(model), model)

    def test_models_that_accept_sampling_params(self):
        for model in ("claude-sonnet-4-5-20250929", "claude-opus-4-6"):
            self.assertTrue(accepts_sampling_params(model), model)

    def test_temperature_is_omitted_where_it_would_be_rejected(self):
        provider = _create_mock_provider("claude-opus-5-5", [None])

        _complete(provider, temperature=0.0)

        self.assertNotIn("temperature", _sent(provider, 0))

    def test_temperature_is_kept_for_older_models(self):
        provider = _create_mock_provider("claude-sonnet-4-5-20250929", [None])

        _complete(provider, temperature=0.0)

        self.assertEqual(_sent(provider, 0)["temperature"], 0.0)


class ThinkingBindingTest(unittest.TestCase):
    def test_requests_send_no_thinking_config_by_default(self):
        provider = _create_mock_provider("claude-opus-5-5", [None])

        _complete(provider)

        self.assertNotIn("thinking", _sent(provider, 0))
        self.assertNotIn("extra_headers", _sent(provider, 0))

    def test_binding_mismatch_retries_once_dropping_mismatched_blocks(self):
        provider = _create_mock_provider(
            "claude-opus-5-5", [_bad_request(_MISMATCH), None]
        )

        response = _complete(provider)

        self.assertEqual(response.content, "ok")
        retry = _sent(provider, 1)
        self.assertEqual(
            retry["thinking"],
            {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            },
        )
        self.assertEqual(
            retry["extra_headers"], {"anthropic-beta": THINKING_BINDING_BETA}
        )

    def test_later_requests_drop_without_failing_first(self):
        provider = _create_mock_provider(
            "claude-opus-5-5", [_bad_request(_MISMATCH), None, None]
        )
        _complete(provider)

        _complete(provider)

        self.assertEqual(provider.client.messages.stream.call_count, 3)
        self.assertIn("thinking", _sent(provider, 2))

    def test_model_switch_stops_dropping(self):
        provider = _create_mock_provider(
            "claude-opus-5-5", [_bad_request(_MISMATCH), None, None]
        )
        _complete(provider)

        provider.set_model("claude-sonnet-4-5-20250929")
        _complete(provider)

        self.assertNotIn("thinking", _sent(provider, 2))

    def test_other_bad_requests_are_not_retried(self):
        provider = _create_mock_provider(
            "claude-opus-5-5", [_bad_request("max_tokens: too large")]
        )

        with self.assertRaises(anthropic.BadRequestError):
            _complete(provider)

        self.assertEqual(provider.client.messages.stream.call_count, 1)

    def test_a_mismatch_while_already_dropping_is_raised(self):
        provider = _create_mock_provider(
            "claude-opus-5-5",
            [_bad_request(_MISMATCH), None, _bad_request(_MISMATCH)],
        )
        _complete(provider)

        with self.assertRaises(anthropic.BadRequestError):
            _complete(provider)

        self.assertEqual(provider.client.messages.stream.call_count, 3)


if __name__ == "__main__":
    unittest.main()
