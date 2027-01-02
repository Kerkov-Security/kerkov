"""Measure fixed Codex input offline. See docs/contributing/testing.md for setup."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import Mock, patch

if TYPE_CHECKING:
    import tiktoken

    from kerkov.agents.agent_manager import AgentManager
    from kerkov.context.skills.skill_manager import SkillManager
    from kerkov.core.config_manager import ConfigManager
    from kerkov.core.session.modes import Mode
    from kerkov.providers.codex.provider import CodexProvider
    from kerkov.tools import BaseTool

ROOT = Path(__file__).resolve().parents[1]
# Pin the catalog for comparisons. Local additions must never enter a measurement.
SKILLS = (
    "htb-machine-setup",
    "htb-machine-solve",
    "kerkov-help",
    "localhost-scan",
    "r2-analyze",
    "sqli-union",
    "vulhub-cve-lab",
    "vulhub-exploit-validator",
)
MISSING_BINS = ("r2", "sqlmap")
Counter = Callable[[str], int]


def _catalogs(directory: Path) -> tuple[SkillManager, AgentManager]:
    from kerkov.agents.agent_manager import AgentManager
    from kerkov.context.skills.skill_manager import SkillManager

    paths = [Path("skills", skill, "SKILL.md") for skill in SKILLS]
    paths.append(Path("agents", "example-recon", "AGENT.md"))
    for path in paths:
        source = ROOT / path
        if source.resolve() != source:
            raise ValueError(f"Expected a bundled file at {path}")
        target = directory / path
        target.parent.mkdir(parents=True)
        shutil.copyfile(source, target)
    skills = SkillManager(str(directory / "skills"))
    agents = AgentManager(str(directory / "agents"))
    return skills, agents


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _without_descriptions(value: Any) -> Any:
    if isinstance(value, list):
        return [_without_descriptions(item) for item in value]
    if isinstance(value, dict):
        return {
            k: _without_descriptions(v)
            for k, v in value.items()
            if k != "description" or not isinstance(v, str)
        }
    return value


class _Fixture(NamedTuple):
    provider: CodexProvider
    tools: list[BaseTool]
    system: str
    sections: dict[str, str]
    deferred: list[str]


def _measure(count: Counter, fixture: _Fixture) -> dict[str, Any]:
    provider, tools, system, sections, deferred = fixture
    rows = [provider._convert_tool(tool) for tool in tools]
    system_tokens = count(system)
    tools_tokens = count(_json(rows))
    return {
        "fixed_tokens": system_tokens + tools_tokens,
        "system_tokens": system_tokens,
        "tools_tokens": tools_tokens,
        "without_descriptions_tokens": count(_json(_without_descriptions(rows))),
        "sections": {name: count(text) for name, text in sections.items()},
        "tools": {row["name"]: count(_json(row)) for row in rows},
        "deferred": deferred,
    }


def _fixture(
    skills: SkillManager,
    agents: AgentManager,
    config: ConfigManager,
    mode: Mode | None,
) -> _Fixture:
    from kerkov.agents.agent_registry import AgentRegistry
    from kerkov.agents.agent_supervisor import AgentSupervisor
    from kerkov.agents.agent_tool import AgentTaskSpec, SpawnAgentTool
    from kerkov.agents.agent_wait_tool import AgentWaitTool
    from kerkov.agents.report_tool import ReportTool
    from kerkov.core.conversation_engine import (
        ApprovalStrategy,
        ConversationEngine,
        LoopSession,
        QuietSink,
    )
    from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
    from kerkov.core.session.continuation import CONTINUATION_PROMPTS, Continuation
    from kerkov.core.session.system_prompt import build_system_prompt
    from kerkov.core.session.verbosity_manager import Verbosity
    from kerkov.core.session.verbosity_prompts import VERBOSITY_MARKER
    from kerkov.models.basic_models import Message
    from kerkov.providers.codex.provider import CodexProvider
    from kerkov.tools.end_turn_tool import offered_tools
    from kerkov.tools.ledger_tool import LedgerTool
    from kerkov.tools.load_tools_tool import LoadToolsTool
    from kerkov.tools.recall_tool import RecallTool
    from kerkov.tools.skill_tool import SkillTool
    from kerkov.tools.tool_suite import ToolSuite, disabled_tools, unoffered_tools

    provider = CodexProvider("fixture", "https://example.invalid", "fixture", "fixture")
    ledger = Mock(spec=FindingsLedger) if config.kb_enabled else None
    # Some constructors call get_config() even when ToolSuite receives a config.
    with patch("kerkov.core.config_manager._config", config):
        tools = ToolSuite.get_tools(config=config)
    tools.append(SkillTool(skills))
    if config.kb_enabled:
        tools.extend(
            [RecallTool(lambda: None), LedgerTool(lambda: ledger, lambda: None)]
        )
    registry = AgentRegistry(max_depth=1)
    supervisor = AgentSupervisor(registry)
    spawn = SpawnAgentTool(
        agents,
        list(tools),
        lambda: provider,
        registry,
        supervisor,
        disabled_tools=disabled_tools(tools),
    )
    if mode is None:
        task = AgentTaskSpec(
            agent_type="analysis",
            instruction="Summarize the supplied text.",
            allowed_tools=["read", "recall"],
        )
        profile = agents.get_profile(task.agent_type)
        assert profile is not None
        tools = spawn._granted_tools(profile, task) + [ReportTool()]
        prompt = profile.system_prompt
        sections = {"profile": prompt}
    else:
        tools.extend([spawn, AgentWaitTool(supervisor)])
        tools.append(LoadToolsTool(lambda: tools, lambda: Mock(loaded_tools=())))
        names = {tool.name for tool in tools}
        catalog = skills.get_catalog_summary()
        index = agents.get_index_summary(unoffered_tools(tools))
        prompt = build_system_prompt(mode, names, catalog, index, Verbosity.NORMAL)
        shared, marker, role = mode.prompt_for(names).partition("MODE: ")
        sections = {
            "shared": shared,
            "role": marker + role,
            "skills": catalog,
            "agents": index,
            "verbosity": prompt[prompt.rindex(VERBOSITY_MARKER) :].strip(),
        }
    # Agents end with `report`, so only a main turn gets the completion policy.
    continuation = None if mode is None else Continuation.AUTO
    session = LoopSession(
        provider=provider,
        history=[Message(role="system", content=prompt)],
        tools=tools if continuation is None else offered_tools(tools, continuation),
        approval=Mock(spec=ApprovalStrategy),
        output=QuietSink(),
        max_iterations=1,
        ledger=ledger,
        continuation=continuation,
    )
    messages = ConversationEngine()._messages_for_provider(session)
    system = provider._extract_instructions(messages)
    policies = messages[0].content.removeprefix(prompt).strip()
    if continuation is not None:
        sections["completion"] = CONTINUATION_PROMPTS[continuation]
        policies = policies.removesuffix(sections["completion"]).strip()
    sections["connections"] = policies
    visible = session.visible_tools
    deferred = sorted({t.name for t in session.tools} - {t.name for t in visible})
    return _Fixture(provider, visible, system, sections, deferred)


def _cases() -> dict[str, tuple[ConfigManager, Mode | None]]:
    from kerkov.core.config_manager import ConfigManager
    from kerkov.core.session.modes import BLUE_MODE, PURPLE_MODE, RED_MODE

    full = ConfigManager(
        execution_enabled=True,
        write_tool_enabled=True,
        kb_enabled=True,
        search_provider="tavily",
        search_api_key="fixture",
    )
    return {
        "purple": (full, PURPLE_MODE),
        "no_execution_or_write": (
            full.model_copy(
                update={"execution_enabled": False, "write_tool_enabled": False}
            ),
            PURPLE_MODE,
        ),
        "no_kb": (full.model_copy(update={"kb_enabled": False}), PURPLE_MODE),
        "no_search": (full.model_copy(update={"search_api_key": None}), PURPLE_MODE),
        "blue": (full, BLUE_MODE),
        "red": (full, RED_MODE),
        "analysis": (full, None),
    }


@contextmanager
def _environment() -> Iterator[tuple[SkillManager, AgentManager]]:
    # Import Kerkov inside the sandbox. Modules can bind loggers and paths at import.
    with (
        TemporaryDirectory() as root,
        patch.dict(
            os.environ,
            {"HOME": root, "USERPROFILE": root, "WINDOWS_DEFAULT_SHELL": "cmd"},
            clear=True,
        ),
        patch("kerkov.core.logging.logger_factory._log_file_path", ""),
        patch("kerkov.core.logging.logger_factory._PrivateSessionLogHandler.emit"),
        patch(
            "kerkov.core.config_manager.load_config",
            side_effect=AssertionError("Unexpected settings load"),
        ),
        patch("kerkov.core.process.shell_wrap.sys", platform="win32"),
        patch(
            "kerkov.context.skills.skill_manager.shutil",
            which=lambda name: None if name in MISSING_BINS else name,
        ),
        patch(
            "kerkov.context.skills.skill_manager.is_process_elevated",
            return_value=False,
        ),
    ):
        yield _catalogs(Path(root))


def fixed_fixture(name: str) -> tuple[list[BaseTool], str]:
    """Return the visible schema-only tools and assembled instructions for replay."""
    with _environment() as (skills, agents):
        fixture = _fixture(skills, agents, *_cases()[name])
        return fixture.tools, fixture.system


def benchmark(count: Counter) -> dict[str, Any]:
    """Measure the same synthetic catalog and settings for each scenario."""
    with _environment() as (skills, agents):
        fixtures = {
            name: _measure(count, _fixture(skills, agents, config, mode))
            for name, (config, mode) in _cases().items()
        }
    universe = {*fixtures["purple"]["tools"], *fixtures["purple"]["deferred"]}
    for row in fixtures.values():
        row["unavailable"] = sorted(universe.difference(row["tools"], row["deferred"]))
    return {
        "provider": "codex",
        "host": "Windows, cmd, unelevated",
        "missing_bins": list(MISSING_BINS),
        "verbosity": "standard",
        "skills": len(skills.list_skills()),
        "profiles": len(agents.list_profiles()),
        "fixtures": fixtures,
    }


def load_encoding() -> tiktoken.Encoding:
    """Load the cached vocabulary without downloading on a cache miss."""
    import tiktoken

    missing = (
        "Missing o200k_base vocabulary. See docs/contributing/testing.md for setup."
    )
    with patch("tiktoken.load.read_file", side_effect=SystemExit(missing)):
        return tiktoken.get_encoding("o200k_base")


def main() -> None:
    import tiktoken

    encoding = load_encoding()
    report = benchmark(lambda text: len(encoding.encode_ordinary(text)))
    report["tokenizer"] = f"tiktoken {tiktoken.__version__} / {encoding.name}"
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
