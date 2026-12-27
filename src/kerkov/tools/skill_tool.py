"""
SkillTool — LLM-invocable tool for listing, loading, and searching skills.
"""

import asyncio
import copy
from typing import Any, Callable, Collection, Dict, Optional

from pydantic import Field

from kerkov.context.skills.compatibility import join_names, load_notes
from kerkov.context.skills.listing import describe_catalog, describe_skill, source_tag
from kerkov.context.skills.models import IneligibilityReason
from kerkov.context.skills.skill_manager import SkillManager
from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.credentials import CredentialManager, CredentialPrompt
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult

# Every bundled skill fits one page. The conversation engine keeps a page whole, so
# this is also the most one load can add to history.
SKILL_PAGE_CHARS = 16_000


def _page(content: str, offset: int) -> tuple[str, Optional[int]]:
    """One page of a skill and where the next starts, broken between lines."""
    end = offset + SKILL_PAGE_CHARS
    if end >= len(content):
        return content[offset:], None
    line_end = content.rfind("\n", offset, end) + 1
    end = line_end or end
    return content[offset:end], end


class SkillToolParams(ToolParams):
    action: str = Field(description="list, load or search")
    skill_id: Optional[str] = Field(default=None, description="load: the skill's name.")
    offset: int = Field(
        default=0,
        description="load: where to continue a long skill, from the previous page.",
    )
    query: Optional[str] = Field(default=None, description="search: keywords.")
    tags: Optional[list[str]] = Field(
        default=None, description="search: only skills with these tags."
    )
    category: Optional[str] = Field(
        default=None, description="search: only this category."
    )


def use_catalog(tools: list[BaseTool], skill_manager: SkillManager) -> None:
    """Point a shared tool list at another catalog, in place.

    Agents already running hold the old tool, so they keep the catalog they
    started with; ones built from this list later get the new one.
    """
    tools[:] = [
        tool.with_catalog(skill_manager) if isinstance(tool, SkillTool) else tool
        for tool in tools
    ]


class SkillTool(BaseTool):
    """Look up skill files: list available skills, load a skill's full instructions, or search by keyword."""

    def __init__(
        self,
        skill_manager: SkillManager,
        *,
        credentials: Optional[CredentialManager] = None,
        credential_prompt: Optional[CredentialPrompt] = None,
        tool_names: Optional[Callable[[], Collection[str]]] = None,
    ):
        super().__init__(
            name="skill_lookup",
            description=(
                "Find and read skill files: step-by-step security instructions and "
                "help with Kerkov itself. load returns a skill's instructions, list "
                "every skill, search those matching a query, tags or category."
            ),
        )
        self._skill_manager = skill_manager
        self._credentials = credentials
        self._credential_prompt = credential_prompt
        self._tool_names = tool_names

    def with_catalog(self, skill_manager: SkillManager) -> "SkillTool":
        """This tool over another catalog; agents holding this one keep theirs."""
        tool = copy.copy(self)
        tool._skill_manager = skill_manager
        return tool

    def with_tool_names(self, tool_names: Callable[[], Collection[str]]) -> "SkillTool":
        """This tool for a caller that holds other tools than its owner."""
        tool = copy.copy(self)
        tool._tool_names = tool_names
        return tool

    def _registered_tools(self) -> Optional[Collection[str]]:
        return self._tool_names() if self._tool_names is not None else None

    def get_params_class(self):
        return SkillToolParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the whole tool: every call and page reads skill definitions."""
        return ApprovalScope.whole_tool()

    def validate_params(self, toolParams: SkillToolParams) -> Optional[str]:
        if toolParams.action not in ("list", "load", "search"):
            return f"Invalid action: '{toolParams.action}'. Must be 'list', 'load', or 'search'."
        if toolParams.action == "load" and not toolParams.skill_id:
            return "skill_id is required for 'load' action."
        if toolParams.offset < 0:
            return "offset must be greater than or equal to 0."
        if toolParams.action == "search" and not any(
            [toolParams.query, toolParams.tags, toolParams.category]
        ):
            return "At least one of query, tags, or category is required for 'search' action."
        return None

    async def run(self, toolParams: SkillToolParams) -> ToolResult:
        if toolParams.action == "list":
            # Listings hash installed skills to say which were edited.
            return await asyncio.to_thread(self._handle_list)
        elif toolParams.action == "load":
            return await self._handle_load(toolParams.skill_id, toolParams.offset)
        elif toolParams.action == "search":
            return await asyncio.to_thread(
                self._handle_search,
                toolParams.query,
                toolParams.tags,
                toolParams.category,
            )
        # Should not reach here due to validate_params
        return ToolResult(success=False, output="", error="Unknown action")

    def _handle_list(self) -> ToolResult:
        skills = self._skill_manager.list_skills()
        if not skills:
            return ToolResult(success=True, output="No skills available.")

        return ToolResult(
            success=True,
            output=describe_catalog(self._skill_manager, self._registered_tools()),
            metadata={"count": len(skills)},
        )

    async def _handle_load(self, skill_id: str, offset: int = 0) -> ToolResult:
        entry = self._skill_manager.get_skill(skill_id)
        if not entry:
            return ToolResult(
                success=False,
                output="",
                error=f"Skill '{skill_id}' not found.",
            )

        if entry.disable_model_invocation:
            return ToolResult(
                success=False,
                output="",
                error=f"Skill '{skill_id}' has model invocation disabled.",
            )

        eligibility = self._skill_manager.check_eligibility(entry)

        if IneligibilityReason.NEEDS_ELEVATION in eligibility.reasons:
            return ToolResult(
                success=False,
                output="",
                error=(
                    f"Skill '{skill_id}' requires elevated privileges, but "
                    f"the kerkov process is not running as root (POSIX) or "
                    f"Administrator (Windows). Restart kerkov with `sudo` on "
                    f"Linux/macOS or from an elevated terminal on Windows, "
                    f"then retry. Alternatively, grant the underlying binaries "
                    f"the capabilities they need (e.g. `setcap` for openvpn) "
                    f"so elevation isn't required."
                ),
                metadata={
                    "skill_id": entry.name,
                    "eligible": False,
                    "reasons": [r.value for r in eligibility.reasons],
                },
            )

        required_credentials = (
            entry.kerkov.requires.credentials
            if entry.kerkov
            and entry.kerkov.requires
            and entry.kerkov.requires.credentials
            else []
        )
        if required_credentials:
            if self._credentials is None:
                missing = required_credentials[0]
                return ToolResult(
                    success=False,
                    output="",
                    error=(
                        f"Skill '{skill_id}' requires {missing}. "
                        f"Run `/auth set {missing}` before loading it."
                    ),
                )
            ensured = await self._credentials.ensure_environment_credentials(
                required_credentials,
                self._credential_prompt,
                context=f"skill '{entry.name}'",
            )
            if not ensured.ready:
                assert ensured.missing is not None
                return ToolResult(
                    success=False,
                    output="",
                    error=(
                        f"Skill '{skill_id}' requires {ensured.missing.env_var}. "
                        f"Run `/auth set {ensured.missing.env_var}` or enter it "
                        "when prompted."
                    ),
                )

        source = await asyncio.to_thread(source_tag, entry)
        header = (
            f"# Skill: {entry.name}\n"
            f"**Location:** `{entry.skill_dir}`{source}\n"
            f"Resolve any relative paths in this skill "
            f"(e.g. `scripts/foo.py`) against this directory.\n\n"
        )
        if eligibility.missing_bins:
            header += (
                f"**Warning:** Missing required binaries: "
                f"{join_names(eligibility.missing_bins)}\n\n"
            )
        notes = load_notes(entry, self._registered_tools())
        if notes:
            header += "\n".join(f"- {note}" for note in notes) + "\n\n"

        metadata: Dict[str, Any] = {
            "skill_id": entry.name,
            "eligible": eligibility.eligible,
        }
        if not entry.requirements_declared:
            metadata["requirements_declared"] = False
        if required_credentials:
            metadata["credentials"] = {
                env_var: "configured" for env_var in required_credentials
            }

        content = self._skill_manager.load_skill(entry.name)
        if content is None:
            return ToolResult(
                success=False,
                output="",
                error=f"Skill '{skill_id}' is no longer available. Reload the skill catalog and retry.",
            )
        if offset and offset >= len(content):
            return ToolResult(
                success=False,
                output="",
                error=(
                    f"offset {offset} is past the end of skill '{entry.name}' "
                    f"({len(content)} characters)."
                ),
            )
        page, next_offset = _page(content, offset)
        if offset:
            header += f"Continued from offset {offset}.\n\n"
        if next_offset is not None:
            metadata["next_offset"] = next_offset
            page += (
                f"\n\n[Skill incomplete: {next_offset} of {len(content)} characters "
                f"so far. Before following it, read the rest with skill_lookup("
                f"action='load', skill_id='{entry.name}', offset={next_offset}).]"
            )
        return ToolResult(success=True, output=header + page, metadata=metadata)

    def _handle_search(
        self,
        query: Optional[str],
        tags: Optional[list[str]],
        category: Optional[str],
    ) -> ToolResult:
        results = self._skill_manager.search(query=query, tags=tags, category=category)
        if not results:
            return ToolResult(
                success=True, output="No skills matched the search criteria."
            )

        return ToolResult(
            success=True,
            output="\n".join(
                describe_skill(self._skill_manager, entry, self._registered_tools())
                for entry in results
            ),
            metadata={"count": len(results)},
        )
