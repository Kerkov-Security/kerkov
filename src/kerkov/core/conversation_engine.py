"""
Provider-agnostic conversation engine.

`ConversationEngine.run_loop` is the tool-execution loop that was previously
inlined in `KerkovCLI.get_response`. It reads everything it needs from a
`LoopSession`, so the same loop can drive the interactive CLI master and an
isolated agent run with no divergence.

Two abstractions decouple the loop from the CLI:
- `OutputSink` — where narration goes (`ConsoleSink` for the master, `QuietSink`
  for agents).
- `ApprovalStrategy` — how a tool call is approved (`InteractiveApproval` for the
  master, `WhitelistAutoApproval` for agents).
"""

import asyncio
import contextlib
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import (
    Any,
    Callable,
    ContextManager,
    Coroutine,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
)

from rich.console import Console, Group
from rich.markdown import Markdown
from rich.panel import Panel
from rich.syntax import Syntax
from rich.text import Text

from kerkov.cli.tool_approval_helper import ToolApprovalCliHelper
from kerkov.context.context_compactor import ContextCompactor, summary_limit_message
from kerkov.context.token_tracker import (
    TokenSnapshot,
    TokenTracker,
    format_session_tokens,
)
from kerkov.core.approval_types import (
    RULE_DENIAL_MESSAGE,
    ToolApprovalResult,
    authorizing_followups,
)
from kerkov.core.cancellable_task import (
    InterruptedByUser,
    InterruptHandle,
    run_interruptible,
)
from kerkov.core.engagement.engagement_store import EngagementStore, message_title
from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
from kerkov.core.knowledge_base.file_reads import FileRead
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.knowledge_base.models import ArtifactKind
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.session.approval_mode_manager import ApprovalModeManager
from kerkov.core.session.approval_rules import (
    render_call_string,
    split_write_content_lines,
)
from kerkov.core.session.continuation import CONTINUATION_PROMPTS, Continuation
from kerkov.core.session.message_queue import MessageQueue, QueuedMessage
from kerkov.core.tool_call_context import ToolCallContext, running_tool_call
from kerkov.core.tool_call_display import summarize_call, summarize_output
from kerkov.core.tool_output import (  # noqa: F401  (re-exported)
    AGENT_REPORT_TOOLS,
    METADATA_VALUE_MAX_CHARS,
    RESULT_HEADER_PREFIX,
    RESULT_HEADER_SUFFIX,
    TOOL_OUTPUT_HEAD_CHARS,
    TOOL_OUTPUT_MARKER,
    TOOL_OUTPUT_MAX_CHARS,
    TOOL_OUTPUT_TAIL_CHARS,
    build_clipped_metadata,
    build_clipped_output,
    deduplicate_history_metadata,
    format_bytes,
    formatted_tool_name,
    history_error,
    normalize_tool_output,
)
from kerkov.core.tool_output import summarize_parameters as _summarize_parameters
from kerkov.core.turn_completion import (
    COMPLETION_CHECK_PROMPT,
    MAX_COMPLETION_CHECKS,
    MISSING_REPLY_PROMPT,
    TurnCompletion,
    extract_raw_blocks,
    looks_like_deferred_execution,
    split_end_turn,
    tried_to_end_turn,
)
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.models.reasoning_effort import SUMMARY_EFFORT, ReasoningEffort
from kerkov.providers.base_provider import (
    BaseLLMProvider,
    FailureReason,
    conversation_scope,
    describe_provider_failure,
    failure_reason,
    provider_name,
)
from kerkov.tools.base_tool import BaseTool, ToolResult
from kerkov.tools.tool_groups import not_loaded_error, visible_tools

TerminateAfterToolFn = Callable[[ToolCall, ToolResult], bool]
_T = TypeVar("_T")

logger = get_logger("ConversationEngine")

INTERRUPTED_NOTICE = "Interrupted by user"
OUTPUT_LIMIT_NOTICE = (
    "The provider reached its output token limit. The reply is incomplete."
)
KB_INGEST_SKIP_TOOLS = frozenset({"recall"})
KB_CLIP_EXEMPT_TOOLS = frozenset({"read", "read_url", "search_files"})
CONNECTION_OBSERVATION_TOOLS = frozenset(
    {"exec", "process", "http", "browser", "container_lifecycle"}
)
CONFIRMED_CONNECTION_INSTRUCTIONS = """NETWORK MAP:
When tool output confirms a successful connection to a host, record it before moving on, replying or reporting, without being asked. In `ledger`, reuse or add the destination domain/IP in assets or targets, then add a connections entry with relation="reaches", provenance="observed", the protocol, port and service actually used, and the confirming result's artifact_ref. Mentioning it in prose does not update the map.
- Source: source_id for a known domain/IP, including the remote host for commands run inside an SSH session. For direct local exec connections use source_vantage="Kerkov runner".
- Confirmation is successful authentication, verified remote command output or an actual service response. These are not: a started process, a host-key or password prompt, failed authentication, a tool's success status, a URL, a DNS answer, a published port or a scan listing.
- Keep bulk scan results in hosts/services. Never invent a source, port, hop or evidence, and note authenticated access only when the artifact proves it.
"""
_TITLE_PARAM_KEYS = (
    "command",
    "url",
    "file_path",
    "pattern",
    "path",
    "query",
    "uri",
    "action",
)
_TOOL_ARTIFACT_KINDS = {
    "read": ArtifactKind.FILE,
    "http": ArtifactKind.HTTP_RESPONSE,
}
WRITE_PREVIEW_MAX_LINES = 30
_CALL_PREFIX = "→ "
_OUTCOME_INDENT = "  "
_PREVIEW_INDENT = "    "


def _pages_its_output(tool_call: ToolCall) -> bool:
    """Whether this call's tool already bounds its output and offers the rest."""
    params = tool_call.parameters or {}
    return (
        tool_call.tool_name == "ledger" and params.get("op") in ("graph", "profile")
    ) or (tool_call.tool_name == "skill_lookup" and params.get("action") == "load")


def _recalled_artifact_ref(tool_result: ToolResult) -> Optional[int]:
    """The artifact a skip-ingest result read back, when it read exactly one.

    A recalled body is already stored, so re-ingesting it would only duplicate
    the row — but the result *is* that stored artifact verbatim, and leaving the
    history message unstamped costs it the one thing the stamp buys: compaction
    evicts an unstamped tool result to an unrecoverable head/tail clip, where a
    stamped one collapses back to the handle it came from.
    """
    metadata = tool_result.metadata or {}
    artifact_id = metadata.get("artifact_id")
    if isinstance(artifact_id, int):
        return artifact_id

    hits = metadata.get("hits")
    if isinstance(hits, list) and len(hits) == 1 and isinstance(hits[0], dict):
        single = hits[0].get("artifact_id")
        if isinstance(single, int):
            return single
    return None


def _records_connections(tools: Sequence[BaseTool], ledger_active: bool) -> bool:
    names = {tool.name for tool in tools}
    return (
        ledger_active
        and "ledger" in names
        and not names.isdisjoint(CONNECTION_OBSERVATION_TOOLS)
    )


def standing_policies(
    tools: Sequence[BaseTool],
    continuation: Optional[Continuation],
    *,
    ledger_active: bool,
) -> str:
    """Instructions every request adds to the system prompt, outside history."""
    policies: List[str] = []
    if _records_connections(tools, ledger_active):
        # Apply to CLI, web, built-in and custom agents, even with an empty
        # ledger.
        policy = CONFIRMED_CONNECTION_INSTRUCTIONS
        if not any(tool.name == "exec" for tool in tools):
            policy = policy.replace("local exec ", "local ")
        policies.append(policy)
    if continuation is not None:
        policies.append(CONTINUATION_PROMPTS[continuation])
    return "\n\n".join(policies)


def _format_seconds(s: float) -> str:
    total = int(s)
    if total < 60:
        return f"{total}s"
    return f"{total // 60}m{total % 60}s"


def _write_preview_lexer(file_path: str, content: str) -> str:
    if Path(file_path).suffix.lower() == ".nse":
        return "lua"
    lexer = Syntax.guess_lexer(file_path, content)
    if lexer != "default":
        return lexer

    first_line = content.partition("\n")[0]
    if first_line.startswith("#!"):
        for name, shebang_lexer in (
            ("python", "python"),
            ("bash", "bash"),
            ("zsh", "zsh"),
            ("sh", "bash"),
            ("ruby", "ruby"),
            ("perl", "perl"),
        ):
            if name in first_line:
                return shebang_lexer

    return "text"


def _escape_write_preview_controls(value: str) -> str:
    """Make display-altering controls visible while preserving code indentation."""
    return "".join(
        (
            character
            if character == "\t" or character.isprintable()
            else ascii(character)[1:-1]
        )
        for character in value
    )


class TurnTimer:
    """Tracks elapsed time for a single assistant turn."""

    def __init__(self) -> None:
        self._start: Optional[float] = None

    def start(self) -> None:
        self._start = time.monotonic()

    def elapsed(self) -> float:
        if self._start is None:
            return 0.0
        return time.monotonic() - self._start

    def formatted(self) -> str:
        return _format_seconds(self.elapsed())


OPERATOR_MESSAGE_PREFIX = "Message from the operator watching this run:\n"


_RESULT_STATUS_LINES = {True: "Status: Success", False: "Status: Failed"}


def format_tool_result(
    tool_name: str, tool_result: ToolResult, *, artifact_ref: Optional[int] = None
) -> str:
    """Format a tool result for adding to conversation history."""
    result_parts = [
        f"{RESULT_HEADER_PREFIX}{tool_name}{RESULT_HEADER_SUFFIX}",
        _RESULT_STATUS_LINES[bool(tool_result.success)],
    ]
    if artifact_ref is not None:
        result_parts.append(
            f"Evidence: artifact#{artifact_ref} (artifact_ref={artifact_ref})"
        )

    if tool_result.error:
        result_parts.append(f"Error: {tool_result.error}")

    if tool_result.metadata:
        result_parts.append(f"Metadata: {tool_result.metadata}")

    # Output goes last so `split_tool_output` can lift it off at compaction
    # without parsing past a body that may contain anything.
    result_parts.append(f"{TOOL_OUTPUT_MARKER}{tool_result.output}")

    return "\n".join(result_parts)


def formatted_tool_result_success(content: str) -> Optional[bool]:
    """Read the status `format_tool_result` wrote; None for any other tool text."""
    if formatted_tool_name(content) is None:
        return None
    _, _, rest = content.partition("\n")
    status = rest.partition("\n")[0]
    return next(
        (ok for ok, line in _RESULT_STATUS_LINES.items() if line == status), None
    )


def artifact_title(tool_call: ToolCall) -> str:
    """Short human label for a stored artifact, e.g. "exec: nmap -sV 10.0.0.5"."""
    params = tool_call.parameters or {}
    hint = next(
        (
            value
            for value in (params.get(key) for key in _TITLE_PARAM_KEYS)
            if isinstance(value, str) and value.strip()
        ),
        None,
    )
    if hint is None:
        # MCP tools define their own arguments; `recall(source=...)` matches the
        # title, so a bare tool name would leave their artifacts unfindable.
        hint = " ".join(
            f"{key}={value}"
            for key, value in params.items()
            if isinstance(value, (str, int, float)) and str(value).strip()
        )
    if not hint:
        return tool_call.tool_name
    hint = " ".join(hint.split())
    if len(hint) > 80:
        hint = hint[:77] + "..."
    return f"{tool_call.tool_name}: {hint}"


def artifact_kind_for_tool(tool_name: str) -> ArtifactKind:
    """Classify a tool's output so `recall(kind=...)` can narrow to it."""
    return _TOOL_ARTIFACT_KINDS.get(tool_name, ArtifactKind.TOOL_OUTPUT)


def history_footprint_bytes(tool_result: ToolResult) -> int:
    """Size a result will occupy in history — output and metadata together."""
    size = len(tool_result.output.encode("utf-8"))
    if tool_result.metadata:
        size += len(repr(tool_result.metadata).encode("utf-8"))
    return size


def format_cache_share(usage: TokenUsage) -> str:
    """Render the cached part of a prompt, e.g. ` (9600 cached, 96%)`."""
    if not usage.cache_reported:
        return ""
    if not usage.prompt_tokens:
        return f" ({usage.cache_read_tokens} cached)"
    share = usage.cache_read_tokens * 100 // usage.prompt_tokens
    return f" ({usage.cache_read_tokens} cached, {share}%)"


def _format_context(
    usage: Optional[TokenUsage], snapshot: Optional[TokenSnapshot]
) -> str:
    if snapshot is not None:
        context = snapshot.context_tokens
    elif usage is not None and usage.prompt_tokens:
        context = usage.prompt_tokens + usage.completion_tokens
    else:
        context = None
    return f"Context: {context:,}" if context is not None else "Context: unknown"


def _usage_line(usage: Optional[TokenUsage], snapshot: Optional[TokenSnapshot]) -> str:
    """One agent call's usage, for the agent's own output view."""
    total = (
        format_session_tokens(snapshot.session_tokens, snapshot.complete)
        if snapshot is not None
        else "unknown"
    )
    line = (
        f"{_format_context(usage, snapshot)} · Session total (this agent only): {total}"
    )
    if usage is not None:
        line += f" · {usage.prompt_tokens:,} in{format_cache_share(usage)}, {usage.completion_tokens:,} out"
    return line


class _TurnUsage:
    """Adds up the usage of one turn's model calls for a single closing line."""

    def __init__(self) -> None:
        self._started = 0
        self._measured: List[TokenUsage] = []
        self._context: Optional[str] = None

    def call_started(self) -> None:
        self._started += 1

    def add(
        self, usage: Optional[TokenUsage], snapshot: Optional[TokenSnapshot]
    ) -> None:
        if usage is None and snapshot is None:
            return
        self._context = _format_context(usage, snapshot)
        if usage is not None and (usage.prompt_tokens or usage.completion_tokens):
            self._measured.append(usage)

    def describe(self) -> Optional[str]:
        """The context size and turn totals, or None if nothing was reported."""
        if self._context is None:
            return None
        if not self._measured:
            return f"{self._context} · Turn: unknown"
        completion = sum(usage.completion_tokens for usage in self._measured)
        line = f"{self._context} · Turn: {self._describe_input()}, {completion:,} out"
        # An interrupted or failed call reports nothing but may still be billed.
        return line if self._every_call_measured() else f"{line} (partial)"

    def _every_call_measured(self) -> bool:
        return len(self._measured) >= self._started

    def _describe_input(self) -> str:
        prompt = sum(usage.prompt_tokens for usage in self._measured)
        if not prompt:
            return "unknown in"
        if not all(usage.prompt_tokens for usage in self._measured):
            return f"{prompt:,} in (partial)"
        return f"{prompt:,} in{self._cache_share(prompt)}"

    def _cache_share(self, prompt: int) -> str:
        if not self._every_call_measured() or not all(
            usage.cache_reported for usage in self._measured
        ):
            return ""
        cached = sum(usage.cache_read_tokens for usage in self._measured)
        return f" ({cached * 100 // prompt}% cached)"


def cache_miss_message(dropped_tokens: int) -> str:
    return (
        f"Cache read dropped: {dropped_tokens} fewer prompt tokens came from the "
        "provider's cache than on the previous call. Possible causes include an "
        "expired cache entry or a change early in the prompt."
    )


class OutputSink(ABC):
    """Where the loop's narration is delivered."""

    @property
    def supports_streaming(self) -> bool:
        """Whether this sink renders assistant text token-by-token.

        The engine only threads a delta callback into the provider when this is
        True. When False (for example, agents) the provider accumulates the
        response internally and returns it whole — the cheap, unchanged path.
        """
        return False

    def begin_assistant_stream(self) -> None:
        """A streamed assistant turn is starting. Default: no-op."""

    def assistant_delta(self, text: str) -> None:
        """One chunk of streamed assistant text. Default: no-op."""

    def end_assistant_stream(self) -> None:
        """The streamed assistant turn has ended. Default: no-op."""

    @abstractmethod
    def status(self, label: str) -> ContextManager[Any]:
        """Context manager for a long-running operation (spinner / no-op)."""
        pass

    @abstractmethod
    def info(self, msg: str) -> None:
        """Low-emphasis progress line."""
        pass

    @abstractmethod
    def warning(self, msg: str) -> None:
        """Low-emphasis warning line."""
        pass

    @abstractmethod
    def error(self, msg: str) -> None:
        """Error line."""
        pass

    def operator_message(self, entry: QueuedMessage) -> None:
        """A queued message was just added to the conversation. Default: no-op."""

    @abstractmethod
    def assistant_text(self, content: str) -> None:
        """Intermediate assistant text emitted alongside tool calls."""
        pass

    def partial_response(self, content: str) -> None:
        """Show the partial text and explain why the reply ended early."""
        self.assistant_text(content)
        self.warning(OUTPUT_LIMIT_NOTICE)

    @abstractmethod
    def final(self, content: str) -> None:
        """The assistant's final response for the turn."""
        pass

    @abstractmethod
    def tool_start(self, tool_name: str, params: dict) -> None:
        """A tool call is about to be executed."""
        pass

    @abstractmethod
    def tool_succeeded(self, tool_name: str, result: ToolResult) -> None:
        """A tool call finished successfully."""
        pass

    @abstractmethod
    def tool_failed(self, tool_name: str, result: ToolResult) -> None:
        """A tool call finished with an error."""
        pass

    @abstractmethod
    def token_usage(
        self, usage: Optional[TokenUsage], snapshot: Optional[TokenSnapshot] = None
    ) -> None:
        """Report an optional call breakdown and the conversation's running totals."""
        pass

    def cache_miss(self, dropped_tokens: int) -> None:
        """A call read `dropped_tokens` fewer cached tokens than the call before."""

    def iteration_start(self, n: int) -> None:
        """A new loop iteration is beginning (1-based)."""
        pass

    def start_turn(self) -> None:
        """Called at the beginning of each assistant turn."""

    def end_turn(self) -> None:
        """Called at the end of each assistant turn."""

    def tool_pending_approval(self, tool_name: str, params: dict) -> None:
        """Called just before a tool call is submitted for approval."""


@contextlib.contextmanager
def _make_timed_status(console: Console, label: str, timer: TurnTimer) -> Iterator[Any]:
    """Rich status with a live elapsed-time counter updated via asyncio callbacks.

    Falls back to a static label when no running event loop is detected.
    """
    phase_start = time.monotonic()
    handle: List[Any] = [None]

    with console.status("") as rich_status:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            rich_status.update(label)
            yield rich_status
            return

        def _refresh() -> None:
            phase_s = time.monotonic() - phase_start
            turn_s = timer.elapsed()
            rich_status.update(
                f"{label} [dim]({_format_seconds(phase_s)} · {_format_seconds(turn_s)} total)[/dim]"
            )
            handle[0] = loop.call_later(0.5, _refresh)

        handle[0] = loop.call_soon(_refresh)
        try:
            yield rich_status
        finally:
            if handle[0] is not None:
                handle[0].cancel()


class ConsoleSink(OutputSink):
    """`OutputSink` that renders to a Rich console — current master behavior."""

    def __init__(self, console: Console, stream: bool = True) -> None:
        self._console = console
        self._stream = stream
        self._timer = TurnTimer()
        self._turn_usage = _TurnUsage()
        self._active_status: Optional[Any] = None
        self._streamed_content = ""
        self._stream_open = False

    @property
    def supports_streaming(self) -> bool:
        return self._stream

    def begin_assistant_stream(self) -> None:
        # The leading separator and spinner stop are deferred to the first
        # actual delta, so a stream that yields nothing leaves no stray blank.
        self._streamed_content = ""
        self._stream_open = False

    def assistant_delta(self, text: str) -> None:
        if not text:
            return
        if not self._stream_open:
            if self._active_status is not None:
                self._active_status.stop()
            self._console.print()
            self._stream_open = True
        self._streamed_content += text
        # emoji=False keeps `:a:`-style substrings (e.g. inside an IPv6 URL)
        # from being rewritten as emoji shortcodes in raw streamed text.
        self._console.print(
            text,
            end="",
            markup=False,
            highlight=False,
            emoji=False,
            soft_wrap=True,
        )

    def end_assistant_stream(self) -> None:
        if self._stream_open:
            self._console.print()
            self._stream_open = False

    def _consume_streamed(self, content: str) -> bool:
        """True when `content` was already streamed live, so skip re-rendering.

        Avoids double-printing the completed Markdown on top of the raw text the
        user already watched arrive. A mismatch (e.g. the stream was interrupted
        by an attach mid-way) falls through and renders normally, so nothing is
        lost.
        """
        streamed = self._streamed_content
        if streamed and content.strip() == streamed.strip():
            self._streamed_content = ""
            return True
        return False

    def start_turn(self) -> None:
        self._timer.start()
        self._turn_usage = _TurnUsage()

    def iteration_start(self, n: int) -> None:
        self._turn_usage.call_started()

    def end_turn(self) -> None:
        self.print_turn_summary(self.turn_summary())

    def turn_summary(self) -> str:
        """The current turn's closing line, or an empty string if it has none."""
        elapsed = self._timer.elapsed()
        parts = [_format_seconds(elapsed)] if elapsed >= 1.0 else []
        usage = self._turn_usage.describe()
        if usage:
            parts.append(usage)
        return f"↩ {' · '.join(parts)}" if parts else ""

    def print_turn_summary(self, summary: str) -> None:
        if summary:
            self._console.print(Text(summary, style="dim"))

    # tool_pending_approval intentionally prints nothing: the hook fires for
    # every tool call, including ones auto-approved by rule, and any notice
    # here would be stranded above the approval box that erases itself.

    def status(self, label: str) -> ContextManager[Any]:
        if not self._console.is_terminal:
            self._console.print(f"[dim]{label}[/dim]")
            return contextlib.nullcontext()
        return self._tracked_status(label)

    @contextlib.contextmanager
    def _tracked_status(self, label: str) -> Iterator[Any]:
        with _make_timed_status(self._console, label, self._timer) as status:
            self._active_status = status
            try:
                yield status
            finally:
                if self._active_status is status:
                    self._active_status = None

    @contextlib.contextmanager
    def suspend_status(self) -> Iterator[None]:
        """Temporarily give an interactive terminal prompt exclusive rendering."""

        status = self._active_status
        if status is None:
            yield
            return

        status.stop()
        try:
            yield
        finally:
            if self._active_status is status:
                status.start()

    def info(self, msg: str) -> None:
        self._console.print(f"[dim]{msg}[/dim]")

    def warning(self, msg: str) -> None:
        self._console.print(f"[dim yellow]{msg}[/dim yellow]")

    def error(self, msg: str) -> None:
        self._console.print(f"[red]{msg}[/red]")

    def assistant_text(self, content: str) -> None:
        if self._consume_streamed(content):
            return
        self._console.print()
        self._console.print(Markdown(content))
        self._console.print()

    def final(self, content: str) -> None:
        if self._consume_streamed(content):
            return
        self._console.print()
        self._console.print(Markdown(content))
        self._console.print()

    def tool_start(self, tool_name: str, params: dict) -> None:
        width = self._console.width - len(_CALL_PREFIX)
        self._print_line(_CALL_PREFIX + summarize_call(tool_name, params, width))
        if tool_name == "write":
            self._render_write_preview(params)

    def _render_write_preview(self, params: dict) -> None:
        file_path = str(params.get("file_path", "<unknown>"))
        content = str(params.get("content", ""))
        lines = split_write_content_lines(content)
        if not lines:
            return

        visible_lines = lines[:WRITE_PREVIEW_MAX_LINES]
        preview = "\n".join(
            _escape_write_preview_controls(line) for line in visible_lines
        )
        omitted_lines = len(lines) - len(visible_lines)

        renderables: List[Any] = [
            Syntax(
                preview,
                _write_preview_lexer(file_path, content),
                line_numbers=True,
                word_wrap=False,
                background_color="default",
            )
        ]
        if omitted_lines:
            renderables.append(
                Text(f"… +{omitted_lines} more lines", style="dim italic")
            )
        self._console.print(
            Panel(Group(*renderables), border_style="dim", padding=(0, 1))
        )

    def tool_succeeded(self, tool_name: str, result: ToolResult) -> None:
        output = result.output or ""
        status = "✓ done"
        if output:
            status += f" · {format_bytes(len(output.encode('utf-8')))}"
        self._print_outcome(status, "dim green", output)

    def tool_failed(self, tool_name: str, result: ToolResult) -> None:
        self._print_outcome("✗ failed", "dim red", str(result.error or ""))

    def _print_outcome(self, status: str, style: str, body: str) -> None:
        self._print_line(_OUTCOME_INDENT + status, style)
        width = self._console.width - len(_PREVIEW_INDENT)
        for line in summarize_output(body, width):
            self._print_line(_PREVIEW_INDENT + line)

    def _print_line(self, line: str, style: str = "dim") -> None:
        # A Text renderable is neither parsed as markup nor auto-highlighted,
        # and cropping by cells keeps wide characters from wrapping the line.
        self._console.print(Text(line, style=style), no_wrap=True, overflow="ellipsis")

    def token_usage(
        self, usage: Optional[TokenUsage], snapshot: Optional[TokenSnapshot] = None
    ) -> None:
        # Printed once, by `end_turn`: a line per call buries the tool output.
        self._turn_usage.add(usage, snapshot)

    def cache_miss(self, dropped_tokens: int) -> None:
        self._console.print(f"[yellow]{cache_miss_message(dropped_tokens)}[/yellow]")


def describe_response(response: LLMResponse) -> str:
    """Log line for a completion: its shape, never its text or tool arguments."""
    calls = ", ".join(
        f"{call.tool_name}#{call.call_id}" for call in response.tool_calls or ()
    )
    usage = response.usage
    tokens = (
        f"{usage.prompt_tokens}/{usage.completion_tokens}/{usage.total_tokens}"
        if usage
        else "unknown"
    )
    return (
        f"LLM response: model={response.model}, "
        f"content_chars={len(response.content or '')}, "
        f"tool_calls=[{calls}], tokens(prompt/completion/total)={tokens}"
    )


class QuietSink(OutputSink):
    """`OutputSink` for agent runs: logs + buffers, no console contention.

    The buffer feeds the operator's attached view, so it keeps everything; the
    log gets tool names and text lengths, as arguments, errors and model text
    can carry secrets.
    """

    def __init__(self, agent_logger: Optional[Any] = None):
        self._logger = agent_logger or logger
        self.buffer: List[str] = []
        self._timer = TurnTimer()

    def start_turn(self) -> None:
        self._timer.start()

    def end_turn(self) -> None:
        self._record(f"turn elapsed: {self._timer.formatted()}")

    def _record(self, msg: str, *, log_line: Optional[str] = None) -> None:
        self.buffer.append(msg)
        self._logger.info(msg if log_line is None else log_line)

    def status(self, label: str) -> ContextManager[Any]:
        return contextlib.nullcontext()

    def info(self, msg: str) -> None:
        self._record(msg)

    def warning(self, msg: str) -> None:
        self._record(f"WARNING: {msg}")

    def error(self, msg: str) -> None:
        self._record(f"ERROR: {msg}")

    def assistant_text(self, content: str) -> None:
        self._record(content, log_line=f"assistant text ({len(content)} chars)")

    def final(self, content: str) -> None:
        self._record(content, log_line=f"final text ({len(content)} chars)")

    def tool_start(self, tool_name: str, params: dict) -> None:
        call = (
            render_call_string(tool_name, params)
            if tool_name == "write"
            else f"{tool_name}({params})"
        )
        self._record(f"→ {call}", log_line=f"→ {tool_name}")

    def tool_succeeded(self, tool_name: str, result: ToolResult) -> None:
        self._record(f"✓ {tool_name}")

    def tool_failed(self, tool_name: str, result: ToolResult) -> None:
        self._record(f"✗ {tool_name}: {result.error}", log_line=f"✗ {tool_name}")

    def token_usage(
        self, usage: Optional[TokenUsage], snapshot: Optional[TokenSnapshot] = None
    ) -> None:
        if usage or snapshot:
            self._record(_usage_line(usage, snapshot))


class ApprovalStrategy(ABC):
    """How a tool call is approved before execution."""

    @abstractmethod
    async def approve(self, tool: BaseTool, params: dict) -> ToolApprovalResult:
        pass

    def permits_unprompted(self, tool: BaseTool, params: dict) -> bool:
        """Whether the live policy approves a call with nobody asked.

        A running tool checks the further calls its own call leads to here, such
        as a redirect hop. Refusing is the safe default: the model can still
        make that call itself and have it approved.
        """
        return False

    def denied_by_rule(self, tool_name: str, params: Dict[str, Any]) -> bool:
        """Whether a deny rule in force covers a call to the named tool.

        A tool that reaches the same targets another way, as `search_files` reaches
        files, checks each one here. A strategy without rules denies nothing.
        """
        return False


class InteractiveApproval(ApprovalStrategy):
    """Master strategy: defer to the CLI approval helper + current mode."""

    def __init__(
        self,
        helper: ToolApprovalCliHelper,
        mode_manager: ApprovalModeManager,
    ):
        self._helper = helper
        self._mode_manager = mode_manager

    async def approve(self, tool: BaseTool, params: dict) -> ToolApprovalResult:
        return await self._helper.get_tool_usage_approval(
            tool, params, self._mode_manager.current
        )

    def permits_unprompted(self, tool: BaseTool, params: dict) -> bool:
        return self._helper.permits_unprompted(tool, params, self._mode_manager.current)

    def denied_by_rule(self, tool_name: str, params: Dict[str, Any]) -> bool:
        return self._helper.denied_by_rule(
            tool_name, params, self._mode_manager.current
        )


class WhitelistAutoApproval(ApprovalStrategy):
    """Agent strategy: a tool that reaches the loop is already whitelisted.

    An agent's tool list is the restricted set the user signed off on when
    approving the delegation, so anything the loop is asked to run is granted.
    """

    async def approve(self, tool: BaseTool, params: dict) -> ToolApprovalResult:
        return ToolApprovalResult(approved=True)

    def permits_unprompted(self, tool: BaseTool, params: dict) -> bool:
        return True


@dataclass
class LoopSession:
    """Everything `ConversationEngine.run_loop` needs for one turn.

    `history` is mutated in place — the caller's list reference stays valid
    across appends and compaction.
    """

    provider: BaseLLMProvider
    history: List[Message]
    tools: List[BaseTool]
    approval: ApprovalStrategy
    output: OutputSink
    max_iterations: int
    temperature: Optional[float] = None
    reasoning_effort: Optional[ReasoningEffort] = None
    max_response_tokens: Optional[int] = None
    engagement_store: Optional[EngagementStore] = None
    knowledge_base: Optional[EngagementKnowledgeBase] = None
    kb_agent_type: Optional[str] = None
    kb_clip_threshold_bytes: Optional[int] = None
    tool_output_max_chars: int = TOOL_OUTPUT_MAX_CHARS
    tool_output_head_chars: int = TOOL_OUTPUT_HEAD_CHARS
    tool_output_tail_chars: int = TOOL_OUTPUT_TAIL_CHARS
    compactor: Optional[ContextCompactor] = None
    token_tracker: Optional[TokenTracker] = None
    interrupt: Optional[InterruptHandle] = None
    # Agents, the TUI and the web Stop control end the turn on an interrupt. The
    # classic CLI's Escape means "stop this tool", so it keeps the default.
    interrupt_ends_turn: bool = False
    # Operator text queued for this run, drained at the top of each iteration.
    inbox: Optional["asyncio.Queue[str]"] = None
    # The main conversation's counterpart of `inbox`. Its entries can be reordered
    # or taken back, and sending one now ends the turn even in the CLI's mode.
    message_queue: Optional[MessageQueue] = None
    # Tools that still run once a stop is requested. `report` writes nothing
    # outside the run and is how a stopped agent hands back what it found, so
    # skipping it would throw away the findings the stop was meant to preserve.
    stop_exempt_tools: FrozenSet[str] = frozenset()
    transient_prompts: List[str] = field(default_factory=list)
    # When the main assistant hands the turn back; None for agents, which end
    # with `report` instead.
    continuation: Optional[Continuation] = None
    # Question a reply that stops without `end_turn`. Compliance runs leave this
    # off: their plan decides what happens next.
    check_completion: bool = False
    # While true, stopping is right: the caller wakes the master with reports.
    awaiting_agents: Optional[Callable[[], bool]] = None
    # Sent once to an agent that stops in prose instead of calling `report`.
    missing_report_prompt: Optional[str] = None
    # The prose that drew that reminder, until the next response arrives.
    unreported_reply: Optional[str] = field(default=None, init=False)
    compaction_warning_shown: bool = False
    compaction_stalled_warning_shown: bool = False
    compaction_failed_warning_shown: bool = False
    terminate_after_tool: Optional[TerminateAfterToolFn] = None
    # `ledger` is the source of truth; `ledger_block` is its serialized string,
    # refreshed each iteration so `_messages_for_provider` never renders a stale
    # copy. The block is transient — never appended to `history` — so it stays
    # outside the compactable range.
    ledger: Optional[FindingsLedger] = None
    ledger_block: Optional[str] = None
    # AgentRunner records one outcome for its whole run; main conversations
    # record one per turn. Neither changes the context-size token tracker.
    record_outcome: bool = True
    outcome: Optional[str] = field(default=None, init=False)
    failure_reason: Optional[FailureReason] = field(default=None, init=False)
    iterations: int = 0
    context_only: bool = False
    completion: TurnCompletion = field(default_factory=TurnCompletion, init=False)

    @property
    def visible_tools(self) -> List[BaseTool]:
        """The registered tools whose schemas this conversation has in view."""
        store = self.engagement_store
        return visible_tools(self.tools, store.loaded_tools if store else ())


class ConversationEngine:
    """Runs the shared tool-execution loop against a `LoopSession`."""

    async def run_loop(self, session: LoopSession) -> Optional[LLMResponse]:
        """Drive the LLM/tool loop until a final response, cap, or interrupt.

        Returns the last `LLMResponse` seen, or `None` if the user interrupted.
        """
        session.output.start_turn()
        iteration = 0
        report_reminder_sent = False
        # A completion check that found more to do, handled as the next response.
        queued: Optional[LLMResponse] = None
        follow_up: List[Message] = []
        completion = session.completion = TurnCompletion()
        last_response: Optional[LLMResponse] = None
        started = time.monotonic()
        outcome = "failed"
        session.failure_reason = None
        session.unreported_reply = None
        session.iterations = 0
        finished = False
        tracker = session.token_tracker
        reported = tracker.snapshot() if tracker else None

        def report_usage(usage: Optional[TokenUsage]) -> None:
            nonlocal reported
            reported = tracker.snapshot() if tracker else None
            session.output.token_usage(usage, reported)

        try:
            while iteration < session.max_iterations:
                if self._stop_requested(session):
                    # A cancel that landed between awaits raises nowhere; this
                    # is the only place it can be noticed.
                    session.output.info("Stopping at the operator's request")
                    break

                iteration += 1
                session.iterations = iteration
                if queued is None:
                    # A queued response was announced when its check started.
                    session.output.iteration_start(iteration)

                self._drain_inbox(session)
                # A queued response was written without seeing the message, so its
                # calls run first.
                if queued is None and self._deliver_queued_messages(session):
                    completion = session.completion
                    follow_up = []
                await self._refresh_ledger_block(session)

                try:
                    if queued is not None:
                        response, queued = queued, None
                    else:
                        response = await self._complete(session, follow_up)
                        follow_up = []
                except InterruptedByUser as e:
                    outcome = "cancelled"
                    self._record_partial(session, e.partial_text)
                    session.output.info(INTERRUPTED_NOTICE)
                    if session.interrupt_ends_turn:
                        # Leave the handle set: the caller reads it to tell a
                        # cancelled run from one that simply finished.
                        break
                    if session.interrupt is not None:
                        session.interrupt.reset_interrupt()
                    return None

                session.unreported_reply = None
                logger.info(describe_response(response))
                tried_to_end = tried_to_end_turn(response)
                response, end_status = split_end_turn(response)
                completion.status = end_status or completion.status
                last_response = response
                self._update_context(session, response.usage)

                if response.tool_calls:
                    should_terminate = await self._handle_tool_calls(session, response)
                    if should_terminate:
                        # A terminating tool (an agent's `report`) has already
                        # produced the run's result. Compacting now risks a
                        # summarizer failure raising out of the loop, losing that
                        # result to the supervisor's `stuck` stub — and there is
                        # no next turn for a reclaimed context to serve anyway.
                        report_usage(response.usage)
                        finished = True
                        break
                    await self._check_compaction(session)
                    report_usage(response.usage)
                    continue

                if response.content.strip():
                    reply = Message(
                        role="assistant",
                        content=response.content,
                        raw_blocks=extract_raw_blocks(response.raw_response),
                        partial=response.output_limit_reached,
                    )
                    at_cap = iteration >= session.max_iterations
                    if (
                        session.missing_report_prompt
                        and not report_reminder_sent
                        and not completion.operator_intervened
                        and not response.output_limit_reached
                        and not at_cap
                    ):
                        report_reminder_sent = True
                        session.unreported_reply = response.content
                        self._append(session, reply)
                        self._append(
                            session,
                            Message(role="user", content=session.missing_report_prompt),
                        )
                        session.output.assistant_text(response.content)
                        await self._check_compaction(session)
                        report_usage(response.usage)
                        continue

                    unmarked = self._stopped_unmarked(session, response)
                    # Recorded before the check, whose cancellation (a closed
                    # browser tab) must not lose a reply already received.
                    self._append(session, reply)
                    check_usage: Optional[TokenUsage] = None
                    if unmarked and not at_cap:
                        iteration += 1
                        session.iterations = iteration
                        session.output.iteration_start(iteration)
                        queued, check_usage = await self._check_completion(session)
                        if queued is not None:
                            iteration -= 1
                            self._append(
                                session,
                                Message(
                                    role="user",
                                    content=COMPLETION_CHECK_PROMPT,
                                    context_only=True,
                                ),
                            )
                            session.output.assistant_text(response.content)
                            report_usage(response.usage)
                            continue

                    store = session.engagement_store
                    if store is not None and (title := self._engagement_title(session)):
                        try:
                            store.update_summary(title)
                        except OSError:
                            session.output.warning(
                                "Could not save the conversation title."
                            )
                    if response.output_limit_reached:
                        self._hold_queued_messages(session)
                        session.output.partial_response(response.content)
                    else:
                        session.output.final(response.content)
                        # Announced work the cap left undone is not a result.
                        finished = not (
                            unmarked
                            and at_cap
                            and looks_like_deferred_execution(response.content)
                        )
                        if not finished:
                            self._hold_queued_messages(session)
                    await self._check_compaction(session)
                    report_usage(response.usage)
                    if check_usage is not None:
                        report_usage(check_usage)
                    session.output.info("")
                elif (
                    tried_to_end
                    and not completion.asked_for_reply
                    and iteration < session.max_iterations
                ):
                    completion.asked_for_reply = True
                    follow_up = [Message(role="user", content=MISSING_REPLY_PROMPT)]
                    report_usage(response.usage)
                    continue
                else:
                    self._hold_queued_messages(session)
                    session.output.warning(
                        OUTPUT_LIMIT_NOTICE
                        if response.output_limit_reached
                        else "The provider returned no answer or tool calls. "
                        "Retry the message or choose another model."
                    )
                    report_usage(response.usage)

                break
            else:
                # Every other exit breaks, so this runs only when the cap ended
                # the loop, not when an answer arrived on its last iteration.
                self._hold_queued_messages(session)
                session.output.warning(
                    f"⚠ Reached maximum iterations ({session.max_iterations}). "
                    "Stopping to prevent infinite loops."
                )

            outcome = "completed" if finished else "stuck"
            if self._stop_requested(session):
                outcome = "cancelled"
            return last_response
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            session.failure_reason = failure_reason(exc)
            raise
        finally:
            session.outcome = outcome
            if session.record_outcome and session.engagement_store is not None:
                session.engagement_store.record_run_outcome(
                    status=outcome,
                    elapsed_seconds=time.monotonic() - started,
                    iterations=session.iterations,
                    failure_reason=session.failure_reason,
                    turn_end=completion.status,
                )
            # A failed request or a late completion discarded by Stop can
            # change the session total without delivering a response above.
            if tracker is not None and tracker.snapshot() != reported:
                report_usage(None)
            session.output.end_turn()

    @staticmethod
    def _stopped_unmarked(session: LoopSession, response: LLMResponse) -> bool:
        """Whether this reply hands the turn back without saying it is finished."""
        state = session.completion
        return (
            session.check_completion
            and session.continuation is Continuation.AUTO
            and state.status is None
            and not response.output_limit_reached
            and not state.operator_intervened
            and not state.checked_since_tools
            and state.checks < MAX_COMPLETION_CHECKS
            and not (session.awaiting_agents is not None and session.awaiting_agents())
            # The next turn starts on it, so the operator decides what comes next.
            and not (session.message_queue and session.message_queue.has_message)
            # Most chat needs no tools; there, only announced work is suspicious.
            and (state.used_tools or looks_like_deferred_execution(response.content))
        )

    async def _check_completion(
        self, session: LoopSession
    ) -> Tuple[Optional[LLMResponse], Optional[TokenUsage]]:
        """Ask whether the last reply ends the turn; return the response if not.

        A check that ends the turn returns only its usage, which no later
        iteration reports. The reply is already in history, so nothing that goes
        wrong here may cost the operator it: a failed or interrupted check just
        ends the turn.
        """
        state = session.completion
        state.checks += 1
        state.checked_since_tools = True
        try:
            response = await self._complete(
                session,
                [Message(role="user", content=COMPLETION_CHECK_PROMPT)],
                stream=False,
            )
        except InterruptedByUser:
            if not session.interrupt_ends_turn and session.interrupt is not None:
                session.interrupt.reset_interrupt()
            return None, None
        except Exception as exc:
            logger.warning(f"Completion check failed ({type(exc).__name__})")
            return None, None
        remaining, status = split_end_turn(response)
        if (
            remaining.output_limit_reached
            or remaining.tool_calls
            or remaining.content.strip()
        ):
            return response, None
        state.status = status
        logger.info(f"Completion check ended the turn: {status or 'no answer'}")
        return None, response.usage

    async def _complete(
        self,
        session: LoopSession,
        follow_up: Sequence[Message] = (),
        *,
        stream: bool = True,
    ) -> LLMResponse:
        """Make one provider completion call, watching for interrupts.

        `follow_up` is sent after the history without being recorded in it.

        When the sink streams, a delta callback is threaded into the provider so
        assistant text renders as it arrives; the chunks are also accumulated so
        an interrupt mid-generation can surface what was already shown as
        `InterruptedByUser.partial_text` instead of losing it.
        """
        if self._stop_requested(session):
            raise InterruptedByUser()
        max_response_tokens = await self._await_stoppable(
            session, self._resolve_max_response_tokens(session)
        )
        if self._stop_requested(session):
            raise InterruptedByUser()
        messages = self._messages_for_provider(session, follow_up)

        streamed_parts: List[str] = []
        on_delta: Optional[Callable[[str], None]] = None
        if stream and session.output.supports_streaming:

            def on_delta(text: str) -> None:
                streamed_parts.append(text)
                session.output.assistant_delta(text)

            session.output.begin_assistant_stream()

        async def complete() -> LLMResponse:
            if self._stop_requested(session):
                raise InterruptedByUser()
            return await self.request_completion(
                session,
                messages=messages,
                temperature=session.temperature,
                max_tokens=max_response_tokens,
                tools=session.visible_tools,
                on_delta=on_delta,
                reasoning_effort=session.reasoning_effort,
            )

        try:
            with session.output.status(
                "[bold cyan]Thinking... [dim](Esc to interrupt)[/dim]"
            ):
                response = await self._await_interruptible(session, complete())
                if response.output_limit_reached and response.tool_calls:
                    # SDKs can decode partial arguments into a valid dictionary.
                    # Neither execute the batch nor replay it on the next turn.
                    response = response.model_copy(
                        update={"tool_calls": None, "raw_response": None}
                    )
                # Completion can beat the polling watcher after Stop is set.
                # Keep any streamed text partial instead of committing this
                # late response as a completed answer or a new tool batch.
                if self._stop_requested(session) and not any(
                    call.tool_name in session.stop_exempt_tools
                    for call in response.tool_calls or []
                ):
                    raise InterruptedByUser()
                return response
        except InterruptedByUser as e:
            if streamed_parts:
                e.partial_text = "".join(streamed_parts)
            raise
        except Exception:
            # A stream that errors or is cut short has already shown its text;
            # keep it partial so it is neither lost nor mistaken for an answer.
            self._record_partial(session, "".join(streamed_parts))
            raise
        finally:
            if on_delta is not None:
                session.output.end_assistant_stream()

    async def request_completion(
        self, session: LoopSession, *, purpose: str = "completion", **kwargs: Any
    ) -> LLMResponse:
        """Count every request, including summaries outside a normal turn."""
        response = None
        try:
            response = await self._measured_complete(session, purpose=purpose, **kwargs)
            return response
        finally:
            if session.token_tracker is not None:
                session.token_tracker.record_call(response.usage if response else None)

    async def _measured_complete(
        self, session: LoopSession, *, purpose: str = "completion", **kwargs: Any
    ) -> LLMResponse:
        """Record each provider request once, even if execution later fails.

        A failed or interrupted request can still incur charges, but without a
        provider response its usage is unknown. Never substitute zero for it.
        """
        if session.engagement_store is None:
            with conversation_scope(None, purpose=purpose):
                return await session.provider.complete(**kwargs)
        started = time.monotonic()
        provider = session.provider
        model = provider.model
        recorded_provider = provider_name(provider)
        response = None
        sent = None
        status = "failed"
        reason = None
        try:
            with conversation_scope(
                session.engagement_store.recorded_id, purpose=purpose
            ) as sent:
                response = await provider.complete(**kwargs)
            status = "completed"
            return response
        except (asyncio.CancelledError, InterruptedByUser):
            status = "cancelled"
            raise
        except Exception as exc:
            reason = failure_reason(exc)
            raise
        finally:
            if session.engagement_store is not None:
                session.engagement_store.record_model_call(
                    provider=recorded_provider,
                    model=model,
                    usage=response.usage if response is not None else None,
                    elapsed_seconds=time.monotonic() - started,
                    status=status,
                    purpose=purpose,
                    reasoning_effort=sent.reasoning_effort if sent else None,
                    failure_reason=reason,
                )

    async def _handle_tool_calls(
        self, session: LoopSession, response: LLMResponse
    ) -> bool:
        """Execute every tool call in a turn, appending results to history.

        Returns True when `session.terminate_after_tool` signals the loop
        should stop after this turn (the typical agent path: stop right
        after `report` is called).
        """
        if response.content and response.content.strip():
            session.output.assistant_text(response.content)

        assert response.tool_calls is not None

        self._append(
            session,
            Message(
                role="assistant",
                content=response.content,
                raw_blocks=extract_raw_blocks(response.raw_response),
            ),
        )

        completion = session.completion
        completion.status = None
        completion.used_tools = True
        completion.checked_since_tools = False
        denied = False
        interrupted = False
        stopped = False
        terminated = False
        should_terminate = False
        free_context = self._free_context(session)
        for tool_call in response.tool_calls:
            if not stopped and self._stop_requested(session):
                # A stop that lands between calls must not start the next one:
                # `run_cancellable` schedules the coroutine anyway, and a tool
                # that finishes without yielding beats the interrupt watcher
                # and lands its side effect regardless.
                stopped = True
                should_terminate = True

            skip_reason = self._skip_reason(
                session, tool_call, denied, interrupted, stopped, terminated
            )
            if skip_reason is not None:
                self._append(
                    session,
                    Message(
                        role="tool", content=skip_reason, call_id=tool_call.call_id
                    ),
                )
                continue

            session.output.tool_start(tool_call.tool_name, tool_call.parameters)

            tool = self._get_tool(session, tool_call.tool_name)
            if not tool:
                registered = any(t.name == tool_call.tool_name for t in session.tools)
                error_msg = (
                    not_loaded_error(tool_call.tool_name)
                    if registered
                    else f"Tool '{tool_call.tool_name}' not found"
                )
                session.output.error(error_msg)
                self._append(
                    session,
                    Message(role="tool", content=error_msg, call_id=tool_call.call_id),
                )
                continue

            # Malformed arguments parse as no arguments, and a tool without
            # required fields would then pass validation and run on defaults.
            if tool_call.argument_error:
                error_msg = (
                    f"Tool '{tool_call.tool_name}' was not run: "
                    f"{tool_call.argument_error}"
                )
                session.output.error(error_msg)
                self._append(
                    session,
                    Message(role="tool", content=error_msg, call_id=tool_call.call_id),
                )
                continue

            context = ToolCallContext(
                context_window=(
                    session.compactor.max_tokens if session.compactor else None
                ),
                free_context=free_context,
                load_file_reads=(
                    session.knowledge_base.list_file_reads
                    if session.knowledge_base
                    else None
                ),
            )
            try:
                approval_result, tool_result = await self.execute_tool_call(
                    tool,
                    tool_call,
                    approval=session.approval,
                    output=session.output,
                    interrupt=session.interrupt,
                    stop_sensitive=(
                        session.interrupt_ends_turn
                        and tool_call.tool_name not in session.stop_exempt_tools
                    ),
                    send_now=self._send_now_event(session),
                    context=context,
                )
                if tool_result is None:
                    if approval_result.denied_by_rule:
                        # Like a failed call, this says nothing about the
                        # operator's view of the rest of the batch, which
                        # still goes through approval call by call.
                        denial_msg = RULE_DENIAL_MESSAGE
                        completion.operator_intervened = True
                    else:
                        denial_msg = "User denied the tool call."
                        if approval_result.user_message:
                            denial_msg += f" User said: {approval_result.user_message}"
                        denied = True
                        completion.operator_intervened = True
                    self._append(
                        session,
                        Message(
                            role="tool", content=denial_msg, call_id=tool_call.call_id
                        ),
                    )
                    continue
            except InterruptedByUser:
                session.output.info(f"Interrupted: {tool_call.tool_name}")
                if session.interrupt_ends_turn:
                    # Leave the handle set so the caller can tell why the loop
                    # ended, and stop after the remaining calls are answered.
                    should_terminate = True
                elif session.interrupt is not None:
                    session.interrupt.reset_interrupt()
                self._append(
                    session,
                    Message(
                        role="tool",
                        content="Tool execution interrupted by user.",
                        call_id=tool_call.call_id,
                    ),
                )
                interrupted = True
                completion.operator_intervened = True
                continue

            if tool_result.success:
                session.output.tool_succeeded(tool_call.tool_name, tool_result)
            else:
                session.output.tool_failed(tool_call.tool_name, tool_result)

            history_result, artifact_id = await self._ingest_and_clip(
                session, tool_call, tool_result
            )
            await self._save_file_reads(session, context.file_reads)
            if free_context is not None:
                free_context -= len(history_result.output.encode("utf-8"))
            self._append(
                session,
                Message(
                    role="tool",
                    content=format_tool_result(
                        tool_call.tool_name,
                        history_result,
                        artifact_ref=(
                            artifact_id
                            if self._connection_recording_enabled(session)
                            and tool_result.success
                            and tool_call.tool_name in CONNECTION_OBSERVATION_TOOLS
                            else None
                        ),
                    ),
                    call_id=tool_call.call_id,
                    artifact_ref=artifact_id,
                ),
            )

            if (
                session.terminate_after_tool is not None
                and session.terminate_after_tool(tool_call, tool_result)
            ):
                should_terminate = True
                terminated = True

        return should_terminate or self._stop_requested(session)

    @staticmethod
    def _free_context(session: LoopSession) -> Optional[int]:
        """Tokens the window has left, going by the usage the provider reported."""
        if session.compactor is None or session.token_tracker is None:
            return None
        used = session.token_tracker.total_tokens
        return max(session.compactor.max_tokens - used, 0)

    async def execute_tool_call(
        self,
        tool: BaseTool,
        tool_call: ToolCall,
        *,
        approval: ApprovalStrategy,
        output: OutputSink,
        interrupt: Optional[InterruptHandle],
        stop_sensitive: bool,
        send_now: Optional[asyncio.Event] = None,
        context: Optional[ToolCallContext] = None,
    ) -> Tuple[ToolApprovalResult, Optional[ToolResult]]:
        """Approve and execute one tool call, returning no result on denial."""
        params = tool_call.parameters

        def check_stop() -> None:
            if stop_sensitive and interrupt and interrupt.interrupt_requested.is_set():
                raise InterruptedByUser()
            if send_now is not None and send_now.is_set():
                raise InterruptedByUser()

        async def approve() -> ToolApprovalResult:
            check_stop()
            return await approval.approve(tool, params)

        async def execute() -> ToolResult:
            # Stop can arrive before the scheduled execution gets its first turn.
            check_stop()
            with (
                authorizing_followups(
                    lambda followup: approval.permits_unprompted(tool, followup)
                ),
                running_tool_call(
                    replace(
                        context or ToolCallContext(),
                        denied_by_rule=approval.denied_by_rule,
                    )
                ),
            ):
                return await tool.execute(params, call_id=tool_call.call_id)

        check_stop()
        output.tool_pending_approval(tool.name, params)
        approved = await run_interruptible(
            approve(), interrupt if stop_sensitive else None, send_now
        )
        check_stop()
        if not approved.approved:
            return approved, None
        with output.status(
            f"[bold yellow]Running {tool.name}... [dim](Esc to interrupt)[/dim]"
        ):
            return approved, await run_interruptible(execute(), interrupt, send_now)

    @staticmethod
    def _skip_reason(
        session: LoopSession,
        tool_call: ToolCall,
        denied: bool,
        interrupted: bool,
        stopped: bool,
        terminated: bool,
    ) -> Optional[str]:
        """Why this call is answered without running it, if it is.

        Every `tool_use` still needs a `tool_result`, so a skipped call is
        answered with the reason rather than dropped.
        """
        if denied:
            return "Skipped due to prior tool denial."
        if interrupted:
            return "Skipped — user interrupted a prior tool."
        if terminated:
            return "Skipped — a prior tool call ended the run."
        if stopped and tool_call.tool_name not in session.stop_exempt_tools:
            return "Skipped — the run was stopped at the operator's request."
        return None

    async def _ingest_and_clip(
        self,
        session: LoopSession,
        tool_call: ToolCall,
        tool_result: ToolResult,
    ) -> Tuple[ToolResult, Optional[int]]:
        """Store raw output, then normalize only the copy entering history.

        Normalization works independently of the KB and its byte threshold.
        Any stored output that normalization changes gets a recall handle, even
        below that threshold. The original result remains available to sinks
        and termination callbacks. Recall itself is exempt: clipping an explicit
        full-artifact expansion would make the omitted middle inaccessible.
        File, search, read URL, skill and ledger graph/profile pages keep their own
        budgets and boundaries.
        """
        if tool_call.tool_name in KB_INGEST_SKIP_TOOLS:
            return tool_result, _recalled_artifact_ref(tool_result)

        artifact_id = await self._ingest_tool_output(session, tool_call, tool_result)
        # Keep the requested page visible; any second preview hides text before
        # next_offset, including when the KB is disabled or ingestion fails.
        if tool_call.tool_name in KB_CLIP_EXEMPT_TOOLS or (
            tool_result.success and _pages_its_output(tool_call)
        ):
            return tool_result, artifact_id

        normalized, meta = normalize_tool_output(
            tool_result.output,
            max_chars=session.tool_output_max_chars,
            head=session.tool_output_head_chars,
            tail=session.tool_output_tail_chars,
        )
        kb_clip = (
            artifact_id is not None
            and session.kb_clip_threshold_bytes is not None
            and history_footprint_bytes(tool_result) > session.kb_clip_threshold_bytes
        )
        # HTTP results may repeat the entire body in parsed metadata. Eliding
        # only output would let that second copy leak straight into history,
        # including when the KB is off or its write failed.
        metadata = tool_result.metadata
        metadata_chars = len(repr(metadata)) if metadata else 0
        oversized = (
            kb_clip
            or len(tool_result.output) + metadata_chars > session.tool_output_max_chars
        )
        if (
            oversized
            and artifact_id is None
            and tool_call.tool_name in AGENT_REPORT_TOOLS
        ):
            # A report is delivered once and nothing else holds its full text.
            return tool_result, None
        if oversized:
            metadata = build_clipped_metadata(metadata, artifact_id)
        elif metadata and (
            artifact_id is not None
            or len(normalized.encode("utf-8"))
            < ContextCompactor.EVICT_TOOL_RESULT_MIN_BYTES
        ):
            # Without a stored artifact, eviction could remove the only copy.
            metadata = deduplicate_history_metadata(
                tool_call.tool_name, metadata, normalized
            )

        error = history_error(tool_result.error, tool_result.output, normalized)
        if artifact_id is not None and (kb_clip or meta.was_clipped):
            normalized = build_clipped_output(
                tool_result.output, artifact_id, normalized_preview=normalized
            )
        if (
            normalized == tool_result.output
            and metadata == tool_result.metadata
            and error == tool_result.error
        ):
            return tool_result, artifact_id
        return (
            tool_result.model_copy(
                update={"output": normalized, "metadata": metadata, "error": error}
            ),
            artifact_id,
        )

    @staticmethod
    def _recording_engagement_id(
        session: LoopSession, knowledge_base: EngagementKnowledgeBase
    ) -> str:
        store = session.engagement_store
        return (store and store.engagement_id) or knowledge_base.root_engagement_id

    async def _save_file_reads(
        self, session: LoopSession, reads: List[FileRead]
    ) -> None:
        """Remember what `read` showed; a failure only leaves files unmarked."""
        if session.knowledge_base is None or not reads:
            return
        try:
            await session.knowledge_base.add_file_reads(
                self._recording_engagement_id(session, session.knowledge_base), reads
            )
        except Exception as e:
            logger.warning(f"Could not record which files were read: {e}")

    async def _ingest_tool_output(
        self,
        session: LoopSession,
        tool_call: ToolCall,
        tool_result: ToolResult,
    ) -> Optional[int]:
        """Index the unmodified body; storage failure must not bypass clipping."""
        if session.knowledge_base is None or not tool_result.output:
            return None

        try:
            return await session.knowledge_base.add_artifact(
                engagement_id=self._recording_engagement_id(
                    session, session.knowledge_base
                ),
                body=tool_result.output,
                kind=artifact_kind_for_tool(tool_call.tool_name),
                source=tool_call.tool_name,
                title=artifact_title(tool_call),
                metadata={
                    "call_id": tool_call.call_id,
                    "success": tool_result.success,
                    "parameters": _summarize_parameters(tool_call.parameters),
                },
                agent_type=session.kb_agent_type,
            )
        except Exception as e:
            # Indexing is a bonus; never fail a tool call over it.
            logger.warning(f"Knowledge base ingestion failed: {e}")
            return None

    async def _await_interruptible(self, session: LoopSession, coro: Any) -> Any:
        """Await a coroutine, honoring the session's interrupt handle if present."""
        return await run_interruptible(
            coro, session.interrupt, self._send_now_event(session)
        )

    async def _await_stoppable(
        self, session: LoopSession, coro: Coroutine[Any, Any, _T]
    ) -> _T:
        """Await work that is cancelled only when the turn ends with it."""
        return await run_interruptible(
            coro,
            session.interrupt if session.interrupt_ends_turn else None,
            self._send_now_event(session),
        )

    @staticmethod
    def _send_now_event(session: LoopSession) -> Optional[asyncio.Event]:
        queue = session.message_queue
        return queue.send_now_requested if queue is not None else None

    async def _resolve_max_response_tokens(self, session: LoopSession) -> Optional[int]:
        """Pick the per-turn output cap: explicit config, else the model's cap."""
        if self._stop_requested(session):
            raise InterruptedByUser()
        if session.max_response_tokens is not None:
            return session.max_response_tokens
        return await session.provider.get_max_output_tokens()

    def _stop_requested(self, session: LoopSession) -> bool:
        """True when this run should end: it was stopped, or a message is sent now."""
        send_now = self._send_now_event(session)
        return (send_now is not None and send_now.is_set()) or (
            session.interrupt_ends_turn
            and session.interrupt is not None
            and session.interrupt.interrupt_requested.is_set()
        )

    def _drain_inbox(self, session: LoopSession) -> None:
        """Take whatever the operator queued since the last iteration.

        The iteration top is the only point where history is provider-valid for
        an insert: every `tool_use` already has its result, so no provider sees
        a user message wedged between a call and its result.
        """
        if session.inbox is None:
            return
        while True:
            try:
                text = session.inbox.get_nowait()
            except asyncio.QueueEmpty:
                return
            self._append(
                session,
                Message(role="user", content=OPERATOR_MESSAGE_PREFIX + text),
            )

    def _deliver_queued_messages(self, session: LoopSession) -> bool:
        """Add the queued messages to the conversation; True if there were any.

        Runs where `_drain_inbox` does, and for the same reason. They share the
        turn's id: a reply that answers more than one message is not a rateable pair.
        """
        queue = session.message_queue
        if queue is None or not queue.has_message:
            return False
        if not session.interrupt_ends_turn and session.interrupt is not None:
            # An interrupt that lost its race with a finishing tool is spent; left
            # set, it would cancel the request that answers these messages.
            session.interrupt.reset_interrupt()
        while (entry := queue.take_message()) is not None:
            session.output.operator_message(entry)
            self._append(session, Message(role="user", content=entry.text))
        # New instructions reset what the turn has shown so far, except the checks
        # it has used up and a refusal, which may be newer than the message.
        session.completion = TurnCompletion(
            checks=session.completion.checks,
            operator_intervened=session.completion.operator_intervened,
        )
        return True

    def _hold_queued_messages(self, session: LoopSession) -> None:
        """Keep queued input out of the next turn after one that did not finish.

        A message being sent now still goes: the operator asked for it by name.
        """
        queue = session.message_queue
        if queue is not None and not queue.send_now_requested.is_set():
            queue.hold()

    async def _refresh_ledger_block(self, session: LoopSession) -> None:
        """Re-serialize the ledger for this iteration (cheap — memoized on revision).

        Runs per iteration, not per call, so a fact recorded earlier in the same
        turn is reflected in the next iteration's injected block.
        """
        if session.ledger is None:
            return
        try:
            session.ledger_block = await session.ledger.serialize() or None
        except Exception as e:
            logger.warning(f"Could not serialize findings ledger: {e}")

    def _messages_for_provider(
        self, session: LoopSession, follow_up: Sequence[Message] = ()
    ) -> List[Message]:
        """Build the message list sent to the provider.

        Placement of the mutable ledger block depends on the provider. Providers
        that cache a stable prompt prefix (`caches_prompt_prefix`: every hosted
        provider except Gemini) get the ledger at the *tail*, after the
        conversation, so it stays out of the cached prefix and only the small
        ledger tail is re-sent uncached each turn. This trades the ledger's
        head-position salience for recency-position salience — a deliberate
        change from the historical "high-priority working state before the
        history" placement, made to keep the cache prefix stable. Ollama and
        Gemini keep the ledger high (just under the base system prompt), where it
        is most salient and where a trailing system block would risk a
        consecutive same-role turn.

        Transient prompts (non-interactive nudge, verbosity) always append at the
        end. Neither the ledger nor transient prompts are written into `history`.
        """
        messages = [*session.history, *follow_up]
        # Keep stable policies in the cacheable system prefix and out of
        # persisted/compactable history.
        instructions = standing_policies(
            session.tools,
            session.continuation,
            ledger_active=session.ledger is not None,
        )
        if instructions:
            if messages and messages[0].role == "system":
                messages[0] = messages[0].model_copy(
                    update={"content": messages[0].content + "\n\n" + instructions}
                )
            else:
                messages.insert(0, Message(role="system", content=instructions))
        tail_ledger = session.provider.caches_prompt_prefix
        if session.ledger_block and not tail_ledger:
            insert_at = 1 if messages and messages[0].role == "system" else 0
            messages.insert(
                insert_at, Message(role="system", content=session.ledger_block)
            )
        if session.transient_prompts:
            messages.extend(
                Message(role="system", content=prompt)
                for prompt in session.transient_prompts
            )
        if session.ledger_block and tail_ledger:
            messages.append(Message(role="system", content=session.ledger_block))
        return messages

    @staticmethod
    def _connection_recording_enabled(session: LoopSession) -> bool:
        return _records_connections(session.tools, session.ledger is not None)

    def _record_partial(self, session: LoopSession, text: str) -> None:
        """Record assistant text the operator already watched stream in."""
        if text.strip():
            self._append(session, Message(role="assistant", content=text, partial=True))

    def _append(self, session: LoopSession, msg: Message) -> None:
        """Append a message to history and (if present) the engagement store."""
        if session.context_only:
            msg.context_only = True
        session.history.append(msg)
        if session.engagement_store is not None:
            session.engagement_store.append_message(msg)

    def _get_tool(self, session: LoopSession, tool_name: str) -> Optional[BaseTool]:
        return next((t for t in session.visible_tools if t.name == tool_name), None)

    def _update_context(
        self, session: LoopSession, usage: Optional[TokenUsage]
    ) -> None:
        """Update context and cache diagnostics for an accepted completion."""
        if session.token_tracker is None:
            return
        if usage is None:
            session.token_tracker.invalidate_context()
            return
        session.token_tracker.update_context(
            usage.prompt_tokens, usage.completion_tokens
        )
        if usage.cache_reported and usage.prompt_tokens:
            model_key = f"{provider_name(session.provider)}/{session.provider.model}"
            dropped = session.token_tracker.record_cache_read(
                model_key, usage.cache_read_tokens
            )
            if dropped:
                session.output.cache_miss(dropped)

    def _engagement_title(self, session: LoopSession) -> str:
        """Pick a first title before compaction can drop the original prompt."""
        store = session.engagement_store
        if store is None or store.summary.strip():
            return ""
        for msg in session.history:
            if title := message_title(msg, limit=80):
                return title
        return ""

    async def _check_compaction(self, session: LoopSession) -> None:
        """Run context compaction if the token threshold is exceeded."""
        if self._stop_requested(session):
            return
        if session.compactor is None:
            return
        if not session.compactor.should_compact():
            self._warn_if_approaching_threshold(session)
            return

        store = session.engagement_store
        snapshot = None
        if store is not None:
            try:
                snapshot = await asyncio.to_thread(store.prepare_rewrite)
            except (OSError, ValueError):
                self._warn_compaction_failed(session, save_failed=True)
                return
            if self._stop_requested(session):
                return

        compaction = session.compactor.compact(
            session.history, summarize_fn=self._make_summarize_fn(session)
        )
        try:
            updated_history = await self._await_stoppable(session, compaction)
        except InterruptedByUser:
            session.output.info("Stopped context compaction at the operator's request")
            return
        except Exception as exc:
            # The turn's answer is already shown and persisted; failing it here
            # would repeat every turn while history never shrinks.
            logger.exception("Context compaction failed")
            detail = describe_provider_failure(exc, quote_provider=False)
            self._warn_compaction_failed(session, detail or type(exc).__name__)
            return
        if self._stop_requested(session):
            return
        if updated_history is None:
            self._warn_compaction_stalled(session)
            return

        if store is not None and snapshot is not None:
            try:
                store.override_engagement_messages(
                    updated_history,
                    title=self._engagement_title(session),
                    snapshot=snapshot,
                )
            except (OSError, TypeError, ValueError):
                self._warn_compaction_failed(session, save_failed=True)
                return
        session.history[:] = updated_history
        session.compaction_warning_shown = False
        session.compaction_stalled_warning_shown = False
        session.compaction_failed_warning_shown = False
        if session.token_tracker is not None:
            # The rewritten history cannot match the cached prefix, so the next
            # call's smaller cache read is expected, not a miss worth reporting.
            session.token_tracker.forget_cache_read()
            session.token_tracker.invalidate_context()
        session.output.info("[context compacted]")

    def _warn_compaction_stalled(self, session: LoopSession) -> None:
        """Surface a compaction that reclaimed nothing while over the threshold.

        Without this the engine asks for compaction, gets nothing back and says
        nothing, every turn — the state that most needs reporting is the one
        that used to be silent. Warned once per stall, reset by the next
        compaction that succeeds.
        """
        if session.compaction_stalled_warning_shown:
            return

        session.compaction_stalled_warning_shown = True
        session.output.warning(
            "Context is over the compaction threshold but nothing could be "
            "compacted — recent messages are filling the window"
        )

    def _warn_compaction_failed(
        self, session: LoopSession, detail: str = "", *, save_failed: bool = False
    ) -> None:
        """Surface a compaction failure once, until a compaction succeeds."""
        if session.compaction_failed_warning_shown:
            return

        session.compaction_failed_warning_shown = True
        if save_failed:
            session.output.warning(
                "Could not save the compacted conversation. History was kept in memory. "
                "Check the transcript and reopen the conversation if it changed."
            )
            return
        session.output.warning(
            f"Context compaction failed ({detail}). "
            "History was kept as is; compaction will be retried after the next "
            "response"
        )

    def _make_summarize_fn(
        self, session: LoopSession
    ) -> Callable[[str], Coroutine[Any, Any, str]]:
        """Build the focused-LLM-call summarizer the compactor invokes."""

        async def summarize(prompt: str) -> str:
            if self._stop_requested(session):
                raise InterruptedByUser()
            reserve = (
                session.compactor.summary_reserve
                if session.compactor is not None
                else None
            )
            with session.output.status("[bold orange]Compacting...[/bold orange]"):
                response = await self.request_completion(
                    session,
                    purpose="compaction",
                    messages=[Message(role="user", content=prompt)],
                    temperature=0.0,
                    max_tokens=reserve,
                    reasoning_effort=SUMMARY_EFFORT,
                )
                if response.output_limit_reached:
                    raise ValueError(summary_limit_message(reserve))
                return response.content

        return summarize

    def _warn_if_approaching_threshold(self, session: LoopSession) -> None:
        """Warn once when context usage approaches the compaction threshold."""
        if session.compactor is None:
            return
        usage_pct = session.compactor.usage_pct()
        if usage_pct >= 0.85 and not session.compaction_warning_shown:
            session.output.warning(
                f"Context at {usage_pct:.0%} capacity " "— compaction will trigger soon"
            )
            session.compaction_warning_shown = True
