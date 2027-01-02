"""
Engagement persistence using JSONL format.

Each engagement is stored as an append-only .jsonl file where:
- Line 1: metadata header (id, created_at, updated_at, mode, model, summary)
- Lines 2+: messages in order (role, content, call_id, timestamp), interleaved
  with `metadata_update` records that later settings changes append. Readers
  fold those records over the header; compaction folds them into a new header
  when it rewrites the file atomically.
"""

import json
import os
import tempfile
import uuid
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Generator, List, Optional, Sequence

from pydantic import BaseModel, ValidationError, field_validator

from kerkov.core.knowledge_base.engagement_kb import (
    EngagementKnowledgeBase,
    delete_kb_for_root,
    kb_path_for,
    resolve_root_engagement_id,
)
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.private_files import prepare_private_data_dir
from kerkov.core.session.autonomy_presets import AutonomyLevel, preset_for
from kerkov.core.training.review import forget_training
from kerkov.models.basic_models import Message, TokenUsage
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.replay import restore_missing_tool_results

logger = get_logger("EngagementStore")

DEFAULT_STORE_DIR = Path.home() / ".kerkov" / "engagements"

METADATA_UPDATE = "metadata_update"
MUTABLE_METADATA_FIELDS = (
    "summary",
    "mode",
    "verbosity",
    "approval_mode",
    "workflow",
    "loaded_tools",
)
# Bump when the cache format or folding rules change, even for unchanged files.
LISTING_CACHE_VERSION = 7
_UNKNOWN_TIMESTAMP = datetime.min.replace(tzinfo=timezone.utc)


def _read_records(path: Path) -> Generator[tuple[int, Any], None, None]:
    """Yield `(line_number, record)` for each parseable line of a transcript.

    A crash mid-append leaves a torn line; it is skipped with a warning so the
    rest of the engagement still loads.
    """
    with open(path, "rb") as stream:
        for number, raw in enumerate(stream, start=1):
            if not raw.strip():
                continue
            try:
                yield number, json.loads(raw)
            except ValueError:
                logger.warning(f"Skipping unreadable line {number} of {path.name}")


def _describe_record_error(exc: Exception) -> str:
    """Name the field and error category, never the rejected value.

    Transcripts hold conversation content, and Pydantic's own message quotes
    the input it rejected.
    """
    if isinstance(exc, ValidationError):
        return ", ".join(
            f"{error['loc'][0] if error['loc'] else 'record'}: {error['type']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
    if isinstance(exc, KeyError):
        return f"{exc.args[0]}: missing"
    if isinstance(exc, json.JSONDecodeError):
        return f"invalid JSON at line {exc.lineno} column {exc.colno}"
    return type(exc).__name__


def _utc_timestamp(value: Any) -> Optional[datetime]:
    """Interpret older timestamps without a zone as UTC, just like new records."""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            return stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _timestamp_key(value: Any) -> datetime:
    """Compare saved instants in UTC, sorting unreadable timestamps last."""
    return _utc_timestamp(value) or _UNKNOWN_TIMESTAMP


def _fold_record(metadata: dict[str, Any], record: dict[str, Any]) -> None:
    """Apply one appended record's settings and timestamp to the header."""
    if record.get("type") == METADATA_UPDATE:
        for field in MUTABLE_METADATA_FIELDS:
            if field in record:
                metadata[field] = record[field]
    timestamp = record.get("timestamp")
    if _timestamp_key(timestamp) > _timestamp_key(metadata.get("updated_at")):
        metadata["updated_at"] = timestamp


def _parse_message(entry: dict[str, Any]) -> Message:
    """Decode a saved message with the same defaults for listing and resume."""
    return Message(
        role=entry["role"],
        content=entry["content"],
        call_id=entry.get("call_id"),
        raw_blocks=_serialize_raw_blocks(entry.get("raw_blocks")),
        summary_level=entry.get("summary_level"),
        artifact_ref=entry.get("artifact_ref"),
        partial=entry.get("partial", False),
        context_only=entry.get("context_only", False),
        timestamp=_text_or_none(entry.get("timestamp")),
        turn_id=_text_or_none(entry.get("turn_id")),
    )


def _scan_transcript(
    path: Path, on_message: Optional[Callable[[Message], None]] = None
) -> dict[str, Any]:
    """Fold the header and pass readable saved messages to the caller in order."""
    with closing(_read_records(path)) as records:
        first = next(records, None)
        if (
            first is None
            or first[0] != 1
            or not isinstance(first[1], dict)
            or first[1].get("type") != "metadata"
        ):
            raise ValueError(f"{path.name} does not start with a metadata header")
        metadata = dict(first[1])
        position = 0
        for _, record in records:
            if not isinstance(record, dict):
                continue
            if record.get("type") == "message" and on_message is not None:
                position += 1
                try:
                    message = _parse_message(record)
                except (KeyError, ValidationError) as exc:
                    logger.warning(
                        f"Skipping malformed message {position} of {path.name}: "
                        f"{_describe_record_error(exc)}"
                    )
                    continue
                on_message(message)
            _fold_record(metadata, record)
    return metadata


def _append_only(path: str, flags: int) -> int:
    """Open for appending without creating a file that lost its header."""
    return os.open(path, flags & ~os.O_CREAT)


def _metadata_settings(metadata: dict[str, Any]) -> tuple[str, str]:
    """Restore split settings from the autonomy preset in older transcripts."""
    if "verbosity" in metadata and "approval_mode" in metadata:
        return metadata["verbosity"], metadata["approval_mode"]
    level = metadata.get("autonomy", AutonomyLevel.STANDARD)
    if isinstance(level, bool) or not isinstance(level, (int, str)):
        raise ValueError("Invalid saved autonomy preset")
    verbosity, approval = preset_for(AutonomyLevel(int(level)))
    return (
        metadata.get("verbosity", verbosity.value),
        metadata.get("approval_mode", approval.value),
    )


def _serialize_raw_blocks(raw_blocks: Optional[Any]) -> Optional[List[Any]]:
    """Serialize provider-specific raw content blocks to JSON-safe dicts.

    Handles Anthropic SDK objects (TextBlock, ToolUseBlock) which are Pydantic
    models with .model_dump(). Plain dicts pass through unchanged. The Anthropic
    API accepts both SDK objects and equivalent dicts, so round-tripping works.
    """
    if raw_blocks is None:
        return None

    if not isinstance(raw_blocks, list):
        logger.warning(f"Ignoring non-list raw_blocks: {type(raw_blocks).__name__}")
        return None

    serialized: List[Any] = []
    for block in raw_blocks:
        if hasattr(block, "model_dump"):
            dumped = block.model_dump()
        elif isinstance(block, dict):
            dumped = block
        else:
            logger.warning(f"Skipping non-serializable raw_block: {type(block)}")
            continue
        # Remove fields the Anthropic API rejects on input (e.g. parsed_output
        # added by the SDK on TextBlock responses).
        dumped.pop("parsed_output", None)
        serialized.append(dumped)
    return serialized if serialized else None


def _ends_mid_line(path: Path) -> bool:
    """Whether an interrupted write left the file's last line unterminated."""
    try:
        with path.open("rb") as handle:
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except OSError:  # missing or empty: seeking before the start fails
        return False


class EngagementMetadata(BaseModel):
    """Metadata header for an engagement file.

    Timestamps (created_at, updated_at) are stored as ISO 8601 UTC strings
    (e.g. "2026-03-23T14:30:00.123456+00:00") for consistent sorting and
    human-readable display. Displayed to users as "YYYY-MM-DD HH:MM:SS" UTC.

    Agent runs reuse this same metadata shape (`kind="agent"`) and link back
    to their parent via `parent_engagement_id` / `parent_call_id`. Existing
    pre-agent files parse cleanly because every link field is optional.
    """

    id: str
    created_at: str  # ISO 8601 UTC
    updated_at: str  # ISO 8601 UTC
    mode: str
    model: str
    verbosity: str
    approval_mode: str
    summary: str = ""
    kind: str = "conversation"  # "conversation" | "agent"
    parent_engagement_id: Optional[str] = None
    parent_call_id: Optional[str] = None  # the SpawnAgentTool call_id
    agent_type: Optional[str] = None  # profile name
    task_instruction: Optional[str] = None  # truncated, for listings
    provider: Optional[str] = None
    routing_tier: Optional[str] = None
    routing_reason: Optional[str] = None
    # The engagement-scoped workflow (e.g. "ctf") whose overlay rides every
    # main turn; None for a plain conversation.
    workflow: Optional[str] = None
    # Specialist tools the conversation loaded, in load order. Names only: a
    # resume shows the ones the running session still registers.
    loaded_tools: List[str] = []

    @field_validator("loaded_tools", mode="before")
    @classmethod
    def _readable_names(cls, value: Any) -> List[str]:
        """Drop what cannot be a tool name; a bad entry must not block a resume."""
        if not isinstance(value, list):
            return []
        return [name for name in value if isinstance(name, str)]


def _parse_metadata(record: Any, store_dir: Path) -> EngagementMetadata:
    if not isinstance(record, dict) or record.get("type") != "metadata":
        raise ValueError("Expected an engagement metadata header")
    verbosity, approval_mode = _metadata_settings(record)
    metadata = EngagementMetadata.model_validate(
        {**record, "verbosity": verbosity, "approval_mode": approval_mode}
    )
    # Older agents recorded the path used to resume their parent.
    metadata.parent_engagement_id = _engagement_tree_id(
        store_dir, metadata.parent_engagement_id
    )
    return metadata


def local_transcript_id(store_dir: Path, engagement_id: str) -> Optional[str]:
    """Identify a store entry by its filename, even when resumed by path."""
    path = store_dir / f"{engagement_id}.jsonl"
    if path.parent != store_dir:
        try:
            if not path.parent.samefile(store_dir):
                return None
        except (OSError, ValueError):
            return None
    return path.stem


def _engagement_tree_id(store_dir: Path, engagement_id: Optional[str]) -> Optional[str]:
    """Link local transcripts by filename and keep external paths distinct."""
    if not engagement_id:
        return engagement_id
    return local_transcript_id(store_dir, engagement_id) or engagement_id


def read_engagement_header(
    path: Path, *, store_dir: Optional[Path] = None
) -> Optional[EngagementMetadata]:
    """Read only the first physical line, even if later records contain invalid UTF-8."""
    try:
        with path.open("rb") as stream:
            return _parse_metadata(
                json.loads(stream.readline()), store_dir or path.parent
            )
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning(
            f"Skipping unreadable header of {path.name}: {_describe_record_error(exc)}"
        )
        return None


class EngagementEntry(BaseModel):
    """A single message entry in the engagement file."""

    type: str = "message"
    role: str
    content: str
    call_id: Optional[str] = None
    raw_blocks: Optional[List[Any]] = None
    # Compaction provenance carried through from `Message`. Without these on the
    # entry the marks are dropped on persist, and a resumed engagement would
    # re-summarize summaries it had already compacted. Optional with None
    # defaults, so pre-existing files load unchanged.
    summary_level: Optional[int] = None
    artifact_ref: Optional[int] = None
    partial: bool = False
    context_only: bool = False
    timestamp: str  # ISO 8601 UTC
    turn_id: Optional[str] = None


class EngagementInfo(BaseModel):
    """Listing data with the original timestamps preserved."""

    id: str
    created_at: str  # ISO 8601 UTC
    updated_at: str  # ISO 8601 UTC
    mode: str
    model: str
    verbosity: str
    approval_mode: str
    summary: str
    message_count: int
    kind: str = "conversation"
    parent_engagement_id: Optional[str] = None
    agent_type: Optional[str] = None
    task_instruction: Optional[str] = None
    provider: Optional[str] = None
    routing_tier: Optional[str] = None
    routing_reason: Optional[str] = None

    @property
    def updated_at_utc(self) -> str:
        """Explicit UTC for clients that interpret unzoned times as local."""
        stamp = _utc_timestamp(self.updated_at)
        return stamp.isoformat() if stamp is not None else ""

    @property
    def updated_label(self) -> str:
        """UTC update time for terminal tables and pickers."""
        return self.updated_at_utc[:19].replace("T", " ") or "Unknown date"


def message_title(message: Message, *, limit: int) -> str:
    """A one-line title candidate from a visible user message."""
    if message.role != "user" or message.context_only:
        return ""
    return " ".join(message.content.split())[:limit].rstrip()


def _text_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _entry_for(message: Message, timestamp: str) -> EngagementEntry:
    """The persisted line for one message."""
    return EngagementEntry(
        role=message.role,
        content=message.content,
        call_id=message.call_id,
        raw_blocks=_serialize_raw_blocks(message.raw_blocks),
        summary_level=message.summary_level,
        artifact_ref=message.artifact_ref,
        partial=message.partial,
        context_only=message.context_only,
        timestamp=timestamp,
        turn_id=message.turn_id,
    )


class Engangement(BaseModel):
    metadata: EngagementMetadata
    messages: List[Message]


def _transcript_revision(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@dataclass(frozen=True)
class RewriteSnapshot:
    """Folded header and file revision from before a summary was requested."""

    engagement_id: str
    revision: tuple[int, int, int, int, int]
    metadata: dict[str, Any]


@dataclass(frozen=True)
class EngagementSnapshot:
    """A parsed conversation and the file revision it came from."""

    engagement_id: str
    revision: tuple[int, int, int, int, int]
    engagement: Engangement
    # Synthetic results added for replay are absent from the saved count.
    message_count: int


class EngagementStore:
    """Manages engagement persistence using JSONL files."""

    def __init__(self, store_dir: Optional[Path] = None):
        self.store_dir = store_dir or DEFAULT_STORE_DIR
        self._ensure_dir()
        self._engagement_id: Optional[str] = None
        self._recorded_id: Optional[str] = None
        self._turn_id: Optional[str] = None
        self._message_count: int = 0
        self._routing_tier: Optional[str] = None
        self._usage_gap: bool = False
        self._workflow: Optional[str] = None
        self._loaded_tools: tuple[str, ...] = ()
        self._summary: str = ""

    @property
    def engagement_id(self) -> Optional[str]:
        return self._engagement_id

    @property
    def recorded_id(self) -> Optional[str]:
        """The id the selected transcript's header records.

        `engagement_id` is whatever the caller resumed with, which can be a
        local path; this one is the same for every way of naming the transcript.
        """
        return self._recorded_id

    @property
    def summary(self) -> str:
        """The selected engagement's saved title, or empty until one is set."""
        return self._summary

    @property
    def workflow(self) -> Optional[str]:
        """The selected engagement's active workflow name, if any."""
        return self._workflow

    @property
    def loaded_tools(self) -> tuple[str, ...]:
        """The tool groups the selected engagement loaded, in load order."""
        return self._loaded_tools

    def detach(self) -> None:
        """Stop appending to the selected conversation without deleting it."""
        self._engagement_id = None
        self._recorded_id = None
        self._turn_id = None
        self._message_count = 0
        self._workflow = None
        self._loaded_tools = ()
        self._summary = ""

    def _ensure_dir(self) -> None:
        prepare_private_data_dir(self.store_dir)

    def _engagement_path(self, engagement_id: str) -> Path:
        return self.store_dir / f"{engagement_id}.jsonl"

    def _create_transcript(self, metadata: EngagementMetadata) -> None:
        """Write a new header without replacing an existing conversation."""
        path = self._engagement_path(metadata.id)
        header = json.dumps({"type": "metadata", **metadata.model_dump()}) + "\n"
        transcript = open(path, "x", encoding="utf-8")
        try:
            with transcript as stream:
                stream.write(header)
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def start_engagement(
        self,
        mode: str,
        model: str,
        verbosity: str,
        approval_mode: str,
        kind: str = "conversation",
        parent_engagement_id: Optional[str] = None,
        parent_call_id: Optional[str] = None,
        agent_type: Optional[str] = None,
        task_instruction: Optional[str] = None,
        provider: Optional[str] = None,
        routing_tier: Optional[str] = None,
        routing_reason: Optional[str] = None,
    ) -> str:
        """Start a new engagement. Returns the engagement ID.

        Pass `kind="agent"` plus the parent/agent fields to record an agent
        sub-run. Conversation engagements leave them at their defaults.
        """
        now_dt = datetime.now(timezone.utc)
        date_str = now_dt.strftime("%Y-%m-%d")
        now = now_dt.isoformat()

        metadata = EngagementMetadata(
            id=f"{date_str}-{uuid.uuid4().hex[:8]}",
            created_at=now,
            updated_at=now,
            mode=mode,
            model=model,
            verbosity=verbosity,
            approval_mode=approval_mode,
            kind=kind,
            parent_engagement_id=_engagement_tree_id(
                self.store_dir, parent_engagement_id
            ),
            parent_call_id=parent_call_id,
            agent_type=agent_type,
            task_instruction=task_instruction,
            provider=provider,
            routing_tier=routing_tier,
            routing_reason=routing_reason,
        )

        try:
            self._create_transcript(metadata)
        except FileExistsError:
            metadata.id = f"{date_str}-{uuid.uuid4().hex[:8]}"
            self._create_transcript(metadata)

        self._engagement_id = metadata.id
        self._recorded_id = metadata.id
        self._message_count = 0
        self._usage_gap = False
        self._turn_id = None
        self._routing_tier = routing_tier
        self._workflow = None
        self._loaded_tools = ()
        self._summary = ""
        self._append_usage_event(
            {"type": "measurement_start", "complete_history": True}
        )

        logger.info(f"Started engagement: {self._engagement_id} (kind={kind})")
        return self._engagement_id

    def _append_usage_event(self, event: dict) -> None:
        """Append measurements outside the compactable transcript.

        A legacy engagement's first measurement explicitly marks earlier usage
        as unknown. Persistence errors must not interrupt the conversation.
        """
        if not self._engagement_id:
            return
        local_id = local_transcript_id(self.store_dir, self._engagement_id)
        if local_id is None:
            self._usage_gap = True
            return
        path = self.store_dir / "usage" / f"{local_id}.jsonl"
        try:
            prepare_private_data_dir(path.parent)
            needs_start = not path.exists() and event["type"] != "measurement_start"
            common = {
                "version": 1,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            if self._turn_id and event["type"] in {"model_call", "run_outcome"}:
                event = {**event, "turn_id": self._turn_id}
            unterminated = _ends_mid_line(path)
            with path.open("a", encoding="utf-8") as handle:
                if unterminated:
                    handle.write("\n")
                if needs_start:
                    handle.write(
                        json.dumps(
                            {
                                **common,
                                "type": "measurement_start",
                                "complete_history": False,
                            }
                        )
                        + "\n"
                    )
                if self._usage_gap:
                    handle.write(
                        json.dumps({**common, "type": "measurement_gap"}) + "\n"
                    )
                handle.write(json.dumps({**common, **event}) + "\n")
            self._usage_gap = False
        except OSError as exc:
            self._usage_gap = True
            logger.warning(f"Could not persist usage for {self._engagement_id}: {exc}")

    def record_model_call(
        self,
        *,
        provider: str,
        model: str,
        usage: Optional[TokenUsage],
        elapsed_seconds: float,
        status: str,
        purpose: str = "completion",
        reasoning_effort: Optional[ReasoningEffort] = None,
        failure_reason: Optional[str] = None,
    ) -> None:
        """Record one provider call, including calls with unavailable usage."""
        self._append_usage_event(
            {
                "type": "model_call",
                "provider": provider,
                "model": model,
                "tier": self._routing_tier,
                "usage": usage.model_dump() if usage is not None else None,
                "elapsed_seconds": elapsed_seconds,
                "status": status,
                "purpose": purpose,
                "reasoning_effort": (
                    reasoning_effort.value if reasoning_effort is not None else None
                ),
                "failure_reason": failure_reason,
            }
        )

    def record_run_outcome(
        self,
        *,
        status: str,
        elapsed_seconds: float,
        iterations: int,
        report_status: Optional[str] = None,
        failure_reason: Optional[str] = None,
        turn_end: Optional[str] = None,
    ) -> None:
        """Record an agent result or one main-conversation turn's outcome."""
        self._append_usage_event(
            {
                "type": "run_outcome",
                "status": status,
                "report_status": report_status,
                "failure_reason": failure_reason,
                "elapsed_seconds": elapsed_seconds,
                "iterations": iterations,
                "turn_end": turn_end,
            }
        )
        self._turn_id = None

    def prepare_rewrite(self) -> Optional[RewriteSnapshot]:
        """Check the selected transcript before spending tokens on a summary."""
        engagement_id = self._engagement_id
        if not engagement_id:
            return None
        path = self._engagement_path(engagement_id)
        revision = _transcript_revision(path)
        count = 0

        def count_message(_: Message) -> None:
            nonlocal count
            count += 1

        metadata = _scan_transcript(path, count_message)
        if (
            _parse_metadata(metadata, self.store_dir).id != self._recorded_id
            or count != self._message_count
        ):
            raise ValueError("The selected conversation has changed.")
        return RewriteSnapshot(engagement_id, revision, metadata)

    def override_engagement_messages(
        self,
        update_messages: List[Message],
        *,
        title: str = "",
        snapshot: Optional[RewriteSnapshot] = None,
    ) -> None:
        """Replace all stored messages in the current engagement with the given list.

        Folds appended settings into a new metadata header and rewrites all
        message lines. Used after context compaction when the in-memory history
        has been collapsed into a summary and should be re-persisted. A failed
        rewrite of a selected transcript must raise so callers keep live history.
        """
        if snapshot is None:
            snapshot = self.prepare_rewrite()
        if snapshot is None:
            return
        if self._engagement_id != snapshot.engagement_id:
            raise ValueError("The selected conversation has changed.")
        path = self._engagement_path(snapshot.engagement_id)
        metadata = dict(snapshot.metadata)
        if title and not metadata.get("summary", "").strip():
            metadata["summary"] = title
        now = datetime.now(timezone.utc).isoformat()
        metadata["updated_at"] = now

        # Surviving messages keep the time they were first saved; only new
        # ones, such as compaction summaries, take the rewrite time.
        new_lines = [json.dumps(metadata)]
        for message in update_messages:
            entry = _entry_for(message, message.timestamp or now)
            new_lines.append(json.dumps(entry.model_dump()))

        # Prepare the entire replacement before touching the saved conversation.
        # A failed compaction write must not truncate the working engagement.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write("\n".join(new_lines) + "\n")
            if _transcript_revision(path) != snapshot.revision:
                raise ValueError("The saved conversation changed during the rewrite.")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        # Only a successful replacement establishes a new message's first save.
        for message in update_messages:
            if not message.timestamp:
                message.timestamp = now
        self._summary = metadata.get("summary", "")
        self._message_count = len(update_messages)
        logger.info(
            f"Overrode engagement {self._engagement_id} with {self._message_count} messages"
        )

    def append_message(self, message: Message) -> None:
        """Append a message to the current engagement file.

        Stamps `message.timestamp` with the save time unless it already has
        one, so a later compaction rewrite can keep it.
        """
        if not self._engagement_id:
            return

        if message.role == "user" and message.turn_id:
            self._turn_id = message.turn_id
        elif self._turn_id and message.role != "system":
            message.turn_id = self._turn_id
        timestamp = message.timestamp or datetime.now(timezone.utc).isoformat()
        try:
            self._append_record(_entry_for(message, timestamp).model_dump())
        except FileNotFoundError:
            logger.warning(f"Engagement file not found: {self._engagement_id}")
            return
        message.timestamp = timestamp
        self._message_count += 1

    def _append_record(self, record: dict[str, Any]) -> None:
        """Append one line to the current transcript without rewriting it.

        A torn line from an earlier failed write has no newline; one is added
        first so the new record does not merge into it.
        """
        assert self._engagement_id is not None
        path = self._engagement_path(self._engagement_id)
        line = (json.dumps(record) + "\n").encode("utf-8")
        with open(path, "a+b", opener=_append_only) as stream:
            if stream.seek(0, os.SEEK_END):
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    line = b"\n" + line
            stream.write(line)

    def _append_metadata_update(self, **fields: Any) -> None:
        """Record changed settings as an appended `metadata_update` line."""
        self._append_record(
            {
                "type": METADATA_UPDATE,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                **fields,
            }
        )

    def _update_metadata(self, **fields: Any) -> bool:
        """Return whether the settings were appended to a selected transcript."""
        if not self._engagement_id:
            return False
        try:
            self._append_metadata_update(**fields)
        except FileNotFoundError:
            logger.warning(f"Engagement file not found: {self._engagement_id}")
            return False
        return True

    def update_summary(self, summary: str) -> None:
        """Update the engagement summary in metadata."""
        if summary and self._update_metadata(summary=summary):
            self._summary = summary

    def update_mode(self, mode: str, *, end_workflow: bool = False) -> None:
        """Record the mode, and with `end_workflow` clear the workflow with it.

        Unlike other settings, a failed write raises, a missing transcript
        included: the caller keeps the old mode live, so a retry still has a
        switch to save. Both fields share one record, so neither changes alone.
        """
        if not self._engagement_id:
            raise ValueError("No engagement is selected.")
        if end_workflow:
            self._append_metadata_update(mode=mode, workflow=None)
            self._workflow = None
        else:
            self._append_metadata_update(mode=mode)

    def update_verbosity(self, verbosity: str) -> bool:
        """Return whether the selected transcript recorded the verbosity."""
        return self._update_metadata(verbosity=verbosity)

    def update_approval_mode(
        self, approval_mode: str, *, verbosity: Optional[str] = None
    ) -> bool:
        """Record an approval preference and any paired verbosity in one line."""
        fields = {"approval_mode": approval_mode}
        if verbosity is not None:
            fields["verbosity"] = verbosity
        return self._update_metadata(**fields)

    def update_workflow(self, workflow: Optional[str]) -> None:
        """Record (or with None, clear) the selected engagement's workflow."""
        if not self._engagement_id:
            raise ValueError("No engagement is selected.")
        self._append_metadata_update(workflow=workflow)
        self._workflow = workflow

    def update_loaded_tools(self, names: Sequence[str]) -> None:
        """Record the conversation's loaded tools; a failed write raises."""
        if not self._engagement_id:
            raise ValueError("No engagement is selected.")
        self._append_metadata_update(loaded_tools=list(names))
        self._loaded_tools = tuple(names)

    def load_engagement(self, engagement_id: str) -> Engangement | None:
        """Load and select a saved engagement."""
        snapshot = self.read_snapshot(engagement_id)
        if snapshot is None:
            return None
        self.select_snapshot(snapshot)
        return snapshot.engagement

    def read_snapshot(self, engagement_id: str) -> Optional[EngagementSnapshot]:
        """Read a transcript without changing the active engagement.

        Unreadable lines, such as a torn tail left by a crash, are skipped
        with a warning; a missing or malformed header raises `ValueError`.
        """
        path = self._engagement_path(engagement_id)
        try:
            revision = _transcript_revision(path)
        except FileNotFoundError:
            logger.warning(f"Engagement file not found: {engagement_id}")
            return None

        messages: List[Message] = []
        try:
            header = _scan_transcript(path, messages.append)
            metadata = _parse_metadata(header, self.store_dir)
        except ValueError as exc:
            logger.warning(
                f"Malformed metadata for {path.name}: {_describe_record_error(exc)}"
            )
            raise ValueError(
                "Engagement metadata is malformed and unable to be loaded."
            ) from None

        return EngagementSnapshot(
            engagement_id=engagement_id,
            revision=revision,
            message_count=len(messages),
            engagement=Engangement(
                metadata=metadata, messages=restore_missing_tool_results(messages)
            ),
        )

    def select_snapshot(self, snapshot: EngagementSnapshot) -> None:
        """Select the validated transcript only if it is still current."""
        path = self._engagement_path(snapshot.engagement_id)
        if _transcript_revision(path) != snapshot.revision:
            raise ValueError("The saved conversation changed while opening.")
        metadata = snapshot.engagement.metadata
        self._engagement_id = snapshot.engagement_id
        self._recorded_id = metadata.id
        self._turn_id = None
        self._routing_tier = metadata.routing_tier
        self._workflow = metadata.workflow
        self._loaded_tools = tuple(metadata.loaded_tools)
        self._summary = metadata.summary
        self._usage_gap = False
        self._message_count = snapshot.message_count
        logger.info(
            f"Loaded engagement {snapshot.engagement_id} with {snapshot.message_count} messages"
        )

    def read_metadata(self, engagement_id: str) -> Optional[EngagementMetadata]:
        """Read one engagement's metadata header without loading its messages.

        Identity and parent links are exact. To include settings changes
        appended after the header, use `read_snapshot`, `load_engagement`
        or `list_engagements`.
        """
        return read_engagement_header(
            self._engagement_path(engagement_id), store_dir=self.store_dir
        )

    def parent_engagement_id_of(self, engagement_id: str) -> Optional[str]:
        """The engagement that spawned this one, or None for a root.

        Used to resolve which knowledge base an engagement belongs to: agents
        share their master's, so the id is walked up to the root of the tree.
        """
        metadata = self.read_metadata(engagement_id)
        return metadata.parent_engagement_id if metadata else None

    def get_latest_engagement_id(self) -> Optional[str]:
        """Get the most recently updated conversation ID.

        Conversations only: agent sub-runs share this directory, so an
        unfiltered lookup hands `--continue` a run it cannot restore.
        """
        engagements = self.list_engagements(limit=1, kind="conversation")
        if not engagements:
            return None
        return engagements[0].id

    def count_by_kind(self, kind: str) -> int:
        """Count all engagement files whose metadata `kind` matches.

        Reads only the first line of each file (the metadata header), so this
        is cheaper than `list_engagements`, which also folds and counts the
        body of any transcript changed since its last listing.
        """
        total = 0
        for path in self.store_dir.glob("*.jsonl"):
            header = read_engagement_header(path)
            if header is not None and header.id == path.stem and header.kind == kind:
                total += 1
        return total

    def _listing_cache_path(self, engagement_id: str) -> Path:
        return self.store_dir / "index" / f"{engagement_id}.json"

    def _listing_info(self, record: dict[str, Any], expected_id: str) -> EngagementInfo:
        """Use the same validation for cached and freshly scanned listings."""
        metadata = record["metadata"]
        if not isinstance(metadata, dict) or metadata.get("id") != expected_id:
            raise ValueError("Listing does not match the transcript")
        count = record["message_count"]
        if type(count) is not int or count < 0:
            raise ValueError("Invalid message count")
        verbosity, approval_mode = _metadata_settings(metadata)
        listing = EngagementInfo.model_validate(
            {
                **metadata,
                "verbosity": verbosity,
                "approval_mode": approval_mode,
                "summary": record["summary"],
                "message_count": count,
            },
            strict=True,
        )
        listing.parent_engagement_id = _engagement_tree_id(
            self.store_dir, listing.parent_engagement_id
        )
        return listing

    def _listing_record(self, path: Path) -> EngagementInfo:
        """Folded metadata, message count and display title for one transcript.

        Use the same revision as resume so restoring a backup with preserved
        timestamps invalidates the old entry. Missing, stale or unreadable
        cache entries only cost a rescan.
        """
        stamp = list(_transcript_revision(path))
        cache = self._listing_cache_path(path.stem)
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            if (
                cached.get("version") == LISTING_CACHE_VERSION
                and cached.get("stamp") == stamp
            ):
                return self._listing_info(cached, path.stem)
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            pass

        count = 0
        fallback_title = ""

        def count_message(message: Message) -> None:
            nonlocal count, fallback_title
            count += 1
            if not fallback_title:
                fallback_title = message_title(message, limit=240)

        metadata = _scan_transcript(path, count_message)
        summary = metadata.get("summary") or ""
        record = {
            "version": LISTING_CACHE_VERSION,
            "stamp": stamp,
            "metadata": metadata,
            "summary": summary if summary.strip() else fallback_title,
            "message_count": count,
        }
        listing = self._listing_info(record, path.stem)
        self._write_listing_cache(cache, record)
        return listing

    @staticmethod
    def _write_listing_cache(cache: Path, record: dict[str, Any]) -> None:
        """Atomically replace one listing cache entry; failures only cost speed."""
        temporary = None
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=cache.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(json.dumps(record))
            os.replace(temporary, cache)
            temporary = None
        except OSError as exc:
            logger.debug(f"Could not cache listing for {cache.stem}: {exc}")
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def list_engagements(
        self,
        limit: Optional[int],
        kind: Optional[str] = None,
        *,
        query: str = "",
        offset: int = 0,
    ) -> List[EngagementInfo]:
        """List saved engagements, most recent first.

        `kind` filters before the limit is applied — without it a directory of
        agent sub-runs can push every conversation out of the result.
        Pass `limit=None` for all matches from the requested offset.
        """
        engagements: List[EngagementInfo] = []
        search = query.strip().casefold()

        for path in self.store_dir.glob("*.jsonl"):
            header = read_engagement_header(path)
            if (
                header is None
                or header.id != path.stem
                or (kind is not None and header.kind != kind)
            ):
                continue
            try:
                listing = self._listing_record(path)
                if (
                    search
                    and search
                    not in " ".join(
                        (listing.id, listing.summary, listing.mode, listing.model)
                    ).casefold()
                ):
                    continue
                engagements.append(listing)
            except (
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                OSError,
                ValidationError,
            ) as e:
                logger.warning(
                    f"Skipping malformed engagement file {path.name}: "
                    f"{_describe_record_error(e)}"
                )
                continue

        engagements.sort(key=lambda s: _timestamp_key(s.updated_at), reverse=True)
        end = None if limit is None else offset + limit
        return engagements[offset:end]

    def delete_engagement(self, engagement_id: str) -> bool:
        """Delete an engagement, the agent sub-runs beneath it and their KB share.

        Knowledge-base cleanup runs first, and its failure (on Windows, an open
        `.kb.sqlite` cannot be unlinked) raises before any transcript is
        removed. Runs then go deepest first and the engagement itself last, each
        one's sidecars before its transcript: a retry finds the subtree through
        its transcripts, so one that still has files must keep its own.
        """
        local_id = local_transcript_id(self.store_dir, engagement_id)
        if local_id is None or not self._engagement_path(local_id).exists():
            return False

        selected = (
            local_transcript_id(self.store_dir, self._engagement_id)
            if self._engagement_id is not None
            else None
        )
        parent_id = self.parent_engagement_id_of(local_id)
        doomed = [*self._descendants_of(local_id), local_id]
        self._delete_knowledge_base(doomed, parent_id)
        for doomed_id in doomed:
            forget_training(self.store_dir, doomed_id)
            (self.store_dir / "usage" / f"{doomed_id}.jsonl").unlink(missing_ok=True)
            self._listing_cache_path(doomed_id).unlink(missing_ok=True)
            self._engagement_path(doomed_id).unlink(missing_ok=True)
            if selected == doomed_id:
                self.detach()

        logger.info(
            f"Deleted engagement: {engagement_id}"
            + (f" and {len(doomed) - 1} agent sub-run(s)" if len(doomed) > 1 else "")
        )
        return True

    def _descendants_of(self, engagement_id: str) -> List[str]:
        """Every agent sub-run below an engagement, deepest first."""
        children: dict[str, List[str]] = {}
        for path in self.store_dir.glob("*.jsonl"):
            header = read_engagement_header(path)
            if header is None or header.id != path.stem:
                continue
            if header.parent_engagement_id is not None:
                children.setdefault(header.parent_engagement_id, []).append(path.stem)
        found: List[str] = []
        frontier = [engagement_id]
        while frontier:
            level = [
                child
                for parent in frontier
                for child in children.get(parent, [])
                if child not in found and child != engagement_id
            ]
            found.extend(level)
            frontier = level
        return list(reversed(found))

    def _delete_knowledge_base(
        self, engagement_ids: List[str], parent_id: Optional[str]
    ) -> None:
        """Drop the deleted engagements' artifacts, raising if that fails.

        `engagement_ids` ends with the engagement being deleted, preceded by
        its sub-runs. A root owns its `.kb.sqlite` outright, so the file goes.
        An agent sub-run only has rows inside its master's file — deleting
        that file would take the master's whole engagement with it, so just
        the subtree's artifacts go. Ledger facts stay: the ledger is the
        tree's working memory, and the master may have enriched or acted on
        what the agents recorded.
        """
        if parent_id is None:
            delete_kb_for_root(self.store_dir, engagement_ids[-1])
            return
        root_id = resolve_root_engagement_id(parent_id, self.parent_engagement_id_of)
        if not kb_path_for(self.store_dir, root_id).exists():
            return
        kb = EngagementKnowledgeBase(root_id, self.store_dir)
        try:
            for engagement_id in engagement_ids:
                kb.delete_engagement_rows(engagement_id)
        finally:
            kb.close()
