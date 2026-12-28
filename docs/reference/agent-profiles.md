# Agent profiles

An **agent profile** is the reusable definition of an agent: a name, a
description the master reads when deciding what to delegate, a system prompt the
agent runs under, and — most importantly — the maximum set of tools that agent may
use. Kerkov ships six built-in profiles, and you can add your own as `AGENT.md`
files.

For how agents run, see [`delegate` and `agent_wait`](tools/delegate.md) and the
[agent subsystem concept page](../concepts/agent-subsystem.md).

## Built-in profiles

| Profile | For | Tools |
|---|---|---|
| `recon` | Enumeration, OSINT, and scanning — no exploitation, no write. | `read`, `search_files`, `http`, `web_search`, `read_url`, `cve_lookup`, `exec`, `process`, `sbom_generate`, `vulnerability_scan`, `skill_lookup`, `recall`, `ledger` |
| `analysis` | Read-only review of logs, code, or artifacts. | `read`, `search_files`, `skill_lookup`, `recall`, `ledger` |
| `exploit` | Exploitation and payload work on authorized targets. | `read`, `search_files`, `write`, `http`, `web_search`, `read_url`, `cve_lookup`, `exec`, `process`, `skill_lookup`, `recall`, `ledger`, `zap` |
| `general` | Default ad-hoc delegation. | `read`, `search_files`, `http`, `web_search`, `read_url`, `cve_lookup`, `exec`, `process`, `skill_lookup`, `recall`, `ledger` |
| `research` | Public advisory and documentation research without commands or access to engagement memory. | `web_search`, `read_url`, `cve_lookup`, `skill_lookup` |
| `container-operator` | Low-token Docker Compose startup, readiness, status, and shutdown. | `read`, `exec`, `container_lifecycle`, `skill_lookup`, `recall`, `ledger` |

Two things every profile has that are not in the table: the `report` tool (how any
agent finishes — always present, never listed) and, below the depth cap,
`delegate` (so an agent can fan out further).

Notably absent from every built-in whitelist: [`sast_scan`](tools/sast.md). A
whitelisted call bypasses interactive approval, and a wide OpenGrep scan is
expensive enough that the operator should see it first. A user-defined profile can
opt into it. [`ansible`](tools/ansible.md) is also excluded: playbooks can
execute on controllers and remote hosts. [`compliance_scan`](tools/compliance.md)
is excluded because profiles are executable Ruby with remote command access.
Engagement automation profiles are
separate from these agent role/tool profiles.

### Web access

Agents get [`web_search`](tools/web-search.md) only when a search backend is
configured. They call it, [`read_url`](tools/web-search.md#read_url) and
[`cve_lookup`](tools/cve-lookup.md) without a prompt, so an agent's search query
reaches your search provider before you see it. To stop agents searching, add
`deny: "web_search({})"` to your [approval rules](../guides/approvals.md). It also
denies your own searches, and `yolo` ignores it.

Deny rules match one tool at a time. A rule that keeps agents away from a site must
name `read_url` as well as `http`.

An agent never asks for a missing Tavily key, because nobody is watching for the
prompt. Its search fails until you save one with `/auth set tavily`.

`research` and its children cannot read the ledger or recall stored outputs.
The master can still recall their tool results. Keep secrets out of delegated
instructions and success criteria. The prompt asks the agent to avoid targets
and keep client details out of queries, but `read_url` can contact any reachable
HTTP or HTTPS address allowed by the operator's rules.

## The `AGENT.md` schema

A user-defined profile is a Markdown file with YAML frontmatter, saved at
`agents/<name>/AGENT.md` in the project root. The frontmatter declares the profile;
the body is the system prompt.

```markdown
---
name: example-recon
description: Example user-defined recon agent — narrow tools, OSINT-focused.
allowed_tools:
  - read
  - http
  - skill_lookup
max_iterations: 20
---

You are a focused open-source reconnaissance agent.

Your job is to enumerate publicly-available information about the target the
master delegates to you. You have no execution or write capability — read, HTTP
fetch, and skill lookup only.

Stay on-task. When done (or when you cannot make progress), call the `report` tool
with status="completed", "partial", or "stuck". Do NOT emit further tool calls
after `report`.
```

### Fields

| Field | Required | Default | Description |
|---|---|---|---|
| `name` | ✓ | — | Unique profile name. The `agent_type` passed to `delegate`. |
| `description` | ✓ | — | One line shown to the master LLM in its profile index. This is what the master reads to decide when to use the profile, so make it discriminating. |
| `allowed_tools` | ✓ | — | A list of tool names, or `mcp__<server>__*` for every tool of one [MCP server](#mcp-tools). The **maximum** whitelist for any spawn of this profile, and for every agent beneath it; see [the scope of the ceiling](#the-ceiling-covers-the-whole-subtree). |
| `max_iterations` | — | `30` | Per-agent loop cap. Also bounded by [`AGENT_MAX_ITERATIONS`](configuration.md#agents); the effective cap is the lower of the two. |
| `system_prompt` | — | the body | The agent's system prompt. If omitted, the Markdown body after the frontmatter is used — which is the normal way to write it. |

The system prompt comes from `system_prompt` if set, otherwise the body; a profile
with neither is skipped. `report` is always available and never listed in
`allowed_tools`.

### `allowed_tools` is a ceiling

The whitelist is the *maximum* set a spawn may use. `delegate` can request a subset
via its own `allowed_tools` field, which **narrows** the profile's set — it can
never widen it. Requesting a tool outside the profile's whitelist rejects the
**entire batch** before any agent starts. For example, requesting `["read", "exec"]`
for `analysis` fails because that profile does not allow `exec`.

`report` is accepted in the requested list as a special case, since every agent
has it. An explicit subset must still retain at least one of the profile's tools;
an empty list or `["report"]` alone is rejected. `container-operator` is also
rejected when its agent would not receive `container_lifecycle`, whether the
subset leaves it out, configuration disables it or a nested parent lacks it.
Successful requests receive the
selected profile tools, plus `report` and the depth-dependent `delegate` described
above.

Tool names must match the registered names exactly — see the [tools
reference](tools/index.md) — except for an MCP server grant, below. Every built-in
profile except `research` lists `recall` and `ledger`. An agent receives the
automatic ledger copy only if it actually receives the `ledger` tool after
task and parent restrictions.

### MCP tools

No built-in profile names an MCP tool. A user profile opts in by naming the
mapped tool, such as `mcp__burp__scan`, or a whole server with
`mcp__burp__*` — the honest way to name a server whose tool names had to be
shortened or hashed. A server grant matches that one server's tools only, and a
`delegate` call may narrow it to single tools.

Only tools from a server marked [`trusted`](tools/mcp.md#trusted-servers) reach
an agent. Every call to an untrusted server's tool must be approved by a person,
and agents approve whitelisted calls on their own, so those tools are withheld
even when the profile names them, with a warning in the log. A trusted server's
tools a profile names run **without a prompt** at every spawn and depth,
including spawns made through nested `delegate`.

### The ceiling covers the whole subtree

The whitelist bounds the tools an agent may call, and the tools of every agent
beneath it.

`delegate` is appended by the runner after `allowed_tools` has been applied, so it is
outside the whitelist by construction — which is also why naming it in a `delegate`
request *fails*: validation checks the request against the profile's list, and
`delegate` is in no profile's list. (`report` is the one name excused there, since it
is the tool an agent must call to finish.) Any agent below
[`AGENT_MAX_DEPTH`](configuration.md#agents) has it. A nested delegation still
resolves its `agent_type` against the full profile index, but it draws from the
**parent agent's own tools**, not the master's pool. A child gets its profile's
whitelist intersected with what its parent holds, and its children inherit that
narrowed set in turn: an `analysis` agent restricted to `read` can spawn an `exploit`
child, but that child gets `read` and nothing else.

A nested request is rejected when its `allowed_tools` names a tool the parent does
not hold, or when the child's profile shares no tools with the parent at all, so a
sub-agent learns at once that it should do the work itself. The master's own
`delegate` draws from the full tool pool as before.

Two settings bound a tree further:

- `AGENT_MAX_DEPTH=1` withholds `delegate` from every agent, so no agent fans out.
- [`/agents review <name>`](../guides/agents.md#reviewing-an-agents-tool-calls) puts
  one agent's calls back through the operator's approval path, but only while you are
  attached to it.

## Loading and precedence

Profiles are loaded at startup:

- The six built-ins are always present.
- Every `agents/<name>/AGENT.md` under the project root is scanned and parsed.

A file is **skipped with a logged warning**, not fatally rejected, when it is
missing a required field, has no valid frontmatter, has an empty system prompt, is
larger than 256 KB, or fails validation. One bad profile never stops the others
loading.

A user-defined profile may **shadow a built-in** of the same name — a warning is
logged, and the user-defined one wins, because writing the file is opting into
that. Two user-defined profiles with the same name: the last one loaded wins, also
with a warning.

The master does not see full profiles — it sees a compact index of names,
descriptions, and tool sets, truncated past 8 KB so a large `agents/` directory
cannot crowd out the master's own context.

## Related

- [`delegate` and `agent_wait`](tools/delegate.md) — spawning agents against these
  profiles and collecting their reports.
- [Agents guide](../guides/agents.md) — watching, talking to, reviewing, and
  stopping a running agent.
- [Agent subsystem](../concepts/agent-subsystem.md) — the internals.
- [Tools reference](tools/index.md) — the tool names `allowed_tools` draws from.
