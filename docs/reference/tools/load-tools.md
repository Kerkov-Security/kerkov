# `load_tools`

Specialist tools are registered for every session, but their definitions are not
sent to the model until a conversation needs them. `load_tools` is how the model
asks for them. It changes what the model can see and nothing else: it runs no tool,
grants no permission and does not connect a server.

## What is deferred

| Group | Tools |
|---|---|
| `compliance` | [`compliance_scan`, `compliance_profile`, `compliance_report`](compliance.md), [`ansible`](ansible.md) |
| `supply_chain` | [`sbom_generate`, `vulnerability_scan`](sbom-vulnerability-scan.md), [`sast_scan`](sast.md) |
| `browser` | [`browser`](browser.md) |
| `proxy` | [`zap`](zap.md) |
| `containers` | [`container_lifecycle`](container.md) |
| `scoring` | [`cvss_calculate`](cvss-calculate.md) |
| `mcp:<server>` | An [MCP server's](mcp.md#large-servers) tools, when their definitions exceed [`MCP_DEFER_SCHEMA_BYTES`](../configuration.md#mcp-servers) |

Every other tool is always visible. A group lists only the tools this session has:
with [`EXECUTION_ENABLED=false`](../configuration.md#tool-execution), for example,
`supply_chain` disappears. When nothing is deferred, `load_tools` is not offered.

## Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `names` | array[string] | `[]` | Up to 20 group or tool names. |
| `query` | string | — | Search the deferred tools by keyword instead. Loads nothing. |

Pass one or the other.

A built-in tool's name loads its whole group. An MCP tool's name loads that tool
alone, as `mcp__<server>__<tool>`, `mcp:<server>:<tool>` or just `<tool>`;
`mcp:<server>` loads the whole server. When two servers have a tool with the same short name, neither is loaded and
the error gives both full names.

`query` returns up to 10 matches, names first, each with the start of its
description.

## How long a group stays loaded

The selection belongs to the engagement. It survives compaction, a mode or provider
switch and [`/resume`](../slash-commands.md), and it ends with
[`/clear`](../slash-commands.md). On resume only tools that are registered now can be
shown, so a saved name never brings back a disabled tool or a disconnected server.

A [workflow](../../concepts/workflows.md) that depends on a group loads it before its
first model call.

[Delegated agents](delegate.md) never see `load_tools`. They receive every tool their
profile allows from the start.

## Approval

Auto-approved by the packaged rules:

```yaml
- allow: "load_tools({})"
```

Each call to a loaded tool is still approved on its own terms.

## Returns

The tools that were loaded, those that already were, and any name that was unknown,
ambiguous or unavailable in this session. The call fails when nothing it named is
loaded. If the engagement cannot be saved, nothing is loaded.

A call to a tool that is registered but not loaded does not run. Its error tells the
model to load the tool first.

## Examples

```json
{ "names": ["compliance"] }
```

```json
{ "query": "search host records" }
```

```json
{ "names": ["mcp__desk__search_host", "mcp__desk__create_ticket"] }
```

## Related

- [Prompt cost](../../contributing/prompt-cost.md) — what deferring saves, and when it
  does not.
- [MCP servers](mcp.md#large-servers)
