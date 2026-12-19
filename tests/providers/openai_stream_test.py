"""Tests for the OpenAI-compatible SSE stream reassembler."""

import asyncio
import unittest
from typing import AsyncIterator, List

from kerkov.providers.base_provider import IncompleteStreamError
from kerkov.providers.openai_stream import reconstruct_openai_stream


async def _aiter(lines: List[str]) -> AsyncIterator[str]:
    for line in lines:
        yield line


def _run(lines, on_delta=None):
    return asyncio.run(reconstruct_openai_stream(_aiter(lines), on_delta))


class ReconstructOpenAIStreamTest(unittest.TestCase):
    def test_content_deltas_concatenate_and_forward(self):
        deltas: List[str] = []
        data = _run(
            [
                'data: {"choices":[{"delta":{"role":"assistant"}}]}',
                'data: {"choices":[{"delta":{"content":"Hel"}}]}',
                'data: {"choices":[{"delta":{"content":"lo"}}]}',
                "data: [DONE]",
            ],
            deltas.append,
        )
        self.assertEqual(deltas, ["Hel", "lo"])
        self.assertEqual(data["choices"][0]["message"]["content"], "Hello")

    def test_tool_call_fragments_are_reassembled(self):
        data = _run(
            [
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
                '"type":"function","function":{"name":"exec","arguments":"{\\"cmd\\""}}]}}]}',
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
                '"function":{"arguments":":\\"ls\\"}"}}]}}]}',
                'data: {"choices":[{"finish_reason":"tool_calls","delta":{}}]}',
                "data: [DONE]",
            ]
        )
        tool_calls = data["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0]["id"], "call_1")
        self.assertEqual(tool_calls[0]["function"]["name"], "exec")
        self.assertEqual(tool_calls[0]["function"]["arguments"], '{"cmd":"ls"}')
        self.assertEqual(data["choices"][0]["finish_reason"], "tool_calls")

    def test_reasoning_is_reassembled_without_forwarding_to_output(self):
        deltas = []
        data = _run(
            [
                'data: {"choices":[{"delta":{"reasoning_content":"Inspect "}}]}',
                'data: {"choices":[{"delta":{"reasoning_content":"the file."}}]}',
                'data: {"choices":[{"delta":{"content":"Done."}}]}',
                "data: [DONE]",
            ],
            deltas.append,
        )
        self.assertEqual(deltas, ["Done."])
        self.assertEqual(
            data["choices"][0]["message"]["reasoning_content"], "Inspect the file."
        )

    def test_empty_reasoning_is_distinct_from_missing_reasoning(self):
        for delta, expected in [
            ('{"reasoning_content":""}', {"reasoning_content": ""}),
            ('{"reasoning_content":null}', {}),
            ("{}", {}),
        ]:
            with self.subTest(delta=delta):
                data = _run(
                    ['data: {"choices":[{"delta":' + delta + "}]}", "data: [DONE]"]
                )
                self.assertEqual(
                    data["choices"][0]["message"],
                    {"role": "assistant", "content": "", **expected},
                )

    def test_usage_and_model_are_captured(self):
        data = _run(
            [
                'data: {"model":"m1","choices":[{"delta":{"content":"x"}}]}',
                'data: {"usage":{"prompt_tokens":10,"completion_tokens":5,'
                '"total_tokens":15},"choices":[]}',
                "data: [DONE]",
            ]
        )
        self.assertEqual(data["model"], "m1")
        self.assertEqual(data["usage"]["prompt_tokens"], 10)
        self.assertEqual(data["usage"]["total_tokens"], 15)

    def test_malformed_and_non_data_lines_are_skipped(self):
        data = _run(
            [
                ": comment / keep-alive",
                "",
                "data: not-json",
                'data: {"choices":[{"delta":{"content":"ok"}}]}',
                "data: [DONE]",
            ]
        )
        self.assertEqual(data["choices"][0]["message"]["content"], "ok")

    def test_no_tool_calls_leaves_message_without_the_key(self):
        data = _run(['data: {"choices":[{"delta":{"content":"hi"}}]}', "data: [DONE]"])
        self.assertNotIn("tool_calls", data["choices"][0]["message"])

    def test_mid_stream_error_after_content_raises(self):
        with self.assertRaises(ValueError) as ctx:
            _run(
                [
                    'data: {"choices":[{"delta":{"content":"The scan shows "}}]}',
                    'data: {"error":{"code":500,"message":"upstream failure"}}',
                    "data: [DONE]",
                ]
            )
        self.assertIn("upstream failure", str(ctx.exception))

    def test_mid_stream_error_after_partial_tool_call_raises(self):
        with self.assertRaises(ValueError) as ctx:
            _run(
                [
                    'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
                    '"function":{"name":"exec","arguments":"{\\"cmd\\""}}]}}]}',
                    'data: {"error":"rate limited"}',
                    "data: [DONE]",
                ]
            )
        self.assertIn("rate limited", str(ctx.exception))

    def test_stream_closed_before_completion_raises(self):
        for lines in [
            ['data: {"choices":[{"delta":{"content":"The answer is "}}]}', ""],
            [
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
                '"function":{"name":"exec","arguments":"{\\"cmd\\""}}]}}]}'
            ],
            [],
        ]:
            with self.subTest(lines=lines):
                with self.assertRaises(IncompleteStreamError):
                    _run(lines)

    def test_finish_reason_without_done_completes(self):
        data = _run(
            [
                'data: {"choices":[{"delta":{"content":"Done."}}]}',
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            ]
        )
        self.assertEqual(data["choices"][0]["message"]["content"], "Done.")
        self.assertEqual(data["choices"][0]["finish_reason"], "stop")


if __name__ == "__main__":
    unittest.main()
