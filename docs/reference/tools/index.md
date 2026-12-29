# Tools

Tools are what turn a conversation into an engagement: the model asks for one by
name, Kerkov checks the call against your [approval
rules](../../guides/approvals.md), runs it locally, and hands the result back.
Nothing runs that you have not permitted, directly or by rule.

This section documents every tool the model can call. Each page follows one
shape: what the tool is for, its parameters, how it is approved, what it returns,
worked examples, and the configuration and tools related to it.

## The suite

`ToolSuite.get_tools()` (`src/kerkov/tools/tool_suite.py`) always builds eighteen
tools. Two more are conditional, and the CLI adds six on top once the session
exists. The main assistant also has `end_turn`.

| Tool | Page | Registered |
|---|---|---|
| `read` | [Read, search and write](read-write.md) | Always |
| `search_files` | [Read, search and write](read-write.md#search_files) | Always |
| `write` | [Read, search and write](read-write.md) | Always |
| `exec` | [Exec and process](exec-process.md) | Always |
| `process` | [Exec and process](exec-process.md) | Always |
| `http` | [HTTP](http.md) | Always |
| `read_url` | [Web search and page reads](web-search.md) | Always |
| `cve_lookup` | [CVE lookup](cve-lookup.md) | Always |
| `cvss_calculate` | [CVSS calculator](cvss-calculate.md) | Always |
| `container_lifecycle` | [Container lifecycle](container.md) | Always |
| `sbom_generate` | [SBOM and vulnerability scan](sbom-vulnerability-scan.md) | Always |
| `vulnerability_scan` | [SBOM and vulnerability scan](sbom-vulnerability-scan.md) | Always |
| `sast_scan` | [SAST](sast.md) | Always |
| `ansible` | [Ansible automation](ansible.md) | Always |
| `compliance_report` | [Compliance assessment](compliance.md) | Always |
| `compliance_profile` | [Compliance project preparation](compliance.md#catalog-and-url-downloads) | Always; preparation is execution-gated |
| `compliance_scan` | [Compliance assessment](compliance.md) | Always |
| `zap` | [ZAP](zap.md) | Always |
| `browser` | [Browser](browser.md) | Unless the caller passes `include_browser=False` — the [web console](../../guides/web-console.md) does |
| `web_search` | [Web search and page reads](web-search.md) | When the selected search provider can run: Tavily with a key (saved, in the environment, or promptable), or SearXNG with `SEARCH_BASE_URL` |
| `skill_lookup` | [Skills](skill.md) | CLI level, always |
| `recall` | [Recall](recall.md) | CLI level, when `KB_ENABLED=true` |
| `ledger` | [Ledger](ledger.md) | CLI level, when `KB_ENABLED=true` |
| `delegate` | [Delegate and agent_wait](delegate.md) | CLI level, always |
| `agent_wait` | [Delegate and agent_wait](delegate.md) | CLI level, always |
| `load_tools` | [load_tools](load-tools.md) | CLI level, always; offered while a specialist group is deferred |
| `mcp__<server>__<tool>` | [MCP servers](mcp.md) | CLI level, one per tool on each connected server in `mcp.json` |
| `local_browser_*` | [Local browser](local-browser.md) | CLI and web, only while connected with `/browser local`; never given to agents |

Registered does not mean sent. The definitions of the specialist tools — compliance
and Ansible, SBOM, vulnerability and SAST scanning, `browser`, `zap`,
`container_lifecycle`, `cvss_calculate` and large MCP servers — reach the model only once the
conversation loads them. See [`load_tools`](load-tools.md).

Six tools are registered by the front end rather than the suite because they
need something that does not exist when tools are built: `recall` and `ledger`
need a store keyed to the live engagement id, `delegate` and `agent_wait` need the
session's agent supervisor, and `load_tools` needs the finished tool list. They take
late-bound getters instead of the objects themselves.

`end_turn` is how the main assistant marks a turn as done, blocked or waiting for
you. It has no side effects, needs no approval, and never appears in the
transcript. It is offered unless
[continuation](../../guides/modes-and-autonomy.md#continuation) is `step`.

Delegated agents receive a subset of this same snapshot, filtered by their
profile's whitelist — see [agent profiles](../agent-profiles.md). They also get
one tool the master never has: `report`, how an agent finishes.

`ansible` is absent from built-in agent whitelists because playbooks can
change controller and remote systems. Its engagement profiles describe intended
configuration and do not grant permission.

`sast_scan` is deliberately absent from every built-in profile's whitelist,
because a whitelisted call bypasses interactive approval and a wide OpenGrep
scan is expensive enough to be worth seeing first.

## What every tool returns

Every tool returns a `ToolResult`: a success flag, an output string, an optional
error, and optional structured metadata. `success=false` means the tool call
failed — not that it found something bad. A vulnerability scan that reports
forty findings succeeded; a scan whose scanner would not start failed.

Metadata is where the machine-readable detail lives (status codes, session ids,
artifact paths, normalized findings). The output string is what the model reads
as prose.

## Capability gates

Two settings disable whole tools rather than prompting for them. A disabled tool
is left out of the model's tool list, and the system prompt does not tell the
model to use it. The tool's own runtime check remains as a safety net.

| Setting | Default | Effect when `false` |
|---|---|---|
| [`EXECUTION_ENABLED`](../configuration.md#tool-execution) | `true` | `exec`, `process`, `container_lifecycle`, `sbom_generate`, `vulnerability_scan`, `sast_scan`, `ansible`, and `compliance_scan` are not offered; `compliance_profile` preparation refuses to run, and `zap` can no longer start its managed container |
| [`WRITE_TOOL_ENABLED`](../configuration.md#tool-execution) | `true` | `write` is not offered |

Agent profiles that name a disabled tool still load and run without it, and the
`delegate` result says which tools were withheld. A task that would receive none
of its tools, because they are disabled or absent from the session (`recall`
without the knowledge base, say), is refused before it uses a spawn, as is a
`container-operator` task whose agent would not receive `container_lifecycle`.

The system prompt is fixed when a conversation starts, so resuming one recorded
with different settings keeps its original prompt.

## The workspace

Each engagement gets a workspace directory under
[`WORKSPACE_DIR`](../configuration.md#storage-and-logging)
(`~/.kerkov/workspaces` by default), named for the engagement id. It holds bulky
artifacts — scan reports, screenshots, scanner logs — and supplies the default
working directory for commands. Path resolution and confinement depend on the tool:

| Tool | Path behavior |
|---|---|
| [`read`, `write`](read-write.md), [`sast_scan`](sast.md) | Relative paths resolve inside the active workspace and cannot escape it, including through `..` or symlinks. Absolute paths are accepted outside it. |
| [`compliance_report`](compliance.md) | Relative JSON and XML report paths stay inside the workspace, including through symlinks. Absolute local report paths are accepted; saved evidence copies stay inside the workspace. |
| [`compliance_scan`](compliance.md) | Relative profile and SSH/input file paths stay workspace-confined. Absolute local inputs are accepted. A private profile snapshot and all assessment output stay in the workspace. |
| [`search_files`](read-write.md#search_files) | All paths, including absolute ones, must stay inside the workspace. Links that lead out of it are not followed. |
| [`sbom_generate`, `vulnerability_scan`](sbom-vulnerability-scan.md) | All local targets, including absolute paths, must stay inside the workspace. Image references are not local paths. |
| [`container_lifecycle`](container.md) | Relative `compose_dir` paths resolve from the CLI's launch directory. Compose projects are not confined to the workspace. |
| [`exec`](exec-process.md) | Uses the workspace when `workdir` is omitted. An explicit `workdir` is passed to the process launcher; commands and their file access are not workspace-confined. |
| [`browser`](browser.md) screenshots | Relative paths resolve under `<workspace>/browser/screenshots`; every screenshot path must stay inside that root. |

The whole agent tree shares one workspace, keyed on the root engagement, so a
master can read what its agents wrote. Concurrent agents can therefore overwrite
each other's files by name; namespacing output is a prompt convention, not an
enforced boundary.

## Output size and artifacts

Tool output is normalized before it enters the conversation so one large scan
cannot consume the context window. Output at or below
[`TOOL_OUTPUT_MAX_CHARS`](../configuration.md#context-and-compaction)
(6000) passes through untouched. Larger output collapses repeated lines, then
falls back to a head-and-tail preview. `read`, `search_files` and `read_url` are exempt:
they return pages with [their own size limits](../configuration.md#file-and-web-page-reads)
and say how to get the next one.

When the knowledge base is on, the full original output is stored first and the
conversation keeps an `artifact#N` handle to it, so the detail is one
[`recall`](recall.md) away. Several tools go further and write their complete
report to the workspace themselves, returning only a bounded summary — see
[SBOM and vulnerability scan](sbom-vulnerability-scan.md), [SAST](sast.md), and
[container lifecycle](container.md).

For those tools, `recall` retrieves the returned summary. Files named in the result
are not automatically indexed: use [`read`](read-write.md), or filter a large file
with [`exec`](exec-process.md), to inspect the complete report or log.

## Approval breadth

Every tool declares how far a single approval may be generalized when you save
it as a rule. This is the tool's own answer, not a shared default: an origin, a
directory, an action, the whole tool, or nothing at all.

| Breadth | Tools |
|---|---|
| Whole tool | `search_files`, `cve_lookup`, `cvss_calculate`, `web_search`, `skill_lookup`, `recall`, `ledger`, `agent_wait`, `load_tools` |
| The action | `process`, `zap`, `browser`, `container_lifecycle` |
| The origin | `http`, `read_url` |
| The containing directory | `read`, `write` |
| This call only | `exec`, `sast_scan`, `sbom_generate`, `vulnerability_scan`, `compliance_report`, `delegate` |
| Never saved | `mcp__*` (every [MCP](mcp.md) call prompts) |

`exec` offers no broad rung on purpose: `sudo *` and `bash *` are blanket grants
wearing a program name, so widening `exec` should be a deliberate edit to
`approvals.yaml`, never a keystroke at a prompt.

Values that vary per call, or that would leak into the rules file, never reach a
saved rule at all — timeouts, `write`'s `content`, `http`'s headers and request
bodies. See [Approvals](../../guides/approvals.md) for the prompt, the modes,
and the rules file.

[`ansible`](ansible.md) does not offer a saved interactive grant: its local
playbook and inventory paths select mutable executable content.
The same restriction applies to `compliance_scan` and its executable profiles,
and `compliance_profile` project preparation. These tools are absent from built-in
agent whitelists.
