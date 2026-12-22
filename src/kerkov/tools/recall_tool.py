"""RecallTool — query the engagement knowledge base.

Stage 2 of the store-then-recall loop: the ingestion hook in
`conversation_engine` writes every tool result into the engagement's knowledge
base and replaces the large ones in history with an `artifact#N` reference.
`recall` reads them back, so the agent stops re-running enumeration it already
did and large output stops occupying the context window.

Snippet-first, like `web_search`: the default response is ranked snippets, and
`full=true` (or an `artifact#N` query) expands one record. That keeps recall
itself cheap enough to use freely.
"""

import re
from typing import Any, Callable, Dict, List, Optional, Type

from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
from kerkov.core.knowledge_base.models import ArtifactHit, ArtifactKind
from kerkov.core.tool_output import summarize_parameters
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult

MAX_LIMIT = 20
DEFAULT_LIMIT = 5
SNIPPET_CHARS = 400

MAX_BODY_CHARS = 30_000
MAX_TOTAL_BODY_CHARS = 60_000

ARTIFACT_REF_PATTERN = re.compile(r"artifact#(\d+)", re.IGNORECASE)
ARTIFACT_FILLER_WORDS = frozenset(
    "a an and artifact body can expand fetch for from full get in me of please "
    "read return show that the this to with you".split()
)

KnowledgeBaseGetter = Callable[[], Optional[EngagementKnowledgeBase]]


def _recall_metadata(hit: ArtifactHit) -> Dict[str, Any]:
    """Apply the parameter budget to older artifacts without rewriting them."""
    params = hit.metadata.get("parameters")
    if isinstance(params, dict):
        return {**hit.metadata, "parameters": summarize_parameters(params)}
    return hit.metadata


def clip_body(body: str, budget: int, artifact_id: int) -> str:
    """Head/tail clip a stored body that does not fit its budget."""
    if len(body) <= budget:
        return body

    head = budget * 3 // 4
    tail = budget - head
    elided = len(body) - head - tail
    return (
        f"{body[:head]}"
        f"\n\n[... {elided:,} of {len(body):,} characters elided from "
        f"artifact#{artifact_id}. Narrow with recall(query='artifact#{artifact_id} <keywords>') to get "
        f"the matching region of this artifact instead. ...]\n\n"
        f"{body[-tail:]}"
    )


def matching_regions(body: str, query: str) -> str:
    """Return bounded, labelled context around the first match of each keyword."""
    terms = list(dict.fromkeys(re.findall(r"[\w./:@-]+", query)))
    terms = [term for term in terms if term.strip("._:/@-")][:32]
    radius = min(512, MAX_BODY_CHARS // (2 * max(1, len(terms))))
    ranges = []
    missing = []
    for term in terms:
        match = re.search(re.escape(term), body, re.IGNORECASE)
        if match is None:
            missing.append(term)
        else:
            ranges.append(
                (max(0, match.start() - radius), min(len(body), match.end() + radius))
            )
    merged: List[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    blocks = [
        "Matching excerpts (first occurrence per keyword; not the full artifact):"
    ]
    if missing:
        blocks.append("Keywords not found: " + ", ".join(missing))
    remaining = MAX_BODY_CHARS
    for start, end in merged:
        excerpt = body[start:end][:remaining]
        if not excerpt:
            break
        blocks.append(f"[characters {start}:{start + len(excerpt)}]\n{excerpt}")
        remaining -= len(excerpt)
    if not merged:
        blocks.append("No matching region in this artifact.")
    return "\n\n".join(blocks)


class RecallToolParams(ToolParams):
    query: str = Field(
        description=(
            "What to look for, in plain words or keywords "
            "(e.g. 'port 8080', 'SMB signing', 'creds for 10.10.10.5'). "
            "Pass 'artifact#42' to fetch that stored artifact directly. "
            "Add keywords before or after the handle to return matching "
            "excerpts from that artifact (e.g. 'SV-270743 artifact#42')."
        )
    )
    kind: Optional[ArtifactKind] = Field(
        default=None,
        description=(
            "Filter by artifact kind: 'file' for files read, 'http_response' "
            "for fetched pages, 'tool_output' for everything else."
        ),
    )
    source: Optional[str] = Field(
        default=None,
        description=(
            "Filter by substring of the producing tool name or of the target "
            "it acted on — the command, URL, or path the artifact is titled "
            "with (e.g. 'exec', 'http', '10.10.10.5', '/etc/passwd')."
        ),
    )
    engagement: Optional[str] = Field(
        default=None,
        description=(
            "Restrict to one engagement id. Omit to search this engagement and "
            "every agent spawned from it. Pass the id printed next to a "
            "delegated agent's report to read the raw output behind its "
            "summarized findings."
        ),
    )
    limit: Optional[int] = Field(
        default=DEFAULT_LIMIT,
        description=f"Maximum results to return (capped at {MAX_LIMIT}).",
    )
    full: Optional[bool] = Field(
        default=False,
        description=(
            "Return each match's complete stored body instead of a snippet. "
            "Use after a snippet shows the artifact is the one you need."
        ),
    )


class RecallTool(BaseTool):
    """Search everything this engagement (and its agents) has gathered."""

    def __init__(self, kb_getter: KnowledgeBaseGetter):
        super().__init__(
            name="recall",
            description=(
                "Search the engagement knowledge base — the full output of every "
                "tool run so far in this engagement, including runs by delegated "
                "agents. Use it before re-running a scan or re-fetching a page: "
                "if you already did it, the output is here in full even when the "
                "conversation only kept a short reference to it. Returns ranked "
                "snippets by default; set full=true or query 'artifact#N' to "
                "expand one record. When a delegated agent's findings are too "
                "thin, pass its engagement id as `engagement` to read the raw "
                "output behind them."
            ),
        )
        # Late-bound: the engagement id does not exist when tools are built.
        # It is minted on the first message of a conversation (or restored on
        # resume), so the knowledge base has to be fetched per call.
        self._kb_getter = kb_getter

    def get_params_class(self) -> Type[ToolParams]:
        return RecallToolParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the whole tool: reads this engagement's own artifacts."""
        return ApprovalScope.whole_tool()

    def validate_params(self, toolParams: ToolParams) -> Optional[str]:
        assert isinstance(toolParams, RecallToolParams)
        if not toolParams.query or not toolParams.query.strip():
            return "query is required."
        if toolParams.limit is not None and toolParams.limit < 1:
            return f"limit must be at least 1, got {toolParams.limit}."
        return None

    async def run(self, toolParams: ToolParams) -> ToolResult:
        assert isinstance(toolParams, RecallToolParams)
        kb = self._kb_getter()
        if kb is None:
            return ToolResult(
                success=False,
                output="",
                error=(
                    "No knowledge base is active for this session, so there is "
                    "nothing to recall yet."
                ),
            )

        limit = min(toolParams.limit or DEFAULT_LIMIT, MAX_LIMIT)

        direct = ARTIFACT_REF_PATTERN.search(toolParams.query)
        if direct:
            remaining = ARTIFACT_REF_PATTERN.sub(" ", toolParams.query)
            keywords = " ".join(
                term
                for term in re.findall(r"[\w./:@-]+", remaining)
                if len(term.strip("._:/@-")) >= 3
                and term.casefold() not in ARTIFACT_FILLER_WORDS
            )
            return await self._expand_artifact(
                kb, int(direct.group(1)), keywords, toolParams
            )

        hits = await kb.search(
            toolParams.query,
            engagement_id=toolParams.engagement,
            kind=toolParams.kind,
            source=toolParams.source,
            limit=limit,
            full=bool(toolParams.full),
        )

        if not hits:
            return await self._empty_result(kb, toolParams)

        output = self._format_hits(hits, full=bool(toolParams.full))
        any_term = any(hit.any_term_match for hit in hits)
        if any_term:
            output = (
                f"No stored artifact matches every term of '{toolParams.query}'. "
                f"These match at least one term, so they may concern a different "
                f"host or service — check each before relying on it.\n\n{output}"
            )
        return ToolResult(
            success=True,
            output=output,
            metadata={
                "count": len(hits),
                "match": "any_term" if any_term else "all_terms",
                "hits": [
                    {
                        "artifact_id": h.artifact_id,
                        "engagement_id": h.engagement_id,
                        "kind": h.kind.value,
                        "source": h.source,
                        "title": h.title,
                        "size_bytes": h.size_bytes,
                        "agent_type": h.agent_type,
                        **_recall_metadata(h),
                    }
                    for h in hits
                ],
            },
        )

    async def _expand_artifact(
        self,
        kb: EngagementKnowledgeBase,
        artifact_id: int,
        keywords: str,
        params: RecallToolParams,
    ) -> ToolResult:
        hit = await kb.get_artifact(
            artifact_id,
            engagement_id=params.engagement,
            kind=params.kind,
            source=params.source,
        )
        if hit is None:
            return ToolResult(
                success=False,
                output="",
                error=(
                    f"No artifact#{artifact_id} found in the current scope. "
                    "Check the ID and any engagement, kind or source filters."
                ),
            )
        header = self._format_header(hit)
        body = (
            matching_regions(hit.body or "", keywords)
            if keywords
            else clip_body(hit.body or "", MAX_BODY_CHARS, artifact_id)
        )
        return ToolResult(
            success=True,
            output=f"{header}\n{body}",
            metadata={
                "artifact_id": hit.artifact_id,
                "engagement_id": hit.engagement_id,
                "kind": hit.kind.value,
                "source": hit.source,
                "size_bytes": hit.size_bytes,
                **_recall_metadata(hit),
            },
        )

    async def _empty_result(
        self, kb: EngagementKnowledgeBase, toolParams: RecallToolParams
    ) -> ToolResult:
        """Explain *why* nothing came back."""
        scope = toolParams.engagement
        stored = await kb.count(scope)
        if scope and stored == 0:
            known = await kb.engagement_ids()
            suffix = (
                f" Engagements with artifacts: {', '.join(known)}." if known else ""
            )
            return ToolResult(
                success=True,
                output=(
                    f"No artifacts recorded for engagement '{scope}'. It may "
                    f"still be running, or it produced no tool output.{suffix}"
                ),
                metadata={"count": 0, "stored_in_scope": 0, "engagement": scope},
            )

        where = f" for engagement '{scope}'" if scope else ""
        return ToolResult(
            success=True,
            output=(
                f"No stored artifact matches '{toolParams.query}'{where} "
                f"({stored} artifact(s) searched). Try broader keywords, or drop "
                f"the kind/source filters."
            ),
            metadata={"count": 0, "stored_in_scope": stored},
        )

    def _format_hits(self, hits: List[ArtifactHit], *, full: bool) -> str:
        blocks: List[str] = []
        remaining = MAX_TOTAL_BODY_CHARS
        for hit in hits:
            header = self._format_header(hit)
            if full and hit.body is not None:
                # `full` expands every hit, so the per-body cap alone still
                # multiplies by `limit` — up to MAX_LIMIT bodies in one result.
                if remaining <= 0:
                    blocks.append(
                        f"{header}\n[body omitted — this recall's output budget "
                        f"is spent. Expand it on its own with "
                        f"recall(query='artifact#{hit.artifact_id}').]"
                    )
                    continue
                body = clip_body(
                    hit.body, min(MAX_BODY_CHARS, remaining), hit.artifact_id
                )
                remaining -= len(body)
                blocks.append(f"{header}\n{body}")
            else:
                snippet = hit.snippet[:SNIPPET_CHARS]
                blocks.append(f"{header}\n{snippet}")
        footer = (
            ""
            if full
            else "\n\nExpand any of these with recall(query='artifact#<id>')."
        )
        return "\n\n".join(blocks) + footer

    @staticmethod
    def _format_header(hit: ArtifactHit) -> str:
        parts = [f"artifact#{hit.artifact_id}"]
        if hit.title:
            parts.append(hit.title)
        if hit.source:
            parts.append(f"via {hit.source}")
        origin = hit.agent_type or "this session"
        parts.append(
            f"[{hit.kind.value}, {hit.size_bytes} B, {origin}: {hit.engagement_id}]"
        )
        return "— " + " | ".join(parts)
