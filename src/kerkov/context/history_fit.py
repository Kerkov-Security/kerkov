"""Whether a conversation fits a model's context window before it is installed.

Providers expose no common tokenizer, so this is a byte estimate: about three
bytes per token over the messages, tool schemas and injected ledger, calibrated
by the authoritative tracker while the history is untouched. It vets a history
at resume and model switch only. It never feeds `TokenTracker` or decides when
compaction runs; that stays reactive to `response.usage`.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

from kerkov.context.context_compactor import ContextCompactor
from kerkov.context.token_tracker import TokenTracker
from kerkov.core.knowledge_base.engagement_kb import kb_path_for, open_knowledge_base
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.session.continuation import Continuation
from kerkov.models.basic_models import Message

if TYPE_CHECKING:
    from kerkov.core.config_manager import ConfigManager
    from kerkov.core.engagement.engagement_store import Engangement
    from kerkov.tools.base_tool import BaseTool

logger = logging.getLogger(__name__)

MESSAGE_FRAMING_BYTES = 32


@dataclass(frozen=True)
class HistoryFit:
    """A token budget and the byte-based estimate to compare histories with."""

    budget: int
    overhead_bytes: int
    tokens_per_byte: float

    def footprint(self, messages: Sequence[Message]) -> int:
        return _footprint(messages, self.overhead_bytes)

    def estimate(self, messages: Sequence[Message]) -> int:
        return math.ceil(self.footprint(messages) * self.tokens_per_byte)

    def fits(self, messages: Sequence[Message]) -> bool:
        return self.estimate(messages) <= self.budget


async def measure_history_fit(
    history: Sequence[Message],
    tools: Sequence[BaseTool],
    findings_ledger: FindingsLedger | None,
    token_tracker: TokenTracker,
    config: ConfigManager,
    max_context: int,
    max_output: int | None,
    *,
    continuation: Continuation,
    ledger_active: bool | None = None,
    use_compaction_threshold: bool = True,
) -> HistoryFit:
    """Budget `history` against a window, less the output reserve.

    With `use_compaction_threshold` the budget is also capped at the proactive
    compaction threshold, which a model switch must leave room under; resume
    only needs the history to fit the window. `ledger_active` says whether the
    turn will have a ledger when `findings_ledger` does not show it.
    """
    # Imported here: the engine imports this package.
    from kerkov.core.conversation_engine import standing_policies
    from kerkov.tools.end_turn_tool import offered_tools

    if ledger_active is None:
        ledger_active = findings_ledger is not None
    tools = offered_tools(tools, continuation)
    policies = standing_policies(tools, continuation, ledger_active=ledger_active)
    overhead = len(policies.encode("utf-8")) + sum(
        len(tool.get_generic_schema().model_dump_json().encode("utf-8"))
        for tool in tools
    )
    if findings_ledger is not None:
        overhead += len((await findings_ledger.serialize()).encode("utf-8"))

    tokens_per_byte = 1 / 3
    # Once summaries exist, the tracker may still describe a pre-compaction
    # history. Only calibrate untouched history; cap at one token per byte.
    if not any(message.summary_level is not None for message in history):
        tokens_per_byte = max(
            tokens_per_byte,
            min(1, token_tracker.total_tokens / max(_footprint(history, overhead), 1)),
        )

    budget = max_context - (max_output or config.summary_reserve_tokens)
    if use_compaction_threshold:
        budget = min(budget, int(max_context * config.compaction_threshold_pct))
    return HistoryFit(
        budget=budget, overhead_bytes=overhead, tokens_per_byte=tokens_per_byte
    )


def _footprint(messages: Sequence[Message], overhead_bytes: int) -> int:
    return overhead_bytes + sum(
        ContextCompactor._message_size_bytes(message) + MESSAGE_FRAMING_BYTES
        for message in messages
    )


async def saved_history_fits(
    engagement: Engangement,
    *,
    tools: Sequence[BaseTool],
    config: ConfigManager,
    store_dir: Path,
    max_context: int,
    max_output: int | None,
    continuation: Continuation,
) -> bool:
    """Whether a saved conversation, with its own ledger, fits a model's window.

    Run before retiring the current conversation, so a resume that cannot fit
    is refused instead of failing every turn at the provider. Its tracker has
    no usage yet, so compaction could never start.
    """
    knowledge_base = None
    if config.kb_enabled and kb_path_for(store_dir, engagement.metadata.id).is_file():
        try:
            knowledge_base = open_knowledge_base(engagement.metadata.id, store_dir)
        except Exception as exc:
            # Resume tolerates a broken store and runs without its ledger.
            logger.warning(f"Could not open knowledge base to size a resume: {exc}")
    try:
        fit = await measure_history_fit(
            engagement.messages,
            tools,
            FindingsLedger(knowledge_base) if knowledge_base is not None else None,
            TokenTracker(),
            config,
            max_context,
            max_output,
            continuation=continuation,
            # Resuming opens a ledger even where none was saved.
            ledger_active=bool(config.kb_enabled),
            use_compaction_threshold=False,
        )
    finally:
        if knowledge_base is not None:
            # A cancelled ledger read may still own the SQLite lock in its
            # worker; never wait for that lock on the event loop.
            await asyncio.to_thread(knowledge_base.close)
    return fit.budget > 0 and fit.fits(engagement.messages)
