"""LedgerTool — record confirmed facts into the always-in-context findings ledger.

The ledger is the model's durable working memory: hosts, services, credentials,
findings, flags and next steps written here are re-injected at the top of context
every turn and survive context compaction verbatim. Anything the model does not
record here can be lost when the conversation is summarized.

Late-bound like `recall`: the ledger is keyed to the engagement, which does not
exist when tools are built, so both the ledger and the writing engagement id are
fetched through getters per call.
"""

import json
import sqlite3
from typing import Any, Callable, Dict, Optional, Type

from pydantic import Field, ValidationInfo, field_validator

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.knowledge_base.connections import SQLITE_MAX_ID
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.knowledge_base.ledger_identity import identity_error
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult

LedgerGetter = Callable[[], Optional[FindingsLedger]]
EngagementIdGetter = Callable[[], Optional[str]]

_LEDGER_OP = ("add", "list", "remove", "graph", "profile")
GRAPH_PAGE_MAX_CHARS = 5000
PROFILE_PAGE_MAX_CHARS = 5000


def _connection_id(value: Any, field: str) -> int:
    """Accept integer-valued provider numbers without relaxing storage models."""
    # Gemini's protobuf Struct encodes every JSON number as a double. Normalize
    # only integral floats here; strings, booleans and fractional/nonfinite values
    # must still fail before a connection reaches the strict storage model.
    if type(value) is float and value.is_integer():
        value = int(value)
    if type(value) is not int or not 0 < value <= SQLITE_MAX_ID:
        raise ValueError(
            f"Connection {field} must be a positive integer within the SQLite id range."
        )
    return value


# Returned with a rejected entry, so the schema need not carry it on every request.
_RESOURCE_REFERENCE = (
    "Resource entries accept kind, value, name, environment (up to 128 characters), "
    "tags (up to 20 strings of 64 characters, no commas) and notes (up to 4096 "
    "characters). kind is domain, ip, url (http/https) or repository (absolute "
    "local path or ~/path). Examples: {'kind': 'repository', 'value': '/work/api'}, "
    "{'kind': 'url', 'value': 'https://example.com'}."
)
_CONNECTION_REFERENCE = (
    "Connection entries accept source_id or source_vantage (up to 200 characters), "
    "target_id, relation, provenance and note; reaches also takes protocol, port "
    "(1-65535), service (up to 80 characters) and observed_at. Ids are positive "
    "integers of existing assets or targets, from op=list or op=graph. observed_at "
    "is ISO 8601 with a timezone, no later than the evidence, and only for observed "
    "reaches; omit it to use the evidence's creation time. resolves_to and "
    "deploys_to need source_id. uses_host edges are derived and cannot be added. "
    "Example: {'source_vantage': 'Kerkov runner', 'target_id': 4, 'relation': "
    "'reaches', 'provenance': 'observed', 'protocol': 'tcp', 'port': 22, 'service': "
    "'SSH'} with the confirming artifact_ref."
)
_ENTRY_REFERENCES = {
    LedgerSection.ASSETS: _RESOURCE_REFERENCE,
    LedgerSection.TARGETS: _RESOURCE_REFERENCE,
    LedgerSection.CONNECTIONS: _CONNECTION_REFERENCE,
}


class LedgerToolParams(ToolParams):
    op: str = Field(description="add, list, remove, graph or profile")
    section: Optional[LedgerSection] = Field(
        default=None,
        description="Required for add; an optional filter for list. assets are what "
        "we protect, targets what we assess; neither changes tool permissions.",
    )
    entry: Optional[Dict[str, Any]] = Field(
        default=None,
        description="The record to add. Keys marked * are required.\n"
        "assets, targets: kind* (domain, ip, url or repository), value* (for a "
        "repository, an absolute or ~/ path), name, environment, tags, notes\n"
        "connections: relation*, target_id*, provenance*, source_id or "
        "source_vantage, note. The ids name existing assets/targets. relation is "
        "resolves_to (domain to ip), deploys_to (repository to domain/ip/url) or "
        "reaches (domain/ip or vantage to domain/ip; needs protocol tcp|udp and "
        "port, optional service). source_vantage is a stable label for a known "
        "execution environment. provenance is observed (needs artifact_ref) or "
        "declared (needs a note citing the explicit statement or configuration). "
        "Never infer a connection from names, URLs, DNS or deployment. reaches "
        "claims direct transport, not authentication or a multi-hop route.\n"
        "hosts: ip* or hostname*, os, technologies, note\n"
        "services: host*, port*, protocol, service, version, technologies, note\n"
        "credentials: username*, host* or source*, secret, kind, validated, port, "
        "private_key_file, known_hosts_file, sudo. For SSH use kind='ssh', the exact "
        "host and port, and paths to existing key files, never key contents.\n"
        "findings: title*, check_id (CVE or scanner check id; reuse it so a "
        "reworded title merges), severity, host (for a URL, the tested endpoint), "
        "description, status, remediation, note\n"
        "flags: value*, label, host\n"
        "next_steps: step*",
    )
    entry_id: Optional[int] = Field(
        default=None,
        description="The entry to remove, or the asset/target to profile.",
    )
    artifact_ref: Optional[int] = Field(
        default=None,
        description="N of the artifact#N that proves the entry. Required for "
        "observed connections.",
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="graph, profile: the previous page's next_offset. Restart at 0 "
        "after an edit.",
    )

    @field_validator("entry", mode="before")
    @classmethod
    def normalize_connection_ids(cls, value: Any, info: ValidationInfo) -> Any:
        if info.data.get("section") is LedgerSection.CONNECTIONS and isinstance(
            value, dict
        ):
            value = dict(value)
            for field in ("source_id", "target_id"):
                if field == "source_id" and value.get(field) is None:
                    continue
                if field in value:
                    value[field] = _connection_id(value[field], field)
            # Provider Structs also encode ports as doubles. Keep strict range
            # and boolean validation in the Connection storage model.
            if type(value.get("port")) is float and value["port"].is_integer():
                value["port"] = int(value["port"])
        return value

    @field_validator("artifact_ref", mode="before")
    @classmethod
    def validate_connection_artifact_ref(cls, value: Any, info: ValidationInfo) -> Any:
        # Preserve legacy coercion for other ledger sections.
        if info.data.get("section") is LedgerSection.CONNECTIONS and value is not None:
            return _connection_id(value, "artifact_ref")
        return value


class LedgerTool(BaseTool):
    """Write and read the engagement's structured findings ledger."""

    def __init__(
        self,
        ledger_getter: LedgerGetter,
        engagement_id_getter: EngagementIdGetter,
    ):
        super().__init__(
            name="ledger",
            description=(
                "The findings ledger: confirmed facts, shown to you every turn and "
                "kept verbatim when the conversation is summarized. Record each "
                "fact as soon as it is confirmed; anything else may be lost.\n"
                "- add: store `entry` in `section`. Entries merge by identity, so "
                "add again with more detail to enrich one.\n"
                "- list: entries with ids, full notes and evidence.\n"
                "- remove: retract an entry that proved wrong.\n"
                "- graph: assets, targets and their connections as JSON. A "
                "resource node's entry_ids and an edge's source_id/target_id are "
                "resource ids; an edge's connection_ids are what remove takes. "
                "Container entry_ids are not connection endpoints.\n"
                "- profile: what is recorded for exactly one asset or target, "
                "without its neighbours' findings.\n"
                "graph and profile are paged: repeat with offset=next_offset "
                "until it is null. list shows any omitted_fields in full."
            ),
        )
        self._ledger_getter = ledger_getter
        self._engagement_id_getter = engagement_id_getter

    def get_params_class(self) -> Type[ToolParams]:
        return LedgerToolParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the whole tool: writes only to local engagement state."""
        return ApprovalScope.whole_tool()

    def validate_params(self, toolParams: ToolParams) -> Optional[str]:
        assert isinstance(toolParams, LedgerToolParams)
        if toolParams.op not in _LEDGER_OP:
            return f"op must be one of {', '.join(_LEDGER_OP)}."
        if toolParams.op == "add":
            if toolParams.section is None:
                return "add requires a section."
            if not toolParams.entry:
                return "add requires a non-empty entry."
            missing = identity_error(toolParams.section, toolParams.entry)
            if missing:
                reference = _ENTRY_REFERENCES.get(toolParams.section)
                return f"{missing} {reference}" if reference else missing
            if (
                toolParams.section is LedgerSection.CONNECTIONS
                and toolParams.entry.get("provenance") == "observed"
                and toolParams.artifact_ref is None
            ):
                return "Observed connections require an artifact_ref."
        if toolParams.op in ("remove", "profile") and toolParams.entry_id is None:
            return f"{toolParams.op} requires an entry_id."
        return None

    async def run(self, toolParams: ToolParams) -> ToolResult:
        assert isinstance(toolParams, LedgerToolParams)
        ledger = self._ledger_getter()
        if ledger is None:
            return ToolResult(
                success=False,
                output="",
                error=(
                    "No knowledge base is active for this session, so there is "
                    "no findings ledger to write to."
                ),
            )

        try:
            if toolParams.op == "add":
                return await self._add(ledger, toolParams)
            if toolParams.op == "remove":
                return await self._remove(ledger, toolParams)
        except ValueError as exc:
            return ToolResult(success=False, output="", error=str(exc))
        except sqlite3.IntegrityError:
            return ToolResult(
                success=False,
                output="",
                error="This change conflicts with an existing ledger entry. Check the ledger before retrying.",
            )
        if toolParams.op == "graph":
            return await self._graph(ledger, toolParams.offset)
        if toolParams.op == "profile":
            assert toolParams.entry_id is not None
            return await self._profile(ledger, toolParams.entry_id, toolParams.offset)
        return await self._list(ledger, toolParams)

    async def _profile(
        self, ledger: FindingsLedger, entry_id: int, offset: int
    ) -> ToolResult:
        profile = await ledger.profile(entry_id)
        if profile is None:
            return ToolResult(
                success=False,
                output="",
                error=f"entry_id {entry_id} is not an existing asset/target entry; "
                "use a resource id from ledger op=list or op=graph.",
            )
        sections = (
            "findings",
            "services",
            "hosts",
            "records",
            "connections",
            "related_resources",
            "activity",
        )
        resource = {
            key: value for key, value in profile["resource"].items() if key != "records"
        }
        if len(json.dumps(resource, ensure_ascii=True)) > 2000:
            resource.pop("value", None)
            resource["omitted_fields"] = ["value"]
        items = []
        for section in sections:
            for record in profile[section]:
                item = dict(record)
                if section == "related_resources":
                    item.pop("records", None)
                items.append((section, item))
        if offset > len(items):
            return ToolResult(
                success=False,
                output="",
                error="Profile offset is beyond the profile; restart with offset=0.",
            )
        page: Dict[str, Any] = {
            "resource": resource,
            **{
                key: profile[key]
                for key in (
                    "counts",
                    "truncated",
                    "last_recorded_at",
                    "last_observed_at",
                )
            },
            **{section: [] for section in sections},
            "next_offset": None,
        }
        output = json.dumps(page, ensure_ascii=True, separators=(",", ":"))
        for index in range(offset, len(items)):
            section, item = items[index]
            page[section].append(item)
            page["next_offset"] = index + 1 if index + 1 < len(items) else None
            candidate = json.dumps(page, ensure_ascii=True, separators=(",", ":"))
            if len(candidate) > PROFILE_PAGE_MAX_CHARS:
                if index > offset:
                    break
                # A large field must not block later records or turn a shortened
                # resource identity into a plausible but different address.
                if "entry" in item:
                    item["entry"] = dict(item["entry"])
                item["omitted_fields"] = []
                while len(candidate) > PROFILE_PAGE_MAX_CHARS:
                    fields = [
                        (item, key, key)
                        for key in item
                        if key
                        not in {
                            "id",
                            "section",
                            "artifact_ref",
                            "entry_ids",
                            "kind",
                            "source",
                            "target",
                            "connection_ids",
                            "entry",
                            "omitted_fields",
                        }
                    ] + [
                        (item["entry"], key, f"entry.{key}")
                        for key in item.get("entry", {})
                    ]
                    if not fields:
                        return ToolResult(
                            success=False,
                            output="",
                            error="Profile record exceeds the page budget; inspect with ledger op=list.",
                        )
                    parent, key, path = max(
                        fields,
                        key=lambda field: len(
                            json.dumps(field[0][field[1]], ensure_ascii=True)
                        ),
                    )
                    del parent[key]
                    item["omitted_fields"].append(path)
                    candidate = json.dumps(
                        page, ensure_ascii=True, separators=(",", ":")
                    )
            output = candidate
        return ToolResult(success=True, output=output, metadata={"entry_id": entry_id})

    async def _add(
        self, ledger: FindingsLedger, params: LedgerToolParams
    ) -> ToolResult:
        assert params.section is not None and params.entry is not None
        engagement_id = self._engagement_id_getter() or ledger._kb.root_engagement_id
        if params.section is LedgerSection.CONNECTIONS:
            result = await ledger.add_connection(
                params.entry, artifact_ref=params.artifact_ref
            )
            entry_id = result.entry_id
            if result.outcome == "observation_retained":
                return ToolResult(
                    success=True,
                    output=(
                        f"Kept observed connection #{entry_id} and its evidence. "
                        "The declaration and its note were not stored."
                    ),
                    metadata={
                        "entry_id": entry_id,
                        "section": params.section.value,
                        "outcome": result.outcome,
                    },
                )
            if result.outcome == "stale_observation_retained":
                return ToolResult(
                    success=True,
                    output=(
                        f"Kept newer observed connection #{entry_id} and its evidence. "
                        "The older observation was not stored."
                    ),
                    metadata={
                        "entry_id": entry_id,
                        "section": params.section.value,
                        "outcome": result.outcome,
                    },
                )
        else:
            entry_id = await ledger.add(
                params.section,
                params.entry,
                engagement_id=engagement_id,
                artifact_ref=params.artifact_ref,
            )
        return ToolResult(
            success=True,
            output=f"Recorded to {params.section.value} ledger as entry #{entry_id}.",
            metadata={"entry_id": entry_id, "section": params.section.value},
        )

    async def _remove(
        self, ledger: FindingsLedger, params: LedgerToolParams
    ) -> ToolResult:
        assert params.entry_id is not None
        removed = await ledger.remove(params.entry_id)
        if not removed:
            return ToolResult(
                success=False,
                output="",
                error=f"No ledger entry #{params.entry_id}.",
            )
        return ToolResult(
            success=True,
            output=f"Removed ledger entry #{params.entry_id}.",
            metadata={"entry_id": params.entry_id},
        )

    async def _list(
        self, ledger: FindingsLedger, params: LedgerToolParams
    ) -> ToolResult:
        entries = await ledger.list(params.section)
        if not entries:
            where = f" in {params.section.value}" if params.section else ""
            return ToolResult(
                success=True,
                output=f"The findings ledger is empty{where}.",
                metadata={"count": 0},
            )
        lines = [
            f"#{e.id} [{e.section.value}] {e.entry}"
            + (f" (artifact#{e.artifact_ref})" if e.artifact_ref is not None else "")
            for e in entries
        ]
        return ToolResult(
            success=True,
            output="\n".join(lines),
            metadata={"count": len(entries)},
        )

    async def _graph(self, ledger: FindingsLedger, offset: int) -> ToolResult:
        graph = await ledger.graph()
        # Keep the complete hash-addressed graph API for application clients;
        # model output needs only actionable ledger ids, without repeated hashes
        # or evidence notes that can hide edges behind generic output clipping.
        graph_nodes = {node["id"]: node for node in graph["nodes"]}
        nodes = []
        for node in graph["nodes"]:
            compact_node = {
                field: node[field] for field in ("kind", "value", "roles", "entry_ids")
            }
            if node["kind"] == "container":
                compact_node["state"] = node["container"]["state"]
                compact_node["ready"] = node["container"]["ready"]
            names = {
                record["role"]: record["name"]
                for record in node["records"]
                if record["name"] is not None
            }
            if names:
                compact_node["names"] = names
            nodes.append(compact_node)
        edges = []
        for edge in graph["edges"]:
            compact_edge = {
                "target_id": graph_nodes[edge["target"]]["entry_ids"][0],
                "relation": edge["relation"],
                "connection_ids": edge["connection_ids"],
                "provenances": edge["provenances"],
            }
            source = graph_nodes[edge["source"]]
            if source["kind"] == "vantage":
                compact_edge["source_vantage"] = source["value"]
            else:
                compact_edge["source_id"] = source["entry_ids"][0]
            for field in (
                "protocol",
                "port",
                "service",
                "observed_at",
                "container_port",
                "bind_host",
            ):
                if field in edge:
                    compact_edge[field] = edge[field]
            artifact_refs = sorted(
                {
                    evidence["artifact_ref"]
                    for evidence in edge["evidence"]
                    if evidence.get("artifact_ref") is not None
                }
            )
            if artifact_refs:
                compact_edge["artifact_refs"] = artifact_refs
            edges.append(compact_edge)
        items = [("nodes", node) for node in nodes] + [
            ("edges", edge) for edge in edges
        ]
        if offset > len(items):
            return ToolResult(
                success=False,
                output="",
                error="Graph offset is beyond the inventory; restart with offset=0.",
            )
        page: Dict[str, Any] = {"nodes": [], "edges": [], "next_offset": None}
        output = json.dumps(page, ensure_ascii=True, separators=(",", ":"))
        for index in range(offset, len(items)):
            section, item = items[index]
            page[section].append(item)
            page["next_offset"] = index + 1 if index + 1 < len(items) else None
            candidate = json.dumps(page, ensure_ascii=True, separators=(",", ":"))
            if len(candidate) > GRAPH_PAGE_MAX_CHARS:
                if index > offset:
                    break
                # A single unbounded URL/path/name must not prevent pagination.
                # Keep its handles and mark omitted text instead of shortening
                # resource identities into plausible but incorrect values.
                item = {
                    key: value
                    for key, value in item.items()
                    if key not in {"value", "names"}
                }
                item["omitted_fields"] = [
                    key for key in ("value", "names") if key in items[index][1]
                ]
                page[section][-1] = item
                candidate = json.dumps(page, ensure_ascii=True, separators=(",", ":"))
                if len(candidate) > GRAPH_PAGE_MAX_CHARS:
                    return ToolResult(
                        success=False,
                        output="",
                        error="Graph record exceeds the page budget; inspect the ledger with list.",
                    )
            output = candidate
        return ToolResult(
            success=True,
            output=output,
            metadata={
                "node_count": len(graph["nodes"]),
                "edge_count": len(graph["edges"]),
            },
        )
