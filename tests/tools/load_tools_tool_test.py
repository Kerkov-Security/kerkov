"""Tests for deferred tool groups and the `load_tools` tool that reveals them."""

import asyncio
import unittest
from typing import Optional, Sequence
from unittest.mock import MagicMock

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.config_manager import ConfigManager
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult
from kerkov.tools.load_tools_tool import LoadToolsTool
from kerkov.tools.tool_groups import (
    LOAD_TOOLS_NAME,
    TOOL_GROUPS,
    visible_tools,
)
from kerkov.tools.tool_suite import ToolSuite


class _NoParams(ToolParams):
    pass


class _NamedTool(BaseTool):
    def __init__(self, name: str) -> None:
        super().__init__(name, f"{name} description")
        self.ran = 0

    def get_params_class(self):
        return _NoParams

    def approval_scope(self, params):
        return ApprovalScope.exact_only()

    def validate_params(self, toolParams) -> Optional[str]:
        return None

    async def run(self, toolParams) -> ToolResult:
        self.ran += 1
        return ToolResult(success=True, output=f"{self.name} ran")


class _Store:
    """The two members of `EngagementStore` that loading uses."""

    def __init__(self, loaded: Sequence[str] = (), broken: bool = False) -> None:
        self.loaded_tools = tuple(loaded)
        self.broken = broken
        self.saves = 0

    def update_loaded_tools(self, names: Sequence[str]) -> None:
        if self.broken:
            raise OSError("disk full")
        self.saves += 1
        self.loaded_tools = tuple(names)


def _create_session(names, store=None):
    store = store or _Store()
    tools: list[BaseTool] = [_NamedTool(name) for name in names]
    loader = LoadToolsTool(lambda: tools, lambda: store)
    tools.append(loader)
    return tools, loader, store


def _load(loader, *names):
    return asyncio.run(loader.execute({"names": list(names)}))


def _names(tools):
    return [tool.name for tool in tools]


class VisibleToolsTest(unittest.TestCase):
    def test_grouped_tools_stay_hidden_until_loaded(self):
        tools, _, _ = _create_session(["exec", "ansible", "sast_scan"])

        self.assertEqual(_names(visible_tools(tools, ())), ["exec", LOAD_TOOLS_NAME])

    def test_loaded_groups_follow_the_core_in_load_order(self):
        tools, _, _ = _create_session(["ansible", "exec", "sast_scan", "http"])
        core = ["exec", "http", LOAD_TOOLS_NAME]

        self.assertEqual(
            _names(visible_tools(tools, ("supply_chain",))), core + ["sast_scan"]
        )
        self.assertEqual(
            _names(visible_tools(tools, ("supply_chain", "compliance"))),
            core + ["sast_scan", "ansible"],
        )

    def test_a_pool_without_the_loader_is_shown_whole(self):
        tools = [_NamedTool("exec"), _NamedTool("sast_scan")]

        self.assertEqual(visible_tools(tools, ()), tools)

    def test_the_loader_is_hidden_when_there_is_nothing_to_load(self):
        tools, _, _ = _create_session(["exec"])

        self.assertEqual(_names(visible_tools(tools, ())), ["exec"])

    def test_a_loaded_group_that_is_gone_shows_nothing(self):
        tools, _, _ = _create_session(["exec", "sast_scan"])

        visible = visible_tools(tools, ("compliance", "retired_group"))

        self.assertEqual(_names(visible), ["exec", LOAD_TOOLS_NAME])


class LoadToolsTest(unittest.TestCase):
    def test_a_group_can_be_named_by_any_of_its_tools(self):
        for name in ("compliance", "ansible", "compliance_scan"):
            with self.subTest(name=name):
                tools, loader, store = _create_session(["ansible", "compliance_scan"])

                result = _load(loader, name)

                self.assertTrue(result.success, result.error)
                self.assertEqual(store.loaded_tools, ("compliance",))
                self.assertIn("ansible, compliance_scan", result.output)

    def test_blank_query_does_not_turn_a_load_into_a_search(self):
        _, loader, store = _create_session(["compliance_report"])
        result = asyncio.run(loader.execute({"names": ["compliance"], "query": " "}))
        self.assertTrue(result.success)
        self.assertEqual(store.loaded_tools, ("compliance",))

    def test_repeating_a_load_changes_and_saves_nothing(self):
        _, loader, store = _create_session(["ansible"])
        _load(loader, "compliance", "ansible")
        result = _load(loader, "ansible")

        self.assertTrue(result.success)
        self.assertIn("Already loaded: compliance", result.output)
        self.assertEqual(store.loaded_tools, ("compliance",))
        self.assertEqual(store.saves, 1)

    def test_an_always_visible_tool_is_reported_as_loaded(self):
        _, loader, store = _create_session(["exec", "ansible"])

        result = _load(loader, "exec")

        self.assertTrue(result.success)
        self.assertEqual(store.loaded_tools, ())

    def test_disabled_and_invented_names_load_nothing(self):
        _, loader, store = _create_session(["ansible"])

        result = _load(loader, "sast_scan", "supply_chain", "root_shell")

        self.assertFalse(result.success)
        self.assertIn("Not available in this session: sast_scan", result.error)
        self.assertIn("Unknown: root_shell", result.error)
        self.assertEqual(store.loaded_tools, ())

    def test_a_partly_disabled_group_loads_only_what_is_registered(self):
        tools, loader, store = _create_session(["compliance_report"])

        self.assertFalse(_load(loader, "ansible").success)
        self.assertTrue(_load(loader, "compliance").success)
        self.assertEqual(
            _names(visible_tools(tools, store.loaded_tools)),
            [LOAD_TOOLS_NAME, "compliance_report"],
        )

    def test_a_failed_save_leaves_the_tools_as_they_were(self):
        tools, loader, store = _create_session(["ansible"], _Store(broken=True))

        result = _load(loader, "ansible")

        self.assertFalse(result.success)
        self.assertIn("Nothing was loaded", result.error)
        self.assertEqual(
            _names(visible_tools(tools, store.loaded_tools)), [LOAD_TOOLS_NAME]
        )

    def test_loading_runs_nothing(self):
        tools, loader, _ = _create_session(["ansible", "sast_scan"])

        _load(loader, "compliance", "supply_chain")

        self.assertEqual([t.ran for t in tools if isinstance(t, _NamedTool)], [0, 0])

    def test_the_catalog_lists_only_registered_tools_and_never_moves(self):
        _, loader, _ = _create_session(["ansible", "exec", "zap"])
        before = loader.get_generic_schema().model_dump_json()

        _load(loader, "compliance")
        description = loader.get_generic_schema().description

        self.assertEqual(loader.get_generic_schema().model_dump_json(), before)
        self.assertIn("compliance (ansible)", description)
        self.assertIn("proxy (zap)", description)
        self.assertNotIn("sast_scan", description)
        self.assertNotIn("compliance_scan", description)


class RegisteredToolsTest(unittest.TestCase):
    def _tools(self, **settings):
        config = ConfigManager(**settings)
        return ToolSuite.get_tools({}, config=config, credentials=MagicMock())

    def test_every_grouped_name_is_a_real_tool_in_one_group(self):
        grouped = [name for group in TOOL_GROUPS for name in group.tools]
        registered = _names(
            self._tools(EXECUTION_ENABLED=True, WRITE_TOOL_ENABLED=True)
        )

        self.assertEqual(len(grouped), len(set(grouped)))
        self.assertLessEqual(set(grouped), set(registered))
        self.assertFalse(
            set(grouped) & {group.name for group in TOOL_GROUPS} - {"browser"}
        )

    def test_the_everyday_tools_are_not_grouped(self):
        ungrouped = {
            tool.name
            for tool in self._tools(EXECUTION_ENABLED=True, WRITE_TOOL_ENABLED=True)
            if not any(tool.name in group.tools for group in TOOL_GROUPS)
        }

        self.assertLessEqual(
            {
                "exec",
                "process",
                "read",
                "search_files",
                "write",
                "http",
                "read_url",
                "cve_lookup",
            },
            ungrouped,
        )

    def test_locking_execution_removes_its_tools_from_the_catalog(self):
        tools = self._tools(EXECUTION_ENABLED=False)
        loader = LoadToolsTool(lambda: tools, _Store)

        description = loader.get_generic_schema().description

        self.assertNotIn("ansible", description)
        self.assertNotIn("sast_scan", description)
        self.assertFalse(_load(loader, "sast_scan").success)


class ApprovalTest(unittest.TestCase):
    def test_packaged_rules_approve_loading_but_not_the_loaded_tool(self):
        from kerkov.core.session.approval_rules import default_approvals_source

        rules = default_approvals_source().read_text(encoding="utf-8")

        self.assertIn('allow: "load_tools({})"', rules)
        self.assertNotIn("ansible(", rules)
        self.assertNotIn("compliance_scan(", rules)


if __name__ == "__main__":
    unittest.main()
