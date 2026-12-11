"""Validating the settings a saved engagement records before restoring them.

Separate from `kerkov_cli` so the message handlers it imports can catch this.
"""

from typing import Any, Optional

from kerkov.core.engagement.engagement_store import EngagementStore, Engangement
from kerkov.core.workflows.registry import WORKFLOW_DEFINITIONS, engagement_workflow


class EngagementRestoreError(Exception):
    """A saved engagement cannot be read or names a setting this build lacks."""


def load_saved_engagement(
    store: EngagementStore, engagement_id: str
) -> Optional[Engangement]:
    """Load through `store`, reporting an unreadable transcript as a restore error.

    Loading makes the engagement `store`'s active one, so validate a candidate
    through a throwaway `EngagementStore` and load it into the live store only
    once it is accepted.
    """
    try:
        return store.load_engagement(engagement_id)
    # A damaged transcript can fail in as many ways as its JSON can be wrong.
    except Exception as exc:
        raise EngagementRestoreError(
            f"Engagement '{engagement_id}' could not be read "
            f"({type(exc).__name__}: {exc})."
        ) from exc


def restored_setting(
    enum_cls: Any,
    saved: str,
    engagement_id: str,
    label: str,
    *,
    by_name: bool = False,
) -> Any:
    """Look a persisted setting up in its enum, or say what is wrong with it."""
    try:
        return enum_cls[saved.upper()] if by_name else enum_cls(saved)
    except (KeyError, ValueError):
        known = ", ".join(m.value for m in enum_cls)
        raise EngagementRestoreError(
            f"Engagement '{engagement_id}' records {label} '{saved}', which this "
            f"build does not have. Known values: {known}."
        ) from None


def restored_workflow(saved: Optional[str], engagement_id: str) -> Optional[str]:
    """Validate a saved engagement workflow name, or say what is wrong with it."""
    if saved is None or engagement_workflow(saved) is not None:
        return saved
    known = [d.name for d in WORKFLOW_DEFINITIONS if d.engagement_scoped]
    raise EngagementRestoreError(
        f"Engagement '{engagement_id}' records workflow '{saved}', which this "
        f"build does not have. Known values: {', '.join(known)}."
    )
