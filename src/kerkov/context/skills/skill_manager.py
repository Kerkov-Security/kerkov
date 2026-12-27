"""
SkillManager — discovery, parsing, indexing, and search for SKILL.md files.
"""

import copy
import errno
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

import yaml

from kerkov.context.skills.compatibility import (
    MAX_COMPATIBILITY_CHARS,
    MAX_DESCRIPTION_CHARS,
    MAX_LABEL_CHARS,
    ineligibility_text,
    optional_text,
    parse_allowed_tools,
    plain_text,
)
from kerkov.context.skills.install_record import installed_skills_dir, read_record
from kerkov.context.skills.models import (
    EligibilityResult,
    IneligibilityReason,
    KerkovMetadata,
    RequiresSpec,
    SkillCollision,
    SkillEntry,
    SkillReload,
    SkillRoot,
)
from kerkov.context.skills.skill_retriever import SkillRetriever
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.process.shell_wrap import default_shell
from kerkov.core.project_paths import (
    bundled_asset_path,
    find_project_root,
    resolve_project_dir,
)
from kerkov.utils.privileges import is_process_elevated

logger = get_logger("SkillManager")

SKILL_CATALOG_HEADING = "SKILLS CATALOG:"
MAX_SKILL_FILE_BYTES = 256_000
MAX_SKILLS_LOADED = 200
MAX_SKILLS_IN_PROMPT = 100
MAX_SKILLS_PROMPT_CHARS = 20_000
MAX_CATALOG_DESC_CHARS = 80
MAX_SKILL_NAME_CHARS = 64
MAX_PROBLEMS_REPORTED = 20
MAX_PROBLEM_CHARS = 500

# Narrow enough that a name stays usable as a `/skill <name>` argument and in
# prompt text, wide enough for the Agent Skills naming convention.
SKILL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# The skills CLI's `universal` target inside a Kerkov checkout.
AGENTS_SKILLS_SUBDIR = Path(".agents") / "skills"

PRIMARY_ROOT_LABEL = "skills"
PROJECT_ROOT_LABEL = "project-agents"
EXTERNAL_ROOT_LABEL = "external"
INSTALLED_ROOT_LABEL = "installed"
GLOBAL_ROOT_LABEL = "global-agents"


def global_skill_dirs() -> list[str]:
    """The operator's own skill directories, shared with other AI agents.

    The skills CLI installs `-g` skills into the first; its documentation names
    the second for the `universal` target.
    """
    config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    # A relative value would follow the launch directory, which may be a target.
    if not Path(config_home).is_absolute():
        config_home = "~/.config"
    return ["~/.agents/skills", f"{config_home}/agents/skills"]


class SkillManager:
    """Discovers, parses, and indexes SKILL.md files from one or more skill roots."""

    def __init__(
        self,
        skills_dir: Optional[str] = None,
        extra_dirs: Optional[list[str]] = None,
        include_global: bool = False,
        include_installed: bool = False,
    ):
        self._roots = self._resolve_roots(
            skills_dir, extra_dirs, include_global, include_installed
        )
        self._load({})

    def _load(self, previous: dict[str, SkillEntry]) -> None:
        """Scan into fresh state; `previous` stands in for roots that fail to read."""
        self._skills: dict[str, SkillEntry] = {}
        self._collisions: list[SkillCollision] = []
        self._problems: list[str] = []
        self._scan(previous)
        self._retriever = SkillRetriever(list(self._skills.values()))

    def reloaded(self) -> tuple["SkillManager", SkillReload]:
        """Scan the same roots again into a new manager and say what changed.

        This manager stays as it was, for agents that started with it.
        """
        fresh = copy.copy(self)
        fresh._load(self._skills)
        old, new = self._skills, fresh._skills
        changed = []
        for name, entry in new.items():
            if name in old and entry != old[name]:
                moved = entry.file_path != old[name].file_path
                changed.append(f"{name} (now {entry.file_path})" if moved else name)
        return fresh, SkillReload(
            added=[name for name in new if name not in old],
            changed=changed,
            removed=[name for name in old if name not in new],
            shadowed=[c for c in fresh._collisions if c not in self._collisions],
            problems=fresh.problems(),
        )

    def problems(self) -> list[str]:
        """Directories and skills the scan had to skip, and why."""
        hidden = len(self._problems) - MAX_PROBLEMS_REPORTED
        shown = self._problems[:MAX_PROBLEMS_REPORTED]
        return shown + ([f"{hidden} more; see the log"] if hidden > 0 else [])

    def _skip(self, message: str) -> None:
        """Log why something was left out, and keep it for the reload report."""
        logger.warning(message)
        self._problems.append(plain_text(message, MAX_PROBLEM_CHARS))

    @staticmethod
    def _resolve_roots(
        skills_dir: Optional[str],
        extra_dirs: Optional[list[str]],
        include_global: bool,
        include_installed: bool,
    ) -> list[SkillRoot]:
        """Order the roots to scan: shipped, configured, installed, then global.

        Precedence is first-wins, so an external skill can never replace a
        shipped playbook of the same name. No root depends on the launch
        directory: a target repository met during an engagement is never scanned.
        """
        roots: list[SkillRoot] = []
        seen: set[Path] = set()

        def add(label: str, path: object, optional: bool = False) -> None:
            # expanduser() raises for an unknown `~user` and path operations can
            # fail on an inaccessible location; one unusable root must not stop
            # the others from being scanned.
            try:
                candidate = Path(str(path)).expanduser()
            except (OSError, RuntimeError, ValueError) as e:
                logger.warning(f"Skipping unusable skill root {path}: {e}")
                return
            try:
                candidate = candidate.resolve()
            except (OSError, RuntimeError, ValueError):
                pass
            if candidate in seen:
                return
            seen.add(candidate)
            roots.append(SkillRoot(label=label, path=str(candidate), optional=optional))

        if skills_dir is not None:
            add(PRIMARY_ROOT_LABEL, skills_dir)
        else:
            add(PRIMARY_ROOT_LABEL, resolve_project_dir("skills", Path(__file__)))
            checkout = find_project_root()
            if checkout is not None:
                add(
                    PROJECT_ROOT_LABEL,
                    checkout / AGENTS_SKILLS_SUBDIR,
                    optional=True,
                )

        for raw in extra_dirs or []:
            text = str(raw).strip()
            if text:
                add(EXTERNAL_ROOT_LABEL, text)

        if include_installed:
            add(INSTALLED_ROOT_LABEL, installed_skills_dir(), optional=True)

        if include_global:
            for path in global_skill_dirs():
                add(GLOBAL_ROOT_LABEL, path, optional=True)

        return roots

    def _scan(self, previous: dict[str, SkillEntry]) -> None:
        """Scan every root in order and merge the parsed skills into one catalog."""
        for root in self._roots:
            if len(self._skills) >= MAX_SKILLS_LOADED:
                self._skip(
                    f"Reached max skills limit ({MAX_SKILLS_LOADED}), "
                    f"skipping remaining roots"
                )
                break
            self._scan_root(root, previous)

        logger.info(
            f"Loaded {len(self._skills)} skill(s) from "
            f"{len(self._roots)} root(s): "
            f"{', '.join(root.path for root in self._roots)}"
        )

    def _scan_root(self, root: SkillRoot, previous: dict[str, SkillEntry]) -> None:
        """Parse one root's skills, then merge them without displacing earlier roots."""
        root_path = Path(root.path)
        try:
            children = sorted(root_path.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            message = f"Skills directory not found: {root_path}"
            if root.optional:
                logger.debug(message)
            else:
                self._skip(message)
            return
        except (OSError, RuntimeError, ValueError) as e:
            self._skip(f"Cannot read skills directory {root_path}: {e}")
            # Its contents are unknown, not gone. Dropping them would also let a
            # later root take over the name of a shipped playbook.
            for name, known in previous.items():
                if known.source_root == root.path:
                    self._skills.setdefault(name, known)
            return

        found: dict[str, SkillEntry] = {}
        for child in children:
            # Only entries this root contributes count: a shadowed name adds
            # nothing to the catalog and must not consume the remaining budget.
            if len(self._skills) + len(found) >= MAX_SKILLS_LOADED:
                self._skip(
                    f"Reached max skills limit ({MAX_SKILLS_LOADED}), "
                    f"skipping remaining skills in {root_path}"
                )
                break

            skill_file = child / "SKILL.md"
            try:
                if not self._has_skill_file(child):
                    if child.is_symlink() and not child.exists():
                        self._skip(f"Skipping broken skill symlink: {child}")
                    elif skill_file.is_symlink():
                        self._skip(f"Skipping broken SKILL.md symlink: {skill_file}")
                    continue
                entry = self._parse_skill_file(skill_file, root)
            except (OSError, ValueError) as e:
                self._skip(f"Cannot read skill {child}: {e}")
                # As for a whole root: unknown is not gone.
                entry = next(
                    (k for k in previous.values() if k.listed_path == str(skill_file)),
                    None,
                )
            if entry is None:
                continue

            existing = self._skills.get(entry.name)
            if existing is not None:
                # Installers link one copy into several roots; that hides nothing.
                if existing.file_path != entry.file_path:
                    self._record_collision(existing, entry)
                continue

            duplicate = found.get(entry.name)
            if duplicate is not None:
                self._skip(
                    f"Duplicate skill name '{entry.name}' from {skill_file}, "
                    f"overwriting previous from {duplicate.file_path}"
                )
            found[entry.name] = entry

        self._skills.update(found)

    @staticmethod
    def _has_skill_file(directory: Path) -> bool:
        """Whether a SKILL.md is there; raises when that cannot be determined."""
        skill_file = directory / "SKILL.md"
        if skill_file.is_file():
            return True
        try:
            # From Python 3.14, is_file() answers False for a denied directory.
            skill_file.stat()
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as e:
            if e.errno != errno.ELOOP:
                raise
        return False

    def _record_collision(self, selected: SkillEntry, shadowed: SkillEntry) -> None:
        """Note a skill name an earlier root already claimed."""
        self._collisions.append(
            SkillCollision(
                name=shadowed.name,
                selected_source=selected.source,
                selected_path=selected.file_path,
                shadowed_source=shadowed.source,
                shadowed_path=shadowed.file_path,
            )
        )
        logger.warning(
            f"Skill '{shadowed.name}' from {shadowed.file_path} is shadowed by "
            f"{selected.file_path} ({selected.source} root wins)"
        )

    def roots(self) -> list[SkillRoot]:
        """Return the scanned roots, highest precedence first."""
        return list(self._roots)

    def collisions(self) -> list[SkillCollision]:
        """Return skill names that another root also defined and lost."""
        return list(self._collisions)

    def _parse_skill_file(self, path: Path, root: SkillRoot) -> Optional[SkillEntry]:
        """Parse a SKILL.md file into a SkillEntry; raises when it cannot be read."""
        try:
            file_size = path.stat().st_size
            if file_size > MAX_SKILL_FILE_BYTES:
                self._skip(f"Skipping {path}: file too large ({file_size} bytes)")
                return None

            raw = path.read_text(encoding="utf-8")
            frontmatter, content = self._split_frontmatter(raw)
            if frontmatter is None:
                self._skip(f"Skipping {path}: no valid YAML frontmatter")
                return None

            meta = yaml.safe_load(frontmatter)
            if not isinstance(meta, dict):
                self._skip(f"Skipping {path}: frontmatter is not a mapping")
                return None

            name = meta.get("name")
            description = meta.get("description")
            if (
                not isinstance(name, str)
                or not name.strip()
                or not isinstance(description, str)
                or not description.strip()
            ):
                self._skip(
                    f"Skipping {path}: missing or non-string required field "
                    f"(name or description)"
                )
                return None

            name = name.strip()
            description = plain_text(description, MAX_DESCRIPTION_CHARS)
            if len(name) > MAX_SKILL_NAME_CHARS or not SKILL_NAME_PATTERN.match(name):
                self._skip(
                    f"Skipping {path}: invalid skill name {name!r} (expected at "
                    f"most {MAX_SKILL_NAME_CHARS} characters of letters, digits, "
                    f"'.', '_' or '-')"
                )
                return None

            kerkov_meta = None
            raw_metadata = meta.get("metadata", {})
            if isinstance(raw_metadata, dict):
                raw_kerkov = raw_metadata.get("kerkov")
                if isinstance(raw_kerkov, dict):
                    requires = None
                    raw_requires = raw_kerkov.get("requires")
                    # Keys Kerkov cannot check declare nothing; `{}` says the
                    # skill needs nothing.
                    if isinstance(raw_requires, dict) and (
                        not raw_requires
                        or raw_requires.keys() & RequiresSpec.model_fields.keys()
                    ):
                        requires = RequiresSpec(**raw_requires)
                    kerkov_meta = KerkovMetadata(
                        category=optional_text(
                            raw_kerkov.get("category"), MAX_LABEL_CHARS
                        ),
                        tactic=raw_kerkov.get("tactic"),
                        mitre=raw_kerkov.get("mitre"),
                        difficulty=optional_text(
                            raw_kerkov.get("difficulty"), MAX_LABEL_CHARS
                        ),
                        platforms=raw_kerkov.get("platforms"),
                        tags=raw_kerkov.get("tags"),
                        products=raw_kerkov.get("products"),
                        vuln_classes=raw_kerkov.get("vuln_classes"),
                        cves=raw_kerkov.get("cves"),
                        lab_sources=raw_kerkov.get("lab_sources"),
                        safe_verification=raw_kerkov.get("safe_verification"),
                        requires=requires,
                    )

            resolved = path.resolve()
            origin = None
            if root.label == INSTALLED_ROOT_LABEL:
                origin = read_record(resolved.parent)
            return SkillEntry(
                name=name,
                description=description,
                user_invocable=meta.get("user-invocable", True),
                disable_model_invocation=meta.get("disable-model-invocation", False),
                kerkov=kerkov_meta,
                file_path=str(resolved),
                listed_path=str(path),
                skill_dir=str(resolved.parent),
                content=content,
                source=root.label,
                source_root=root.path,
                origin=origin,
                compatibility=optional_text(
                    meta.get("compatibility"), MAX_COMPATIBILITY_CHARS
                ),
                license=optional_text(meta.get("license"), MAX_LABEL_CHARS),
                allowed_tools=parse_allowed_tools(meta.get("allowed-tools")),
            )

        except OSError:
            raise
        except yaml.YAMLError as e:
            self._skip(f"Skipping {path}: YAML parse error: {e}")
            return None
        except Exception as e:
            self._skip(f"Skipping {path}: unexpected error: {e}")
            return None

    @staticmethod
    def _split_frontmatter(raw: str) -> tuple[Optional[str], str]:
        """Split a markdown file into YAML frontmatter and body content."""
        match = re.match(
            r"\s*^---[ \t]*\r?\n(.+?)^---[ \t]*\r?\n(.*)", raw, re.DOTALL | re.MULTILINE
        )
        if not match:
            return None, raw

        frontmatter = match.group(1).strip()
        content = match.group(2).strip()
        return frontmatter, content

    def list_skills(self) -> list[SkillEntry]:
        """Return all loaded skills."""
        return list(self._skills.values())

    def load_skill(self, skill_id: str) -> Optional[str]:
        """Render runtime placeholders without changing the stored skill."""
        entry = self._skills.get(skill_id)
        if entry is None:
            return None
        if sys.platform != "win32":
            python = shlex.quote(sys.executable)
        elif default_shell() in ("powershell", "pwsh"):
            python = "& '" + sys.executable.replace("'", "''") + "'"
        else:
            python = subprocess.list2cmdline([sys.executable])
        # The package's own docs match the running version; ~/.kerkov has none.
        docs = bundled_asset_path("docs").as_posix()
        return entry.content.replace("<kerkov_python>", python).replace(
            "<kerkov_docs>", docs
        )

    def get_skill(self, skill_id: str) -> Optional[SkillEntry]:
        """Return a SkillEntry by name, or None if not found."""
        return self._skills.get(skill_id)

    def search(
        self,
        query: Optional[str] = None,
        tags: Optional[list[str]] = None,
        category: Optional[str] = None,
        difficulty: Optional[str] = None,
    ) -> list[SkillEntry]:
        """Search skills by keyword, tags, category, or difficulty.

        Delegates to SkillRetriever: synonym-expanded keyword ranking (exact
        name match first) combined with hard tag/category/difficulty filters.
        Returns empty when no query and no filters are given.
        """
        ranked = self._retriever.rank(
            query, tags=tags, category=category, difficulty=difficulty
        )
        return [entry for _, entry in ranked]

    def check_eligibility(self, entry: SkillEntry) -> EligibilityResult:
        """Check whether a skill's runtime requirements (bins, elevation) are satisfied."""
        requires = entry.kerkov.requires if entry.kerkov else None

        missing = (
            [b for b in (requires.bins or []) if shutil.which(b) is None]
            if requires
            else []
        )

        reasons: list[IneligibilityReason] = []
        if missing:
            reasons.append(IneligibilityReason.MISSING_BINS)
        if requires and requires.elevated and not is_process_elevated():
            reasons.append(IneligibilityReason.NEEDS_ELEVATION)

        return EligibilityResult(
            eligible=not reasons,
            reasons=reasons,
            missing_bins=missing,
        )

    def get_catalog_summary(self) -> str:
        """Build a thin skill catalog (name + one-liner) for prompt injection.

        A table of contents only: full descriptions and instructions are
        pulled on demand through skill_lookup, so prompt size stays flat as
        the skill library grows.
        """
        if not self._skills:
            return ""

        lines = [
            SKILL_CATALOG_HEADING,
            "Before applying a technique one of these covers, or answering a question "
            "about Kerkov itself, load its full instructions with `skill_lookup` "
            '(action "load").',
        ]

        count = 0
        total_chars = 0
        for entry in self._skills.values():
            if entry.disable_model_invocation:
                continue
            if count >= MAX_SKILLS_IN_PROMPT:
                break

            one_liner = entry.description.splitlines()[0] if entry.description else ""
            if len(one_liner) > MAX_CATALOG_DESC_CHARS:
                one_liner = one_liner[: MAX_CATALOG_DESC_CHARS - 1].rstrip() + "…"

            line = f"- {entry.name}: {one_liner}{self._eligibility_tag(entry)}"

            if total_chars + len(line) > MAX_SKILLS_PROMPT_CHARS:
                lines.append(f"  ... and {len(self._skills) - count} more skills")
                break

            lines.append(line)
            total_chars += len(line)
            count += 1

        return "\n".join(lines)

    def _eligibility_tag(self, entry: SkillEntry) -> str:
        """Render difficulty and any ineligibility hints as an inline suffix."""
        difficulty_tag = ""
        if entry.kerkov and entry.kerkov.difficulty:
            difficulty_tag = f" [{entry.kerkov.difficulty}]"

        unmet = ineligibility_text(self.check_eligibility(entry))
        return f"{difficulty_tag} ({unmet})" if unmet else difficulty_tag
