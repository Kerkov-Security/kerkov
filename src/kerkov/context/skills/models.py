"""
Pydantic models for the skills framework.
"""

from enum import Enum
from typing import Optional

from pydantic import BaseModel, field_validator

from kerkov.context.skills.install_record import InstallRecord


class IneligibilityReason(str, Enum):
    """Reasons a skill cannot currently be loaded/run."""

    MISSING_BINS = "missing_bins"
    NEEDS_ELEVATION = "needs_elevation"


class RequiresSpec(BaseModel):
    """Runtime requirements for a skill."""

    bins: Optional[list[str]] = None
    elevated: Optional[bool] = None
    credentials: Optional[list[str]] = None


class KerkovMetadata(BaseModel):
    """Security-domain metadata under metadata.kerkov."""

    category: Optional[str] = None
    tactic: Optional[str] = None
    mitre: Optional[list[str]] = None
    difficulty: Optional[str] = None
    platforms: Optional[list[str]] = None
    tags: Optional[list[str]] = None
    products: Optional[list[str]] = None
    vuln_classes: Optional[list[str]] = None
    cves: Optional[list[str]] = None
    lab_sources: Optional[list[str]] = None
    safe_verification: Optional[bool] = None
    requires: Optional[RequiresSpec] = None

    @field_validator("mitre", mode="before")
    @classmethod
    def _normalize_mitre(cls, value):
        if value is None:
            return None
        if isinstance(value, str):
            return [value]
        return value


class SkillRoot(BaseModel):
    """A directory scanned for SKILL.md files."""

    label: str
    path: str
    # Implicit roots are absent on most installs; missing ones are not warned about.
    optional: bool = False


class SkillCollision(BaseModel):
    """A skill name found in more than one root, and the root that won."""

    name: str
    selected_source: str
    selected_path: str
    shadowed_source: str
    shadowed_path: str

    def describe(self) -> str:
        """One plain-text line naming the hidden file and the one in use."""
        return (
            f"'{self.name}' in {self.shadowed_path} ({self.shadowed_source}) is "
            f"shadowed by {self.selected_path} ({self.selected_source})"
        )


class SkillReload(BaseModel):
    """What changed between two scans of the same skill directories."""

    added: list[str] = []
    changed: list[str] = []
    removed: list[str] = []
    shadowed: list[SkillCollision] = []
    problems: list[str] = []
    prompt_updated: bool = False

    def lines(self) -> list[str]:
        """The report as plain text, one fact per line."""
        lines = [
            f"{label}: {', '.join(names)}"
            for label, names in (
                ("Added", self.added),
                ("Changed", self.changed),
                ("Removed", self.removed),
            )
            if names
        ]
        lines += [f"Shadowed: {collision.describe()}" for collision in self.shadowed]
        if not lines:
            lines.append("No skills changed.")
        lines += [f"Problem: {problem}" for problem in self.problems]
        if self.prompt_updated:
            lines.append(
                "The skill catalog in the system prompt changed; the next request "
                "rebuilds the provider's prompt cache."
            )
        return lines


class SkillEntry(BaseModel):
    """A parsed skill from a SKILL.md file."""

    name: str
    description: str
    user_invocable: bool = True
    disable_model_invocation: bool = False
    kerkov: Optional[KerkovMetadata] = None
    file_path: str
    skill_dir: str
    content: str
    source: str = "skills"
    source_root: str = ""
    # Where the scan found it, before links are resolved.
    listed_path: str = ""
    # Set only for a skill Kerkov installed.
    origin: Optional[InstallRecord] = None
    compatibility: Optional[str] = None
    license: Optional[str] = None
    # Reported when Kerkov lacks a tool; never grants permission to use one.
    allowed_tools: list[str] = []

    @property
    def requirements_declared(self) -> bool:
        """Whether the skill names what Kerkov can check, even if that is nothing."""
        return self.kerkov is not None and self.kerkov.requires is not None


class EligibilityResult(BaseModel):
    """Result of checking whether a skill's runtime requirements are satisfied."""

    eligible: bool
    reasons: list[IneligibilityReason] = []
    missing_bins: list[str] = []
