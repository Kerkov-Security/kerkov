"""Prepare conversation history for a smaller model without changing the session."""

from __future__ import annotations

from typing import TYPE_CHECKING

from kerkov.context.context_compactor import ContextCompactor, summary_limit_message
from kerkov.context.history_fit import measure_history_fit
from kerkov.models.basic_models import Message
from kerkov.models.reasoning_effort import SUMMARY_EFFORT
from kerkov.tools.tool_groups import visible_tools

if TYPE_CHECKING:
    from kerkov.web.runtime.session import WebKerkovSession


HISTORY_TOO_LARGE = (
    "This conversation is too large for that model. "
    "Choose a larger-context model or start a new conversation."
)


async def prepare_history(
    session: WebKerkovSession,
    max_context: int,
    max_output: int | None,
) -> list[Message] | None:
    """Compact a detached history with the old provider before installing the new one.

    Sizes the history with `measure_history_fit`, leaving room for the next
    request and the compaction threshold, and rejects switches that cannot
    reclaim enough.
    """
    from kerkov.web.runtime.providers import ProviderSelectionError

    history = session.conversation_history
    if not history:
        return None
    fit = await measure_history_fit(
        history,
        visible_tools(session.tools, session.engagement_store.loaded_tools),
        session.findings_ledger,
        session.token_tracker,
        session.config,
        max_context,
        max_output,
        continuation=session.continuation_manager.current,
    )
    budget = fit.budget
    if fit.fits(history):
        return None
    if session.provider is None or budget <= 0:
        raise ProviderSelectionError(HISTORY_TOO_LARGE)

    reserve = session.config.summary_reserve_tokens
    switch_limit = max(1, budget // 4)
    compactor = ContextCompactor(
        session.token_tracker,
        max_context,
        session.config.compaction_threshold_pct,
        min(reserve, switch_limit),
        ledger_active=session.findings_ledger is not None,
    )
    # A recent window suitable for the old model may alone exceed the new one.
    fixed_size = fit.footprint(history[: compactor.first_compactable_index(history)])
    recent_budget = max(1, int((budget / fit.tokens_per_byte - fixed_size) / 2))
    compactor.PRESERVE_RECENT_BYTES = min(
        compactor.PRESERVE_RECENT_BYTES, recent_budget
    )
    loop = session.kernel.build_loop_session(
        history=history,
        tools=session.tools,
        approval=session.approval_strategy,
        output=session.output,
    )

    async def summarize(prompt: str) -> str:
        try:
            response = await session.engine.request_completion(
                loop,
                purpose="compaction",
                messages=[Message(role="user", content=prompt)],
                temperature=0.0,
                max_tokens=compactor.summary_reserve,
                reasoning_effort=SUMMARY_EFFORT,
            )
        except Exception as exc:
            raise ProviderSelectionError(
                "The current provider could not summarize this conversation for "
                "the switch. Check its access, choose a larger-context model, "
                "or start a new conversation."
            ) from exc
        if response.output_limit_reached:
            raise ProviderSelectionError(
                summary_limit_message(reserve, switch_limit=switch_limit)
            )
        if not response.content.strip():
            raise ProviderSelectionError(
                "The current provider returned an empty history summary. Try again."
            )
        return response.content

    prepared = await compactor.compact(list(history), summarize)
    if prepared is None or not fit.fits(prepared):
        raise ProviderSelectionError(HISTORY_TOO_LARGE)
    return prepared
