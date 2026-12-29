"""Session: the transcript on the left, the sidebar on the right."""

from __future__ import annotations

from textual.actions import SkipAction
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from kerkov.tui.runtime.store import StoreEvent, TranscriptStore
from kerkov.tui.slots import PROMPT_ABOVE, PROMPT_STATUS, Slot
from kerkov.tui.widgets.approval import ApprovalPrompt
from kerkov.tui.widgets.drawer import ActivityDrawer
from kerkov.tui.widgets.panels import RightPanel
from kerkov.tui.widgets.prompt import PromptBox
from kerkov.tui.widgets.queue import QueuePanel
from kerkov.tui.widgets.sidebar import Sidebar
from kerkov.tui.widgets.transcript import Transcript


class JumpToLatest(Static):
    """Shown while the reader is scrolled up; `end` or a click jumps back."""

    DEFAULT_CSS = """
    JumpToLatest {
        dock: bottom;
        width: 100%;
        height: 1;
        content-align: right middle;
        padding-right: 2;
        color: $text-muted;
        display: none;
    }
    """

    async def on_click(self) -> None:
        await self.app.run_action("jump_to_latest")


class SessionView(Horizontal):
    # Reached only when the prompt passes `up` on from its first line.
    BINDINGS = [Binding("up", "select_queued", show=False)]

    DEFAULT_CSS = """
    SessionView {
        height: 1fr;
    }
    SessionView #session-main {
        width: 1fr;
        height: 1fr;
        padding: 0 1;
    }
    SessionView.narrow #session-main {
        padding: 0;
    }
    SessionView #transcript-pane {
        height: 1fr;
    }
    """

    def __init__(self, store: TranscriptStore, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._store = store

    def compose(self) -> ComposeResult:
        with Vertical(id="session-main"):
            with Vertical(id="transcript-pane"):
                transcript = Transcript(self._store, id="transcript")
                yield transcript
                yield JumpToLatest("Jump to latest ↓", markup=False)
            yield ActivityDrawer()
            yield Slot(PROMPT_ABOVE)
            yield QueuePanel(transcript)
            yield ApprovalPrompt(self._store)
            yield PromptBox(id="session-prompt")
            yield Slot(PROMPT_STATUS)
        yield Sidebar()
        yield RightPanel()

    def on_mount(self) -> None:
        self.watch(self.transcript, "scroll_y", self._update_jump_hint)
        # A tool group that opens or closes can move the end without scrolling.
        self.watch(self.transcript, "virtual_size", self.on_resize)
        self._unsubscribe = self._store.subscribe(self._on_store_event)
        self._sync_approval()

    def on_unmount(self) -> None:
        self._unsubscribe()

    def on_resize(self) -> None:
        self.call_after_refresh(self._sync_after_resize)

    def _sync_after_resize(self) -> None:
        # The end can come into view without a change in scroll_y.
        transcript = self.transcript
        if (
            transcript.size
            and transcript.is_following
            and self.query_one(JumpToLatest).display
        ):
            transcript.follow()
        self._update_jump_hint()

    def _on_store_event(self, event: StoreEvent) -> None:
        if event.name in ("approval.requested", "approval.resolved"):
            self._sync_approval()

    def _sync_approval(self) -> None:
        """While a call waits, the approval prompt stands in for the input."""
        request = self._store.pending_approval
        approval = self.query_one(ApprovalPrompt)
        prompt = self.prompt
        if request is not None:
            approval.show(request)
            prompt.display = False
        else:
            had_focus = approval.has_focus_within
            approval.hide()
            prompt.display = True
            if had_focus:
                prompt.focus_input()
        self.queue_panel.refresh_entries()

    def action_select_queued(self) -> None:
        if not self.queue_panel.has_entries:
            raise SkipAction()
        self.queue_panel.select_last()

    def on_prompt_box_changed(self, event: PromptBox.Changed) -> None:
        self.queue_panel.drafting = bool(event.text.strip())

    @property
    def queue_panel(self) -> QueuePanel:
        return self.query_one(QueuePanel)

    @property
    def panel(self) -> RightPanel:
        return self.query_one(RightPanel)

    @property
    def drawer(self) -> ActivityDrawer:
        return self.query_one(ActivityDrawer)

    @property
    def approval(self) -> ApprovalPrompt:
        return self.query_one(ApprovalPrompt)

    def _update_jump_hint(self) -> None:
        transcript = self.transcript
        self.query_one(JumpToLatest).display = not transcript.is_following

    @property
    def prompt(self) -> PromptBox:
        return self.query_one(PromptBox)

    @property
    def transcript(self) -> Transcript:
        return self.query_one(Transcript)

    @property
    def sidebar(self) -> Sidebar:
        return self.query_one(Sidebar)

    def show_sidebar(self, visible: bool) -> None:
        self.sidebar.display = visible
        self.set_class(not visible, "narrow")
