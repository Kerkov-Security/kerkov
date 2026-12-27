"""Install, update and remove skills from public GitHub repositories.

Every change is prepared in a staging directory and reviewed by the operator before
one rename publishes it. Nothing here runs a skill's files or installs what they need.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import gzip
import io
import re
import shutil
import tarfile
import time
import uuid
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, AsyncIterator, Callable, Iterator, Optional, TypeVar
from urllib.parse import unquote, urlsplit

import yaml

from kerkov.context.skills.compatibility import visible_text
from kerkov.context.skills.install_record import (
    RECORD_NAME,
    REF_PATTERN,
    InstallRecord,
    edited_files,
    hash_files,
    installed_skills_dir,
    read_record,
)
from kerkov.context.skills.models import SkillEntry
from kerkov.context.skills.skill_manager import (
    GLOBAL_ROOT_LABEL,
    INSTALLED_ROOT_LABEL,
    SkillManager,
)
from kerkov.core.compliance.profile_sources import COMMIT_PATTERN, ProfileSource
from kerkov.core.github_repositories import GitHubRepositories
from kerkov.core.private_files import FileLease, prepare_private_data_dir

T = TypeVar("T")

MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 20_000
MAX_SKILL_FILES = 500
MAX_SKILL_BYTES = 10 * 1024 * 1024
MAX_DIFF_LINES = 200
MAX_CHOICES_SHOWN = 40
STALE_STAGE_SECONDS = 24 * 60 * 60

# `/skill <word>` runs these, so a skill of that name could not be loaded.
RESERVED_NAMES = frozenset({"install", "list", "reload", "remove", "search", "update"})
SCRIPT_SUFFIXES = frozenset(
    ".bash .bat .cjs .cmd .exe .fish .go .jar .js .lua .mjs .php .pl .ps1 .psm1 .py "
    ".rb .rs .sh .ts .vbs .zsh".split()
)
_UNSAFE_PATH = re.compile(r'[\x00-\x1f\x7f\\:*?"<>|]|[. ](?:/|$)|(?:^|/)\.\.?(?:/|$)')


class SkillInstallError(ValueError):
    """A problem the operator can act on; the installed skills are unchanged."""


@dataclass(frozen=True)
class SkillSource:
    """A repository, and optionally a ref and directory within it."""

    repository: ProfileSource
    ref: Optional[str] = None
    path: str = ""

    @classmethod
    def parse(cls, text: str) -> SkillSource:
        """Read `owner/repo` or a GitHub URL, including one to a skill's directory."""
        if re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", text):
            text = f"https://github.com/{text}"
        parsed = urlsplit(text)
        parts = unquote(parsed.path).strip("/").split("/")
        ref, path = None, ""
        if len(parts) > 3 and parts[2] == "tree":
            ref, path = parts[3], "/".join(parts[4:])
            text = parsed._replace(path="/".join(parts[:2])).geturl()
        if path and _UNSAFE_PATH.search(path):
            raise SkillInstallError("The skill's directory in that URL is not usable")
        try:
            repository = ProfileSource.parse(text)
        except ValueError:
            raise SkillInstallError(
                "Give a public GitHub repository as owner/repo, "
                "https://github.com/owner/repo, or the /tree/<ref>/<path> URL of a "
                "skill's directory"
            ) from None
        return cls(repository, _checked_ref(ref), path)


@dataclass
class SkillChange:
    """A staged skill waiting for the operator's decision."""

    record: InstallRecord
    entry: SkillEntry
    stage: Path
    sizes: dict[str, int]
    scripts: list[str]
    previous: Optional[InstallRecord] = None
    # Hashes of the installed files this change replaces, as they were reviewed.
    replaces: dict[str, str] = field(default_factory=dict)
    edits: list[str] = field(default_factory=list)
    diff: list[str] = field(default_factory=list)

    @property
    def compare_url(self) -> Optional[str]:
        """GitHub's own view of an update, when both commits are in one repository."""
        if self.previous is None:
            return None
        return (
            f"{self.record.url}/compare/{self.previous.commit}...{self.record.commit}"
        )


@dataclass(frozen=True)
class _ArchivedFile:
    content: bytes
    executable: bool


@dataclass
class _Repository:
    """A downloaded repository, held in memory until one skill is chosen."""

    files: dict[str, _ArchivedFile]
    links: set[str]


async def _finish(function: Callable[..., T], *args: Any) -> T:
    """Run disk work to its end even when cancelled, so none is left half done."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await task
        raise


def _checked_ref(ref: Optional[str]) -> Optional[str]:
    if ref is None:
        return None
    if not REF_PATTERN.fullmatch(ref) or ".." in ref:
        raise SkillInstallError(f"{ref!r} is not a branch, tag or commit name")
    return ref


def _read_archive(raw: bytes) -> _Repository:
    """Read a GitHub tarball in memory, noting links instead of following them."""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
            expanded = compressed.read(MAX_EXPANDED_BYTES + 1)
        if len(expanded) > MAX_EXPANDED_BYTES:
            raise SkillInstallError("The repository is too large to read")
        repository = _Repository({}, set())
        with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as archive:
            for count, member in enumerate(archive, 1):
                if count > MAX_ARCHIVE_ENTRIES:
                    raise SkillInstallError("The repository has too many files to read")
                # GitHub puts everything under one `<owner>-<repo>-<commit>/`.
                path = "/".join(PurePosixPath(member.name).parts[1:])
                if member.issym() or member.islnk():
                    repository.links.add(path)
                elif member.isfile():
                    handle = archive.extractfile(member)
                    if handle is None:
                        raise SkillInstallError("The repository archive is incomplete")
                    repository.files[path] = _ArchivedFile(
                        handle.read(), bool(member.mode & 0o111)
                    )
        return repository
    except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
        raise SkillInstallError("The repository archive could not be read") from exc


def _declared_name(content: bytes) -> Optional[str]:
    try:
        frontmatter, _ = SkillManager._split_frontmatter(content.decode("utf-8"))
        meta = yaml.safe_load(frontmatter) if frontmatter else None
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError):
        return None
    name = meta.get("name") if isinstance(meta, dict) else None
    return name.strip() if isinstance(name, str) else None


def _find_skills(repository: _Repository, below: str) -> dict[str, str]:
    """Map each skill directory at or under `below` to the name it declares."""
    found = {}
    for path, file in repository.files.items():
        parent, _, filename = path.rpartition("/")
        inside = not below or parent == below or parent.startswith(below + "/")
        if filename == "SKILL.md" and inside:
            name = _declared_name(file.content)
            if name:
                found[parent] = name
    return dict(sorted(found.items()))


def _choose_skill(found: dict[str, str], wanted: Optional[str]) -> str:
    """The directory to install, or an error listing what there is to choose from."""
    if not found:
        raise SkillInstallError("No SKILL.md with a name was found there")
    matches = [path for path, name in found.items() if wanted in (None, name)]
    if len(matches) == 1:
        return matches[0]
    listed = {path: found[path] for path in matches} or found
    lines = [
        visible_text(f"  {name}  ({path or 'repository root'})")
        for path, name in list(listed.items())[:MAX_CHOICES_SHOWN]
    ]
    if len(listed) > MAX_CHOICES_SHOWN:
        lines.append(f"  and {len(listed) - MAX_CHOICES_SHOWN} more")
    if not matches:
        problem = f"No skill named {wanted!r} there. Available:"
    elif wanted is None:
        problem = "That holds several skills. Add the name of one:"
    else:
        problem = f"{wanted!r} is in several places. Use the URL of one directory:"
    raise SkillInstallError("\n".join([problem, *lines]))


def _skill_files(repository: _Repository, path: str) -> dict[str, _ArchivedFile]:
    """One skill's files by relative path, refusing any it could not write safely."""
    prefix = f"{path}/" if path else ""
    if any(link.startswith(prefix) for link in repository.links):
        raise SkillInstallError(
            "The skill contains symbolic links, which Kerkov does not install"
        )
    files = {
        name[len(prefix) :]: file
        for name, file in repository.files.items()
        if name.startswith(prefix)
    }
    if len(files) > MAX_SKILL_FILES:
        raise SkillInstallError(f"The skill has more than {MAX_SKILL_FILES} files")
    if sum(len(file.content) for file in files.values()) > MAX_SKILL_BYTES:
        raise SkillInstallError(
            f"The skill is larger than {MAX_SKILL_BYTES // (1024 * 1024)} MiB"
        )
    for name in files:
        if _UNSAFE_PATH.search(name) or name.lower() == RECORD_NAME:
            raise SkillInstallError(f"The skill has an unusable file name: {name!r}")
    if len({name.lower() for name in files}) != len(files):
        raise SkillInstallError("The skill has file names that differ only in case")
    return files


def _is_script(name: str, file: _ArchivedFile) -> bool:
    return (
        file.executable
        or PurePosixPath(name).suffix.lower() in SCRIPT_SUFFIXES
        or file.content.startswith(b"#!")
    )


def _text_lines(content: Optional[bytes]) -> Optional[list[str]]:
    """Displayable lines, or None for binary content."""
    try:
        text = (content or b"").decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\x00" in text:
        return None
    return [visible_text(line.expandtabs(4)) for line in text.splitlines()]


def _diff(old: dict[str, bytes], new: dict[str, bytes]) -> list[str]:
    """A bounded unified diff between two versions of a skill."""
    lines: list[str] = []
    for name in sorted(old.keys() | new.keys()):
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        state = "added" if before is None else "removed" if after is None else "changed"
        lines.append(visible_text(f"{state}: {name}"))
        before_lines, after_lines = _text_lines(before), _text_lines(after)
        if before_lines is None or after_lines is None:
            lines.append("  (binary)")
            continue
        body = list(difflib.unified_diff(before_lines, after_lines, lineterm="", n=2))
        lines.extend(body[2:])
    hidden = len(lines) - MAX_DIFF_LINES
    if hidden > 0:
        lines[MAX_DIFF_LINES:] = [f"… {hidden} more lines"]
    return lines


class SkillInstaller:
    """Owns Kerkov's install root. Skills in any other directory are never touched."""

    def __init__(
        self,
        root: Optional[Path] = None,
        remote: Optional[GitHubRepositories] = None,
    ) -> None:
        self.root = root or installed_skills_dir()
        self._remote = remote or GitHubRepositories()

    def record(self, name: str) -> InstallRecord:
        """The record of a skill Kerkov installed; anything else is refused."""
        directory = self.root / name
        record = None
        # A name such as `..` must not reach outside the root.
        if name in self._names() and not directory.is_symlink():
            record = read_record(directory)
        if record is None or record.name != name:
            raise SkillInstallError(
                f"Kerkov did not install a skill named {name!r}, so it will not "
                "change one"
            )
        return record

    def _names(self) -> set[str]:
        try:
            return {path.name for path in self.root.iterdir() if path.is_dir()}
        except OSError:
            return set()

    @contextlib.asynccontextmanager
    async def install(
        self,
        source: SkillSource,
        name: Optional[str],
        ref: Optional[str],
        catalog: SkillManager,
    ) -> AsyncIterator[SkillChange]:
        """Stage a new skill for review; leaving the context discards the stage."""
        ref = _checked_ref(ref) or source.ref
        async with self._staged(source, name, ref) as change:
            self._check_name(change.record.name, catalog)
            yield change

    @contextlib.asynccontextmanager
    async def update(
        self, name: str, ref: Optional[str] = None
    ) -> AsyncIterator[Optional[SkillChange]]:
        """Stage the skill's current upstream version, or None if there is none newer."""
        previous = await _finish(self.record, name)
        wanted = _checked_ref(ref) or previous.ref
        if ref is None and wanted and COMMIT_PATTERN.fullmatch(wanted):
            raise SkillInstallError(
                f"{name} is pinned to commit {wanted}. Name a branch, tag or commit "
                f"with --ref to move it"
            )
        source = SkillSource(previous.source, wanted, previous.path)
        async with self._staged(source, name, wanted, previous) as change:
            yield change

    @contextlib.asynccontextmanager
    async def _staged(
        self,
        source: SkillSource,
        name: Optional[str],
        ref: Optional[str],
        previous: Optional[InstallRecord] = None,
    ) -> AsyncIterator[Any]:
        repository = source.repository
        pinned = ProfileSource(repository.owner, repository.repository, ref)
        try:
            commit = await self._remote.resolve(pinned)
            # A new ref is worth recording even while it names the same commit.
            if previous and (commit, ref) == (previous.commit, previous.ref):
                yield None
                return
            raw = await self._remote.download_commit(
                repository, commit, MAX_ARCHIVE_BYTES
            )
        except SkillInstallError:
            raise
        except ValueError as exc:
            raise SkillInstallError(str(exc)) from exc
        container = self.root / ".staging" / uuid.uuid4().hex
        try:
            yield await _finish(
                self._stage, container, raw, source, name, ref, commit, previous
            )
        finally:
            await _finish(shutil.rmtree, container, True)

    def _stage(
        self,
        container: Path,
        raw: bytes,
        source: SkillSource,
        wanted: Optional[str],
        ref: Optional[str],
        commit: str,
        previous: Optional[InstallRecord],
    ) -> SkillChange:
        """Write the chosen skill and its record to staging, exactly as it will be."""
        repository = _read_archive(raw)
        path = _choose_skill(_find_skills(repository, source.path), wanted)
        files = _skill_files(repository, path)
        name = _declared_name(files["SKILL.md"].content) or ""
        if name.lower() in RESERVED_NAMES or name.endswith("."):
            raise SkillInstallError(f"A skill named {name!r} cannot be installed")

        prepare_private_data_dir(container)
        # Checked before the name becomes a path; `_parse` repeats it in full.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
            raise SkillInstallError(f"The skill's name {name!r} is not usable")
        stage = container / name
        for relative, file in files.items():
            target = stage / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(file.content)
            target.chmod(0o700 if file.executable else 0o600)
        parsed = SkillManager(skills_dir=str(container))
        entry = parsed.get_skill(name)
        if entry is None:
            raise SkillInstallError(
                "\n".join(parsed.problems()) or "The skill could not be read"
            )
        record = InstallRecord(
            name=name,
            url=source.repository.url,
            ref=ref,
            commit=commit,
            path=path,
            installed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            files=hash_files(stage),
        )
        (stage / RECORD_NAME).write_text(
            record.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        change = SkillChange(
            record=record,
            entry=entry,
            stage=stage,
            sizes={relative: len(file.content) for relative, file in files.items()},
            scripts=sorted(n for n, file in files.items() if _is_script(n, file)),
            previous=previous,
        )
        if previous is not None:
            current = self.root / name
            change.replaces = hash_files(current)
            change.edits = edited_files(change.replaces, previous)
            change.diff = _diff(
                {n: (current / n).read_bytes() for n in change.replaces},
                {n: file.content for n, file in files.items()},
            )
        return change

    def _check_name(self, name: str, catalog: SkillManager) -> None:
        """Refuse a skill that could not be used, or that Kerkov does not own."""
        if name.lower() in {existing.lower() for existing in self._names()}:
            raise SkillInstallError(
                f"{name} is already installed. Use /skill update {name}, or remove it "
                "first to install it from elsewhere"
            )
        existing = catalog.get_skill(name)
        if existing is not None and existing.source not in (
            INSTALLED_ROOT_LABEL,
            GLOBAL_ROOT_LABEL,
        ):
            raise SkillInstallError(
                f"{existing.file_path} already provides a skill named {name} and "
                "would hide this one"
            )

    async def apply(self, change: SkillChange) -> None:
        """Publish a reviewed change; on failure the previous version stays."""
        await _finish(self._apply, change)

    def _apply(self, change: SkillChange) -> None:
        name = change.record.name
        target = self.root / name
        with self._lease():
            if hash_files(change.stage) != change.record.files:
                raise SkillInstallError("The staged files changed during review")
            if change.previous is None:
                if target.exists():
                    raise SkillInstallError(f"{name} was installed meanwhile")
                change.stage.rename(target)
                return
            self._check_unchanged(name, change.previous, change.replaces)
            backup = self.root / ".previous" / name
            backup.parent.mkdir(exist_ok=True)
            target.rename(backup)
            try:
                change.stage.rename(target)
            except BaseException:
                backup.rename(target)
                raise
            shutil.rmtree(backup, ignore_errors=True)

    def _check_unchanged(
        self, name: str, record: InstallRecord, files: dict[str, str]
    ) -> None:
        """Refuse to discard edits made after the operator saw the review."""
        if self.record(name) != record or hash_files(self.root / name) != files:
            raise SkillInstallError(f"{name} changed during review; try again")

    async def remove(
        self, name: str, reviewed: InstallRecord, files: dict[str, str]
    ) -> None:
        """Delete a skill Kerkov installed, if its files are still those reviewed."""
        await _finish(self._remove, name, reviewed, files)

    def _remove(
        self, name: str, reviewed: InstallRecord, files: dict[str, str]
    ) -> None:
        with self._lease():
            self._check_unchanged(name, reviewed, files)
            trash = self.root / ".staging" / uuid.uuid4().hex
            trash.parent.mkdir(exist_ok=True)
            # One rename, so a failed removal cannot leave half a skill behind.
            (self.root / name).rename(trash)
            shutil.rmtree(trash, ignore_errors=True)

    async def settle(self) -> bool:
        """Restore what an interrupted update set aside; say whether it did.

        Such a skill has no directory, so nothing finds its record until then.
        """
        return await _finish(self._settle)

    def _settle(self) -> bool:
        previous = self.root / ".previous"
        if not previous.is_dir() or not any(previous.iterdir()):
            return False
        with self._lease() as restored:
            return restored

    @contextlib.contextmanager
    def _lease(self) -> Iterator[bool]:
        """Hold the root for one change, first settling one that was cut short.

        Yields whether that restored a skill.
        """
        prepare_private_data_dir(self.root)
        try:
            lease = FileLease(self.root / ".lock")
        except OSError as exc:
            raise SkillInstallError(
                "Another Kerkov session is changing installed skills; try again"
            ) from exc
        try:
            yield self._recover()
        except OSError as exc:
            raise SkillInstallError(f"Could not change {self.root}: {exc}") from exc
        finally:
            lease.close()

    def _recover(self) -> bool:
        """Restore a version set aside by an update that never finished."""
        restored = False
        previous = self.root / ".previous"
        for backup in list(previous.iterdir()) if previous.is_dir() else []:
            if (self.root / backup.name).exists():
                shutil.rmtree(backup, ignore_errors=True)
            else:
                backup.rename(self.root / backup.name)
                restored = True
        staging = self.root / ".staging"
        for stage in list(staging.iterdir()) if staging.is_dir() else []:
            # A newer one may belong to a review open in another session.
            if time.time() - stage.stat().st_mtime > STALE_STAGE_SECONDS:
                shutil.rmtree(stage, ignore_errors=True)
        return restored
