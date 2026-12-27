"""Tests for EngagementStore JSONL persistence."""

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, TextIO
from unittest.mock import MagicMock, patch

from kerkov.core.engagement import engagement_store as engagement_store_module
from kerkov.core.engagement.engagement_store import (
    EngagementStore,
    _serialize_raw_blocks,
)
from kerkov.core.knowledge_base.engagement_kb import (
    EngagementKnowledgeBase,
    kb_path_for,
)
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.models.basic_models import Message
from tests import PRODUCTION_STORE_DIR


def _run(coro):
    return asyncio.run(coro)


def _create_message(
    role: str = "user",
    content: str = "hello",
    call_id: str = None,
    raw_blocks=None,
) -> Message:
    return Message(role=role, content=content, call_id=call_id, raw_blocks=raw_blocks)


def _read_jsonl(path: Path):
    """Return parsed JSON objects from a JSONL file."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


class SerializeRawBlocksTest(unittest.TestCase):

    def test_none_returns_none(self):
        assert _serialize_raw_blocks(None) is None

    def test_non_list_returns_none(self):
        assert _serialize_raw_blocks("not a list") is None

    def test_empty_list_returns_none(self):
        assert _serialize_raw_blocks([]) is None

    def test_dict_blocks_pass_through(self):
        blocks = [{"type": "text", "text": "hi"}]
        result = _serialize_raw_blocks(blocks)
        assert result == blocks

    def test_pydantic_model_dump(self):
        mock_block = MagicMock()
        mock_block.model_dump.return_value = {"type": "text", "text": "hi"}
        result = _serialize_raw_blocks([mock_block])
        assert result == [{"type": "text", "text": "hi"}]
        mock_block.model_dump.assert_called_once()

    def test_non_serializable_blocks_skipped(self):
        result = _serialize_raw_blocks([42, "string"])
        assert result is None

    def test_mixed_blocks(self):
        mock_block = MagicMock()
        mock_block.model_dump.return_value = {"type": "tool_use", "id": "1"}
        blocks = [mock_block, {"type": "text", "text": "ok"}, 999]
        result = _serialize_raw_blocks(blocks)
        assert len(result) == 2
        assert result[0] == {"type": "tool_use", "id": "1"}
        assert result[1] == {"type": "text", "text": "ok"}


class EngagementLifecycleTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)
        self.eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_start_engagement_creates_file(self):
        assert self.eid is not None
        assert self.store.engagement_id == self.eid
        assert (self.store_dir / f"{self.eid}.jsonl").exists()

    def test_failed_first_start_leaves_the_store_detached(self) -> None:
        store = EngagementStore(self.store_dir)
        with patch("builtins.open", side_effect=PermissionError("read-only")):
            with self.assertRaises(PermissionError):
                store.start_engagement("purple", "test", "standard", "normal")

        assert store.engagement_id is None
        assert store.recorded_id is None

    def test_failed_header_write_preserves_the_previous_conversation(self) -> None:
        self.store.update_summary("Original")
        self.store.append_message(_create_message(content="first"))
        path = self.store_dir / f"{self.eid}.jsonl"

        @contextmanager
        def fail_on_flush(file: Path, mode: str, *, encoding: str) -> Iterator[TextIO]:
            with open(file, mode, encoding=encoding) as stream:
                yield stream
                raise OSError("disk full")

        with patch.object(engagement_store_module, "open", fail_on_flush):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.store.start_engagement("purple", "test", "standard", "normal")

        assert self.store.engagement_id == self.store.recorded_id == self.eid
        assert self.store.summary == "Original"
        assert self.store._message_count == 1
        assert list(self.store_dir.glob("*.jsonl")) == [path]
        self.store.append_message(_create_message(content="second"))
        assert [m.content for m in self._saved().messages] == ["first", "second"]

    def test_interrupt_during_creation_removes_the_empty_transcript(self) -> None:
        @contextmanager
        def interrupt_on_write(
            file: Path, mode: str, *, encoding: str
        ) -> Iterator[TextIO]:
            with open(file, mode, encoding=encoding) as stream:
                with patch.object(stream, "write", side_effect=KeyboardInterrupt):
                    yield stream

        self.store.detach()
        with patch.object(engagement_store_module, "open", interrupt_on_write):
            with self.assertRaises(KeyboardInterrupt):
                self.store.start_engagement("purple", "test", "standard", "normal")

        assert self.store.engagement_id is None
        assert list(self.store_dir.glob("*.jsonl")) == [
            self.store_dir / f"{self.eid}.jsonl"
        ]

    def test_duplicate_id_never_replaces_a_transcript_or_its_usage(self) -> None:
        self.store.append_message(_create_message(content="original"))
        path = self.store_dir / f"{self.eid}.jsonl"
        usage = self.store_dir / "usage" / path.name
        original = path.read_bytes(), usage.read_bytes()
        repeated = MagicMock(hex=self.eid[-8:])
        fresh = MagicMock(hex="00112233" if repeated.hex != "00112233" else "11223344")
        with patch.object(
            engagement_store_module.uuid, "uuid4", side_effect=[repeated, fresh]
        ):
            new = self.store.start_engagement("purple", "test", "standard", "normal")

        assert (path.read_bytes(), usage.read_bytes()) == original
        assert new != self.eid
        assert self.store.engagement_id == self.store.recorded_id == new
        assert self.store.read_metadata(new).id == new
        assert (self.store_dir / "usage" / f"{new}.jsonl").is_file()

    def test_start_engagement_writes_metadata(self):
        records = _read_jsonl(self.store_dir / f"{self.eid}.jsonl")
        assert len(records) == 1
        meta = records[0]
        assert meta["type"] == "metadata"
        assert meta["id"] == self.eid
        assert meta["mode"] == "audit"
        assert meta["model"] == "claude"
        assert meta["summary"] == ""
        assert "created_at" in meta
        assert "updated_at" in meta

    def test_append_writes_entry(self):
        self.store.append_message(_create_message(role="user", content="hello"))
        records = _read_jsonl(self.store_dir / f"{self.eid}.jsonl")
        assert len(records) == 2
        entry = records[1]
        assert entry["type"] == "message"
        assert entry["role"] == "user"
        assert entry["content"] == "hello"
        assert "timestamp" in entry

    def test_append_without_engagement_is_noop(self):
        store = EngagementStore(store_dir=self.store_dir)
        store.append_message(_create_message())
        assert store._message_count == 0

    def test_append_multiple_preserves_order(self):
        for i in range(5):
            self.store.append_message(_create_message(content=f"msg-{i}"))
        records = _read_jsonl(self.store_dir / f"{self.eid}.jsonl")
        messages = [r for r in records if r["type"] == "message"]
        assert len(messages) == 5
        for i, msg in enumerate(messages):
            assert msg["content"] == f"msg-{i}"

    def _saved(self):
        """Load the engagement through a separate store, as `/resume` would."""
        return EngagementStore(store_dir=self.store_dir).load_engagement(self.eid)

    def test_update_summary(self):
        self.store.update_summary("Discussed nmap scanning")
        assert self._saved().metadata.summary == "Discussed nmap scanning"

    def test_unavailable_transcript_does_not_cache_an_unsaved_title(self) -> None:
        path = self.store_dir / f"{self.eid}.jsonl"
        moved = path.with_suffix(".moved")
        path.rename(moved)
        self.store.update_summary("First question")
        assert self.store.summary == ""
        assert not path.exists()

        moved.rename(path)
        self.store.update_summary("First question")
        assert self.store.summary == self._saved().metadata.summary == "First question"
        path.rename(moved)
        self.store.update_summary("Unwritten")
        assert self.store.summary == "First question"

    def test_detached_store_has_no_title(self) -> None:
        self.store.detach()
        self.store.update_summary("Unwritten")
        assert self.store.summary == ""
        assert self._saved().metadata.summary == ""

    def test_update_summary_preserves_messages(self):
        self.store.append_message(_create_message(content="hi"))
        self.store.update_summary("Test summary")
        saved = self._saved()
        assert saved.metadata.summary == "Test summary"
        assert [m.content for m in saved.messages] == ["hi"]

    def test_appends_and_updates_never_rewrite_earlier_lines(self):
        path = self.store_dir / f"{self.eid}.jsonl"
        self.store.append_message(_create_message(content="hi"))
        written = path.read_bytes()
        self.store.update_summary("Test summary")
        self.store.update_approval_mode("strict")
        self.store.append_message(_create_message(content="again"))
        assert path.read_bytes().startswith(written)
        records = _read_jsonl(path)
        assert [r["type"] for r in records] == [
            "metadata",
            "message",
            "metadata_update",
            "metadata_update",
            "message",
        ]
        assert records[0]["summary"] == ""
        assert records[2]["summary"] == "Test summary"
        assert records[3]["approval_mode"] == "strict"

    def test_update_workflow_persists_and_clears(self):
        self.store.append_message(_create_message(content="hi"))
        self.store.update_workflow("ctf")
        assert self._saved().metadata.workflow == "ctf"
        assert [m.content for m in self._saved().messages] == ["hi"]
        assert self.store.workflow == "ctf"
        self.store.update_workflow(None)
        assert self._saved().metadata.workflow is None
        assert self.store.workflow is None

    def test_update_workflow_needs_the_transcript(self):
        (self.store_dir / f"{self.eid}.jsonl").unlink()
        with self.assertRaises(FileNotFoundError):
            self.store.update_workflow("ctf")
        assert not (self.store_dir / f"{self.eid}.jsonl").exists()

    def test_update_mode_needs_the_transcript(self):
        (self.store_dir / f"{self.eid}.jsonl").unlink()
        with self.assertRaises(FileNotFoundError):
            self.store.update_mode("Blue")
        assert not (self.store_dir / f"{self.eid}.jsonl").exists()

    def test_update_mode_needs_a_selected_engagement(self):
        self.store.detach()
        with self.assertRaises(ValueError):
            self.store.update_mode("Blue")

    def test_append_does_not_recreate_a_deleted_transcript(self):
        (self.store_dir / f"{self.eid}.jsonl").unlink()
        self.store.append_message(_create_message(content="hi"))
        self.store.update_summary("lost")
        assert not (self.store_dir / f"{self.eid}.jsonl").exists()

    def test_workflow_follows_the_selected_engagement(self):
        self.store.update_workflow("ctf")
        reader = EngagementStore(store_dir=self.store_dir)
        engagement = reader.load_engagement(self.eid)
        assert engagement.metadata.workflow == "ctf"
        assert reader.workflow == "ctf"
        reader.detach()
        assert reader.workflow is None
        self.store.start_engagement(
            mode="red", model="claude", verbosity="standard", approval_mode="normal"
        )
        assert self.store.workflow is None

    def test_engagements_saved_before_workflows_load_without_one(self):
        path = self.store_dir / f"{self.eid}.jsonl"
        meta = _read_jsonl(path)[0]
        del meta["workflow"]
        path.write_text(json.dumps(meta) + "\n", encoding="utf-8")
        reader = EngagementStore(store_dir=self.store_dir)
        assert reader.load_engagement(self.eid).metadata.workflow is None
        assert reader.workflow is None

    def test_update_workflow_needs_a_selected_engagement(self):
        self.store.detach()
        with self.assertRaises(ValueError):
            self.store.update_workflow("ctf")

    def test_update_verbosity(self):
        self.store.update_verbosity("silent")
        assert self._saved().metadata.verbosity == "silent"

    def test_update_approval_mode(self):
        self.store.update_approval_mode("permissive")
        assert self._saved().metadata.approval_mode == "permissive"

    def test_update_verbosity_preserves_messages(self):
        self.store.append_message(_create_message(content="hi"))
        self.store.update_verbosity("aggressive")
        saved = self._saved()
        assert saved.metadata.verbosity == "aggressive"
        assert [m.content for m in saved.messages] == ["hi"]

    def test_later_updates_win_in_load_and_listing(self):
        self.store.update_approval_mode("strict")
        self.store.update_approval_mode("permissive")
        self.store.update_summary("Second title")
        assert self._saved().metadata.approval_mode == "permissive"
        [info] = self.store.list_engagements(limit=5)
        assert info.approval_mode == "permissive"
        assert info.summary == "Second title"
        assert info.message_count == 0

    def test_start_engagement_writes_axes(self):
        records = _read_jsonl(self.store_dir / f"{self.eid}.jsonl")
        assert records[0]["verbosity"] == "standard"
        assert records[0]["approval_mode"] == "normal"


class LoadEngagementTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)

    def tearDown(self):
        self._tmp.cleanup()

    def test_load_returns_messages_and_metadata(self):
        eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.store.append_message(_create_message(role="user", content="hello"))
        self.store.append_message(_create_message(role="assistant", content="hi back"))

        store2 = EngagementStore(store_dir=self.store_dir)
        engagement = store2.load_engagement(eid)

        assert engagement is not None
        assert len(engagement.messages) == 2
        assert engagement.messages[0].role == "user"
        assert engagement.messages[0].content == "hello"
        assert engagement.messages[1].role == "assistant"
        assert engagement.messages[1].content == "hi back"
        assert engagement.metadata.mode.lower() == "audit"
        assert engagement.metadata.verbosity == "standard"
        assert engagement.metadata.approval_mode == "normal"

    def test_load_axes_after_update(self):
        eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="guided", approval_mode="strict"
        )
        self.store.update_verbosity("aggressive")
        self.store.update_approval_mode("permissive")

        store2 = EngagementStore(store_dir=self.store_dir)
        engagement = store2.load_engagement(eid)
        assert engagement.metadata.verbosity == "aggressive"
        assert engagement.metadata.approval_mode == "permissive"

    def test_load_sets_internal_state(self):
        eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.store.append_message(_create_message())

        store2 = EngagementStore(store_dir=self.store_dir)
        store2.load_engagement(eid)
        assert store2.engagement_id == eid
        assert store2._message_count == 1

    def test_load_nonexistent_returns_none(self):
        assert self.store.load_engagement("nonexistent") is None

    def test_load_preserves_call_id_and_raw_blocks(self):
        eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.store.append_message(
            _create_message(
                role="tool",
                content="ok",
                call_id="call_abc",
                raw_blocks=[{"type": "text", "text": "ok"}],
            )
        )

        store2 = EngagementStore(store_dir=self.store_dir)
        engagement = store2.load_engagement(eid)
        assert engagement.messages[0].call_id == "call_abc"
        assert engagement.messages[0].raw_blocks == [{"type": "text", "text": "ok"}]


class TornTranscriptTest(unittest.TestCase):
    """A crash mid-append must cost at most the line being written."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)
        self.eid = self.store.start_engagement(
            mode="red", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.store.append_message(_create_message(role="user", content="hello"))
        self.store.append_message(_create_message(role="assistant", content="hi"))
        self.path = self.store_dir / f"{self.eid}.jsonl"
        with open(self.path, "ab") as stream:
            stream.write(b'{"type": "message", "role": "user", "content": "tor')

    def tearDown(self):
        self._tmp.cleanup()

    def test_torn_tail_line_is_skipped_on_load(self):
        with self.assertLogs("EngagementStore", level="WARNING") as logs:
            engagement = EngagementStore(store_dir=self.store_dir).load_engagement(
                self.eid
            )
        assert [m.content for m in engagement.messages] == ["hello", "hi"]
        assert any("line 4" in line for line in logs.output)

    def test_torn_tail_line_is_not_counted_in_the_listing(self):
        [info] = self.store.list_engagements(limit=5)
        assert info.id == self.eid
        assert info.message_count == 2

    def test_incomplete_utf8_in_body_keeps_newest_conversation_discoverable(self):
        newer = self.store.start_engagement(
            mode="purple", model="m", verbosity="standard", approval_mode="normal"
        )
        self.store.append_message(_create_message(content="hello"))
        path = self.store_dir / f"{newer}.jsonl"
        with path.open("ab") as stream:
            stream.write(b'{"type":"message","content":"\xe2\x82\n')
        self.store.append_message(_create_message(role="assistant", content="hi"))
        self.store.update_summary("Recovered")
        saved = path.read_bytes()

        assert self.store.get_latest_engagement_id() == newer
        assert self.store.count_by_kind("conversation") == 2
        assert self.store.read_metadata(newer).summary == ""
        newest, older = self.store.list_engagements(limit=5)
        assert (newest.id, older.id) == (newer, self.eid)
        assert newest.message_count == 2
        assert newest.summary == "Recovered"
        assert path.read_bytes() == saved

    def test_bad_first_line_is_never_replaced_with_a_later_header(self):
        header = self.path.read_bytes().splitlines()[0]
        for bad in (b"[]", b"\xff", b"", b'{"type":"message"}', b'{"type":"metadata"}'):
            with self.subTest(bad=bad):
                self.path.write_bytes(bad + b"\n" + header + b"\n")
                assert self.store.read_metadata(self.eid) is None
                assert self.store.count_by_kind("conversation") == 0
                assert self.store.list_engagements(limit=5) == []
                with self.assertRaises(ValueError):
                    self.store.load_engagement(self.eid)

    def test_next_append_starts_on_a_fresh_line(self):
        self.store.append_message(_create_message(role="user", content="after"))
        self.store.update_summary("Still readable")
        engagement = EngagementStore(store_dir=self.store_dir).load_engagement(self.eid)
        assert [m.content for m in engagement.messages] == ["hello", "hi", "after"]
        assert engagement.metadata.summary == "Still readable"

    def test_compaction_drops_the_torn_line(self):
        self.store.override_engagement_messages(
            [_create_message(role="user", content="compacted")]
        )
        records = _read_jsonl(self.path)
        assert [r.get("content") for r in records[1:]] == ["compacted"]

    def test_torn_header_still_fails_loudly(self):
        self.path.write_bytes(b'{"type": "metadata", "id": "x')
        with self.assertRaises(ValueError):
            EngagementStore(store_dir=self.store_dir).load_engagement(self.eid)
        assert self.store.list_engagements(limit=5) == []


class MalformedRecordLoggingTest(unittest.TestCase):
    """Rejected transcript values are conversation content, so logs omit them."""

    SECRET = "hunter2-from-transcript"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)
        self.eid = self.store.start_engagement(
            mode="red", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.path = self.store_dir / f"{self.eid}.jsonl"

    def tearDown(self):
        self._tmp.cleanup()

    def _rewrite_header(self, **fields):
        header = {**_read_jsonl(self.path)[0], **fields}
        self.path.write_text(json.dumps(header) + "\n", encoding="utf-8")

    def test_malformed_message_logs_position_field_and_category(self):
        self.store.append_message(_create_message(role="user", content="kept"))
        with open(self.path, "a", encoding="utf-8") as stream:
            for record in (
                {"role": "user", "content": {"password": self.SECRET}},
                {"content": self.SECRET},
            ):
                stream.write(json.dumps({"type": "message", **record}) + "\n")

        with self.assertLogs("EngagementStore", level="WARNING") as logs:
            engagement = self.store.load_engagement(self.eid)

        assert [m.content for m in engagement.messages] == ["kept"]
        output = "\n".join(logs.output)
        assert f"message 2 of {self.path.name}: content: " in output
        assert f"message 3 of {self.path.name}: role: missing" in output
        assert self.SECRET not in output

    def test_invalid_optional_blocks_do_not_hide_text_or_other_messages(self) -> None:
        self.store.append_message(_create_message(content="first"))
        text = {"type": "text", "text": "kept"}
        with self.path.open("a", encoding="utf-8") as stream:
            for blocks in (
                True,
                42,
                {"text": self.SECRET},
                [self.SECRET, None, {**text, "parsed_output": {}}],
            ):
                record = {
                    "type": "message",
                    "role": "assistant",
                    "content": "kept",
                    "raw_blocks": blocks,
                }
                stream.write(json.dumps(record) + "\n")
        self.store.append_message(_create_message(content="last"))
        original = self.path.read_bytes()

        with self.assertLogs("EngagementStore", level="WARNING") as logs:
            engagement = self.store.load_engagement(self.eid)

        assert engagement is not None
        assert [m.content for m in engagement.messages] == [
            "first",
            "kept",
            "kept",
            "kept",
            "kept",
            "last",
        ]
        assert [m.raw_blocks for m in engagement.messages[1:-1]] == [
            None,
            None,
            None,
            [text],
        ]
        assert self.path.read_bytes() == original
        assert self.SECRET not in "\n".join(logs.output)

    def test_malformed_header_value_is_not_logged_on_load(self):
        self._rewrite_header(task_instruction={"note": self.SECRET})
        with self.assertLogs("EngagementStore", level="WARNING") as logs:
            with self.assertRaises(ValueError):
                self.store.load_engagement(self.eid)
        output = "\n".join(logs.output)
        assert "task_instruction: " in output
        assert self.SECRET not in output

    def test_malformed_header_value_is_not_logged_by_the_listing(self):
        self._rewrite_header(task_instruction={"note": self.SECRET})
        with self.assertLogs("EngagementStore", level="WARNING") as logs:
            assert self.store.list_engagements(limit=5) == []
        output = "\n".join(logs.output)
        assert "task_instruction: " in output
        assert self.SECRET not in output


class LegacyTranscriptTest(unittest.TestCase):
    """Transcripts written before append-only metadata keep loading unchanged."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.eid = "2026-01-02-abcdef12"
        header = {
            "type": "metadata",
            "id": self.eid,
            "created_at": "2026-01-02T10:00:00+00:00",
            "updated_at": "2026-01-02T11:00:00+00:00",
            "mode": "purple",
            "model": "claude",
            "verbosity": "guided",
            "approval_mode": "strict",
            "summary": "Old title",
            "workflow": "ctf",
        }
        message = {
            "type": "message",
            "role": "user",
            "content": "legacy hello",
            "call_id": None,
            "raw_blocks": None,
            "timestamp": "2026-01-02T10:30:00+00:00",
        }
        self.path = self.store_dir / f"{self.eid}.jsonl"
        # Older Windows builds appended in text mode, so lines end in CRLF.
        self.path.write_bytes(
            (json.dumps(header) + "\r\n" + json.dumps(message) + "\r\n").encode()
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_old_format_file_loads_and_lists(self):
        store = EngagementStore(store_dir=self.store_dir)
        engagement = store.load_engagement(self.eid)
        assert engagement.metadata.summary == "Old title"
        assert engagement.metadata.approval_mode == "strict"
        assert engagement.metadata.updated_at == "2026-01-02T11:00:00+00:00"
        assert store.workflow == "ctf"
        assert [m.content for m in engagement.messages] == ["legacy hello"]
        [info] = store.list_engagements(limit=5)
        assert (info.summary, info.message_count) == ("Old title", 1)
        assert info.updated_at == "2026-01-02T11:00:00+00:00"

    def test_latest_valid_instant_wins_without_discarding_message_text(self) -> None:
        header, message = _read_jsonl(self.path)
        header["updated_at"] = "2026-01-02T11:00:00Z"
        newest = "2026-01-02T11:00:00.100+00:00"
        records = [
            header,
            {**message, "timestamp": newest},
            {**message, "timestamp": "not-a-date", "content": "still readable"},
        ]
        self.path.write_text(
            "".join(json.dumps(row) + "\n" for row in records), encoding="utf-8"
        )
        original = self.path.read_bytes()
        store = EngagementStore(store_dir=self.store_dir)
        snapshot = store.read_snapshot(self.eid)
        assert snapshot is not None
        assert snapshot.engagement.metadata.updated_at == newest
        assert snapshot.engagement.messages[-1].content == "still readable"
        [info] = store.list_engagements(limit=1)
        assert info.updated_at == newest
        assert info.message_count == 2
        assert self.path.read_bytes() == original

    def test_resumed_old_file_takes_appends_without_a_rewrite(self):
        original = self.path.read_bytes()
        store = EngagementStore(store_dir=self.store_dir)
        store.load_engagement(self.eid)
        store.append_message(_create_message(role="assistant", content="new"))
        store.update_approval_mode("normal")
        assert self.path.read_bytes().startswith(original)
        engagement = EngagementStore(store_dir=self.store_dir).load_engagement(self.eid)
        assert [m.content for m in engagement.messages] == ["legacy hello", "new"]
        assert engagement.metadata.approval_mode == "normal"
        assert engagement.metadata.updated_at > "2026-01-02T11:00:00+00:00"


class CompactionProvenanceTest(unittest.TestCase):
    """The marks must survive a round trip, or /resume re-summarizes summaries."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)
        self.eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _marked_history(self):
        return [
            Message(role="assistant", content="[CONTEXT SUMMARY]", summary_level=1),
            Message(role="tool", content="out", call_id="c1", artifact_ref=17),
            Message(role="user", content="plain"),
        ]

    def _reload(self):
        return EngagementStore(store_dir=self.store_dir).load_engagement(self.eid)

    def test_append_round_trips_both_fields(self):
        for message in self._marked_history():
            self.store.append_message(message)

        messages = self._reload().messages
        assert messages[0].summary_level == 1
        assert messages[1].artifact_ref == 17
        assert messages[2].summary_level is None
        assert messages[2].artifact_ref is None

    def test_override_round_trips_both_fields(self):
        self.store.append_message(_create_message(content="old"))

        self.store.override_engagement_messages(self._marked_history())

        messages = self._reload().messages
        assert messages[0].summary_level == 1
        assert messages[1].artifact_ref == 17

    def test_legacy_entry_without_the_fields_loads_as_none(self):
        path = self.store_dir / f"{self.eid}.jsonl"
        legacy = {
            "type": "message",
            "role": "assistant",
            "content": "written before compaction provenance existed",
            "timestamp": "2026-01-01T00:00:00+00:00",
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(legacy) + "\n")

        message = self._reload().messages[0]
        assert message.summary_level is None
        assert message.artifact_ref is None
        assert message.context_only is False

    def test_resume_closes_an_interrupted_batch_without_rewriting_evidence(self):
        self.store.append_message(
            Message(
                role="assistant",
                content="",
                raw_blocks=[
                    {
                        "type": "function_call",
                        "call_id": "done",
                        "name": "read",
                        "arguments": "{}",
                    },
                    {
                        "type": "function_call",
                        "call_id": "missing",
                        "name": "ansible",
                        "arguments": "{}",
                    },
                ],
                context_only=True,
            )
        )
        self.store.append_message(
            Message(
                role="tool",
                content="actual evidence",
                call_id="done",
                context_only=True,
            )
        )
        self.store.append_message(Message(role="user", content="How did it go?"))
        path = self.store_dir / f"{self.eid}.jsonl"
        original = path.read_bytes()
        messages = self._reload().messages
        assert [message.call_id for message in messages] == [
            None,
            "done",
            "missing",
            None,
        ]
        unknown = messages[2]
        assert unknown.context_only
        assert "Execution outcome is unknown" in unknown.content
        assert "Do not automatically repeat" in unknown.content
        assert messages[1].content == "actual evidence"
        assert path.read_bytes() == original
        self.store.override_engagement_messages(messages)
        assert len(self._reload().messages) == 4

    def test_resume_closes_a_trailing_interrupted_call(self):
        self.store.append_message(
            Message(
                role="assistant",
                content="",
                raw_blocks=[
                    {"type": "tool_use", "id": "call", "name": "ansible", "input": {}},
                ],
            )
        )
        messages = self._reload().messages
        assert len(messages) == 2
        assert messages[-1].call_id == "call"
        assert "may have made changes" in messages[-1].content

    def test_context_only_survives_append_and_history_rewrite(self):
        self.store.append_message(
            Message(role="assistant", content="workflow evidence", context_only=True)
        )
        self.store.append_message(Message(role="user", content="ordinary chat"))
        for _ in range(2):
            messages = self._reload().messages
            assert [message.context_only for message in messages] == [True, False]
            self.store.override_engagement_messages(messages)

    def test_partial_flag_round_trips(self):
        self.store.append_message(
            Message(role="assistant", content="cut off here", partial=True)
        )
        self.store.append_message(Message(role="user", content="whole"))

        messages = self._reload().messages
        assert messages[0].partial is True
        assert messages[1].partial is False


class ListEngagementsTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)

    def tearDown(self):
        self._tmp.cleanup()

    def test_list_empty(self):
        assert self.store.list_engagements(limit=10) == []

    def test_untitled_listing_skips_hidden_workflow_prompts(self):
        self.store.start_engagement(
            mode="purple", model="m", verbosity="standard", approval_mode="normal"
        )
        self.store.append_message(
            Message(role="user", content="Compliance plan", context_only=True)
        )
        self.store.append_message(_create_message(content="Visible question"))

        (info,) = self.store.list_engagements(limit=10)

        assert info.summary == "Visible question"

    def test_summary_follows_the_selected_engagement(self):
        first = self.store.start_engagement(
            mode="purple", model="m", verbosity="standard", approval_mode="normal"
        )
        assert self.store.summary == ""
        self.store.update_summary("First title")
        assert self.store.summary == "First title"

        self.store.start_engagement(
            mode="purple", model="m", verbosity="standard", approval_mode="normal"
        )
        assert self.store.summary == ""
        self.store.load_engagement(first)
        assert self.store.summary == "First title"
        self.store.detach()
        assert self.store.summary == ""

    def test_legacy_settings_match_in_listing_and_load_without_rewriting(self):
        for autonomy, expected in (
            (None, ("normal", "normal")),
            (1, ("detailed", "strict")),
            (2, ("normal", "normal")),
            (3, ("quiet", "permissive")),
            (4, ("quiet", "yolo")),
            ("2", ("normal", "normal")),
        ):
            with self.subTest(autonomy=autonomy):
                eid = self.store.start_engagement(
                    mode="audit",
                    model="old-model",
                    verbosity="standard",
                    approval_mode="normal",
                )
                self.store.append_message(_create_message())
                path = self.store_dir / f"{eid}.jsonl"
                lines = _read_jsonl(path)
                del lines[0]["verbosity"], lines[0]["approval_mode"]
                if autonomy is not None:
                    lines[0]["autonomy"] = autonomy
                original = "\n".join(json.dumps(line) for line in lines) + "\n"
                path.write_text(original, encoding="utf-8")

                info = next(s for s in self.store.list_engagements(100) if s.id == eid)
                loaded = self.store.load_engagement(eid)
                assert loaded is not None
                for record in (info, loaded.metadata):
                    assert (record.verbosity, record.approval_mode) == expected
                assert loaded.messages[0].content == "hello"
                assert path.read_text(encoding="utf-8") == original

    def test_explicit_settings_override_legacy_preset(self):
        eid = self.store.start_engagement(
            mode="audit",
            model="old-model",
            verbosity="guided",
            approval_mode="strict",
        )
        path = self.store_dir / f"{eid}.jsonl"
        metadata = _read_jsonl(path)[0]
        metadata["autonomy"] = 4
        for missing, expected in (
            (None, ("guided", "strict")),
            ("verbosity", ("quiet", "strict")),
            ("approval_mode", ("guided", "yolo")),
        ):
            with self.subTest(missing=missing):
                candidate = dict(metadata)
                if missing:
                    del candidate[missing]
                path.write_text(json.dumps(candidate) + "\n", encoding="utf-8")
                info = self.store.list_engagements(10)[0]
                loaded = self.store.load_engagement(eid)
                assert loaded is not None
                for record in (info, loaded.metadata):
                    assert (record.verbosity, record.approval_mode) == expected

    def test_invalid_legacy_autonomy_is_not_replaced_with_defaults(self):
        eid = self.store.start_engagement(
            mode="audit",
            model="old-model",
            verbosity="standard",
            approval_mode="normal",
        )
        path = self.store_dir / f"{eid}.jsonl"
        metadata = _read_jsonl(path)[0]
        del metadata["verbosity"], metadata["approval_mode"]
        for invalid in (0, 5, True, 2.5, None, "invalid"):
            with self.subTest(invalid=invalid):
                metadata["autonomy"] = invalid
                path.write_text(json.dumps(metadata) + "\n", encoding="utf-8")
                assert self.store.list_engagements(10) == []
                with self.assertRaisesRegex(ValueError, "metadata is malformed"):
                    self.store.load_engagement(eid)

    def test_list_returns_info(self):
        eid = self.store.start_engagement(
            mode="ctf", model="gemini", verbosity="guided", approval_mode="strict"
        )
        self.store.append_message(_create_message())
        self.store.update_summary("CTF challenge")

        engagements = self.store.list_engagements(limit=10)
        assert len(engagements) == 1
        info = engagements[0]
        assert info.id == eid
        assert info.mode == "ctf"
        assert info.model == "gemini"
        assert info.summary == "CTF challenge"
        assert info.message_count == 1

    def test_list_sorted_most_recent_first(self):
        eid1 = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.store.append_message(_create_message(content="first"))

        eid2 = self.store.start_engagement(
            mode="defense",
            model="claude",
            verbosity="aggressive",
            approval_mode="permissive",
        )
        self.store.append_message(_create_message(content="second"))

        engagements = self.store.list_engagements(limit=10)
        assert engagements[0].id == eid2
        assert engagements[1].id == eid1

    def test_list_respects_limit(self):
        for _ in range(5):
            self.store.start_engagement(
                mode="audit",
                model="claude",
                verbosity="standard",
                approval_mode="normal",
            )

        engagements = self.store.list_engagements(limit=3)
        assert len(engagements) == 3

    def test_no_limit_returns_all_remaining_matches_in_order(self):
        ids = [
            self.store.start_engagement("purple", model, "standard", "normal")
            for model in ("notes-a", "notes-b", "other", "notes-c")
        ]
        matches = self.store.list_engagements(limit=None, query="notes", offset=1)
        self.assertEqual([info.id for info in matches], [ids[1], ids[0]])

    def test_list_skips_malformed_files(self):
        bad_path = self.store_dir / "garbage.jsonl"
        bad_path.write_text("not valid json\n", encoding="utf-8")

        self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        engagements = self.store.list_engagements(limit=10)
        assert len(engagements) == 1

    def test_get_latest_engagement_id_none_when_empty(self):
        assert self.store.get_latest_engagement_id() is None

    def test_get_latest_engagement_id_returns_most_recent(self):
        self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        eid2 = self.store.start_engagement(
            mode="defense",
            model="claude",
            verbosity="aggressive",
            approval_mode="permissive",
        )
        assert self.store.get_latest_engagement_id() == eid2

    def test_get_latest_engagement_id_ignores_agent_runs(self):
        eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.store.start_engagement(
            mode="agent",
            model="claude",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
            parent_engagement_id=eid,
        )

        assert self.store.get_latest_engagement_id() == eid

    def test_get_latest_engagement_id_none_when_only_agent_runs(self):
        self.store.start_engagement(
            mode="agent",
            model="claude",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
        )

        assert self.store.get_latest_engagement_id() is None


class OverrideEngagementMessagesTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)
        self.eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_preserves_metadata(self):
        self.store.update_summary("original summary")
        self.store.append_message(_create_message(content="old"))

        self.store.override_engagement_messages([_create_message(content="new")])

        records = _read_jsonl(self.store_dir / f"{self.eid}.jsonl")
        meta = records[0]
        assert meta["type"] == "metadata"
        assert meta["id"] == self.eid
        assert meta["mode"] == "audit"
        assert meta["model"] == "claude"
        assert meta["verbosity"] == "standard"
        assert meta["approval_mode"] == "normal"
        assert meta["summary"] == "original summary"

    def test_folds_appended_updates_and_keeps_usage(self):
        self.store.update_approval_mode("strict")
        self.store.update_workflow("ctf")
        self.store.append_message(_create_message(content="old"))
        usage = self.store_dir / "usage" / f"{self.eid}.jsonl"
        measured = usage.read_bytes()

        self.store.override_engagement_messages([_create_message(content="new")])

        records = _read_jsonl(self.store_dir / f"{self.eid}.jsonl")
        assert [r["type"] for r in records] == ["metadata", "message"]
        assert records[0]["approval_mode"] == "strict"
        assert records[0]["workflow"] == "ctf"
        assert usage.read_bytes() == measured

    def test_override_with_empty_list_removes_all_messages(self):
        self.store.append_message(_create_message(content="old-1"))
        self.store.append_message(_create_message(content="old-2"))

        self.store.override_engagement_messages([])

        records = _read_jsonl(self.store_dir / f"{self.eid}.jsonl")
        messages = [r for r in records if r["type"] == "message"]
        assert len(messages) == 0
        assert self.store._message_count == 0

    def test_override_without_engagement_is_noop(self):
        store = EngagementStore(store_dir=self.store_dir)
        store.override_engagement_messages([_create_message()])
        assert store._message_count == 0

    def test_rewrite_reports_a_missing_or_damaged_selected_transcript(self) -> None:
        path = self.store_dir / f"{self.eid}.jsonl"
        row = _create_message(content="Replacement")
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.store.override_engagement_messages([row])
        self.assertFalse(path.exists())
        for header in (b"", b'{"type":"metadata"}\n'):
            path.write_bytes(header)
            with self.assertRaises(ValueError):
                self.store.override_engagement_messages([row])
            self.assertEqual(path.read_bytes(), header)
        self.assertFalse(row.timestamp)
        self.assertEqual(self.store._message_count, 0)

    def test_rewrite_does_not_overwrite_a_different_conversation(self) -> None:
        path = self.store_dir / f"{self.eid}.jsonl"
        other = EngagementStore(store_dir=self.store_dir)
        eid = other.start_engagement("purple", "test", "normal", "normal")
        replacement = (self.store_dir / f"{eid}.jsonl").read_bytes()
        path.write_bytes(replacement)

        with self.assertRaises(ValueError):
            self.store.override_engagement_messages([_create_message()])
        self.assertEqual(path.read_bytes(), replacement)

    def test_rewrite_preserves_a_concurrent_append_even_on_retry(self) -> None:
        path = self.store_dir / f"{self.eid}.jsonl"
        other = EngagementStore(store_dir=self.store_dir)
        other.load_engagement(self.eid)
        original_files = set(self.store_dir.iterdir())
        create = tempfile.NamedTemporaryFile

        def append_during_rewrite(**kwargs):
            other.append_message(_create_message(content="Newer message"))
            return create(**kwargs)

        summary = _create_message(content="Stale summary")
        with patch.object(tempfile, "NamedTemporaryFile", append_during_rewrite):
            with self.assertRaises(ValueError):
                self.store.override_engagement_messages([summary])
        with self.assertRaises(ValueError):
            self.store.override_engagement_messages([summary])
        self.assertEqual(set(self.store_dir.iterdir()), original_files)
        self.assertEqual(_read_jsonl(path)[-1]["content"], "Newer message")
        self.assertIsNone(summary.timestamp)

        self.store.load_engagement(self.eid)
        self.store.override_engagement_messages([summary])
        self.assertIsNotNone(summary.timestamp)

    def test_rewrite_does_not_recreate_a_concurrently_removed_file(self) -> None:
        path = self.store_dir / f"{self.eid}.jsonl"
        original_files = set(self.store_dir.iterdir())
        create = tempfile.NamedTemporaryFile

        def remove_during_rewrite(**kwargs):
            path.unlink()
            return create(**kwargs)

        with patch.object(tempfile, "NamedTemporaryFile", remove_during_rewrite):
            with self.assertRaises(FileNotFoundError):
                self.store.override_engagement_messages([_create_message()])
        self.assertEqual(set(self.store_dir.iterdir()), original_files - {path})

    def test_preserves_call_id_and_raw_blocks(self):
        new_messages = [
            _create_message(
                role="tool",
                content="result",
                call_id="call_abc",
                raw_blocks=[{"type": "text", "text": "result"}],
            ),
        ]
        self.store.override_engagement_messages(new_messages)

        records = _read_jsonl(self.store_dir / f"{self.eid}.jsonl")
        entry = records[1]
        assert entry["call_id"] == "call_abc"
        assert entry["raw_blocks"] == [{"type": "text", "text": "result"}]

    def test_override_roundtrips_via_load(self):
        self.store.append_message(_create_message(content="old"))
        self.store.override_engagement_messages(
            [
                _create_message(role="assistant", content="summary"),
                _create_message(role="user", content="continue"),
            ]
        )

        store2 = EngagementStore(store_dir=self.store_dir)
        engagement = store2.load_engagement(self.eid)

        assert engagement is not None
        assert len(engagement.messages) == 2
        assert engagement.messages[0].role == "assistant"
        assert engagement.messages[0].content == "summary"
        assert engagement.messages[1].role == "user"
        assert engagement.messages[1].content == "continue"

    def test_surviving_messages_keep_their_original_timestamps(self):
        old = _create_message(content="old")
        recent = _create_message(content="recent")
        self.store.append_message(old)
        self.store.append_message(recent)
        saved = [r["timestamp"] for r in _read_jsonl(self._path())[1:]]
        assert [old.timestamp, recent.timestamp] == saved

        summary = _create_message(role="assistant", content="summary")
        self.store.override_engagement_messages([summary, recent])

        records = _read_jsonl(self._path())
        assert records[2]["timestamp"] == saved[1]
        assert records[1]["timestamp"] == records[0]["updated_at"]
        assert records[1]["timestamp"] >= saved[1]

    def test_live_summary_keeps_its_first_rewrite_time(self) -> None:
        first = Message(role="assistant", content="first", summary_level=1)
        second = Message(role="assistant", content="second", summary_level=1)
        times = [datetime(2026, 5, day, tzinfo=timezone.utc) for day in (1, 2)]
        with patch.object(engagement_store_module, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = times
            self.store.override_engagement_messages([first])
            self.store.override_engagement_messages([first, second])

        expected = [stamp.isoformat() for stamp in times]
        assert [row["timestamp"] for row in _read_jsonl(self._path())[1:]] == expected
        assert [first.timestamp, second.timestamp] == expected

    def test_failed_rewrite_leaves_a_new_summary_undated(self) -> None:
        before = self._path().read_bytes()
        summary = Message(role="assistant", content="new", summary_level=1)
        with patch.object(os, "replace", side_effect=OSError("busy")):
            with self.assertRaises(OSError):
                self.store.override_engagement_messages([summary], title="First title")
        assert summary.timestamp is None
        assert self.store.summary == ""
        assert self._path().read_bytes() == before

        self.store.override_engagement_messages([summary], title="First title")
        assert self.store.summary == "First title"
        assert _read_jsonl(self._path())[0]["summary"] == "First title"

    def test_resumed_messages_keep_their_timestamps_through_compaction(self):
        self.store.append_message(_create_message(content="first"))
        self.store.append_message(_create_message(content="second"))
        saved = [r["timestamp"] for r in _read_jsonl(self._path())[1:]]

        reader = EngagementStore(store_dir=self.store_dir)
        history = reader.load_engagement(self.eid).messages
        assert [m.timestamp for m in history] == saved
        reader.override_engagement_messages(history)

        assert [r["timestamp"] for r in _read_jsonl(self._path())[1:]] == saved

    def _path(self) -> Path:
        return self.store_dir / f"{self.eid}.jsonl"


class ListingCacheTest(unittest.TestCase):
    """Listings rescan only the transcripts that changed since the last one."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)
        self.ids = []
        for title in ("first", "second", "third"):
            self.ids.append(
                self.store.start_engagement(
                    mode="red",
                    model="claude",
                    verbosity="standard",
                    approval_mode="normal",
                )
            )
            self.store.append_message(_create_message(content=title))

    def tearDown(self):
        self._tmp.cleanup()

    def _list_counting_scans(self):
        with patch.object(
            engagement_store_module,
            "_scan_transcript",
            wraps=engagement_store_module._scan_transcript,
        ) as scan:
            infos = EngagementStore(store_dir=self.store_dir).list_engagements(10)
        return {info.id: info for info in infos}, scan.call_count

    def test_unchanged_transcripts_are_not_rescanned(self):
        first, scans = self._list_counting_scans()
        assert scans == 3
        second, scans = self._list_counting_scans()
        assert scans == 0
        assert second == first
        assert {info.summary for info in second.values()} == {
            "first",
            "second",
            "third",
        }

    def test_a_changed_transcript_is_rescanned(self):
        self._list_counting_scans()
        self.store.append_message(_create_message(role="assistant", content="more"))
        self.store.update_summary("Renamed")
        infos, scans = self._list_counting_scans()
        assert scans == 1
        assert infos[self.ids[2]].message_count == 2
        assert infos[self.ids[2]].summary == "Renamed"

    def test_listing_uses_only_readable_messages_for_count_and_title(self) -> None:
        eid = self.ids[-1]
        path = self.store_dir / f"{eid}.jsonl"
        header, question = _read_jsonl(path)
        records = [
            header,
            {**question, "content": "rejected", "partial": "invalid"},
            {**question, "content": None, "timestamp": "2099-01-01T00:00:00+00:00"},
            {**question, "content": "hidden", "context_only": True},
            {**question, "content": "  "},
            question,
        ]
        path.write_text(
            "".join(json.dumps(row) + "\n" for row in records), encoding="utf-8"
        )
        original = path.read_bytes()

        snapshot = self.store.read_snapshot(eid)
        infos, _ = self._list_counting_scans()
        assert snapshot is not None
        assert infos[eid].message_count == snapshot.message_count == 3
        assert infos[eid].updated_at == snapshot.engagement.metadata.updated_at
        assert infos[eid].updated_at == question["timestamp"]
        assert infos[eid].summary == "third"
        assert self._list_counting_scans() == (infos, 0)
        assert self.store.list_engagements(10, query="rejected") == []
        assert self.store.list_engagements(10, query="third") == [infos[eid]]
        assert path.read_bytes() == original

    def test_cache_from_before_message_validation_is_rebuilt(self) -> None:
        original, _ = self._list_counting_scans()
        cache = self.store_dir / "index" / f"{self.ids[-1]}.json"
        stale = json.loads(cache.read_bytes())
        stale.update(version=4, message_count=5, summary="rejected")
        cache.write_text(json.dumps(stale), encoding="utf-8")
        assert self._list_counting_scans() == (original, 1)
        assert self._list_counting_scans() == (original, 0)

    def test_blank_saved_title_and_old_index_cannot_hide_search_results(self) -> None:
        latest = self.ids[-1]
        self.store.update_summary(" \t ")
        path = self.store_dir / f"{latest}.jsonl"
        original = path.read_bytes()
        self._list_counting_scans()
        cache = self.store_dir / "index" / f"{latest}.json"
        entry = json.loads(cache.read_bytes())
        entry.update(version=5, summary=" \t ")
        cache.write_text(json.dumps(entry), encoding="utf-8")

        infos, scans = self._list_counting_scans()
        assert infos[latest].summary == "third"
        assert scans == 1
        assert self.store.list_engagements(None, query="third") == [infos[latest]]
        assert self._list_counting_scans() == (infos, 0)
        assert path.read_bytes() == original

    def test_restored_backup_with_matching_size_and_mtime_is_rescanned(self) -> None:
        self._list_counting_scans()
        path = self.store_dir / f"{self.ids[0]}.jsonl"
        original = path.stat()
        backup = path.with_suffix(".backup")
        backup.write_bytes(path.read_bytes().replace(b'"first"', b'"other"'))
        os.utime(backup, ns=(original.st_atime_ns, original.st_mtime_ns))
        backup.replace(path)

        assert path.stat().st_size == original.st_size
        assert path.stat().st_mtime_ns == original.st_mtime_ns
        infos, scans = self._list_counting_scans()
        assert scans == 1
        assert infos[self.ids[0]].summary == "other"
        assert self.store.list_engagements(10, query="first") == []
        assert self.store.list_engagements(10, query="other") == [infos[self.ids[0]]]
        _, scans = self._list_counting_scans()
        assert scans == 0

    def test_a_compaction_rewrite_is_rescanned(self):
        self._list_counting_scans()
        self.store.override_engagement_messages([])
        infos, scans = self._list_counting_scans()
        assert scans == 1
        assert infos[self.ids[2]].message_count == 0

    def test_an_unreadable_cache_entry_is_ignored(self):
        self._list_counting_scans()
        (self.store_dir / "index" / f"{self.ids[0]}.json").write_text("{broken")
        infos, scans = self._list_counting_scans()
        assert scans == 1
        assert infos[self.ids[0]].summary == "first"

    def test_locked_cache_cleanup_cannot_hide_the_latest_conversation(self) -> None:
        self._list_counting_scans()
        latest = self.ids[-1]
        self.store.append_message(
            Message(role="user", content="last", timestamp="2099-01-01T00:00:00Z")
        )
        transcript = self.store_dir / f"{latest}.jsonl"
        contents = transcript.read_bytes()
        with (
            patch.object(
                engagement_store_module.os, "replace", side_effect=PermissionError
            ),
            patch.object(Path, "unlink", side_effect=PermissionError) as cleanup,
        ):
            infos, scans = self._list_counting_scans()
            cleanup.assert_called_once_with(missing_ok=True)
            assert scans == 1
            assert set(infos) == set(self.ids)
            assert infos[latest].message_count == 2
            assert self.store.get_latest_engagement_id() == latest
            assert self.store.list_engagements(1, query="third") == [infos[latest]]

        assert self._list_counting_scans() == (infos, 1)
        assert self._list_counting_scans() == (infos, 0)
        assert transcript.read_bytes() == contents

    def test_continue_orders_cached_and_fresh_conversations_by_instant(self) -> None:
        timestamps = (
            "2099-06-01T09:00:00Z",
            "2099-06-01T09:00:00.100+00:00",
            "2099-06-01T10:00:00+02:00",
        )
        for eid, timestamp in zip(self.ids, timestamps, strict=True):
            self.store.load_engagement(eid)
            self.store.append_message(
                Message(role="user", content="next", timestamp=timestamp)
            )

        assert self.store.get_latest_engagement_id() == self.ids[1]
        assert self._list_counting_scans()[1] == 0
        assert self.store.get_latest_engagement_id() == self.ids[1]
        assert [row.id for row in self.store.list_engagements(None)] == [
            self.ids[1],
            self.ids[0],
            self.ids[2],
        ]

    def test_incomplete_cache_cannot_hide_the_latest_conversation(self) -> None:
        latest = self.ids[-1]
        self.store.append_message(
            Message(role="user", content="last", timestamp="2099-01-01T00:00:00+00:00")
        )
        original, _ = self._list_counting_scans()
        assert self.store.get_latest_engagement_id() == latest
        transcript = self.store_dir / f"{latest}.jsonl"
        contents = transcript.read_bytes()
        cache = self.store_dir / "index" / f"{latest}.json"
        valid = json.loads(cache.read_bytes())
        for field in ("message_count", "summary", "metadata"):
            with self.subTest(field=field):
                broken = valid.copy()
                del broken[field]
                cache.write_text(json.dumps(broken), encoding="utf-8")
                assert self.store.get_latest_engagement_id() == latest
                assert json.loads(cache.read_bytes()) == valid
                assert self._list_counting_scans() == (original, 0)
                assert transcript.read_bytes() == contents

    def test_malformed_cached_fields_rescan_only_the_affected_transcript(self) -> None:
        original, _ = self._list_counting_scans()
        cache = self.store_dir / "index" / f"{self.ids[-1]}.json"
        valid = json.loads(cache.read_bytes())
        for change in (
            {"message_count": False},
            {"message_count": -1},
            {"summary": []},
            {"metadata": {}},
            {"metadata": {**valid["metadata"], "id": self.ids[0]}},
            {"metadata": {**valid["metadata"], "updated_at": None}},
        ):
            with self.subTest(change=change):
                cache.write_text(json.dumps({**valid, **change}), encoding="utf-8")
                assert self._list_counting_scans() == (original, 1)
                assert json.loads(cache.read_bytes()) == valid

    def test_copy_under_another_name_is_not_a_resumable_conversation(self) -> None:
        original, _ = self._list_counting_scans()
        transcript = self.store_dir / f"{self.ids[0]}.jsonl"
        (self.store_dir / "copy.jsonl").write_bytes(transcript.read_bytes())
        assert self._list_counting_scans() == (original, 0)
        assert self._list_counting_scans() == (original, 0)
        assert self.store.count_by_kind("conversation") == len(original)
        assert not (self.store_dir / "index" / "copy.json").exists()

    def test_an_entry_folded_before_mode_was_saved_is_rescanned(self):
        self.store.update_mode("Blue")
        cache = self.store_dir / "index" / f"{self.ids[2]}.json"
        self._list_counting_scans()
        record = json.loads(cache.read_text())
        record["version"] = 2
        record["metadata"]["mode"] = "red"
        cache.write_text(json.dumps(record))

        infos, scans = self._list_counting_scans()

        assert scans == 1
        assert infos[self.ids[2]].mode == "Blue"

    def test_delete_removes_the_cache_entry(self):
        self._list_counting_scans()
        self.store.delete_engagement(self.ids[0])
        assert not (self.store_dir / "index" / f"{self.ids[0]}.json").exists()
        infos, _ = self._list_counting_scans()
        assert self.ids[0] not in infos


class DeleteEngagementTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)

    def tearDown(self):
        self._tmp.cleanup()

    def test_delete_existing_engagement(self):
        eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        assert self.store.delete_engagement(eid) is True
        assert not (self.store_dir / f"{eid}.jsonl").exists()
        assert self.store.engagement_id is None
        assert self.store._message_count == 0

    def test_delete_nonexistent_returns_false(self):
        assert self.store.delete_engagement("nonexistent") is False

    def test_delete_other_engagement_keeps_current(self):
        eid1 = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        eid2 = self.store.start_engagement(
            mode="defense",
            model="claude",
            verbosity="aggressive",
            approval_mode="permissive",
        )
        self.store.delete_engagement(eid1)
        assert self.store.engagement_id == eid2


class DeleteKnowledgeBaseTest(unittest.TestCase):
    """Deleting an engagement takes its artifacts, and nothing else's."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)

    def tearDown(self):
        self._tmp.cleanup()

    def _start_root(self) -> str:
        return self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )

    def _start_agent(self, parent_id: str) -> str:
        return self.store.start_engagement(
            mode="agent",
            model="claude",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
            parent_engagement_id=parent_id,
            agent_type="recon",
        )

    def _seed_kb(self, root_id: str, engagement_ids) -> EngagementKnowledgeBase:
        kb = EngagementKnowledgeBase(root_id, self.store_dir)
        for eid in engagement_ids:
            _run(kb.add_artifact(engagement_id=eid, body=f"tomcat from {eid}"))
        kb.close()
        return kb

    def test_deleting_a_root_removes_its_knowledge_base_file(self):
        root_id = self._start_root()
        self._seed_kb(root_id, [root_id])

        self.store.delete_engagement(root_id)

        assert not kb_path_for(self.store_dir, root_id).exists()

    def test_deleting_an_agent_keeps_the_shared_file_and_drops_only_its_rows(self):
        root_id = self._start_root()
        agent_id = self._start_agent(root_id)
        self._seed_kb(root_id, [root_id, agent_id])

        self.store.delete_engagement(agent_id)

        # The file is the master's; taking it would delete the master's
        # engagement along with the sub-run.
        assert kb_path_for(self.store_dir, root_id).exists()
        kb = EngagementKnowledgeBase(root_id, self.store_dir)
        try:
            assert _run(kb.count(agent_id)) == 0
            assert _run(kb.count(root_id)) == 1
        finally:
            kb.close()

    def _files_of(self, engagement_id: str):
        return [
            self.store_dir / f"{engagement_id}.jsonl",
            self.store_dir / "usage" / f"{engagement_id}.jsonl",
            self.store_dir / "index" / f"{engagement_id}.json",
        ]

    def test_deleting_a_root_removes_its_agent_sub_runs(self):
        root_id = self._start_root()
        agent_id = self._start_agent(root_id)
        nested_id = self._start_agent(agent_id)
        other_id = self._start_root()
        self.store.list_engagements(limit=10)
        doomed = [root_id, agent_id, nested_id]
        assert all(p.exists() for eid in doomed for p in self._files_of(eid))

        assert self.store.delete_engagement(root_id) is True

        assert not any(p.exists() for eid in doomed for p in self._files_of(eid))
        listed = [info.id for info in self.store.list_engagements(limit=10)]
        assert listed == [other_id]

    def test_deleting_an_agent_removes_its_nested_runs_and_their_rows(self):
        root_id = self._start_root()
        agent_id = self._start_agent(root_id)
        nested_id = self._start_agent(agent_id)
        sibling_id = self._start_agent(root_id)
        self._seed_kb(root_id, [root_id, agent_id, nested_id, sibling_id])

        self.store.delete_engagement(agent_id)

        listed = {info.id for info in self.store.list_engagements(limit=10)}
        assert listed == {root_id, sibling_id}
        kb = EngagementKnowledgeBase(root_id, self.store_dir)
        try:
            assert _run(kb.count(agent_id)) == 0
            assert _run(kb.count(nested_id)) == 0
            assert _run(kb.count(sibling_id)) == 1
            assert _run(kb.count(root_id)) == 1
        finally:
            kb.close()

    def test_a_locked_knowledge_base_aborts_before_removing_transcripts(self):
        root_id = self._start_root()
        agent_id = self._start_agent(root_id)
        self._seed_kb(root_id, [root_id])
        self.store.list_engagements(limit=10)
        kept = [p for eid in (root_id, agent_id) for p in self._files_of(eid)]

        with patch.object(
            engagement_store_module,
            "delete_kb_for_root",
            side_effect=PermissionError("in use"),
        ):
            with self.assertRaises(PermissionError):
                self.store.delete_engagement(root_id)

        assert all(p.exists() for p in kept)
        assert kb_path_for(self.store_dir, root_id).exists()
        assert self.store.delete_engagement(root_id) is True
        assert not any(p.exists() for p in kept)

    def test_a_locked_sidecar_leaves_the_delete_retryable(self):
        unlink = Path.unlink
        for locked_run in ("root", "agent"):
            for sidecar in (1, 2):
                with self.subTest(locked_run=locked_run, sidecar=sidecar):
                    root_id = self._start_root()
                    agent_id = self._start_agent(root_id)
                    nested_id = self._start_agent(agent_id)
                    self._seed_kb(root_id, [root_id, agent_id])
                    self.store.list_engagements(limit=10)
                    locked_id = {"root": root_id, "agent": agent_id}[locked_run]
                    locked = self._files_of(locked_id)[sidecar]

                    def _unlink(path: Path, missing_ok: bool = False) -> None:
                        if path == locked:
                            raise PermissionError("in use")
                        unlink(path, missing_ok=missing_ok)

                    with patch.object(Path, "unlink", _unlink):
                        with self.assertRaises(PermissionError):
                            self.store.delete_engagement(root_id)

                    assert locked.exists()
                    assert self._files_of(locked_id)[0].exists()
                    assert self.store.delete_engagement(root_id) is True
                    runs = (root_id, agent_id, nested_id)
                    assert not any(p.exists() for r in runs for p in self._files_of(r))

    def test_deleting_the_selected_root_detaches_the_store(self):
        root_id = self._start_root()
        self._start_agent(root_id)
        self.store.load_engagement(root_id)
        self.store.delete_engagement(root_id)
        assert self.store.engagement_id is None

    def test_deleting_a_conversation_resumed_by_path_cleans_up_by_either_name(
        self,
    ) -> None:
        other = self._start_root()
        for by_path in (False, True):
            with self.subTest(by_path=by_path):
                root = self._start_root()
                child = self._start_agent(root)
                self.store.list_engagements(limit=None)
                full_name = str(self.store_dir / root)
                assert self.store.load_engagement(full_name) is not None
                assert self.store.delete_engagement(full_name if by_path else root)
                assert self.store.engagement_id is None
                for eid in (root, child):
                    assert not any(p.exists() for p in self._files_of(eid))
                assert all(p.exists() for p in self._files_of(other))

    def test_backup_with_the_same_name_is_separate_from_a_local_delete(self) -> None:
        root = self._start_root()
        self.store.list_engagements(limit=None)
        original = self._files_of(root)[0]
        backup = self.store_dir / "backup" / original.name
        backup.parent.mkdir()
        backup.write_bytes(original.read_bytes())
        assert not self.store.delete_engagement(str(backup.with_suffix("")))
        assert all(p.exists() for p in self._files_of(root))
        assert backup.read_bytes() == original.read_bytes()
        assert self.store.engagement_id == root

    def test_an_interrupted_delete_detaches_from_a_removed_run(self):
        root_id = self._start_root()
        agent_id = self._start_agent(root_id)
        locked = self._files_of(root_id)[1]
        unlink = Path.unlink

        def _unlink(path: Path, missing_ok: bool = False) -> None:
            if path == locked:
                raise PermissionError("in use")
            unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", _unlink):
            with self.assertRaises(PermissionError):
                self.store.delete_engagement(root_id)

        assert not self._files_of(agent_id)[0].exists()
        assert self.store.engagement_id is None

    def test_an_undecodable_transcript_does_not_block_other_deletes(self):
        root_id = self._start_root()
        damaged = self.store_dir / "2026-01-01-deadbeef.jsonl"
        damaged.write_bytes(b'{"type": "metadata", "id": "\xff"}\n')

        assert self.store.delete_engagement(root_id) is True
        assert damaged.exists()

    def _seed_ledger(self, root_id: str, engagement_ids) -> None:
        kb = EngagementKnowledgeBase(root_id, self.store_dir)
        ledger = FindingsLedger(kb)
        for eid in engagement_ids:
            _run(
                ledger.add(
                    LedgerSection.HOSTS, {"ip": f"10.0.0.{eid[-1]}"}, engagement_id=eid
                )
            )
        kb.close()

    def test_deleting_an_agent_keeps_the_ledger_facts_it_recorded(self):
        root_id = self._start_root()
        agent_id = self._start_agent(root_id)
        kb = EngagementKnowledgeBase(root_id, self.store_dir)
        ledger = FindingsLedger(kb)
        _run(
            ledger.add(LedgerSection.HOSTS, {"ip": "10.0.0.5"}, engagement_id=agent_id)
        )
        credential = {"username": "svc_sql", "host": "10.0.0.5", "kind": "password"}
        _run(
            ledger.add(
                LedgerSection.CREDENTIALS,
                {**credential, "secret": "S3cr3t!"},
                engagement_id=agent_id,
            )
        )
        _run(
            ledger.add(
                LedgerSection.CREDENTIALS,
                {**credential, "notes": "valid on MSSQL"},
                engagement_id=root_id,
            )
        )
        kb.close()

        self.store.delete_engagement(agent_id)

        kb = EngagementKnowledgeBase(root_id, self.store_dir)
        ledger = FindingsLedger(kb)
        try:
            [host] = _run(ledger.list(LedgerSection.HOSTS))
            assert host.entry["ip"] == "10.0.0.5"
            [kept] = _run(ledger.list(LedgerSection.CREDENTIALS))
            assert kept.entry["secret"] == "S3cr3t!"
            assert kept.entry["notes"] == "valid on MSSQL"
        finally:
            kb.close()

    def test_deleting_a_root_removes_the_ledger_with_the_file(self):
        root_id = self._start_root()
        self._seed_ledger(root_id, [root_id])

        self.store.delete_engagement(root_id)

        assert not kb_path_for(self.store_dir, root_id).exists()

    def test_delete_succeeds_when_no_knowledge_base_was_ever_created(self):
        root_id = self._start_root()

        assert self.store.delete_engagement(root_id) is True

    def test_parent_lookup_reads_the_link_without_loading_messages(self):
        root_id = self._start_root()
        agent_id = self._start_agent(root_id)

        assert self.store.parent_engagement_id_of(agent_id) == root_id
        assert self.store.parent_engagement_id_of(root_id) is None
        assert self.store.parent_engagement_id_of("missing") is None

    def test_read_metadata_returns_none_for_a_missing_engagement(self):
        assert self.store.read_metadata("nope") is None


class DefaultStoreDirTest(unittest.TestCase):

    def test_default_dir_is_home_kerkov(self):
        # The live constant is redirected for test isolation; assert the
        # shipped default, which is what production uses.
        assert PRODUCTION_STORE_DIR == Path.home() / ".kerkov" / "engagements"


class AgentEngagementTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)
        self.store = EngagementStore(store_dir=self.store_dir)

    def tearDown(self):
        self._tmp.cleanup()

    def test_agent_model_routing_survives_reload_and_listing(self):
        eid = self.store.start_engagement(
            mode="agent",
            model="small-model",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
            provider="anthropic",
            routing_tier="small",
            routing_reason="Explicit extraction with read-only tools",
        )
        reader = EngagementStore(store_dir=self.store_dir)

        metadata = reader.load_engagement(eid).metadata
        listed = reader.list_engagements(limit=10, kind="agent")[0]

        for record in (metadata, listed):
            self.assertEqual(record.provider, "anthropic")
            self.assertEqual(record.model, "small-model")
            self.assertEqual(record.routing_tier, "small")
            self.assertEqual(
                record.routing_reason, "Explicit extraction with read-only tools"
            )

    def test_kind_defaults_to_conversation(self):
        eid = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        loaded = self.store.load_engagement(eid)
        assert loaded.metadata.kind == "conversation"
        assert loaded.metadata.parent_engagement_id is None

        for record in (loaded.metadata, self.store.list_engagements(limit=10)[0]):
            assert record.provider is None
            assert record.routing_tier is None
            assert record.routing_reason is None
        assert loaded.metadata.agent_type is None

    def test_previous_routing_tier_labels_remain_readable(self):
        for tier in ("cheap", "strong"):
            with self.subTest(tier=tier):
                eid = self.store.start_engagement(
                    mode="agent",
                    model="previous-model",
                    verbosity="silent",
                    approval_mode="auto",
                    kind="agent",
                    routing_tier=tier,
                )

                metadata = self.store.load_engagement(eid).metadata
                listed = next(
                    info
                    for info in self.store.list_engagements(limit=10, kind="agent")
                    if info.id == eid
                )

                self.assertEqual(metadata.routing_tier, tier)
                self.assertEqual(listed.routing_tier, tier)

    def test_agent_engagement_persists_link_fields(self):
        eid = self.store.start_engagement(
            mode="agent",
            model="claude",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
            parent_engagement_id="parent123",
            parent_call_id="call456",
            agent_type="recon",
            task_instruction="scan target X",
        )

        store2 = EngagementStore(store_dir=self.store_dir)
        loaded = store2.load_engagement(eid)
        assert loaded.metadata.kind == "agent"
        assert loaded.metadata.parent_engagement_id == "parent123"
        assert loaded.metadata.parent_call_id == "call456"
        assert loaded.metadata.agent_type == "recon"
        assert loaded.metadata.task_instruction == "scan target X"

    def test_count_by_kind_returns_correct_counts(self):
        self.store.start_engagement(
            mode="audit", model="m", verbosity="standard", approval_mode="normal"
        )
        self.store.start_engagement(
            mode="audit", model="m", verbosity="standard", approval_mode="normal"
        )
        self.store.start_engagement(
            mode="agent",
            model="m",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
            parent_engagement_id="p",
            parent_call_id="c",
            agent_type="recon",
            task_instruction="scan",
        )

        self.assertEqual(self.store.count_by_kind("conversation"), 2)
        self.assertEqual(self.store.count_by_kind("agent"), 1)
        self.assertEqual(self.store.count_by_kind("other"), 0)

    def test_count_by_kind_covers_all_files_beyond_list_limit(self):
        # Create more agent files than the display limit (40) to confirm
        # count_by_kind is not subject to the same window.
        for _ in range(45):
            self.store.start_engagement(
                mode="agent",
                model="m",
                verbosity="silent",
                approval_mode="auto",
                kind="agent",
                parent_engagement_id="p",
                parent_call_id="c",
                agent_type="recon",
                task_instruction="t",
            )

        self.assertEqual(self.store.count_by_kind("agent"), 45)
        # list_engagements(limit=40) truncates — count_by_kind must not
        raw = self.store.list_engagements(limit=40)
        self.assertEqual(sum(1 for e in raw if e.kind == "agent"), 40)

    def test_kind_filter_selects_before_the_limit_is_applied(self):
        """Otherwise a directory of agent runs pushes every conversation out."""
        conversation = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        for _ in range(15):
            self.store.start_engagement(
                mode="agent",
                model="m",
                verbosity="silent",
                approval_mode="auto",
                kind="agent",
                parent_engagement_id=conversation,
                parent_call_id="call-1",
                agent_type="recon",
                task_instruction="scan 10.0.0.5",
            )

        conversations = self.store.list_engagements(limit=10, kind="conversation")

        self.assertEqual([e.id for e in conversations], [conversation])

    def test_agent_runs_carry_their_parent_and_task(self):
        parent = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.store.start_engagement(
            mode="agent",
            model="m",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
            parent_engagement_id=parent,
            parent_call_id="call-1",
            agent_type="recon",
            task_instruction="scan 10.0.0.5",
        )

        runs = self.store.list_engagements(limit=10, kind="agent")

        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].parent_engagement_id, parent)
        self.assertEqual(runs[0].agent_type, "recon")
        self.assertEqual(runs[0].task_instruction, "scan 10.0.0.5")

    def test_no_kind_filter_still_lists_everything(self):
        self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.store.start_engagement(
            mode="agent",
            model="m",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
            parent_engagement_id="p",
            parent_call_id="c",
            agent_type="recon",
            task_instruction="t",
        )

        self.assertEqual(len(self.store.list_engagements(limit=10)), 2)

    def test_legacy_file_without_link_fields_still_loads(self):
        # Write a metadata header that predates the link fields, then load.
        legacy_meta = {
            "type": "metadata",
            "id": "legacyfile01",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "mode": "audit",
            "model": "claude",
            "verbosity": "standard",
            "approval_mode": "normal",
            "summary": "old run",
        }
        path = self.store_dir / "legacyfile01.jsonl"
        path.write_text(json.dumps(legacy_meta) + "\n", encoding="utf-8")

        loaded = self.store.load_engagement("legacyfile01")
        assert loaded is not None
        assert loaded.metadata.kind == "conversation"
        assert loaded.metadata.parent_engagement_id is None
        for record in (loaded.metadata, self.store.list_engagements(limit=10)[0]):
            assert record.provider is None
            assert record.routing_tier is None
            assert record.routing_reason is None


if __name__ == "__main__":
    unittest.main()
