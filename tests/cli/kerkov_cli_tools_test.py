"""Live search and skill reloads must preserve session state and agent tool pools."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kerkov.agents.agent_tool import SpawnAgentTool
from kerkov.agents.agent_wait_tool import AgentWaitTool
from kerkov.cli.input_parser import InputParser
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.context.skills.skill_manager import SkillManager
from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.core.session.mode_manager import ModeManager
from kerkov.core.session.verbosity_manager import VerbosityManager
from kerkov.core.websearch.searxng_backend import SearxngBackend
from kerkov.tools.read_tool import ReadTool
from kerkov.tools.skill_tool import SkillTool, SkillToolParams
from kerkov.tools.tool_suite import ToolSuite


def test_skill_reload_updates_the_pool_and_leaves_running_agents(tmp_path) -> None:
    skills = tmp_path / "skills"
    skills.mkdir()
    manager = SkillManager(skills_dir=str(skills))
    cli = KerkovCLI.__new__(KerkovCLI)
    cli.state = MagicMock()
    cli.skill_manager = manager
    cli.mode_manager = ModeManager()
    cli.verbosity_manager = VerbosityManager()
    cli.agent_manager = MagicMock()
    cli.agent_manager.get_index_summary.return_value = ""
    cli.conversation_history = []
    cli.tools = [ReadTool(), SkillTool(manager)]
    cli._master_tools = list(cli.tools)
    pool_ref = cli._master_tools
    running_agent_tools = list(pool_ref)

    (skills / "added").mkdir()
    (skills / "added" / "SKILL.md").write_text(
        "---\nname: added\ndescription: New\n---\n\nBody.\n", encoding="utf-8"
    )
    message = InputParser.parse_for_message_type("/skill reload")
    cli.console = MagicMock()
    asyncio.run(message.execute(cli))

    printed = [
        str(call.args[0]) for call in cli.console.print.call_args_list if call.args
    ]
    assert printed == ["Added: added"]
    assert cli.state.skill_manager is cli.skill_manager
    assert cli._master_tools is pool_ref
    assert [tool.name for tool in pool_ref] == ["read", "skill_lookup"]
    load = SkillToolParams(action="load", skill_id="added")
    assert asyncio.run(cli.tools[1].run(load)).success
    assert asyncio.run(pool_ref[1].run(load)).success
    assert not asyncio.run(running_agent_tools[1].run(load)).success


@pytest.mark.parametrize(
    "initial_provider,initial_url,new_url",
    [
        ("tavily", None, "http://127.0.0.1:8081"),
        ("searxng", None, "http://127.0.0.1:8081"),
        ("searxng", "http://127.0.0.1:8080", "http://127.0.0.1:8081"),
        ("searxng", "http://127.0.0.1:8080", None),
    ],
)
def test_reload_updates_search_and_shared_agent_pool_without_resetting_other_tools(
    initial_provider, initial_url, new_url
) -> None:
    cli = KerkovCLI.__new__(KerkovCLI)
    cli.credentials = CredentialManager(
        environment={}, persistent_store=MemorySecretStore()
    )
    cli.prompt_for_credential = AsyncMock()
    cli.tools = ToolSuite.get_tools(
        config=ConfigManager(
            SEARCH_PROVIDER=initial_provider, SEARCH_BASE_URL=initial_url
        ),
        credentials=cli.credentials,
        credential_prompt=cli.prompt_for_credential,
    )
    cli._master_tools = list(cli.tools)
    delegate = SpawnAgentTool(
        agent_manager=MagicMock(),
        master_tools=cli._master_tools,
        provider_getter=MagicMock(),
        registry=MagicMock(),
        supervisor=MagicMock(),
    )
    cli.tools.extend([delegate, AgentWaitTool(MagicMock())])
    tools_ref = cli.tools
    pool_ref = cli._master_tools
    running_agent_tools = list(pool_ref)
    original_pool = list(pool_ref)
    preserved_tools = [tool for tool in cli.tools if tool.name != "web_search"]
    config = ConfigManager(SEARCH_PROVIDER="searxng", SEARCH_BASE_URL=new_url)

    with patch(
        "kerkov.cli.kerkov_cli.get_config", return_value=config
    ) as reload_config:
        cli.reload_tools()
        cli.reload_tools()

    reload_config.assert_called_with(reload=True)
    assert cli.tools is tools_ref
    assert cli._master_tools is pool_ref
    assert delegate._master_tools is pool_ref
    assert running_agent_tools == original_pool
    assert [tool for tool in cli.tools if tool.name != "web_search"] == preserved_tools
    assert [tool for tool in pool_ref if tool.name != "web_search"] == [
        tool for tool in original_pool if tool.name != "web_search"
    ]
    search_tools = [tool for tool in cli.tools if tool.name == "web_search"]
    assert [tool for tool in pool_ref if tool.name == "web_search"] == search_tools
    if new_url is None:
        assert search_tools == []
    else:
        assert len(search_tools) == 1
        search_tool = search_tools[0]
        assert search_tool not in original_pool
        assert isinstance(search_tool._backend, SearxngBackend)
        assert search_tool._backend._base_url == new_url
        assert search_tool._credentials is cli.credentials
        assert search_tool._credential_prompt is cli.prompt_for_credential
