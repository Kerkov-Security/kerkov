"""Measure stored result text and replayed Codex input on synthetic data."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable
from unittest.mock import patch

import tiktoken
import tiktoken.load


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


async def measure(root: Path, count: Callable[[str], int]) -> None:
    # Import only inside the isolated home so Kerkov never opens a user log.
    from kerkov.agents.agent_session import AgentSession
    from kerkov.agents.models import AgentRunReport
    from kerkov.agents.report_format import build_report_result
    from kerkov.core.conversation_engine import (
        ConversationEngine,
        LoopSession,
        QuietSink,
        WhitelistAutoApproval,
        format_tool_result,
    )
    from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
    from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
    from kerkov.core.knowledge_base.models import LedgerEntry, LedgerSection
    from kerkov.core.tool_output import split_tool_output
    from kerkov.models.basic_models import Message, ToolCall
    from kerkov.providers.codex.provider import CodexProvider
    from kerkov.tools.base_tool import ToolResult

    def response(n: int) -> ToolResult:
        records = [{"id": i, "title": f"Café {i}"} for i in range(n)]
        return ToolResult(
            success=True,
            output=_json(records),
            metadata={"status": 200, "headers": {"x-count": str(n)}, "parsed": records},
        )

    agent = AgentSession(id="a1", agent_run_id="r1", profile="analysis", task="review")
    report = AgentRunReport(
        status="completed",
        agent_type=agent.profile,
        agent_run_id=agent.agent_run_id,
        findings="\n".join(f"Chapter {i} has a table." for i in range(24)),
        next_steps="Check the references.",
        tokens_used=800,
    )
    cases = [
        ("read", ToolResult(success=True, output="ok")),
        ("http", response(48)),
        ("agent_wait", build_report_result([(agent, report)])),
        (
            "mcp__notes__list",
            ToolResult(
                success=True,
                output="ok",
                metadata={"mcp_server": "notes", "mcp_tool": "list"},
            ),
        ),
        ("http", response(48)),
        ("http", response(400)),
    ]
    engine = ConversationEngine()
    provider = CodexProvider("fixture", "https://example.invalid", None)
    rows = [
        LedgerEntry(
            id=i,
            engagement_id="fixture",
            section=LedgerSection.FINDINGS,
            entry={"title": f"Chapter {i}", "note": "The index needs an update"},
            artifact_ref=i,
        )
        for i in range(1, 301)
    ]

    async def replay(label: str) -> None:
        kb = EngagementKnowledgeBase(label, root)
        try:
            ledger = FindingsLedger(kb)
            if label == "before":
                print(
                    "ledger rows | bytes | tokens | tokens without bullet indentation"
                )
                for size in (0, 8, 300):
                    block = ledger._render(rows[:size])
                    print(
                        size,
                        len(block.encode()),
                        count(block),
                        count(block.replace("\n  - ", "\n- ")),
                    )
            session = LoopSession(
                provider=provider,
                tools=[],
                history=[Message(role="user", content="Review notes.")],
                approval=WhitelistAutoApproval(),
                output=QuietSink(),
                max_iterations=10,
                knowledge_base=kb,
                kb_clip_threshold_bytes=8000,
                ledger_block=ledger._render(rows[:8]),
            )
            stored = cumulative = 0
            print(label, "tool | header | metadata | body | stored | request input")
            for index, (name, result) in enumerate(cases):
                call_id = f"c{index}"
                call = ToolCall(tool_name=name, parameters={}, call_id=call_id)
                normalized, ref = await engine._ingest_and_clip(session, call, result)
                text = format_tool_result(name, normalized)
                session.history.extend(
                    [
                        Message(
                            role="assistant",
                            content="",
                            raw_blocks=[
                                {
                                    "type": "function_call",
                                    "call_id": call_id,
                                    "name": name,
                                    "arguments": "{}",
                                }
                            ],
                        ),
                        Message(
                            role="tool", content=text, call_id=call_id, artifact_ref=ref
                        ),
                    ]
                )
                messages = engine._messages_for_provider(session)
                request = count(
                    _json(provider._convert_messages_to_responses_input(messages))
                )
                header, body = split_tool_output(text)
                metadata = next(
                    (
                        line
                        for line in header.splitlines(keepends=True)
                        if line.startswith("Metadata: ")
                    ),
                    "",
                )
                print(
                    name,
                    count(header.replace(metadata, "")),
                    count(metadata),
                    count(body),
                    count(text),
                    request,
                )
                stored += count(text)
                cumulative += request
            print(label, "stored", stored, "replayed", cumulative)
        finally:
            kb.close()

    with patch(
        "kerkov.core.conversation_engine.deduplicate_history_metadata",
        new=lambda name, metadata, output: metadata,
    ):
        await replay("before")
    await replay("after")


if __name__ == "__main__":
    with patch(
        "tiktoken.load.read_file", side_effect=SystemExit("Cache o200k_base first.")
    ):
        encoding = tiktoken.get_encoding("o200k_base")
    with (
        TemporaryDirectory() as home,
        patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}, clear=True),
    ):
        asyncio.run(
            measure(Path(home), lambda text: len(encoding.encode_ordinary(text)))
        )
