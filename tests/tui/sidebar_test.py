"""Sidebar sections, the engagement summary, and Kerkov tool renderers."""

import asyncio
import io
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from rich.console import Console

from kerkov.core.config_manager import ConfigManager
from kerkov.core.knowledge_base.models import LedgerEntry, LedgerSection
from kerkov.tui.app import KerkovTui
from kerkov.tui.features.sidebar import (
    context_section,
    engagement_section,
    ledger_section,
    path_lines,
    services_section,
    workspace_footer,
)
from kerkov.tui.runtime.store import ToolRow, ToolState
from kerkov.tui.runtime.summary import (
    EngagementSummary,
    engagement_cost,
    format_cost,
    ledger_counts,
    service_states,
)
from kerkov.tui.slots import SIDEBAR_SECTIONS, Slot
from kerkov.tui.status import StatusState
from kerkov.tui.widgets.tools.card import ToolCard
from kerkov.tui.widgets.tools.kerkov import (
    DelegateLine,
    FindingsToolCard,
    LedgerLine,
    RecallLine,
)
from kerkov.tui.widgets.tools.registry import default_tool_renderers


def _entry(section: LedgerSection, **data) -> LedgerEntry:
    return LedgerEntry(engagement_id="e1", section=section, entry=data)


def _create_mock_ledger(entries: list[LedgerEntry]) -> MagicMock:
    ledger = MagicMock()
    ledger.list = AsyncMock(return_value=entries)
    return ledger


def _plain(renderable) -> str:
    console = Console(width=60, record=True, file=io.StringIO())
    console.print(renderable)
    return console.export_text()


class SummaryTest(unittest.TestCase):
    def test_ledger_counts_by_section_and_finding_severity(self):
        ledger = _create_mock_ledger(
            [
                _entry(LedgerSection.HOSTS, address="10.0.0.5"),
                _entry(LedgerSection.HOSTS, address="10.0.0.6"),
                _entry(LedgerSection.SERVICES, port=80),
                _entry(LedgerSection.FINDINGS, severity="low"),
                _entry(LedgerSection.FINDINGS, severity="High"),
                _entry(LedgerSection.FINDINGS),
            ]
        )
        available, counts, severities = asyncio.run(ledger_counts(ledger))
        self.assertTrue(available)
        self.assertEqual(dict(counts)["hosts"], 2)
        self.assertEqual(severities, (("high", 1), ("low", 1), ("info", 1)))

    def test_no_ledger_or_a_failing_one_is_unavailable(self):
        self.assertEqual(asyncio.run(ledger_counts(None)), (False, (), ()))
        broken = MagicMock()
        broken.list = AsyncMock(side_effect=RuntimeError("locked"))
        self.assertFalse(asyncio.run(ledger_counts(broken))[0])

    def test_unpriced_usage_is_unknown_not_zero(self):
        self.assertEqual(format_cost({"estimated_cost_usd": None}), "cost unknown")
        self.assertEqual(format_cost({"estimated_cost_usd": 0.4123}), "$0.41 spent")

    def test_pricing_home_lookup_does_not_block_the_sidebar(self) -> None:
        config = MagicMock(model_pricing_file="~missing/prices.json")
        threads: list[int] = []

        def missing_home() -> Path:
            threads.append(threading.get_ident())
            raise RuntimeError("No home")

        with patch.object(Path, "expanduser", side_effect=missing_home):
            cost = asyncio.run(engagement_cost(config, Path("unused"), "saved"))

        self.assertEqual(cost, "cost unknown")
        self.assertTrue(threads)
        self.assertNotIn(threading.get_ident(), threads)

    def test_services_come_from_configuration(self):
        config = ConfigManager(
            GOOGLE_API_KEY="x",
            ZAP_MANAGED=True,
            SEARCH_PROVIDER="searxng",
            SEARCH_BASE_URL="http://127.0.0.1:8888",
        )
        mcp = MagicMock()
        mcp.status.return_value = [
            MagicMock(state="connected"),
            MagicMock(state="failed: boom"),
        ]
        mcp.tools.return_value = [MagicMock(), MagicMock(), MagicMock()]
        self.assertEqual(
            dict(service_states(config, mcp)),
            {
                "mcp": "1/2 connected · 3 tools",
                "zap": "managed",
                "search": "searxng http://127.0.0.1:8888",
            },
        )


class SectionTest(unittest.TestCase):
    def test_engagement_and_context(self):
        status = StatusState(
            engagement_id="3f9c",
            provider="anthropic",
            model="m",
            context_tokens=48_210,
            context_limit=200_000,
            session_tokens=1_298_669,
            summary=EngagementSummary(cost="$0.41 spent"),
        )
        self.assertIn("3f9c  PURPLE", engagement_section(status).plain)
        context = _plain(context_section(status))
        self.assertIn("Context\n 48,210 · 24%", context)
        self.assertIn("Session total (main only)\n 1,298,669", context)
        self.assertIn("$0.41 spent (including agents)", context)

    def test_missing_usage_shows_unknown_context_and_a_partial_total(self):
        status = StatusState(session_tokens=1_200, usage_complete=False)
        context = _plain(context_section(status))
        self.assertIn("Context\n unknown", context)
        self.assertIn("Session total (main only)\n 1,200 (partial)", context)
        missing = _plain(context_section(status.with_changes(session_tokens=0)))
        self.assertIn("Session total (main only)\n unknown", missing)

    def test_status_line_carries_cost_when_priced(self):
        from kerkov.tui.features.prompt_status import status_right

        priced = StatusState(summary=EngagementSummary(cost="$0.41 spent"))
        self.assertEqual(status_right(priced), "$0.41 · ctrl+p commands")
        unknown = StatusState(summary=EngagementSummary(cost="cost unknown"))
        self.assertIn("cost unknown", status_right(unknown))

    def test_cost_line_is_absent_without_pricing(self):
        self.assertNotIn("spent", _plain(context_section(StatusState())))

    def test_ledger_section_hides_without_a_ledger(self):
        self.assertIsNone(ledger_section(StatusState()))
        summary = EngagementSummary(
            ledger_available=True,
            ledger_counts=(("hosts", 1), ("findings", 2)),
            finding_severities=(("high", 2),),
        )
        text = _plain(ledger_section(StatusState(summary=summary)))
        self.assertIn("1 host · 0 services", text)
        self.assertIn("2 findings (2 high)", text)
        self.assertIn("0 creds · 0 flags", text)

    def test_every_ledger_section_is_counted(self) -> None:
        for section in LedgerSection:
            with self.subTest(section=section.value):
                summary = EngagementSummary().with_ledger([_entry(section)] * 7)
                text = _plain(ledger_section(StatusState(summary=summary)))
                self.assertRegex(text, r"\b7 \w+")

    def test_resource_lines_leave_out_empty_sections(self) -> None:
        entries = [_entry(LedgerSection.TARGETS)] * 5 + [
            _entry(LedgerSection.NEXT_STEPS)
        ]
        summary = EngagementSummary().with_ledger(entries)
        text = _plain(ledger_section(StatusState(summary=summary)))
        self.assertIn("5 targets", text)
        self.assertIn("1 next step", text)
        for absent in ("asset", "connection", "container"):
            self.assertNotIn(absent, text)

    def test_services_and_workspace(self):
        self.assertIsNone(services_section(StatusState()))
        summary = EngagementSummary(services=(("zap", "managed"),))
        self.assertIn(
            "zap: managed", _plain(services_section(StatusState(summary=summary)))
        )
        self.assertIn("first message", workspace_footer(StatusState()).plain)

    def test_a_long_path_breaks_after_separators(self):
        path = "~\\.kerkov\\workspaces\\2026-12-03-d8c8c1a0"
        lines = path_lines(path, 24).split("\n")
        self.assertEqual(lines, ["~\\.kerkov\\workspaces\\", "2026-12-03-d8c8c1a0"])
        self.assertEqual(path_lines("/a/b", 24), "/a/b")

    def test_sections_mount_in_the_sidebar(self):
        async def scenario():
            app = KerkovTui(
                StatusState(engagement_id="eng-1"),
                save_setting=MagicMock(),
                show_launch_notice=False,
            )
            async with app.run_test(size=(150, 40)) as pilot:
                app.show_view("session")
                await pilot.pause()
                slot = next(
                    s for s in app.query(Slot) if s.slot_name == SIDEBAR_SECTIONS
                )
                shown = [child for child in slot.children if child.display]
                self.assertEqual(len(shown), 2)
                self.assertIn("eng-1", str(shown[0].render()))

        asyncio.run(scenario())


class KerkovRendererTest(unittest.TestCase):
    def test_registry_routes_kerkov_tools(self):
        registry = default_tool_renderers()
        cases = {
            "http": ToolCard,
            "sast_scan": FindingsToolCard,
            "vulnerability_scan": FindingsToolCard,
            "compliance_report": FindingsToolCard,
            "recall": RecallLine,
            "ledger": LedgerLine,
            "delegate": DelegateLine,
        }
        for name, widget in cases.items():
            with self.subTest(tool=name):
                self.assertIsInstance(registry.create(ToolRow(1, name=name)), widget)

    def test_http_shows_method_url_and_status(self):
        row = ToolRow(
            1,
            name="http",
            params={"method": "post", "url": "http://x/login"},
            metadata={"status": 302, "content_type": "text/html"},
        )
        card = ToolCard(row)
        self.assertEqual(card.main_argument(), "POST http://x/login")
        self.assertEqual(card.footer_note(), "→ 302 · text/html")

    def test_scanner_counts_by_severity(self):
        row = ToolRow(
            1,
            name="vulnerability_scan",
            params={"target": "/srv/app"},
            metadata={
                "match_count": 3,
                "counts_by_severity": {"Low": 1, "Critical": 2, "Medium": 0},
                "artifacts": {"report": "/ws/grype.json"},
            },
        )
        card = FindingsToolCard(row)
        self.assertEqual(card.main_argument(), "/srv/app")
        self.assertEqual(
            card.footer_note(),
            "3 findings · 2 critical · 1 low · report /ws/grype.json",
        )

    def test_compliance_tallies(self):
        row = ToolRow(
            1,
            name="compliance_scan",
            params={"host": "web01"},
            metadata={"counts": {"failed": 2, "passed": 40, "skipped": 1}},
        )
        card = FindingsToolCard(row)
        self.assertEqual(card.main_argument(), "web01")
        self.assertEqual(card.footer_note(), "40 passed · 2 failed · 1 skipped")

    def test_line_notes(self):
        self.assertEqual(
            RecallLine(ToolRow(1, name="recall", metadata={"count": 1})).result_note(),
            "1 match",
        )
        self.assertEqual(
            LedgerLine(
                ToolRow(
                    1, name="ledger", metadata={"outcome": "added", "section": "hosts"}
                )
            ).result_note(),
            "added hosts",
        )
        delegate = DelegateLine(
            ToolRow(
                1,
                name="delegate",
                state=ToolState.SUCCEEDED,
                metadata={"agents": [{"id": "a1", "name": "recon-web"}]},
            )
        )
        self.assertEqual(delegate.result_note(), "recon-web (a1)")


if __name__ == "__main__":
    unittest.main()
