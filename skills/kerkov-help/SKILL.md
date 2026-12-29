---
name: kerkov-help
description: "Questions about Kerkov itself: commands, settings, approvals, providers, skills"
user-invocable: true
disable-model-invocation: false
metadata:
  kerkov:
    category: help
    platforms: [linux, macos, windows]
    tags: [kerkov, help, docs, commands, settings, configuration, approvals, providers, models, skills, agents, modes, install, update]
    requires: {}
---

# Kerkov help

Answer questions about using Kerkov from its own documentation. These pages ship
with the running version, so prefer them to memory and web search.

1. Pick the page that covers the question. Read a second one only if needed.
2. Read it with `read`:
   `<kerkov_docs>/<page>`, for example `<kerkov_docs>/guides/approvals.md`.
   A long page comes in parts. Each part starts with the next `start_line` and
   those of later sections: jump to the section you need.
3. Answer from what you read and name the page. If it does not answer the question,
   say so instead of guessing.

The docs describe how Kerkov works, not its current state. Slash commands are typed
by the operator; you cannot run them. For live values, tell them what to type, such
as `/approval` or `/mode`. Do not edit settings or approval rules unless asked.

## Start here

| Topic | Page |
|---|---|
| Install, update, uninstall | `get-started/install.md` |
| First run, API keys, where settings live | `get-started/configuration.md` |
| A first engagement, step by step | `get-started/first-engagement.md` |

## Using Kerkov

| Topic | Page |
|---|---|
| Stop or allow prompts for a tool, rules, YOLO | `guides/approvals.md` |
| Red, Purple, Blue, verbosity, continuation | `guides/modes-and-autonomy.md` |
| Providers, models, custom endpoints, Codex, effort | `guides/providers.md` |
| Skills: use, write, install | `guides/skills.md` |
| Agents: start, watch, stop | `guides/agents.md` |
| Resume, clear, usage, workspaces | `guides/engagements.md` |
| Recall and the ledger | `guides/memory.md` |
| One-shot runs and scripts | `guides/non-interactive.md` |
| Terminal UI | `guides/terminal-ui.md` |
| Web console, labs, network map | `guides/web-console.md` |

## Reference

| Topic | Page |
|---|---|
| Every slash command | `reference/slash-commands.md` |
| Every setting and environment variable | `reference/configuration.md` |
| Command-line options | `reference/cli.md` |
| Agent profiles | `reference/agent-profiles.md` |
| `SKILL.md` fields | `reference/skill-format.md` |
| Stored data and what leaves the machine | `security/data-handling.md` |
| Authorization and scope | `security/responsible-use.md` |

## Tools

All under `reference/tools/`. `reference/tools/index.md` says which tools exist and
what enables each one.

| Tool | Page |
|---|---|
| `exec`, `process` | `reference/tools/exec-process.md` |
| `read`, `write` | `reference/tools/read-write.md` |
| `http` | `reference/tools/http.md` |
| `web_search`, `read_url`, SearXNG, Tavily | `reference/tools/web-search.md` |
| `cve_lookup` | `reference/tools/cve-lookup.md` |
| `cvss_calculate` | `reference/tools/cvss-calculate.md` |
| `browser` | `reference/tools/browser.md` |
| Your own Chrome or Edge | `reference/tools/local-browser.md` |
| MCP servers | `reference/tools/mcp.md` |
| `delegate`, `agent_wait` | `reference/tools/delegate.md` |
| `skill_lookup` | `reference/tools/skill.md` |
| `recall` | `reference/tools/recall.md` |
| `ledger` | `reference/tools/ledger.md` |
| `container_lifecycle` | `reference/tools/container.md` |
| `zap` | `reference/tools/zap.md` |
| `sast_scan` | `reference/tools/sast.md` |
| `sbom_generate`, `vulnerability_scan` | `reference/tools/sbom-vulnerability-scan.md` |
| `ansible` | `reference/tools/ansible.md` |
| Compliance scans, OpenSCAP | `reference/tools/compliance.md` |
