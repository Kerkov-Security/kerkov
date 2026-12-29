"""Operator input waiting for the main conversation, in delivery order.

The TUI and the web console queue what is sent while a turn runs. The engine
takes messages between iterations; whatever is left when the turn ends starts
the next one. Commands always wait for the turn to end.
"""

import asyncio
import uuid
from dataclasses import dataclass
from typing import Callable, Collection, List, Optional, Tuple


@dataclass(frozen=True)
class QueuedMessage:
    id: str
    text: str
    is_command: bool = False


class MessageQueue:
    """An ordered queue whose entries can be moved, taken back or sent now.

    An action on an entry that has already left the queue returns False or None
    and changes nothing, so a late click cannot affect another message.
    """

    def __init__(self, on_change: Optional[Callable[[], None]] = None) -> None:
        self._entries: List[QueuedMessage] = []
        self._held = False
        self._send_now_id: Optional[str] = None
        self._on_change = on_change
        # Separate from the turn's own interrupt, which Stop and Escape use: it
        # clears when an entry is taken, so it can never cancel the request that
        # answers that entry.
        self.send_now_requested = asyncio.Event()

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def entries(self) -> Tuple[QueuedMessage, ...]:
        return tuple(self._entries)

    @property
    def held(self) -> bool:
        """Whether delivery waits for a new message or an explicit resume."""
        return self._held

    @property
    def ready(self) -> bool:
        """Whether an idle conversation should start on the first entry."""
        return bool(self._entries) and not self._held

    @property
    def has_message(self) -> bool:
        """Whether a running turn could take the first entry."""
        return self.ready and not self._entries[0].is_command

    def add(self, text: str, *, is_command: bool = False) -> QueuedMessage:
        entry = QueuedMessage(uuid.uuid4().hex, text, is_command)
        self._entries.append(entry)
        self._held = False
        self._changed()
        return entry

    def move_to_top(self, entry_id: str) -> bool:
        entry = self._find(entry_id)
        if entry is None:
            return False
        self._entries.remove(entry)
        self._entries.insert(0, entry)
        self._changed()
        return True

    def send_now(self, entry_id: str) -> bool:
        """Put an entry first and ask the running turn to end for it."""
        if self._find(entry_id) is None:
            return False
        self._held = False
        self._send_now_id = entry_id
        self.send_now_requested.set()
        return self.move_to_top(entry_id)

    def resume(self, first_id: str) -> bool:
        """Release a held queue only if the operator still sees its first entry."""
        if not self._held or not self._entries or self._entries[0].id != first_id:
            return False
        self._held = False
        self._changed()
        return True

    def remove(self, entry_id: str) -> Optional[QueuedMessage]:
        entry = self._find(entry_id)
        if entry is not None:
            self.discard({entry_id})
        return entry

    def discard(self, entry_ids: Collection[str]) -> None:
        kept = [entry for entry in self._entries if entry.id not in entry_ids]
        if len(kept) == len(self._entries):
            return
        self._entries = kept
        if self._send_now_id in entry_ids:
            self._forget_send_now()
        self._held = self._held and bool(kept)
        self._changed()

    def take_message(self) -> Optional[QueuedMessage]:
        """The first entry if a running turn may read it; commands stay put."""
        return self.take_next() if self.has_message else None

    def take_next(self) -> Optional[QueuedMessage]:
        """The first entry, message or command, unless the queue is held."""
        if not self.ready:
            return None
        entry = self._entries.pop(0)
        self._forget_send_now()
        self._changed()
        return entry

    def hold(self) -> None:
        """Keep what is queued until the operator sends again or resumes."""
        if not self._entries or self._held:
            return
        self._held = True
        self._forget_send_now()
        self._changed()

    def _find(self, entry_id: str) -> Optional[QueuedMessage]:
        return next((e for e in self._entries if e.id == entry_id), None)

    def _forget_send_now(self) -> None:
        self._send_now_id = None
        self.send_now_requested.clear()

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()
