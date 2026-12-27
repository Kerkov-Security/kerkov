"""Tests for ToolSuite — provider-aware web_search registration."""

import unittest
from unittest.mock import AsyncMock, patch

from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import (
    TAVILY_API_KEY,
    CredentialManager,
    MemorySecretStore,
)
from kerkov.core.session.modes import BLUE_MODE, PURPLE_MODE, RED_MODE
from kerkov.core.websearch.tavily_backend import TavilyBackend
from kerkov.tools.base_tool import BaseTool
from kerkov.tools.read_url_tool import ReadUrlTool
from kerkov.tools.tool_suite import (
    EXECUTION_TOOLS,
    WRITE_TOOLS,
    ToolSuite,
    _search_configured,
    unoffered_tools,
)
from kerkov.tools.web_search_tool import WebSearchTool
from kerkov.tools.zap_tool import ZapTool


def _config(**kwargs: object) -> ConfigManager:
    return ConfigManager(**kwargs)  # type: ignore[arg-type]


class SearchConfiguredTest(unittest.TestCase):
    def test_tavily_needs_api_key(self) -> None:
        self.assertTrue(
            _search_configured(_config(search_provider="tavily", search_api_key="k"))
        )
        self.assertFalse(
            _search_configured(_config(search_provider="tavily", search_api_key=None))
        )

    def test_tavily_prompt_requires_credential_manager(self) -> None:
        config = _config(search_provider="tavily", search_api_key=None)
        prompt = AsyncMock()
        credentials = CredentialManager(
            environment={},
            persistent_store=MemorySecretStore(),
        )

        self.assertFalse(_search_configured(config, credential_prompt=prompt))
        self.assertTrue(_search_configured(config, credentials, prompt))

    def test_tavily_uses_stored_key_when_nothing_can_prompt(self) -> None:
        store = MemorySecretStore()
        store.set(TAVILY_API_KEY.key, "stored-key")
        credentials = CredentialManager(environment={}, persistent_store=store)

        self.assertTrue(
            _search_configured(
                _config(search_provider="tavily", search_api_key=None),
                credentials,
            )
        )

    def test_tavily_does_not_read_the_store_when_it_can_prompt(self) -> None:
        # Reading a stored key can stall on a locked OS keyring, and the answer
        # is already yes once an interactive prompt is available.
        credentials = CredentialManager(
            environment={},
            persistent_store=MemorySecretStore(),
        )
        credentials.get = lambda spec: self.fail(  # type: ignore[method-assign]
            "startup must not read stored credentials to register a tool"
        )

        self.assertTrue(
            _search_configured(
                _config(search_provider="tavily", search_api_key=None),
                credentials,
                AsyncMock(),
            )
        )

    def test_searxng_needs_base_url(self) -> None:
        self.assertTrue(
            _search_configured(
                _config(search_provider="searxng", search_base_url="http://sx:8080")
            )
        )
        self.assertFalse(
            _search_configured(_config(search_provider="searxng", search_base_url=None))
        )

    def test_searxng_ignores_api_key(self) -> None:
        # An api key alone must not enable a searxng tool that has no base URL.
        self.assertFalse(
            _search_configured(
                _config(
                    search_provider="searxng",
                    search_api_key="k",
                    search_base_url=None,
                )
            )
        )

    def test_unknown_provider_not_configured(self) -> None:
        self.assertFalse(
            _search_configured(_config(search_provider="altavista", search_api_key="k"))
        )


class RegistrationTest(unittest.TestCase):
    def _tools(self, config: ConfigManager) -> list[BaseTool]:
        with (
            patch("kerkov.tools.tool_suite.get_config", return_value=config),
            patch("kerkov.tools.web_search_tool.get_config", return_value=config),
        ):
            return ToolSuite.get_tools()

    def _tool_names(self, config: ConfigManager) -> list[str]:
        return [tool.name for tool in self._tools(config)]

    def test_process_running_tools_receive_the_execution_gate(self) -> None:
        names = (
            "exec",
            "container_lifecycle",
            "sbom_generate",
            "vulnerability_scan",
            "sast_scan",
        )
        tools = {tool.name: tool for tool in self._tools(_config())}
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(tools[name].execution_enabled)

    def test_write_receives_independent_capability_setting(self) -> None:
        tools = self._tools(_config(WRITE_TOOL_ENABLED=True))
        write_tool = next(tool for tool in tools if tool.name == "write")

        self.assertTrue(write_tool.write_tool_enabled)

    def test_zap_is_always_registered_for_automatic_start(self) -> None:
        config = _config()
        tools = self._tools(config)

        zap_tool = next(tool for tool in tools if isinstance(tool, ZapTool))
        self.assertIs(zap_tool._config, config)

    def test_configured_searxng_registers_tool(self) -> None:
        names = self._tool_names(
            _config(search_provider="searxng", search_base_url="http://sx:8080")
        )
        self.assertIn("web_search", names)

    def test_read_url_is_registered_without_a_search_backend(self) -> None:
        for provider in ("tavily", "searxng", "unknown"):
            with self.subTest(provider=provider):
                names = self._tool_names(_config(search_provider=provider))

                self.assertIn("read_url", names)
                self.assertNotIn("web_search", names)

    def test_read_url_receives_explicit_session_config(self) -> None:
        config = _config(read_max_chars=4321, read_timeout_seconds=9)
        tools = ToolSuite.get_tools(config=config, include_browser=False)

        read_tool = next(tool for tool in tools if isinstance(tool, ReadUrlTool))
        self.assertIs(read_tool.config, config)

    def test_unconfigured_searxng_omits_tool(self) -> None:
        names = self._tool_names(
            _config(search_provider="searxng", search_base_url=None)
        )
        self.assertNotIn("web_search", names)

    def test_configured_tavily_registers_tool(self) -> None:
        names = self._tool_names(_config(search_provider="tavily", search_api_key="k"))
        self.assertIn("web_search", names)

    def test_web_search_receives_explicit_session_config(self) -> None:
        global_config = _config(search_provider="tavily", search_api_key=None)
        session_config = _config(
            search_provider="tavily",
            search_api_key="session-key",
            search_max_results=3,
            search_timeout_seconds=7,
        )
        with (
            patch("kerkov.tools.tool_suite.get_config", return_value=global_config),
            patch(
                "kerkov.tools.web_search_tool.get_config", return_value=global_config
            ),
        ):
            tools = ToolSuite.get_tools(config=session_config)

        search_tool = next(tool for tool in tools if isinstance(tool, WebSearchTool))
        self.assertIs(search_tool.config, session_config)
        self.assertEqual(search_tool.config.search_max_results, 3)
        self.assertIsInstance(search_tool._backend, TavilyBackend)
        self.assertEqual(search_tool._backend._api_key, "session-key")
        self.assertEqual(search_tool._backend._timeout_seconds, 7)

    def test_ansible_receives_execution_gate_and_live_ledger_getter(self) -> None:
        current = None
        getter = lambda: current
        tools = ToolSuite.get_tools(
            config=_config(), ledger_getter=getter, include_browser=False
        )
        tool = next(tool for tool in tools if tool.name == "ansible")
        self.assertTrue(tool.execution_enabled)
        self.assertIs(tool._ledger_getter, getter)

    def test_compliance_report_is_available_without_process_execution(self) -> None:
        tools = ToolSuite.get_tools(
            config=_config(EXECUTION_ENABLED=False), include_browser=False
        )
        self.assertIn("compliance_report", {tool.name for tool in tools})

    def test_compliance_scan_receives_the_session_config(self) -> None:
        config = _config(CINC_DOCKER_IMAGE="cincproject/auditor:7")
        tool = next(
            tool
            for tool in ToolSuite.get_tools(config=config, include_browser=False)
            if tool.name == "compliance_scan"
        )
        self.assertIs(tool._config, config)


class DisabledToolsTest(unittest.TestCase):
    def _names(self, **settings: object) -> list[str]:
        return [
            tool.name
            for tool in ToolSuite.get_tools(
                config=_config(**settings), include_browser=False
            )
        ]

    def test_defaults_offer_every_gated_tool(self) -> None:
        names = set(self._names())
        self.assertLessEqual(EXECUTION_TOOLS | WRITE_TOOLS, names)

    def test_execution_off_omits_exactly_the_execution_tools(self) -> None:
        default = self._names()
        self.assertEqual(
            self._names(EXECUTION_ENABLED=False),
            [name for name in default if name not in EXECUTION_TOOLS],
        )

    def test_only_a_configured_search_backend_makes_web_search_offered(self) -> None:
        def unoffered(**settings: object) -> frozenset[str]:
            return unoffered_tools(
                ToolSuite.get_tools(config=_config(**settings), include_browser=False)
            )

        searxng = {
            "SEARCH_PROVIDER": "searxng",
            "SEARCH_BASE_URL": "http://127.0.0.1:8080",
        }
        self.assertEqual(unoffered(**searxng), frozenset())
        self.assertEqual(
            unoffered(SEARCH_PROVIDER="searxng", SEARCH_BASE_URL=None), {"web_search"}
        )

    def test_write_off_omits_only_write(self) -> None:
        default = self._names()
        self.assertEqual(
            self._names(WRITE_TOOL_ENABLED=False),
            [name for name in default if name != "write"],
        )

    def _prompt_names(self, **settings: object) -> set[str]:
        """What the front ends offer: `ledger` joins the suite's tools with the KB."""
        return set(self._names(**settings)) | {"ledger"}

    def test_default_prompts_are_unchanged(self) -> None:
        for mode in (RED_MODE, PURPLE_MODE, BLUE_MODE):
            self.assertEqual(mode.prompt_for(self._prompt_names()), mode.system_prompt)

    def test_evidence_goes_only_where_the_session_can_put_it(self) -> None:
        cases = {
            "to the `ledger`.": self._prompt_names(EXECUTION_ENABLED=False) - {"write"},
            "to the engagement workspace.": set(self._names(EXECUTION_ENABLED=False)),
            "in your reply to the operator.": set(
                self._names(EXECUTION_ENABLED=False, WRITE_TOOL_ENABLED=False)
            ),
        }
        for destination, names in cases.items():
            with self.subTest(destination=destination):
                prompt = BLUE_MODE.prompt_for(names)
                self.assertIn(f"how to revert it — {destination}", prompt)

    def test_prompts_do_not_refer_to_omitted_tools(self) -> None:
        names = self._prompt_names(EXECUTION_ENABLED=False, WRITE_TOOL_ENABLED=False)
        for mode in (RED_MODE, PURPLE_MODE, BLUE_MODE):
            prompt = mode.prompt_for(names)
            for omitted in EXECUTION_TOOLS - {"process"} | WRITE_TOOLS:
                self.assertNotIn(f"`{omitted}`", prompt, mode.name)
            self.assertNotIn("container-operator", prompt)
            self.assertIn("EXECUTION_ENABLED=false", prompt)

    def test_script_guidance_needs_write_but_execution_guidance_does_not(self) -> None:
        prompt = PURPLE_MODE.prompt_for(self._prompt_names(WRITE_TOOL_ENABLED=False))
        self.assertNotIn("`write`", prompt)
        self.assertIn("WRITE and RUN code", prompt)


if __name__ == "__main__":
    unittest.main()
