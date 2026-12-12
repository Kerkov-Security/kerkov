"""The engagement summary behind the sidebar: ledger counts, cost, services.

Computed off the event loop at turn boundaries rather than on every redraw:
reading the ledger and the usage sidecars touches SQLite and the disk.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.core.logging.logger_factory import get_logger
from kerkov.routing.measurement import (
    last_context_tokens,
    load_prices,
    summarize_engagement,
)

if TYPE_CHECKING:
    from kerkov.core.config_manager import ConfigManager
    from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
    from kerkov.core.mcp.manager import McpManager

logger = get_logger("TuiSummary")

SEVERITY_ORDER = ("critical", "high", "medium", "low", "info")


@dataclass(frozen=True)
class EngagementSummary:
    ledger_available: bool = False
    ledger_counts: tuple[tuple[str, int], ...] = ()
    finding_severities: tuple[tuple[str, int], ...] = ()
    # Formatted spend; None when no pricing file is configured. Never "$0" for
    # usage that could not be priced: that reads "cost unknown".
    cost: Optional[str] = None
    services: tuple[tuple[str, str], ...] = ()
    # Context size after the latest recorded completion, from the usage
    # sidecar: what a resumed conversation shows until its next turn.
    recorded_context: Optional[int] = None

    def count(self, section: LedgerSection) -> int:
        return dict(self.ledger_counts).get(section.value, 0)


async def ledger_counts(
    ledger: Optional["FindingsLedger"],
) -> tuple[bool, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]]:
    if ledger is None:
        return False, (), ()
    try:
        entries = await ledger.list()
    except Exception as exc:
        logger.warning(f"Sidebar could not read the ledger: {exc}")
        return False, (), ()
    sections = Counter(entry.section.value for entry in entries)
    severities = Counter(
        str(entry.entry.get("severity") or "info").lower()
        for entry in entries
        if entry.section is LedgerSection.FINDINGS
    )
    ordered = sorted(
        severities.items(),
        key=lambda item: (
            SEVERITY_ORDER.index(item[0])
            if item[0] in SEVERITY_ORDER
            else len(SEVERITY_ORDER)
        ),
    )
    return True, tuple(sections.items()), tuple(ordered)


def format_cost(totals: dict) -> str:
    cost = totals.get("estimated_cost_usd")
    if cost is None:
        return "cost unknown"
    return f"${cost:.2f} spent"


async def engagement_cost(
    config: "ConfigManager", store_dir: Path, engagement_id: Optional[str]
) -> Optional[str]:
    if not config.model_pricing_file or engagement_id is None:
        return None
    try:
        prices = await asyncio.to_thread(
            load_prices, Path(config.model_pricing_file).expanduser()
        )
        summary = await asyncio.to_thread(
            summarize_engagement, store_dir, engagement_id, prices
        )
    except Exception as exc:
        logger.warning(f"Sidebar could not price usage: {exc}")
        return "cost unknown"
    return format_cost(summary["totals"])


async def recorded_context(
    store_dir: Path, engagement_id: Optional[str]
) -> Optional[int]:
    if engagement_id is None:
        return None
    try:
        return await asyncio.to_thread(last_context_tokens, store_dir, engagement_id)
    except Exception as exc:
        logger.warning(f"Sidebar could not read recorded usage: {exc}")
        return None


def service_states(
    config: "ConfigManager", mcp: Optional["McpManager"]
) -> tuple[tuple[str, str], ...]:
    """Configured services; no Docker or network probes from a redraw path."""
    services: list[tuple[str, str]] = []
    if mcp is not None:
        rows = mcp.status()
        if rows:
            connected = sum(1 for row in rows if row.state == "connected")
            tools = len(mcp.tools())
            services.append(
                (
                    "mcp",
                    f"{connected}/{len(rows)} connected · "
                    f"{tools} tool{'' if tools == 1 else 's'}",
                )
            )
    services.append(("zap", "managed" if config.zap_managed else config.zap_api_url))
    provider = (config.search_provider or "").strip().lower()
    if provider == "searxng":
        services.append(("search", f"searxng {config.search_base_url or 'unset'}"))
    elif provider:
        services.append(("search", provider))
    return tuple(services)
