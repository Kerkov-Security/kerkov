"""Turn feedback stays local until the operator explicitly reviews an example."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Sequence

from pydantic import BaseModel, Field, ValidationError

from kerkov.core.engagement.usage_events import parse_usage_event
from kerkov.core.private_files import (
    FileLease,
    prepare_private_data_dir,
    write_private_text,
)
from kerkov.core.training.privacy import direct_pair, shareable
from kerkov.models.basic_models import Message

if TYPE_CHECKING:
    from kerkov.core.engagement.engagement_store import EngagementStore

FEEDBACK = {"good", "bad", "skip", "correct"}
ACTIONS = FEEDBACK | {"status", "review", "approve", "revoke", "export"}
PAGE_SIZE = 5
_LOCAL_ID = re.compile(r"\d{4}-\d{2}-\d{2}-[a-f0-9]{8}")
_TURN = re.compile("[a-f0-9]{32}")


class ReviewError(ValueError):
    """A message safe to show without quoting the source data."""


@dataclass(frozen=True)
class Preview:
    code: str
    prompt: str
    answer: str
    corrected: bool
    approved: bool


@dataclass(frozen=True)
class Result:
    message: str
    previews: tuple[Preview, ...] = ()
    page: int = 1
    pages: int = 1
    approved_count: int = 0


class _Rating(BaseModel):
    label: Literal["good", "bad", "correct"]
    prompt: str = ""
    answer: str = ""
    nonce: str = Field(default_factory=lambda: secrets.token_hex(16))
    approval: str = ""

    def code(self, turn_id: str) -> str:
        # Bind consent to this exact revision, including a re-rating of the same text.
        values = [turn_id, self.nonce, self.label, self.prompt, self.answer]
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()[:12]

    def check_pair(self) -> None:
        if self.label == "bad" or not all(map(shareable, (self.prompt, self.answer))):
            raise ReviewError(
                "This pair is too long, incomplete or may contain private data. "
                "It cannot be included in a training export."
            )

    def example(self) -> str:
        self.check_pair()
        return json.dumps(
            {
                "messages": [
                    {"role": "user", "content": self.prompt},
                    {"role": "assistant", "content": self.answer},
                ]
            },
            ensure_ascii=False,
        )


class _Feedback(BaseModel):
    version: Literal[1]
    ratings: dict[str, _Rating] = Field(default_factory=dict)

    def reviewable(self) -> list[str]:
        return [key for key, item in self.ratings.items() if item.label != "bad"]

    def review(self, page: int) -> Result:
        eligible = self.reviewable()
        pages = max(1, (len(eligible) + PAGE_SIZE - 1) // PAGE_SIZE)
        if page < 1 or page > pages:
            raise ReviewError(f"Choose a review page from 1 to {pages}.")
        if not eligible:
            return Result(
                "No examples to review. Mark a direct reply as good or correct it first."
            )
        previews = []
        start = (page - 1) * PAGE_SIZE
        for turn_id in eligible[start : start + PAGE_SIZE]:
            item = self.ratings[turn_id]
            item.check_pair()
            code = item.code(turn_id)
            previews.append(
                Preview(
                    code,
                    item.prompt,
                    item.answer,
                    item.label == "correct",
                    item.approval == code,
                )
            )
        return Result(
            "Approve only accurate, self-contained examples you have permission to train on. "
            "Check both messages for private data.",
            tuple(previews),
            page,
            pages,
            self.approved_count(),
        )

    def approved_count(self) -> int:
        return sum(
            item.approval == item.code(tid) and item.label != "bad"
            for tid, item in self.ratings.items()
        )

    def status(self) -> Result:
        approved = self.approved_count()
        bad = sum(item.label == "bad" for item in self.ratings.values())
        pending = len(self.ratings) - approved - bad
        return Result(
            f"{pending} pending, {approved} approved, {bad} incorrect. Local only."
        )


def _completed_turns(usage: Path) -> set[str]:
    """Turns that ended normally after one model call.

    A visible answer can still be cancelled or fail before the turn ends.
    """
    outcomes: dict[str, bool] = {}
    if not usage.is_file() or usage.is_symlink():
        return set()
    with usage.open("rb") as stream:
        for line in stream:
            event = parse_usage_event(line)
            if (
                event is not None
                and isinstance(event.get("turn_id"), str)
                and event.get("type") == "run_outcome"
            ):
                iterations = event.get("iterations")
                outcomes.setdefault(
                    event["turn_id"],
                    event.get("status") == "completed"
                    and type(iterations) is int
                    and iterations == 1,
                )
    return {turn_id for turn_id, completed in outcomes.items() if completed}


def rateable_turns(
    history: Sequence[Message], usage: Path
) -> dict[str, tuple[Message, Message]]:
    """The prompt and reply of each turn that feedback can be saved for."""
    turns: dict[str, list[Message]] = {}
    for message in history:
        if message.turn_id and _TURN.fullmatch(message.turn_id):
            turns.setdefault(message.turn_id, []).append(message)
    completed = _completed_turns(usage)
    return {
        turn_id: (messages[0], messages[1])
        for turn_id, messages in turns.items()
        if len(messages) == 2 and direct_pair(*messages) and turn_id in completed
    }


def usage_path(store: EngagementStore, engagement_id: str) -> Path:
    return store.store_dir / "usage" / f"{engagement_id}.jsonl"


def _pair(
    history: Sequence[Message], selected: str, usage: Path
) -> tuple[str, Message, Message]:
    # Never silently fall back to an earlier answer when the latest turn failed.
    key = selected or (history[-1].turn_id if history else None)
    pair = rateable_turns(history, usage).get(key) if key else None
    if key and pair:
        return key, *pair
    raise ReviewError(
        "Select a completed direct reply in this conversation. Tool runs, interrupted replies and older untagged chats are excluded."
    )


def _load(path: Path) -> _Feedback:
    if not path.exists():
        return _Feedback(version=1)
    try:
        return _Feedback.model_validate_json(path.read_bytes())
    except ValidationError:
        raise ReviewError(
            "Saved feedback is unreadable. No changes were made."
        ) from None


def _export(data: _Feedback, path: Path) -> Result:
    rows = dict.fromkeys(
        item.example()
        for key, item in data.ratings.items()
        if item.approval == item.code(key)
    )
    if not rows:
        raise ReviewError(
            "No approved examples to export. Review and approve an example first."
        )
    prepare_private_data_dir(path.parent)
    write_private_text(
        path,
        "".join(row + "\n" for row in rows),
        managed_parent=path.parent,
        prefix=".examples-",
    )
    noun = "example" if len(rows) == 1 else "examples"
    return Result(f"Wrote {len(rows)} unique {noun} on this computer to {path}")


def _change(
    data: _Feedback,
    action: str,
    value: str,
    turn_id: str,
    history: Sequence[Message],
    usage: Path,
) -> Result:
    if action in FEEDBACK:
        key, prompt, reply = _pair(history, turn_id, usage)
        if action == "skip":
            data.ratings.pop(key, None)
            return Result(
                "Skipped. Any earlier rating and approval for this reply were removed."
            )
        if action == "bad":
            data.ratings[key] = _Rating(label="bad")
            return Result("Marked incorrect. This answer will stay out of training.")
        rating = _Rating(
            label="correct" if action == "correct" else "good",
            prompt=prompt.content,
            answer=value if action == "correct" else reply.content,
        )
        rating.check_pair()
        data.ratings[key] = rating
        page = data.reviewable().index(key) // PAGE_SIZE + 1
        return Result("Saved for local review. Approval is still required.", page=page)
    for key, item in data.ratings.items():
        if item.label != "bad" and secrets.compare_digest(item.code(key), value):
            if action == "revoke":
                del data.ratings[key]
                return Result(
                    "Removed from local review and export. Previously copied or imported data is unchanged."
                )
            item.check_pair()
            item.approval = value
            return Result(
                "Approved for local export. No data has been sent or used for training."
            )
    raise ReviewError(
        "That review code is out of date or belongs to a different conversation. Review again."
    )


def _validate(action: str, value: str) -> None:
    if action not in ACTIONS:
        raise ReviewError("Unknown feedback or training action.")
    if action == "correct" and not value.strip():
        raise ReviewError("Enter a corrected answer.")
    if action in {"approve", "revoke"} and not re.fullmatch("[a-f0-9]{12}", value):
        raise ReviewError("Use the code from the training review.")
    if action == "review" and value and not re.fullmatch("[1-9][0-9]{0,5}", value):
        raise ReviewError("Use a positive page number for review.")
    if value and action not in {"correct", "review", "approve", "revoke"}:
        raise ReviewError("This action takes no extra text.")


def _check_paths(root: Path, eid: str) -> None:
    # Windows junctions can also redirect a directory outside the managed tree.
    for path in (root, root / ".review.lock", root / "exports", root / f"{eid}.json"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise OSError("Unexpected link in training storage.")


def run_action(
    store: EngagementStore,
    history: Sequence[Message],
    action: str,
    value: str = "",
    *,
    turn_id: str = "",
) -> Result:
    """Run one operator request against the active, locally owned engagement."""
    _validate(action, value)
    eid = store.engagement_id
    if not eid or eid != store.recorded_id or not _LOCAL_ID.fullmatch(eid):
        raise ReviewError("Open a local Kerkov conversation first.")
    base = store.store_dir
    root = base / "training"
    state = root / f"{eid}.json"
    export = root / "exports" / f"{eid}.jsonl"
    try:
        _check_paths(root, eid)
        prepare_private_data_dir(root)
        with closing(FileLease(root / ".review.lock")):
            metadata = store.read_metadata(eid)
            if not metadata or metadata.id != eid or metadata.kind != "conversation":
                raise ReviewError("Only local conversations can be reviewed.")
            data = _load(state)
            if action == "status":
                return data.status()
            if action == "review":
                return data.review(int(value or 1))
            if action == "export":
                return _export(data, export)
            previously_approved = data.approved_count()
            result = _change(
                data, action, value, turn_id, history, usage_path(store, eid)
            )
            if data.approved_count() < previously_approved and export.exists():
                export.unlink()
                result = Result(
                    result.message
                    + " The old export was removed. Export remaining approvals again.",
                    page=result.page,
                )
            # Preserve the operator's review order across pages and restarts.
            write_private_text(
                state,
                data.model_dump_json() + "\n",
                managed_parent=root,
                prefix=".feedback-",
            )
            return result
    except OSError:
        raise ReviewError(
            "Local feedback storage is busy or unavailable. Try again."
        ) from None


def forget_training(base: Path, eid: str) -> None:
    """Remove this conversation's private feedback and managed export on deletion."""
    root = base / "training"
    if not _LOCAL_ID.fullmatch(eid) or not root.exists():
        return
    _check_paths(root, eid)
    with closing(FileLease(root / ".review.lock")):
        (root / "exports" / f"{eid}.jsonl").unlink(missing_ok=True)
        (root / f"{eid}.json").unlink(missing_ok=True)
