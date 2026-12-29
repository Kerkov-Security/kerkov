"""Tests for KerkovCLI.restore_engagement."""

import asyncio
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from rich.console import Console

from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.context.history_fit import measure_history_fit
from kerkov.context.token_tracker import TokenSnapshot, TokenTracker
from kerkov.core.conversation_engine import standing_policies
from kerkov.core.engagement import engagement_store
from kerkov.core.engagement.engagement_restore import EngagementRestoreError
from kerkov.core.engagement.engagement_store import (
    EngagementMetadata,
    EngagementStore,
    Engangement,
)
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.continuation import Continuation, ContinuationManager
from kerkov.core.session.mode_manager import ModeManager
from kerkov.core.session.modes import BLUE_MODE, PURPLE_MODE, ModeType
from kerkov.core.session.verbosity_manager import Verbosity
from kerkov.core.session.verbosity_prompts import VERBOSITY_MARKER
from kerkov.models.basic_models import Message, TokenUsage
from tests.tools.browser.local_browser_tool_test import _tools as _local_browser_tools


def _create_engagement(messages, **overrides):
    fields = {
        "id": "abc123",
        "created_at": "2026-06-24T00:00:00+00:00",
        "updated_at": "2026-06-24T00:00:00+00:00",
        "mode": "purple",
        "model": "claude-sonnet-4-5-20250929",
        "verbosity": "standard",
        "approval_mode": "normal",
    }
    fields.update(overrides)
    return Engangement(metadata=EngagementMetadata(**fields), messages=messages)


class _RestoreFixture(unittest.TestCase):
    """A KerkovCLI shell with mocked managers; holds no tests of its own."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _save(self, engagement):
        """Write a transcript the way the store lays one out on disk."""
        lines = [{"type": "metadata", **engagement.metadata.model_dump()}]
        lines += [
            {"type": "message", "role": m.role, "content": m.content}
            for m in engagement.messages
        ]
        path = self.store_dir / f"{engagement.metadata.id}.jsonl"
        path.write_text(
            "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
        )
        return path

    def _create_cli(self, kb_enabled=True):
        cli = KerkovCLI.__new__(KerkovCLI)
        cli.engagement_store = MagicMock()
        cli.engagement_store.store_dir = self.store_dir
        cli.engagement_store.read_snapshot.side_effect = EngagementStore(
            self.store_dir
        ).read_snapshot
        # A restored conversation is a root: no parent to walk up to.
        cli.engagement_store.parent_engagement_id_of.return_value = None
        cli.provder_manager = MagicMock(provider=None)
        cli.mode_manager = MagicMock()
        cli.skill_manager = MagicMock()
        cli.agent_manager = MagicMock()
        cli.tools = []
        cli.verbosity_manager = MagicMock()
        cli.continuation_manager = ContinuationManager()
        cli.approval_mode_manager = MagicMock()
        cli.workspace_manager = MagicMock()
        cli.tool_approval_helper = MagicMock()
        cli.token_tracker = TokenTracker()
        cli.conversation_history = []
        cli.config = MagicMock(
            kb_enabled=kb_enabled, kb_embeddings=False, kb_embedding_provider=None
        )
        cli._knowledge_base = None
        return cli


class RestoreEngagementTest(_RestoreFixture):
    """Tests for the shared resume state-restoration helper."""

    def test_resume_replaces_prior_usage_and_restores_only_this_conversation(self):
        cli = self._create_cli(kb_enabled=False)
        cli.token_tracker.record_usage(999)
        store = EngagementStore(self.store_dir)
        saved = store.start_engagement("purple", "test", "standard", "normal")
        for size in (100, 200):
            store.record_model_call(
                provider="test",
                model="test",
                usage=TokenUsage(prompt_tokens=size),
                elapsed_seconds=1,
                status="completed",
            )
        asyncio.run(cli.restore_engagement(saved))
        self.assertEqual(cli.token_tracker.snapshot(), TokenSnapshot(200, 300, True))
        self.assertEqual(cli.token_tracker.total_tokens, 0)
        cli.token_tracker.record_usage(150)
        self.assertEqual(cli.token_tracker.snapshot(), TokenSnapshot(150, 450, True))

        cli.console = MagicMock()
        cli.clear_history()
        self.assertEqual(cli.token_tracker.snapshot(), TokenSnapshot(None, 0, True))

    def test_returns_none_when_engagement_missing(self):
        cli = self._create_cli()

        result = asyncio.run(cli.restore_engagement("missing"))

        self.assertIsNone(result)
        cli.mode_manager.switch_mode.assert_not_called()
        cli.workspace_manager.activate.assert_not_called()

    def test_restores_state_and_returns_engagement(self):
        cli = self._create_cli()
        messages = [Message(role="user", content="hello")]
        engagement = _create_engagement(messages)
        self._save(engagement)
        cli.workspace_manager.activate.return_value = "/tmp/workspace"

        with patch(
            "kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"
        ) as mock_apply:
            result = asyncio.run(cli.restore_engagement("abc123"))

        self.assertEqual(result, engagement)
        cli.engagement_store.select_snapshot.assert_called_once()
        self.assertIs(
            cli.engagement_store.select_snapshot.call_args.args[0].engagement, result
        )
        cli.mode_manager.switch_mode.assert_called_once_with(mode_type=ModeType.PURPLE)
        cli.verbosity_manager.set.assert_called_once_with(Verbosity.NORMAL)
        cli.approval_mode_manager.set.assert_called_once_with(ApprovalMode.NORMAL)
        self.assertIs(cli.conversation_history, result.messages)
        mock_apply.assert_called_once_with(result.messages, Verbosity.NORMAL)
        cli.workspace_manager.activate.assert_called_once_with("abc123")
        cli.tool_approval_helper.set_workspace.assert_called_once_with("/tmp/workspace")

    def test_clear_session_rules_flag_controls_clearing(self):
        cli = self._create_cli()
        self._save(_create_engagement([]))

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            asyncio.run(cli.restore_engagement("abc123"))
        cli.tool_approval_helper.clear_session_rules.assert_not_called()

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            asyncio.run(cli.restore_engagement("abc123", clear_session_rules=True))
        cli.tool_approval_helper.clear_session_rules.assert_called_once()

    def test_resume_reattaches_to_the_engagements_knowledge_base(self):
        cli = self._create_cli()
        self._save(_create_engagement([]))

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            asyncio.run(cli.restore_engagement("abc123"))

        self.assertIsNotNone(cli._knowledge_base)
        self.assertEqual(cli._knowledge_base.root_engagement_id, "abc123")

    def test_closing_the_store_releases_its_file_and_preserves_the_session(
        self,
    ) -> None:
        cli = self._create_cli()
        transcript = self._save(_create_engagement([]))
        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            asyncio.run(cli.restore_engagement("abc123"))
        store = cli._knowledge_base
        asyncio.run(store.ledger_revision())
        self.assertIsNotNone(store._conn)
        history = cli.conversation_history

        cli.close_knowledge_base()
        cli.close_knowledge_base()

        self.assertIsNone(store._conn)
        self.assertIsNone(cli._knowledge_base)
        self.assertIsNone(cli._findings_ledger)
        self.assertIs(cli.conversation_history, history)
        self.assertTrue(transcript.exists())
        store.path.rename(self.store_dir / "closed.sqlite")

    def test_resuming_an_agent_run_attaches_to_its_masters_knowledge_base(self):
        cli = self._create_cli()
        self._save(_create_engagement([]))
        cli.engagement_store.parent_engagement_id_of.side_effect = lambda eid: (
            "master-1" if eid == "abc123" else None
        )

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            asyncio.run(cli.restore_engagement("abc123"))

        # Not a second store keyed by the sub-run's own id.
        self.assertEqual(cli._knowledge_base.root_engagement_id, "master-1")

    def test_no_knowledge_base_is_opened_when_disabled(self):
        cli = self._create_cli(kb_enabled=False)
        self._save(_create_engagement([]))

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            asyncio.run(cli.restore_engagement("abc123"))

        self.assertIsNone(cli._knowledge_base)

    def test_a_broken_knowledge_base_does_not_break_resume(self):
        cli = self._create_cli()
        self._save(_create_engagement([]))
        cli.engagement_store.parent_engagement_id_of.side_effect = OSError("bad disk")

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            result = asyncio.run(cli.restore_engagement("abc123"))

        self.assertIsNotNone(result)
        self.assertIsNone(cli._knowledge_base)


class RestoreRejectsUnknownSettingsTest(_RestoreFixture):
    """An engagement naming a setting this build lacks fails loudly and cleanly."""

    def _restore_with(self, **overrides):
        cli = self._create_cli()
        self._save(_create_engagement([], **overrides))
        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            with self.assertRaises(EngagementRestoreError) as caught:
                asyncio.run(cli.restore_engagement("abc123"))
        return cli, str(caught.exception)

    def test_an_agent_run_is_refused_by_mode(self):
        _, message = self._restore_with(mode="agent", kind="agent")

        self.assertIn("abc123", message)
        self.assertIn("agent", message)
        self.assertIn("purple", message)

    def test_a_legacy_mode_name_is_refused(self):
        cli, message = self._restore_with(mode="Recon")

        self.assertIn("abc123", message)
        self.assertIn("Recon", message)
        self.assertIn("purple", message)
        cli.mode_manager.switch_mode.assert_not_called()
        cli.workspace_manager.activate.assert_not_called()

    def test_an_unknown_verbosity_is_refused(self):
        _, message = self._restore_with(verbosity="chatty")

        self.assertIn("chatty", message)

    def test_an_unknown_approval_mode_is_refused(self):
        _, message = self._restore_with(approval_mode="whenever")

        self.assertIn("whenever", message)

    def test_an_unknown_workflow_is_refused(self):
        cli, message = self._restore_with(workflow="recon")

        self.assertIn("abc123", message)
        self.assertIn("recon", message)
        self.assertIn("ctf", message)
        cli.mode_manager.switch_mode.assert_not_called()

    def test_a_run_scoped_workflow_is_not_an_engagement_workflow(self):
        _, message = self._restore_with(workflow="compliance")

        self.assertIn("compliance", message)

    def test_nothing_is_mutated_when_a_setting_is_unknown(self):
        cli, _ = self._restore_with(verbosity="chatty")

        cli.mode_manager.switch_mode.assert_not_called()
        cli.verbosity_manager.set.assert_not_called()
        cli.approval_mode_manager.set.assert_not_called()
        cli.workspace_manager.activate.assert_not_called()
        cli.tool_approval_helper.clear_session_rules.assert_not_called()
        cli.engagement_store.select_snapshot.assert_not_called()


class RejectedResumeKeepsTheLiveStoreTest(_RestoreFixture):
    """A refused resume must not point the current conversation at another file."""

    def _create_live_cli(self):
        cli = self._create_cli()
        cli.engagement_store = EngagementStore(store_dir=self.store_dir)
        current = cli.engagement_store.start_engagement(
            mode="purple",
            model="test-model",
            verbosity="standard",
            approval_mode="normal",
        )
        cli.engagement_store.append_message(Message(role="user", content="from A"))
        return cli, current

    def _assert_refused_and_isolated(self, cli, current, rejected_path):
        before = rejected_path.read_bytes()
        cli.token_tracker.record_usage(135)
        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            with self.assertRaises(EngagementRestoreError):
                asyncio.run(cli.restore_engagement("abc123"))

        self.assertEqual(cli.engagement_store.engagement_id, current)
        self.assertEqual(cli.token_tracker.snapshot(), TokenSnapshot(135, 135, True))
        cli.engagement_store.append_message(Message(role="user", content="next turn"))
        self.assertEqual(rejected_path.read_bytes(), before)
        resumed = EngagementStore(store_dir=self.store_dir).load_engagement(current)
        self.assertEqual([m.content for m in resumed.messages], ["from A", "next turn"])

    def test_a_legacy_mode_leaves_the_current_transcript_in_charge(self):
        cli, current = self._create_live_cli()
        rejected = self._save(
            _create_engagement([Message(role="user", content="from B")], mode="recon")
        )

        self._assert_refused_and_isolated(cli, current, rejected)

    def test_a_damaged_header_is_refused_as_unreadable(self):
        cli, current = self._create_live_cli()
        rejected = self._save(_create_engagement([]))
        rejected.write_text(
            "{broken\n" + rejected.read_text(encoding="utf-8"), encoding="utf-8"
        )

        self._assert_refused_and_isolated(cli, current, rejected)

    def _change_saved_transcript(self, path: Path, change: str) -> None:
        if change == "delete":
            path.unlink()
        elif change == "replace":
            original = path.stat()
            replacement = path.with_suffix(".new")
            replacement.write_bytes(path.read_bytes().replace(b"from B", b"from C"))
            os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
            replacement.replace(path)
        else:
            writer = EngagementStore(self.store_dir)
            writer.load_engagement("abc123")
            if change == "reply":
                writer.append_message(Message(role="assistant", content="new"))
            else:
                writer.update_summary("New title")

    def test_resume_refuses_a_conversation_changed_during_validation(self) -> None:
        for change in ("reply", "title", "replace", "delete"):
            with self.subTest(change=change):
                cli, current = self._create_live_cli()
                cli.token_tracker.record_usage(135)
                history = [Message(role="user", content="from A")]
                cli.conversation_history = history
                path = self._save(
                    _create_engagement([Message(role="user", content="from B")])
                )

                async def change_file(*args: object, **kwargs: object) -> None:
                    self._change_saved_transcript(path, change)

                with patch.object(
                    cli, "_check_saved_history_fits", side_effect=change_file
                ):
                    with self.assertRaisesRegex(EngagementRestoreError, "abc123"):
                        asyncio.run(
                            cli.restore_engagement("abc123", clear_session_rules=True)
                        )

                self.assertIs(cli.conversation_history, history)
                self.assertEqual(cli.engagement_store.engagement_id, current)
                self.assertEqual(
                    cli.token_tracker.snapshot(), TokenSnapshot(135, 135, True)
                )
                cli.tool_approval_helper.clear_session_rules.assert_not_called()
                cli.workspace_manager.activate.assert_not_called()
                cli.mode_manager.switch_mode.assert_not_called()
                cli.engagement_store.append_message(
                    Message(role="user", content="still A")
                )
                active = EngagementStore(self.store_dir).load_engagement(current)
                self.assertEqual(
                    [m.content for m in active.messages], ["from A", "still A"]
                )

    def test_successful_resume_uses_the_validated_transcript_once(self) -> None:
        cli, _ = self._create_live_cli()
        self._save(_create_engagement([Message(role="user", content="from B")]))
        writer = EngagementStore(self.store_dir)
        writer.load_engagement("abc123")
        writer.update_summary("New title")
        with patch.object(
            engagement_store,
            "_scan_transcript",
            wraps=engagement_store._scan_transcript,
        ) as scan:
            saved = asyncio.run(cli.restore_engagement("abc123"))
        scan.assert_called_once()
        self.assertEqual(cli.engagement_store.summary, "New title")
        self.assertIs(cli.conversation_history, saved.messages)
        cli.engagement_store.append_message(Message(role="assistant", content="reply"))
        resumed = writer.load_engagement("abc123")
        self.assertEqual([m.content for m in resumed.messages], ["from B", "reply"])

    def test_unreadable_transcript_names_the_engagement(self):
        cli, _ = self._create_live_cli()
        (self.store_dir / "abc123.jsonl").write_text("not json\n", encoding="utf-8")

        with self.assertRaises(EngagementRestoreError) as caught:
            asyncio.run(cli.restore_engagement("abc123"))

        self.assertIn("abc123", str(caught.exception))
        self.assertIn("could not be read", str(caught.exception))


def _create_mock_provider(max_context=10_000, max_output=1_000):
    provider = MagicMock()
    provider.model = "small-model"
    provider.get_max_context_tokens = AsyncMock(return_value=max_context)
    provider.get_max_output_tokens = AsyncMock(return_value=max_output)
    return provider


def _sized_config(cli):
    cli.config.max_context_tokens = 200_000
    cli.config.max_response_tokens = None
    cli.config.summary_reserve_tokens = 4_000
    cli.config.compaction_threshold_pct = 0.65


class RestoreChecksTheContextWindowTest(_RestoreFixture):
    """A saved history the current model cannot take is refused up front."""

    def _create_sized_cli(self, provider):
        cli = self._create_cli(kb_enabled=False)
        _sized_config(cli)
        cli.provder_manager = MagicMock(provider=provider)
        cli.tools = []
        return cli

    def test_an_oversized_history_is_refused_before_anything_changes(self):
        cli = self._create_sized_cli(_create_mock_provider())
        self._save(_create_engagement([Message(role="user", content="x" * 60_000)]))

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            with self.assertRaises(EngagementRestoreError) as caught:
                asyncio.run(cli.restore_engagement("abc123"))

        message = str(caught.exception)
        self.assertIn("too large", message)
        self.assertIn("small-model", message)
        self.assertIn("10,000", message)
        cli.engagement_store.select_snapshot.assert_not_called()
        cli.mode_manager.switch_mode.assert_not_called()
        cli.workspace_manager.activate.assert_not_called()
        self.assertEqual(cli.conversation_history, [])

    def test_the_output_reserve_counts_against_the_window(self):
        cli = self._create_sized_cli(_create_mock_provider(max_output=9_000))
        self._save(_create_engagement([Message(role="user", content="x" * 6_000)]))

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            with self.assertRaises(EngagementRestoreError):
                asyncio.run(cli.restore_engagement("abc123"))

    def test_a_history_that_fits_is_restored(self):
        cli = self._create_sized_cli(_create_mock_provider())
        self._save(_create_engagement([Message(role="user", content="x" * 6_000)]))

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            result = asyncio.run(cli.restore_engagement("abc123"))

        self.assertIsNotNone(result)
        cli.engagement_store.select_snapshot.assert_called_once()

    def _near_limit_resume(self, continuation, **kwargs):
        """Resume a history that fits only without `continuation`'s overhead."""
        messages = [Message(role="user", content="x" * 6_000)]
        cli = self._create_sized_cli(_create_mock_provider())
        cli.continuation_manager = ContinuationManager(continuation)
        self._save(_create_engagement(messages))
        bare = asyncio.run(
            measure_history_fit(
                messages,
                [],
                None,
                TokenTracker(),
                cli.config,
                10_000,
                1_000,
                continuation=Continuation.STEP,
            )
        )
        policy = standing_policies([], Continuation.STEP, ledger_active=False)
        step = bare.estimate(messages)
        self.assertGreater(len(policy), 150)
        window = 1_000 + (step - 20 if kwargs.pop("tight", False) else step + 20)
        cli.provder_manager = MagicMock(
            provider=_create_mock_provider(max_context=window)
        )
        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            asyncio.run(cli.restore_engagement("abc123", **kwargs))
        return cli

    def test_the_check_counts_what_continuation_adds_to_a_request(self):
        self.assertEqual(
            len(self._near_limit_resume(Continuation.STEP).conversation_history), 1
        )
        for continuation, kwargs in (
            # `end_turn` and the longer policy no longer fit there.
            (Continuation.AUTO, {}),
            # A one-shot run keeps working whatever the preference says.
            (Continuation.STEP, {"one_shot": True}),
            # The Step policy itself is counted too.
            (Continuation.STEP, {"tight": True}),
        ):
            with self.subTest(continuation=continuation, **kwargs):
                with self.assertRaises(EngagementRestoreError):
                    self._near_limit_resume(continuation, **kwargs)

    def test_the_check_leaves_out_the_browser_a_resume_disconnects(self):
        cli = self._create_sized_cli(_create_mock_provider(max_context=3_300))
        cli.continuation_manager.set(Continuation.STEP)
        browser_tools = list(_local_browser_tools().values())
        cli.tools = list(browser_tools)
        self._save(_create_engagement([Message(role="user", content="x" * 6_000)]))

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            self.assertIsNotNone(asyncio.run(cli.restore_engagement("abc123")))

            self._save(_create_engagement([Message(role="user", content="x" * 9_000)]))
            with self.assertRaises(EngagementRestoreError):
                asyncio.run(cli.restore_engagement("abc123"))
        # Only a completed switch disconnects the browser.
        self.assertEqual(cli.tools, browser_tools)

    def test_the_check_measures_the_prompt_resuming_will_send(self):
        """A transcript switched to Blue still records its Purple system prompt."""
        cli = self._create_sized_cli(_create_mock_provider())
        cli.mode_manager = ModeManager()
        cli.skill_manager.get_catalog_summary.return_value = ""
        cli.agent_manager.get_index_summary.return_value = ""
        self._save(
            _create_engagement(
                [
                    Message(role="system", content=PURPLE_MODE.system_prompt),
                    Message(role="user", content="harden it"),
                ],
                mode="blue",
            )
        )
        measured = []

        async def fits(engagement, **kwargs):
            measured.append(engagement.messages[0].content)
            return True

        with patch("kerkov.cli.kerkov_cli.saved_history_fits", side_effect=fits):
            asyncio.run(cli.restore_engagement("abc123"))

        self.assertEqual(len(measured), 1)
        self.assertTrue(measured[0].startswith(BLUE_MODE.prompt_for(set())))
        self.assertIn(VERBOSITY_MARKER, measured[0])

    def test_without_a_provider_the_check_waits_for_one(self):
        cli = self._create_sized_cli(None)
        self._save(_create_engagement([Message(role="user", content="x" * 60_000)]))

        with patch("kerkov.cli.kerkov_cli.apply_verbosity_to_system_prompt"):
            result = asyncio.run(cli.restore_engagement("abc123"))

        self.assertIsNotNone(result)


class SwitchWarnsWhenHistoryOverflowsTest(unittest.TestCase):
    """After /model or /provider the operator hears when requests cannot fit."""

    def _create_cli(self, provider, history):
        cli = KerkovCLI.__new__(KerkovCLI)
        cli.config = MagicMock()
        _sized_config(cli)
        cli.provder_manager = MagicMock(provider=provider)
        cli.conversation_history = history
        cli.tools = []
        cli.engagement_store = MagicMock(loaded_tools=())
        cli._findings_ledger = None
        cli.continuation_manager = ContinuationManager()
        cli.token_tracker = TokenTracker()
        self.output = io.StringIO()
        cli.console = Console(file=self.output, width=300, no_color=True)
        return cli

    def test_an_overflowing_history_is_reported_with_a_way_out(self):
        cli = self._create_cli(
            _create_mock_provider(),
            [
                Message(role="system", content="prompt"),
                Message(role="user", content="x" * 60_000),
            ],
        )

        asyncio.run(cli._warn_if_history_exceeds_window())

        output = self.output.getvalue()
        self.assertIn("small-model", output)
        self.assertIn("10,000-token", output)
        self.assertIn("/clear", output)

    def test_a_history_that_fits_is_not_reported(self):
        cli = self._create_cli(
            _create_mock_provider(),
            [
                Message(role="system", content="prompt"),
                Message(role="user", content="x" * 6_000),
            ],
        )

        asyncio.run(cli._warn_if_history_exceeds_window())

        self.assertEqual(self.output.getvalue(), "")

    def test_a_fresh_conversation_is_not_measured(self):
        provider = _create_mock_provider()
        cli = self._create_cli(provider, [Message(role="system", content="prompt")])

        asyncio.run(cli._warn_if_history_exceeds_window())

        provider.get_max_context_tokens.assert_not_awaited()
        self.assertEqual(self.output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
