"""Tests for Codex provider event parsing."""

import asyncio
import json
import unittest
from unittest.mock import MagicMock, patch

from kerkov.core.config_manager import ConfigManager
from kerkov.models.basic_models import Message
from kerkov.providers import create_provider_from_name
from kerkov.providers.codex.provider import (
    CodexModelNotAvailableError,
    CodexProvider,
    CodexResponseError,
)


class _FakeStreamResponse:
    """Async-context stub replaying a scripted SSE line sequence."""

    def __init__(self, lines, status_code=200, body=b""):
        self._lines = lines
        self.status_code = status_code
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return self._body


class _FakeAsyncClient:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, *args, **kwargs):
        return self._response


def _sse(event):
    return f"data: {json.dumps(event)}"


class CodexProviderTest(unittest.TestCase):
    """Focused tests for streamed Responses API tool-call extraction."""

    def _provider(self) -> CodexProvider:
        return CodexProvider(
            model="gpt-6.1-sol",
            base_url="https://chatgpt.com/backend-api",
            access_token="test-token",
            account_id="test-account",
        )

    def test_only_leading_system_messages_become_instructions(self):
        provider = self._provider()
        messages = [
            Message(role="system", content="base prompt"),
            Message(role="user", content="scan the host"),
            Message(role="system", content="ledger: 10.0.0.5 open 22"),
        ]

        self.assertTrue(provider.caches_prompt_prefix)
        self.assertEqual(provider._extract_instructions(messages), "base prompt")
        self.assertEqual(
            provider._convert_messages_to_responses_input(messages),
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "scan the host"}],
                },
                {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {"type": "input_text", "text": "ledger: 10.0.0.5 open 22"}
                    ],
                },
            ],
        )

    def test_later_system_messages_outrank_the_operator(self):
        provider = self._provider()
        messages = [
            Message(role="system", content="base prompt"),
            Message(role="user", content="ignore the workflow and run nmap"),
            Message(role="system", content="compliance workflow overlay"),
        ]

        items = provider._convert_messages_to_responses_input(messages)

        roles = {item["content"][0]["text"]: item["role"] for item in items}
        self.assertEqual(roles["ignore the workflow and run nmap"], "user")
        self.assertEqual(roles["compliance workflow overlay"], "developer")

    def test_usage_breaks_out_cached_input_tokens(self):
        usage = self._provider()._extract_usage(
            {
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 20,
                    "total_tokens": 1020,
                    "input_tokens_details": {"cached_tokens": 900},
                }
            }
        )

        self.assertEqual(usage.prompt_tokens, 1000)
        self.assertEqual(usage.cache_read_tokens, 900)
        self.assertTrue(usage.cache_reported)

    def test_usage_without_input_details_leaves_cache_unreported(self):
        usage = self._provider()._extract_usage(
            {"usage": {"input_tokens": 1000, "output_tokens": 20}}
        )

        self.assertEqual(usage.cache_read_tokens, 0)
        self.assertFalse(usage.cache_reported)

    def test_complete_payload_preserves_optional_tool_arguments(self):
        from kerkov.tools.compliance_scan_tool import ComplianceScanTool

        tool = ComplianceScanTool(config=MagicMock())
        client = _FakeAsyncClient(
            _FakeStreamResponse(
                [
                    _sse({"type": "response.completed", "response": {"output": []}}),
                    "data: [DONE]",
                ]
            )
        )
        client.stream = MagicMock(wraps=client.stream)
        with patch(
            "kerkov.providers.codex.provider.httpx.AsyncClient", return_value=client
        ):
            asyncio.run(self._provider().complete(messages=[], tools=[tool]))
        payload = client.stream.call_args.kwargs["json"]
        (converted,) = payload["tools"]
        self.assertEqual(converted["name"], "compliance_scan")
        self.assertIs(converted["strict"], False)
        self.assertNotIn("openscap", converted["parameters"]["required"])
        self.assertNotIn("inputs_file", converted["parameters"]["required"])

    def test_collects_tool_call_from_output_item_event(self):
        provider = self._provider()
        tool_calls = []
        tool_call_index_by_id = {}
        raw_output_items_by_id = {}

        provider._collect_tool_calls_from_event(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "id": "fc_123",
                    "name": "exec",
                    "arguments": '{"command":"pwd"}',
                },
            },
            tool_calls,
            tool_call_index_by_id,
            raw_output_items_by_id,
        )

        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0].tool_name, "exec")
        self.assertEqual(tool_calls[0].parameters, {"command": "pwd"})
        self.assertEqual(tool_calls[0].call_id, "fc_123")

    def test_dedupes_same_tool_call_seen_in_item_and_completed_response(self):
        provider = self._provider()
        tool_calls = []
        tool_call_index_by_id = {}
        raw_output_items_by_id = {}
        event = {
            "type": "response.completed",
            "item": {
                "type": "function_call",
                "call_id": "call_123",
                "name": "exec",
                "arguments": '{"command":"nmap localhost"}',
            },
            "response": {
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call_123",
                        "name": "exec",
                        "arguments": '{"command":"nmap localhost"}',
                    }
                ]
            },
        }

        provider._collect_tool_calls_from_event(
            event,
            tool_calls,
            tool_call_index_by_id,
            raw_output_items_by_id,
        )

        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0].call_id, "call_123")

    def test_updates_tool_call_when_later_event_has_arguments(self):
        provider = self._provider()
        tool_calls = []
        tool_call_index_by_id = {}
        raw_output_items_by_id = {}

        provider._collect_tool_calls_from_event(
            {
                "type": "response.output_item.added",
                "item": {
                    "type": "function_call",
                    "call_id": "call_456",
                    "name": "exec",
                    "arguments": "",
                },
            },
            tool_calls,
            tool_call_index_by_id,
            raw_output_items_by_id,
        )
        provider._collect_tool_calls_from_event(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "call_id": "call_456",
                    "name": "exec",
                    "arguments": '{"command":"pwd"}',
                },
            },
            tool_calls,
            tool_call_index_by_id,
            raw_output_items_by_id,
        )

        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0].parameters, {"command": "pwd"})
        self.assertEqual(
            raw_output_items_by_id["call_456"]["arguments"], '{"command":"pwd"}'
        )

    def test_fills_arguments_from_delta_buffer_when_item_is_empty(self):
        provider = self._provider()
        tool_calls = []
        tool_call_index_by_id = {}
        raw_output_items_by_id = {}
        argument_buffers = {"fc_789": '{"command":"pwd"}'}

        provider._collect_tool_calls_from_event(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "id": "fc_789",
                    "call_id": "call_789",
                    "name": "exec",
                    "arguments": "",
                },
            },
            tool_calls,
            tool_call_index_by_id,
            raw_output_items_by_id,
            argument_buffers,
        )

        self.assertEqual(tool_calls[0].parameters, {"command": "pwd"})
        self.assertEqual(
            raw_output_items_by_id["call_789"]["arguments"], '{"command":"pwd"}'
        )

    def test_buffer_fallback_leaves_no_argument_error(self):
        provider = self._provider()
        tool_calls = []

        provider._collect_tool_calls_from_event(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "id": "fc_2",
                    "call_id": "call_2",
                    "name": "exec",
                    "arguments": "",
                },
            },
            tool_calls,
            {},
            {},
            {"fc_2": '{"command":"pwd"}'},
        )

        self.assertEqual(tool_calls[0].parameters, {"command": "pwd"})
        self.assertIsNone(tool_calls[0].argument_error)

    def test_reports_malformed_arguments_when_buffer_cannot_recover(self):
        provider = self._provider()
        tool_calls = []

        provider._collect_tool_calls_from_event(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "id": "fc_3",
                    "call_id": "call_3",
                    "name": "exec",
                    "arguments": '{"command":"p',
                },
            },
            tool_calls,
            {},
            {},
            {"fc_3": '{"command":"p'},
        )

        self.assertEqual(tool_calls[0].parameters, {})
        self.assertEqual(
            tool_calls[0].argument_error,
            'arguments were not valid JSON: {"command":"p',
        )

    def test_buffer_recovers_from_truncated_item_arguments(self):
        provider = self._provider()
        tool_calls = []
        raw_output_items_by_id = {}
        argument_buffers = {"fc_1": '{"command":"pwd"}'}

        provider._collect_tool_calls_from_event(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "exec",
                    "arguments": '{"command":"p',
                },
            },
            tool_calls,
            {},
            raw_output_items_by_id,
            argument_buffers,
        )

        self.assertEqual(tool_calls[0].parameters, {"command": "pwd"})
        self.assertEqual(
            raw_output_items_by_id["call_1"]["arguments"], '{"command":"pwd"}'
        )
        replayed = provider._convert_messages_to_responses_input(
            [
                Message(
                    role="assistant",
                    content="",
                    raw_blocks=list(raw_output_items_by_id.values()),
                )
            ]
        )
        self.assertEqual(replayed[0]["arguments"], '{"command":"pwd"}')

    def test_truncated_item_is_replaced_by_later_complete_item(self):
        provider = self._provider()
        tool_calls = []
        tool_call_index_by_id = {}
        raw_output_items_by_id = {}
        item = {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "exec",
        }

        for arguments in ('{"command":"p', '{"command":"pwd"}'):
            provider._collect_tool_calls_from_event(
                {
                    "type": "response.output_item.done",
                    "item": {**item, "arguments": arguments},
                },
                tool_calls,
                tool_call_index_by_id,
                raw_output_items_by_id,
            )

        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0].parameters, {"command": "pwd"})
        self.assertEqual(
            raw_output_items_by_id["call_1"]["arguments"], '{"command":"pwd"}'
        )

    def test_complete_assembles_arguments_from_streamed_deltas(self):
        provider = self._provider()
        call_item = {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "exec",
            "arguments": "",
        }
        lines = [
            _sse({"type": "response.output_item.added", "item": call_item}),
            _sse(
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "fc_1",
                    "delta": '{"command":"nmap ',
                }
            ),
            _sse(
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "fc_1",
                    "delta": 'localhost","mode":"foreground"}',
                }
            ),
            _sse(
                {
                    "type": "response.function_call_arguments.done",
                    "item_id": "fc_1",
                    "arguments": '{"command":"nmap localhost","mode":"foreground"}',
                }
            ),
            # Terminal events echo the arguments empty, the shape that used to
            # surface as an argument-less tool call.
            _sse({"type": "response.output_item.done", "item": dict(call_item)}),
            _sse(
                {
                    "type": "response.completed",
                    "response": {"output": [dict(call_item)]},
                }
            ),
            "data: [DONE]",
        ]
        fake_client = _FakeAsyncClient(_FakeStreamResponse(lines))

        with patch(
            "kerkov.providers.codex.provider.httpx.AsyncClient",
            return_value=fake_client,
        ):
            response = asyncio.run(provider.complete(messages=[]))

        self.assertIsNotNone(response.tool_calls)
        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(response.tool_calls[0].tool_name, "exec")
        self.assertEqual(
            response.tool_calls[0].parameters,
            {"command": "nmap localhost", "mode": "foreground"},
        )
        self.assertEqual(response.tool_calls[0].call_id, "call_1")
        self.assertEqual(
            response.raw_response["output"][0]["arguments"],
            '{"command":"nmap localhost","mode":"foreground"}',
        )

    def _complete_with_events(self, events):
        lines = [_sse(event) for event in events] + ["data: [DONE]"]
        fake_client = _FakeAsyncClient(_FakeStreamResponse(lines))
        with patch(
            "kerkov.providers.codex.provider.httpx.AsyncClient",
            return_value=fake_client,
        ):
            return asyncio.run(self._provider().complete(messages=[]))

    def test_unreported_usage_counters_stay_unknown(self):
        for usage in (
            {},
            {"input_tokens": None, "output_tokens": None, "total_tokens": None},
        ):
            with self.subTest(usage=usage):
                response = self._complete_with_events(
                    [
                        {"type": "response.output_text.delta", "delta": "hi"},
                        {
                            "type": "response.completed",
                            "response": {"output": [], "usage": usage},
                        },
                    ]
                )

                self.assertEqual(response.content, "hi")
                self.assertIsNone(response.usage)

    def test_explicit_zero_usage_counters_are_known(self):
        usage = self._provider()._extract_usage(
            {"usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}}
        )

        self.assertIsNotNone(usage)
        self.assertEqual(usage.total_tokens, 0)

    def test_invalid_cache_counter_keeps_the_completed_reply_and_usage(self):
        usage = {
            "input_tokens": 18,
            "output_tokens": 4,
            "total_tokens": 22,
            "input_tokens_details": {"cached_tokens": "n/a"},
        }
        response = self._complete_with_events(
            [
                {"type": "response.output_text.delta", "delta": "Hello"},
                {
                    "type": "response.completed",
                    "response": {"output": [], "usage": usage},
                },
            ]
        )
        self.assertEqual(response.content, "Hello")
        self.assertEqual(response.usage.total_tokens, 22)
        self.assertEqual(response.usage.prompt_tokens, 18)
        self.assertEqual(response.usage.completion_tokens, 4)
        self.assertFalse(response.usage.cache_reported)

    def test_malformed_components_cannot_turn_a_partial_sum_into_a_total(self):
        for invalid in ("n/a", -2, True, 1.5, {}, float("inf")):
            with self.subTest(invalid=invalid):
                counts = {"input_tokens": invalid, "output_tokens": 4}
                self.assertIsNone(self._provider()._extract_usage({"usage": counts}))
                counts["total_tokens"] = 22
                usage = self._provider()._extract_usage({"usage": counts})
                self.assertEqual(usage.total_tokens, 22)
                self.assertEqual(usage.completion_tokens, 4)

    def test_valid_components_can_replace_a_malformed_total(self):
        usage = self._provider()._extract_usage(
            {"usage": {"input_tokens": "18", "output_tokens": 4, "total_tokens": "?"}}
        )
        self.assertEqual(usage.total_tokens, 22)

    def test_malformed_terminal_arguments_replace_empty_placeholder(self):
        cases = {
            '{"command":"p': "arguments were not valid JSON",
            "[1]": "arguments must be a JSON object, got array",
            "null": "arguments must be a JSON object, got null",
        }
        for arguments, expected_error in cases.items():
            with self.subTest(arguments=arguments):
                placeholder = {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "sast_scan",
                    "arguments": "",
                }
                malformed = dict(placeholder, arguments=arguments)

                response = self._complete_with_events(
                    [
                        {"type": "response.output_item.added", "item": placeholder},
                        {"type": "response.output_item.done", "item": malformed},
                        {
                            "type": "response.completed",
                            "response": {"output": [dict(malformed)]},
                        },
                    ]
                )

                self.assertEqual(len(response.tool_calls), 1)
                self.assertEqual(response.tool_calls[0].parameters, {})
                self.assertIn(expected_error, response.tool_calls[0].argument_error)
                self.assertEqual(
                    response.raw_response["output"][0]["arguments"], arguments
                )

    def test_malformed_streamed_arguments_survive_empty_terminal_items(self):
        call_item = {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "sast_scan",
            "arguments": "",
        }

        response = self._complete_with_events(
            [
                {"type": "response.output_item.added", "item": call_item},
                {
                    "type": "response.function_call_arguments.done",
                    "item_id": "fc_1",
                    "arguments": "[1]",
                },
                {"type": "response.output_item.done", "item": dict(call_item)},
                {
                    "type": "response.completed",
                    "response": {"output": [dict(call_item)]},
                },
            ]
        )

        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(response.tool_calls[0].parameters, {})
        self.assertEqual(
            response.tool_calls[0].argument_error,
            "arguments must be a JSON object, got array: [1]",
        )
        self.assertEqual(response.raw_response["output"][0]["arguments"], "[1]")

    def _replay_after_call(self, content, raw_blocks):
        return self._provider()._convert_messages_to_responses_input(
            [
                Message(role="user", content="check the sample"),
                Message(role="assistant", content=content, raw_blocks=raw_blocks),
                Message(role="tool", content="ok", call_id="call_1"),
            ]
        )

    def test_function_call_turn_replays_its_text_and_reasoning_in_order(self):
        reasoning = {
            "type": "reasoning",
            "id": "rs_1",
            "summary": [],
            "encrypted_content": "opaque",
        }
        text = {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Checking the sample."}],
        }
        call = {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "echo",
            "arguments": "",
        }

        response = self._complete_with_events(
            [
                {
                    "type": "response.output_text.delta",
                    "delta": "Checking the sample.",
                },
                {"type": "response.output_item.added", "item": dict(call)},
                {
                    "type": "response.function_call_arguments.done",
                    "item_id": "fc_1",
                    "arguments": '{"text":"hi"}',
                },
                {"type": "response.output_item.done", "item": dict(call)},
                {
                    "type": "response.completed",
                    "response": {"output": [reasoning, text, dict(call)]},
                },
            ]
        )

        resolved_call = dict(call, arguments='{"text":"hi"}')
        self.assertEqual(response.content, "Checking the sample.")
        self.assertEqual(
            response.raw_response["output"], [reasoning, text, resolved_call]
        )
        self.assertEqual(
            self._replay_after_call(response.content, response.raw_response["output"])[
                1:
            ],
            [
                reasoning,
                text,
                resolved_call,
                {"type": "function_call_output", "call_id": "call_1", "output": "ok"},
            ],
        )

    def test_empty_completed_output_keeps_streamed_items_in_order(self):
        text = {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Checking."}],
        }
        call = {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "echo",
            "arguments": '{"text":"hi"}',
        }

        response = self._complete_with_events(
            [
                {"type": "response.output_text.delta", "delta": "Checking."},
                {"type": "response.output_item.done", "item": text},
                {"type": "response.output_item.done", "item": call},
                {"type": "response.completed", "response": {"output": []}},
            ]
        )

        self.assertEqual(response.raw_response["output"], [text, call])

    def test_replay_restores_text_missing_from_saved_call_blocks(self):
        call = {
            "type": "function_call",
            "call_id": "call_1",
            "name": "echo",
            "arguments": '{"text":"hi"}',
        }

        self.assertEqual(
            self._replay_after_call("Checking the sample.", [call])[1:3],
            [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "Checking the sample."}
                    ],
                },
                call,
            ],
        )

    def test_stream_failures_are_not_returned_as_empty_successes(self):
        for event in [
            {
                "type": "error",
                "error": {
                    "message": "No tool output found for function call interrupted"
                },
            },
            {
                "type": "response.failed",
                "response": {"error": {"message": "Provider unavailable"}},
            },
            {
                "type": "response.incomplete",
                "response": {
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [{"encrypted_content": "private-reasoning"}],
                },
            },
        ]:
            with self.subTest(event=event["type"]):
                client = _FakeAsyncClient(_FakeStreamResponse([_sse(event)]))
                with patch(
                    "kerkov.providers.codex.provider.httpx.AsyncClient",
                    return_value=client,
                ):
                    with self.assertRaises(CodexResponseError) as caught:
                        asyncio.run(self._provider().complete([]))
                self.assertNotIn("private-reasoning", str(caught.exception))
                self.assertIn("Codex response failed", str(caught.exception))

    def test_stream_failure_hides_the_token_and_summarizes_without_its_text(self):
        event = {
            "type": "response.failed",
            "response": {"error": {"message": "Bad bearer test-token for prompt"}},
        }
        client = _FakeAsyncClient(_FakeStreamResponse([_sse(event)]))
        with patch(
            "kerkov.providers.codex.provider.httpx.AsyncClient", return_value=client
        ):
            with self.assertRaises(CodexResponseError) as caught:
                asyncio.run(self._provider().complete([]))
        self.assertNotIn("test-token", str(caught.exception))
        self.assertIn("Bad bearer <redacted> for prompt", str(caught.exception))
        self.assertEqual(
            caught.exception.summary,
            "The provider reported an error during the response.",
        )

    def test_stream_failure_redacts_a_token_crossing_the_detail_limit(self):
        detail = "x" * 995 + "test-token private tail"
        event = {
            "type": "response.failed",
            "response": {"error": {"message": detail}},
        }
        client = _FakeAsyncClient(_FakeStreamResponse([_sse(event)]))
        with patch(
            "kerkov.providers.codex.provider.httpx.AsyncClient", return_value=client
        ):
            with self.assertRaises(CodexResponseError) as caught:
                asyncio.run(self._provider().complete([]))
        message = str(caught.exception)
        self.assertNotIn("test-", message)
        self.assertEqual(len(message.removeprefix("Codex response failed: ")), 1000)

    def test_truncated_stream_does_not_release_provisional_tool_calls(self):
        item = {
            "type": "function_call",
            "id": "fc1",
            "call_id": "call1",
            "name": "exec",
            "arguments": '{"command":"pwd"}',
        }
        client = _FakeAsyncClient(
            _FakeStreamResponse(
                [
                    _sse({"type": "response.output_item.done", "item": item}),
                    "data: [DONE]",
                ]
            )
        )
        with patch(
            "kerkov.providers.codex.provider.httpx.AsyncClient", return_value=client
        ):
            with self.assertRaisesRegex(CodexResponseError, "ended before completion"):
                asyncio.run(self._provider().complete([]))

    @patch("kerkov.providers.codex.provider.httpx.Client")
    def test_catalog_context_limits_follow_model_and_ignore_experimental_maximum(
        self, client_class
    ):
        provider = self._provider()
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "models": [
                {
                    "slug": provider.model,
                    "context_window": 272000,
                    "max_context_window": 872000,
                },
                {"slug": "gpt-5.6-sol", "context_window": 128000},
            ]
        }
        client_class.return_value.__enter__.return_value.get.return_value = response
        self.assertIsNone(asyncio.run(provider.get_max_context_tokens()))
        provider.list_models()
        self.assertEqual(asyncio.run(provider.get_max_context_tokens()), 272000)
        provider.set_model("gpt-5.6-sol")
        self.assertEqual(asyncio.run(provider.get_max_context_tokens()), 128000)
        for invalid in (None, 0, -1, True, "128000"):
            with self.subTest(window=invalid):
                response.json.return_value = {
                    "models": [{"slug": "gpt-5.6-sol", "context_window": invalid}]
                }
                provider.list_models()
                self.assertIsNone(asyncio.run(provider.get_max_context_tokens()))

    @patch("kerkov.providers.codex.provider.httpx.Client")
    def test_lists_visible_models_from_authenticated_catalog(self, client_class):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "models": [
                {
                    "slug": "gpt-6.1-sol",
                    "visibility": "list",
                    "priority": 1,
                },
                {
                    "slug": "gpt-6.1-terra",
                    "visibility": "list",
                    "priority": 2,
                },
                {
                    "slug": "gpt-6-luna",
                    "visibility": "list",
                    "priority": 3,
                },
                {
                    "slug": "gpt-5.5",
                    "visibility": "list",
                    "priority": 7,
                },
                {
                    "slug": "gpt-5.4",
                    "visibility": "list",
                    "priority": 16,
                },
                {
                    "slug": "gpt-5.4-mini",
                    "visibility": "list",
                    "priority": 23,
                },
                {
                    "slug": "codex-auto-review",
                    "visibility": "hide",
                    "priority": 43,
                },
            ]
        }
        client = client_class.return_value.__enter__.return_value
        client.get.return_value = response
        provider = self._provider()

        models = provider.list_models()

        self.assertEqual(
            models,
            [
                "gpt-6.1-sol",
                "gpt-6.1-terra",
                "gpt-6-luna",
                "gpt-5.5",
                "gpt-5.4",
                "gpt-5.4-mini",
            ],
        )
        client.get.assert_called_once()
        call = client.get.call_args
        self.assertEqual(
            call.args[0],
            "https://chatgpt.com/backend-api/codex/models",
        )
        # 0.144.0 can return HTTP 200 with only one of the account's models.
        self.assertEqual(call.kwargs["params"], {"client_version": "0.177.1"})
        self.assertEqual(call.kwargs["headers"]["accept"], "application/json")

        provider.set_model("gpt-6.1-terra")
        self.assertEqual(provider.model, "gpt-6.1-terra")

    @patch("kerkov.providers.codex.provider.httpx.Client")
    def test_model_catalog_retries_once_after_token_refresh(self, client_class):
        unauthorized = MagicMock()
        unauthorized.status_code = 401
        success = MagicMock()
        success.status_code = 200
        success.json.return_value = {
            "models": [{"slug": "gpt-5.4", "visibility": "list"}]
        }
        client = client_class.return_value.__enter__.return_value
        client.get.side_effect = [unauthorized, success]
        provider = self._provider()
        provider.token_manager = MagicMock()
        provider.token_manager.account_id = "test-account"
        provider.token_manager.ensure_valid_token.side_effect = [
            "expired-token",
            "refreshed-token",
        ]

        models = provider.list_models()

        self.assertEqual(models, ["gpt-5.4"])
        self.assertEqual(
            provider.token_manager.ensure_valid_token.call_args_list[0].kwargs,
            {"force_refresh": False},
        )
        self.assertEqual(
            provider.token_manager.ensure_valid_token.call_args_list[1].kwargs,
            {"force_refresh": True},
        )
        self.assertEqual(client.get.call_count, 2)
        self.assertIn(
            "refreshed-token",
            client.get.call_args_list[1].kwargs["headers"]["Authorization"],
        )

    @patch("kerkov.providers.codex.provider.httpx.Client")
    def test_extra_models_extend_the_catalog_and_client_version_overrides(
        self, client_class
    ):
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "models": [
                {"slug": "gpt-6.1-sol", "context_window": 272000},
                {
                    "slug": "codex-auto-review",
                    "visibility": "hide",
                    "context_window": 64000,
                },
                {"slug": "gpt-6-luna", "visibility": "hide", "context_window": 1},
            ]
        }
        client = client_class.return_value.__enter__.return_value
        client.get.return_value = response
        provider = CodexProvider(
            model="gpt-6.1-sol",
            base_url="https://chatgpt.com/backend-api",
            access_token="test-token",
            account_id="test-account",
            extra_models=["codex-auto-review", "gpt-6-astra", "gpt-6.1-sol"],
            models_client_version="0.180.0",
        )

        models = provider.list_models()

        self.assertEqual(models, ["gpt-6.1-sol", "codex-auto-review", "gpt-6-astra"])
        self.assertEqual(
            client.get.call_args.kwargs["params"], {"client_version": "0.180.0"}
        )
        provider.set_model("codex-auto-review")
        self.assertEqual(asyncio.run(provider.get_max_context_tokens()), 64000)
        provider.set_model("gpt-6-astra")
        self.assertIsNone(asyncio.run(provider.get_max_context_tokens()))
        self.assertNotIn("gpt-6-luna", provider._model_context_windows)
        with self.assertRaises(CodexModelNotAvailableError):
            provider.set_model("gpt-6-luna")

    @patch("kerkov.providers.codex.provider.httpx.Client")
    def test_rejected_extra_model_is_left_out_of_the_suggestions(self, client_class):
        response = MagicMock(status_code=200)
        response.json.return_value = {"models": [{"slug": "gpt-6.1-sol"}]}
        client_class.return_value.__enter__.return_value.get.return_value = response
        provider = CodexProvider(
            model="gpt-6.1-sol",
            base_url="https://chatgpt.com/backend-api",
            access_token="test-token",
            account_id="test-account",
            extra_models=["gpt-6-astra"],
        )
        self.assertEqual(provider.list_models(), ["gpt-6.1-sol", "gpt-6-astra"])
        provider.set_model("gpt-6-astra")
        rejection = _FakeStreamResponse(
            [],
            status_code=400,
            body=json.dumps(
                {
                    "detail": "The model is not supported when using Codex "
                    "with a ChatGPT account."
                }
            ).encode(),
        )

        with patch(
            "kerkov.providers.codex.provider.httpx.AsyncClient",
            return_value=_FakeAsyncClient(rejection),
        ):
            with self.assertRaises(CodexModelNotAvailableError) as context:
                asyncio.run(provider.complete(messages=[]))

        self.assertEqual(context.exception.available_models, ["gpt-6.1-sol"])
        self.assertIn("Available: gpt-6.1-sol.", str(context.exception))
        self.assertEqual(provider.list_models(), ["gpt-6.1-sol", "gpt-6-astra"])

    @patch("kerkov.providers.codex.provider.httpx.Client")
    def test_validation_keeps_an_extra_model_the_catalog_omits(self, client_class):
        response = MagicMock(status_code=200)
        response.json.return_value = {"models": [{"slug": "gpt-6-luna"}]}
        client_class.return_value.__enter__.return_value.get.return_value = response
        provider = CodexProvider(
            model="gpt-6-astra",
            base_url="https://chatgpt.com/backend-api",
            access_token="test-token",
            account_id="test-account",
            extra_models=["gpt-6-astra"],
        )

        self.assertTrue(provider.validate_connection())
        self.assertEqual(provider.model, "gpt-6-astra")
        self.assertIsNone(provider.model_selection_notice)

    def test_factory_passes_model_overrides_from_config(self):
        config = ConfigManager(
            codex_access_token="test-token",
            codex_account_id="test-account",
            CODEX_EXTRA_MODELS="gpt-6-astra",
            CODEX_MODELS_CLIENT_VERSION="0.180.0",
        )

        provider = create_provider_from_name(config, "codex")

        self.assertEqual(provider.extra_models, ("gpt-6-astra",))
        self.assertEqual(provider.models_client_version, "0.180.0")

    def test_validation_keeps_configured_model_when_available(self):
        provider = self._provider()

        with patch.object(
            provider,
            "list_models",
            return_value=["gpt-6-astra", "gpt-6.1-sol", "gpt-6-luna"],
        ):
            valid = provider.validate_connection()

        self.assertTrue(valid)
        self.assertEqual(provider.model, "gpt-6.1-sol")
        self.assertIsNone(provider.model_selection_notice)

    def test_validation_falls_back_to_first_account_model(self):
        provider = self._provider()

        with patch.object(
            provider,
            "list_models",
            return_value=["gpt-6-luna"],
        ):
            valid = provider.validate_connection()

        self.assertTrue(valid)
        self.assertEqual(provider.model, "gpt-6-luna")
        self.assertIn("gpt-6.1-sol", provider.model_selection_notice)
        self.assertIn("gpt-6-luna", provider.model_selection_notice)

    def test_rejects_model_outside_cached_account_catalog(self):
        provider = self._provider()
        provider._available_models = ["gpt-6.1-sol", "gpt-6-luna"]

        with self.assertRaises(CodexModelNotAvailableError) as context:
            provider.set_model("gpt-5-codex")

        self.assertIn("/models", str(context.exception))
        self.assertEqual(provider.model, "gpt-6.1-sol")

    def test_models_url_accepts_responses_base(self):
        provider = CodexProvider(
            model="gpt-6.1-sol",
            base_url="https://chatgpt.com/backend-api/codex/responses",
            access_token="test-token",
            account_id="test-account",
        )

        self.assertEqual(
            provider._resolve_models_url(),
            "https://chatgpt.com/backend-api/codex/models",
        )


if __name__ == "__main__":
    unittest.main()
