"""Where an installed skill came from, stored inside its own directory."""

import hashlib
import json
import re
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from kerkov.core.compliance.profile_sources import COMMIT_PATTERN, ProfileSource
from kerkov.core.logging.logger_factory import get_logger

logger = get_logger("SkillInstallRecord")

RECORD_NAME = ".kerkov-source.json"
MAX_RECORD_BYTES = 1024 * 1024
SHORT_COMMIT_CHARS = 12
REF_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,254}")


def installed_skills_dir() -> Path:
    """Kerkov's own install root; the shared agent directories are never written."""
    return Path.home() / ".kerkov" / "installed-skills"


class InstallRecord(BaseModel):
    """The reviewed source of an installed skill and the content it had."""

    version: Literal[1] = 1
    name: str
    url: str
    # The branch, tag or commit asked for; None follows the default branch.
    ref: Optional[str] = Field(default=None, pattern=REF_PATTERN)
    commit: str
    # The skill's directory in the repository; empty for the repository root.
    path: str = Field(default="", max_length=1024)
    installed_at: str = Field(max_length=64)
    files: dict[str, str]

    @field_validator("url")
    @classmethod
    def _canonical_url(cls, value: str) -> str:
        source = ProfileSource.parse(value)
        if source.ref is not None:
            raise ValueError("must be a repository URL")
        return source.url

    @field_validator("commit")
    @classmethod
    def _full_commit(cls, value: str) -> str:
        if not COMMIT_PATTERN.fullmatch(value):
            raise ValueError("must be a full commit")
        return value

    @property
    def source(self) -> ProfileSource:
        return ProfileSource.parse(self.url)

    @property
    def label(self) -> str:
        """`owner/repository@commit`, short enough for a listing."""
        source = self.source
        commit = self.commit[:SHORT_COMMIT_CHARS]
        return f"{source.owner}/{source.repository}@{commit}"

    @property
    def tree_url(self) -> str:
        """The reviewed files on GitHub."""
        return f"{self.url}/tree/{self.commit}" + (f"/{self.path}" if self.path else "")


def hash_files(directory: Path) -> dict[str, str]:
    """SHA-256 of every file under a skill, keyed by its relative POSIX path."""
    return {
        path.relative_to(directory)
        .as_posix(): hashlib.sha256(path.read_bytes())
        .hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path != directory / RECORD_NAME
    }


def read_record(directory: Path) -> Optional[InstallRecord]:
    """The skill's record, or None when Kerkov did not install it."""
    path = directory / RECORD_NAME
    try:
        if path.is_symlink() or path.stat().st_size > MAX_RECORD_BYTES:
            return None
        return InstallRecord.model_validate(
            json.loads(path.read_text(encoding="utf-8"))
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        logger.warning(f"Ignoring unusable install record {path}: {exc}")
        return None


def local_edits(directory: Path, record: InstallRecord) -> list[str]:
    """Files added, changed or removed since the skill was installed."""
    return edited_files(hash_files(directory), record)


def edited_files(current: dict[str, str], record: InstallRecord) -> list[str]:
    """`local_edits` for files already hashed with `hash_files`."""
    return sorted(
        path
        for path in current.keys() | record.files.keys()
        if current.get(path) != record.files.get(path)
    )
