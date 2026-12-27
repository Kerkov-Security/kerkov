"""Plain-text skill listings shared by `skill_lookup` and the web console."""

from pathlib import Path
from typing import Collection, Optional

from kerkov.context.skills.compatibility import (
    UNDECLARED_REQUIREMENTS,
    compatibility_notes,
    ineligibility_text,
)
from kerkov.context.skills.install_record import local_edits
from kerkov.context.skills.models import SkillEntry
from kerkov.context.skills.skill_manager import PRIMARY_ROOT_LABEL, SkillManager


def source_label(entry: SkillEntry) -> str:
    """The root a skill came from, with the revision of one Kerkov installed."""
    if entry.origin is None:
        return entry.source
    try:
        edited = bool(local_edits(Path(entry.skill_dir), entry.origin))
    except OSError:
        return f"{entry.source}, {entry.origin.label}, unreadable"
    return f"{entry.source}, {entry.origin.label}{', edited locally' if edited else ''}"


def source_tag(entry: SkillEntry) -> str:
    """Name the root an externally installed skill came from."""
    if entry.source == PRIMARY_ROOT_LABEL:
        return ""
    return f" (source: {source_label(entry)})"


def describe_skill(
    manager: SkillManager,
    entry: SkillEntry,
    tool_names: Optional[Collection[str]] = None,
) -> str:
    """One listing entry: what the skill is and what is known about running it."""
    difficulty = ""
    if entry.kerkov and entry.kerkov.difficulty:
        difficulty = f" [{entry.kerkov.difficulty}]"
    status = ineligibility_text(manager.check_eligibility(entry))
    if not entry.requirements_declared:
        status = UNDECLARED_REQUIREMENTS
    line = (
        f"- {entry.name}: {entry.description}{difficulty}"
        f"{f' ({status})' if status else ''}{source_tag(entry)}"
    )
    return "\n  ".join([line, *compatibility_notes(entry, tool_names)])


def describe_catalog(
    manager: SkillManager, tool_names: Optional[Collection[str]] = None
) -> str:
    """Every skill in use, then each file hidden by one of the same name."""
    lines = [
        describe_skill(manager, entry, tool_names) for entry in manager.list_skills()
    ]
    collisions = manager.collisions()
    if collisions:
        lines.append("")
        lines.extend(f"Shadowed: {c.describe()}" for c in collisions)
    return "\n".join(lines)
