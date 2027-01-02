"""Offline capture of the requests Kerkov would send, for prompt-size comparisons.

Everything here runs against fakes: a scripted provider, an in-memory credential
store and a temporary home. The tools, prompts, conversation loop and provider
converters are the real ones, so a change to any of them shows up in the numbers.

These counts compare revisions with each other. They are not billing figures, and
nothing in `kerkov` may import them: runtime accounting uses provider usage only.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
ENCODING = "o200k_base"
FIXED_HOST = "Host: Linux. Commands run through `bash -c`."


@contextlib.contextmanager
def isolated_home() -> Iterator[Path]:
    """A throwaway home, so no saved setting, transcript or key can be read.

    Enter this before importing `kerkov`: some modules resolve paths on import.
    """
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        home = Path(directory)
        kept = {
            name: value
            for name, value in os.environ.items()
            if name.upper()
            in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "COMSPEC", "PATHEXT"}
            or name.upper().startswith("TIKTOKEN")
        }
        environment = {
            **kept,
            "HOME": directory,
            "USERPROFILE": directory,
            "NO_COLOR": "1",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            yield home


class Tokenizer:
    """`o200k_base` counts, or UTF-8 bytes when tiktoken is not installed."""

    def __init__(self, name: str = ENCODING) -> None:
        self._encode: Optional[Callable[[str], Sequence[int]]] = None
        self.label = "UTF-8 bytes"
        if name == "bytes":
            return
        import tiktoken

        encoding = tiktoken.get_encoding(name)
        self._encode = lambda text: encoding.encode(text, disallowed_special=())
        self.label = f"{name} (tiktoken {tiktoken.__version__})"

    def count(self, text: str) -> int:
        if self._encode is None:
            return len(text.encode("utf-8"))
        return len(self._encode(text))


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def revision() -> str:
    """The checkout `kerkov` was imported from, marked when it has local edits."""
    import kerkov

    root = Path(str(kerkov.__file__)).resolve().parents[2]

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()

    dirty = "+local" if git("status", "--porcelain", "--", "src") else ""
    return (git("rev-parse", "--short", "HEAD") or "unknown") + dirty


@dataclass
class CapturedRequest:
    """One completion request, as the provider converter would serialize it."""

    instructions: str
    input_items: List[Dict[str, Any]]
    tools: List[Dict[str, Any]]

    def prefix_text(self) -> str:
        """The request in the order a prefix cache sees it: tools, system, history."""
        return "\n".join(
            [compact_json(self.tools), self.instructions]
            + [compact_json(item) for item in self.input_items]
        )


@dataclass
class Fixture:
    """Which tools and prompts one measured conversation starts with."""

    title: str
    mode: str = "purple"
    execution: bool = True
    write: bool = True
    kb: bool = True
    search: bool = True
    agent_type: Optional[str] = None
    # Tool groups the conversation has already loaded, in order.
    loaded: tuple[str, ...] = ()
    # Text of a single skill that replaces the bundled ones.
    skill: Optional[str] = None
    # Synthetic MCP servers and how many tools each has.
    mcp: Dict[str, int] = field(default_factory=dict)
    # Context window that compacts the conversation; None never compacts.
    window: Optional[int] = None


class Workbench:
    """The objects one fixture's conversation needs, built as a front end does."""

    def __init__(
        self,
        fixture: Fixture,
        home: Path,
        mcp_schema_limit: int = 0,
        **config_overrides: Any,
    ) -> None:
        from kerkov.agents.agent_manager import AgentManager
        from kerkov.agents.agent_registry import AgentRegistry
        from kerkov.agents.agent_supervisor import AgentSupervisor
        from kerkov.agents.agent_tool import SpawnAgentTool
        from kerkov.agents.agent_wait_tool import AgentWaitTool
        from kerkov.context.skills.models import EligibilityResult
        from kerkov.context.skills.skill_manager import SkillManager
        from kerkov.core import config_manager
        from kerkov.core.credentials import CredentialManager, MemorySecretStore
        from kerkov.core.engagement.engagement_store import EngagementStore
        from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
        from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
        from kerkov.tools.ledger_tool import LedgerTool
        from kerkov.tools.recall_tool import RecallTool
        from kerkov.tools.skill_tool import SkillTool
        from kerkov.tools.tool_suite import ToolSuite, disabled_tools

        self.fixture = fixture
        self.home = home
        settings = {
            "EXECUTION_ENABLED": fixture.execution,
            "WRITE_TOOL_ENABLED": fixture.write,
            "KB_ENABLED": fixture.kb,
            "SEARCH_PROVIDER": "searxng",
            "SEARCH_BASE_URL": "http://search.invalid" if fixture.search else None,
            "WORKSPACE_DIR": str(home / "workspaces"),
            **config_overrides,
        }
        self.config = config_manager.ConfigManager(**settings)
        # Some tools read the process-wide configuration instead of taking one.
        config_manager._config = self.config
        self.credentials = CredentialManager(
            environment={}, persistent_store=MemorySecretStore()
        )
        self.store = EngagementStore(store_dir=home / "engagements")
        self.knowledge_base: Optional[EngagementKnowledgeBase] = None
        self.ledger: Optional[FindingsLedger] = None

        with mock.patch(
            "kerkov.tools.exec_tool.describe_host_shell", return_value=FIXED_HOST
        ):
            self.tools = ToolSuite.get_tools(
                {},
                ledger_getter=lambda: self.ledger,
                config=self.config,
                credentials=self.credentials,
            )
        skills_dir = REPO_ROOT / "skills"
        if fixture.skill is not None:
            skills_dir = home / "skills"
            (skills_dir / "fixture").mkdir(parents=True)
            (skills_dir / "fixture" / "SKILL.md").write_text(fixture.skill, "utf-8")
        self.skills = SkillManager(str(skills_dir))
        # Host binaries and elevation would otherwise change the catalog text.
        self.skills.check_eligibility = (  # type: ignore[method-assign]
            lambda entry: EligibilityResult(eligible=True)
        )
        self.tools.append(SkillTool(self.skills, credentials=self.credentials))
        if fixture.kb:
            self.tools.append(RecallTool(lambda: self.knowledge_base))
            self.tools.append(
                LedgerTool(lambda: self.ledger, lambda: self.store.engagement_id)
            )
        self.disabled = disabled_tools(self.tools)
        self.master_tools = list(self.tools)
        self.agents = AgentManager(str(REPO_ROOT / "agents"))
        self.provider: Any = None
        registry = AgentRegistry(
            max_depth=self.config.agent_max_depth,
            max_total=self.config.agent_max_total,
        )
        supervisor = AgentSupervisor(registry, engagement_store=self.store)
        self.delegate = SpawnAgentTool(
            agent_manager=self.agents,
            master_tools=self.master_tools,
            provider_getter=lambda: self.provider,
            registry=registry,
            supervisor=supervisor,
            master_engagement_store=self.store,
            knowledge_base_getter=lambda: self.knowledge_base,
            disabled_tools=self.disabled,
        )
        self.tools.append(self.delegate)
        self.tools.append(AgentWaitTool(supervisor))
        if fixture.mcp:
            from mcp_catalog import mcp_tools

            self.tools[-2:-2] = mcp_tools(fixture.mcp)
        self._add_load_tools(mcp_schema_limit)

    def _add_load_tools(self, mcp_schema_limit: int) -> None:
        """Offer deferred groups; a revision from before them shows every tool."""
        try:
            from kerkov.tools.load_tools_tool import LoadToolsTool
        except ImportError:
            return
        options = {"mcp_schema_limit": mcp_schema_limit} if mcp_schema_limit else {}
        self.tools.append(
            LoadToolsTool(lambda: self.tools, lambda: self.store, **options)
        )

    def system_prompt(self) -> str:
        from kerkov.core.session.system_prompt import build_system_prompt
        from kerkov.core.session.verbosity_manager import Verbosity

        return build_system_prompt(
            self.mode,
            self.tool_names,
            self.skills.get_catalog_summary(),
            self.agents.get_index_summary(self.disabled),
            # `standard` in revisions from before the level was renamed.
            getattr(Verbosity, "NORMAL", None) or Verbosity("standard"),
        )

    def turn_settings(self) -> Dict[str, Any]:
        """The tools and turn-completion rules a front end gives a main turn.

        A revision from before turn completion ends a turn at the first reply
        without a tool call, as its front ends did.
        """
        try:
            from kerkov.core.session.continuation import Continuation
            from kerkov.tools.end_turn_tool import offered_tools
        except ImportError:
            return {"tools": self.tools}
        return {
            "tools": offered_tools(self.tools, Continuation.AUTO),
            "continuation": Continuation.AUTO,
            "check_completion": True,
        }

    def compaction(self) -> Dict[str, Any]:
        """The tracker and compactor for the fixture's window, if it has one."""
        if self.fixture.window is None:
            return {}
        from kerkov.context.context_compactor import ContextCompactor
        from kerkov.context.token_tracker import TokenTracker

        tracker = TokenTracker()
        compactor = ContextCompactor(
            token_tracker=tracker,
            max_context_tokens=self.fixture.window,
            threshold_pct=self.config.compaction_threshold_pct,
            summary_reserve_tokens=self.config.summary_reserve_tokens,
            ledger_active=self.ledger is not None,
        )
        return {"token_tracker": tracker, "compactor": compactor}

    @property
    def mode(self) -> Any:
        from kerkov.core.session.mode_manager import ModeManager
        from kerkov.core.session.modes import ModeType

        return ModeManager().get_mode(ModeType(self.fixture.mode))

    @property
    def tool_names(self) -> set[str]:
        return {tool.name for tool in self.tools}

    def start(self) -> None:
        """Open an engagement and, when the fixture has one, its knowledge base."""
        from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
        from kerkov.core.knowledge_base.findings_ledger import FindingsLedger

        engagement_id = self.store.start_engagement(
            mode=self.mode.name,
            model="fixture",
            verbosity="normal",
            approval_mode="normal",
        )
        if self.fixture.loaded and "load_tools" in self.tool_names:
            self.store.update_loaded_tools(self.fixture.loaded)
        if self.fixture.kb:
            self.knowledge_base = EngagementKnowledgeBase(
                engagement_id, self.store.store_dir
            )
            self.ledger = FindingsLedger(self.knowledge_base)

    def reopen(self) -> List[Any]:
        """Load the engagement from disk as a new process would; its messages."""
        from kerkov.core.engagement.engagement_store import EngagementStore
        from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
        from kerkov.core.knowledge_base.findings_ledger import FindingsLedger

        engagement_id = str(self.store.engagement_id)
        self.store.detach()
        self.store = EngagementStore(store_dir=self.home / "engagements")
        loaded = self.store.load_engagement(engagement_id)
        if loaded is None:
            raise RuntimeError(f"{engagement_id} was not saved")
        if self.knowledge_base is not None:
            self.knowledge_base.close()
            self.knowledge_base = EngagementKnowledgeBase(
                engagement_id, self.store.store_dir
            )
            self.ledger = FindingsLedger(self.knowledge_base)
        return list(loaded.messages)

    def close(self) -> None:
        if self.knowledge_base is not None:
            self.knowledge_base.close()

    async def run(
        self, replies: Sequence[Any], prompt: str = "Fixture request."
    ) -> List[CapturedRequest]:
        """Drive the real loop over scripted replies and return what it sent."""
        from kerkov.core.conversation_engine import (
            ConversationEngine,
            LoopSession,
            QuietSink,
            WhitelistAutoApproval,
        )
        from kerkov.models.basic_models import Message

        self.provider = scripted_provider(replies)
        self.start()
        if self.fixture.agent_type is not None:
            self.provider.replies.append(
                tool_reply("report", status="completed", findings="Done.")
            )
            await self.run_agent(prompt)
            if not self.provider.captured:
                raise RuntimeError("The agent sent no request.")
            return self.provider.captured
        session = LoopSession(
            provider=self.provider,
            history=[
                Message(role="system", content=self.system_prompt()),
                Message(role="user", content=prompt),
            ],
            tools=self.tools,
            approval=WhitelistAutoApproval(),
            output=QuietSink(mock.MagicMock()),
            max_iterations=100,
            engagement_store=self.store,
            knowledge_base=self.knowledge_base,
            ledger=self.ledger,
            kb_clip_threshold_bytes=self.config.kb_clip_threshold_bytes,
            tool_output_max_chars=self.config.tool_output_max_chars,
            tool_output_head_chars=self.config.tool_output_head_chars,
            tool_output_tail_chars=self.config.tool_output_tail_chars,
        )
        self.session = session
        await ConversationEngine().run_loop(session)
        return self.provider.captured

    async def run_agent(self, prompt: str) -> str:
        """Run one agent of the fixture's profile to its report."""
        from kerkov.agents.agent_tool import AgentTaskSpec, SpawnAgentParams

        assert self.fixture.agent_type is not None
        # Collect in-call, so the run is over when `run` returns.
        self.delegate._detached = False
        result = await self.delegate.run(
            SpawnAgentParams(
                tasks=[
                    AgentTaskSpec(
                        agent_type=self.fixture.agent_type, instruction=prompt
                    )
                ]
            )
        )
        if not result.success:
            raise RuntimeError(result.error or result.output)
        return str(result.output)


def tool_reply(name: str, **arguments: Any) -> Any:
    return tool_replies((name, arguments))


def tool_replies(*calls: tuple[str, Dict[str, Any]]) -> Any:
    """A completion asking for these calls, in the Responses output shape."""
    from kerkov.models.basic_models import LLMResponse, ToolCall

    blocks = [
        {
            "type": "function_call",
            "name": name,
            "arguments": compact_json(arguments),
        }
        for name, arguments in calls
    ]
    return LLMResponse(
        content="",
        model="fixture",
        tool_calls=[
            ToolCall(tool_name=name, parameters=arguments) for name, arguments in calls
        ],
        raw_response={"output": blocks},
    )


def scripted_provider(replies: Sequence[Any]) -> Any:
    """A provider that answers from a script and records each converted request."""
    from kerkov.models.basic_models import LLMResponse, Message
    from kerkov.providers.base_provider import BaseLLMProvider
    from kerkov.providers.codex.provider import CodexProvider

    codex = CodexProvider(
        access_token="fixture", model="fixture", base_url="http://codex.invalid"
    )

    class ScriptedProvider(BaseLLMProvider):
        caches_prompt_prefix = True  # type: ignore[assignment]

        def __init__(self) -> None:
            super().__init__(api_key="fixture", model="fixture")
            self.replies = list(replies)
            self.captured: List[CapturedRequest] = []
            self.messages: List[List[Message]] = []
            self.tool_objects: List[List[Any]] = []
            self._calls = 0

        def fork(self, model: Optional[str] = None) -> Any:
            return self

        async def complete(  # type: ignore[no-untyped-def]
            self, messages, tools=None, **_: Any
        ) -> LLMResponse:
            self.messages.append([message.model_copy() for message in messages])
            self.tool_objects.append(list(tools or []))
            self.captured.append(
                CapturedRequest(
                    instructions=codex._extract_instructions(messages),
                    input_items=codex._convert_messages_to_responses_input(messages),
                    tools=[codex._convert_tool(tool) for tool in tools or []],
                )
            )
            if not self.replies:
                return LLMResponse(content="Fixture finished.", model="fixture")
            reply = self.replies.pop(0)
            if callable(reply):
                reply = reply()
            for index, call in enumerate(reply.tool_calls or []):
                self._calls += 1
                call.call_id = f"call_{self._calls:04d}"
                reply.raw_response["output"][index]["call_id"] = call.call_id
            return reply

        def list_models(self) -> List[str]:
            return ["fixture"]

        def validate_connection(self) -> bool:
            return True

        def get_model_info(self) -> Dict[str, Any]:
            return {"provider": "fixture", "model": "fixture"}

        async def get_max_output_tokens(self) -> Optional[int]:
            return None

        async def get_max_context_tokens(self) -> Optional[int]:
            return None

    return ScriptedProvider()


def checkout_on_path() -> None:
    """Measure the checkout this script belongs to unless told otherwise."""
    if not os.environ.get("PYTHONPATH"):
        sys.path.insert(0, str(REPO_ROOT / "src"))
