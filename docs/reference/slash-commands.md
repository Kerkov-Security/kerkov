# Slash Commands

Kerkov checks the first word of your input against its command list.
It handles recognized commands locally. A command can still contact a
provider. For example, `/model` can fetch a list of models, and `/prompt`
sends the text you compose or load from a file as a chat message.

If you mistype a command such as `/aproval`, Kerkov rejects it and suggests
a close match when one exists. The web console also identifies commands
that only work in the terminal. A bare `/` or a path with multiple segments
such as `/etc/hosts` starts an ordinary chat message.

`<angle brackets>` mark required arguments, `[square brackets]` optional ones,
and `a|b` a choice. In an interactive terminal, `/provider`, `/model` and
`/effort` open pickers when you omit the argument. Use `/help <command>` for details.

## Session

| Command | Aliases | Syntax | What it does |
|---|---|---|---|
| `/help` | — | `/help [<command>]` | List commands by category or show one command's syntax and examples. Square brackets mark optional arguments. |
| `/prompt` | — | `/prompt [<path>]` | Compose a message in `$VISUAL` or `$EDITOR`, or [send a UTF-8 file](../guides/terminal-ui.md#composing-long-messages) up to 100 KiB. |
| `/clear` | — | `/clear` | Clear history, token tracker, and session approval rules. Mode, approval mode, provider, and model are kept. |
| `/q` | `quit`, `exit` | `/q` | Exit Kerkov and print the command to resume this engagement. `quit` and `exit` work only on their own, so a message such as "Exit code 137?" is sent as chat. |

## Modes and behavior

| Command | Syntax | What it does |
|---|---|---|
| `/mode` | `/mode [red\|purple\|blue]` | Show or switch the [team role](../guides/modes-and-autonomy.md). Switching keeps the engagement, stops running agents and clears session approval rules. Purple is the default. The old names (`recon`, `audit`, `offensive`, `ctf`) are no longer accepted. |
| `/continuation` | `/continuation [auto\|step]` | Keep working until the task is finished, or [check in after each step](../guides/modes-and-autonomy.md#continuation). Saved for future sessions. |
| `/verbosity` | `/verbosity [quiet\|normal\|detailed]` | Change narration independently of approvals. If the active conversation cannot save the change, the previous setting stays in effect. |
| `/approval` | `/approval [strict\|normal\|permissive\|yolo]` | Change approval gating only, independent of narration. |
| `/yolo` | `/yolo [on\|off]` | Toggle the approval bypass; sugar for `/approval yolo\|normal`. |
| `/autonomy` | `/autonomy [<1-4>]` | Retired. A level still sets [verbosity and approval](../guides/modes-and-autonomy.md#autonomy-levels) together. |

## Providers and models

| Command | Aliases | Syntax | What it does |
|---|---|---|---|
| `/provider` | `/providers` | `/provider [<name>]` | Open the provider picker, or switch directly by name. Selecting Codex starts browser sign-in when needed. `/provider codex plan` uses the [ChatGPT plan sign-in](../guides/providers.md#sign-in-with-a-chatgpt-plan) and `/provider codex browser` returns to the default one. `custom` asks for an OpenAI-compatible endpoint. |
| `/model` | `/models` | `/model [<name>]` | Open the model picker for the current provider, or switch directly by name. |
| `/effort` | — | `/effort [low\|medium\|high\|xhigh\|max]` | Open the [reasoning effort](../guides/providers.md#reasoning-effort) picker, or set a level directly. Cancelling the picker shows the level, what the current model is sent and the level new agents use; the web console and `--message` show that without a picker. The choice is saved for future sessions. |
| `/daybreak` | — | `/daybreak [on\|off\|auto]` | Show or set [OpenAI Daybreak](../guides/providers.md#openai-daybreak) access for the Codex provider. The choice is saved for future sessions. |

## Skills

| Command | Syntax | What it does |
|---|---|---|
| `/skill` | `/skill [search <query> \| reload \| install <owner/repo \| URL> [skill] [--ref <ref>] \| update <name> [--ref <ref>] \| remove <name> \| <name> [args]]` | List, search or [reload](../guides/skills.md#reloading-skills) skills, [install, update or remove](../guides/skills.md#installing-skills-from-github) them after a review, or load one with optional input. The web console lists, searches and reloads. |

## Agents

| Command | Syntax | What it does |
|---|---|---|
| `/agents` | `/agents [<name\|id>] \| /agents stop <name\|id> \| /agents review <name\|id> [on\|off]` | List this session's agents and switch which one you're watching; stop one; or toggle operator review of its tool calls (only while attached). |
| `/back` | `/back` | Return focus to the main conversation. |

`Ctrl-O` is a keybinding for `/agents`. Any text already typed is stashed and
restored as the next prompt's default. It works both at the chat prompt and
mid-turn (POSIX TTY only).

## Engagements

| Command | Aliases | Syntax | What it does |
|---|---|---|---|
| `/engagements` | — | `/engagements [agents]` | List saved engagements, or the agent sub-runs behind them. |
| `/feedback` | — | `/feedback good\|bad\|skip` or `/feedback correct <answer>` | Rate the latest direct answer, clear a rating or propose a corrected answer for local review. |
| `/training` | — | `/training status`, `review [page]`, `approve <code>`, `revoke <code>` or `export` | [Review and export](../guides/engagements.md#review-local-training-examples) approved examples from the current conversation. |
| `/resume` | — | `/resume [<id>]` | Resume a previous engagement; opening an agent sub-run's id shows it read-only. |
| `/usage` | — | `/usage [<engagement-id>]` | Show [Context and Session total](../guides/providers.md#reading-token-usage) for the selected conversation, plus the combined total including agents. Cost estimates require `MODEL_PRICING_FILE`. |
| `/asset` | `/assets` | `/asset [list] \| /asset add <kind> <value> ["name"] \| /asset remove <id>` | List, add, or remove the resources being defended in the current engagement. |
| `/target` | `/targets` | `/target [list] \| /target add <kind> <value> ["name"] \| /target remove <id>` | List, add, or remove the subjects of offensive assessment in the current engagement. |

`/asset` and `/target` write the [findings ledger](tools/ledger.md)'s resource
sections directly, without going through the model. `kind` is one of `domain`, `ip`,
`url` (HTTP/S), or `repository` (an absolute local path, or `~/path`); quote values
or names containing spaces. Records belong to the current engagement, survive
`/resume`, and are shared with its agents. Adding one before the first chat message
starts an engagement. Both require `KB_ENABLED=true`, and neither role changes tool
approvals.

## Proving Ground

Use `/lab` in either terminal interface with `KB_ENABLED=true` and
`EXECUTION_ENABLED=true`. VM setup requires VirtualBox 7 on Linux or Windows.
Automatic VM setup is unavailable on macOS. Container setup requires a
running local Docker engine and, on Linux, `ip` from iproute2.
Starting a new lab downloads and runs third-party software. Use trusted
images on a dedicated host. The [web console guide](../guides/web-console.md#proving-ground)
describes supported images and networking.

| Command | What it does |
|---|---|
| `/lab start vm <entry>` | Set up a VM using the key or release ID from `/vulnhub search`. |
| `/lab start container <path>` | Use an exact `path` from the [Vulhub catalog](https://github.com/vulhub/vulhub/blob/master/environments.toml). |
| `/lab` or `/lab list` | Show managed labs, inventory IDs, power state and connection details. |
| `/lab start <id>` | Start a saved lab and configure access. |
| `/lab connect <id> [<port>]` | Reconnect to a running Docker lab or add a TCP service port. |
| `/lab disconnect <id>` | Close this session's local forwards for a Docker lab. Direct private routes remain available. |
| `/lab stop <id>` | Request VM shutdown or stop a container with a 10-second grace period. Check `/lab list` for completion. |
| `/lab remove <id> --confirm` | Permanently delete the stopped lab, its managed storage and its inventory entry. |

Use the private IP or the listed `127.0.0.1` endpoint on the Kerkov host.
The guest service may still be starting. Other local processes can use
open forwards. Each lab allows eight simultaneous connections across all
forwarded TCP ports. Kerkov provides current mappings to the model during chat
and closes forwards when you switch engagements or quit. With `--message`,
forwards last only until the command exits. After `/resume`, use
`/lab connect <id>` to reopen forwards for a running container.

## VulnHub labs

| Command | Available in |
|---|---|
| `/vulnhub` | CLI and TUI |

Only `browse`, `search` and `show` contact [VulnHub](https://www.vulnhub.com/).
Searches send the query to the public site. Results omit walkthroughs.
Use the entry key from the listing to see release metadata, published
checksums and an official link.

```text
/vulnhub browse
/vulnhub browse 2
/vulnhub search basic pentesting
/vulnhub show basic-pentesting-1,216
/vulnhub add 192.0.2.1 "Local lab" --entry basic-pentesting-1,216
/vulnhub list
/vulnhub progress 1 in-progress
/vulnhub notes 1 "Saved a clean snapshot"
```

Use `--page N` after a search to request another page. Replace the sample IP
with your local VM's address. Both the name and `--entry` are optional.
When you include a release, `/vulnhub list` prints its catalog ID in a
command such as `/vulnhub show 216`.

Adding a machine works offline and requires `KB_ENABLED=true`. If the IP
already belongs to a target, `add` tags that record and preserves its name,
environment, progress, notes, tags and connections. It refuses to replace
an existing lab. The ledger shares these records with the model and restores
them on resume.

For progress and notes, replace `1` with the saved target ID from
`/vulnhub list`. Progress can be `planned`, `in-progress`, `completed` or
`untracked`. Notes and searches preserve apostrophes and backslashes and
accept an optional pair of surrounding quotes. Notes replace the previous
text, and `/vulnhub notes 1 ""` clears it. Use `/target remove` with the
saved ID for a manually registered target. For a VM created by Kerkov,
use the [Proving Ground controls](#proving-ground).

These commands leave the CTF objective unchanged. They never download or
start a VM. Keep community machines on an isolated network.

## Workflows

| Command | Aliases | Syntax | What it does |
|---|---|---|---|
| `/assess` | | `/assess` · `/assess restart` · `/assess review [host]` · `/assess fix [host]` | Start or repeat a scan. In the CLI and TUI, choose a host to review checks or run automatic fixes. |
| `/workflow` | `/workflows` | `/workflow [list]` · `/workflow compliance <action> [host:port]` · `/workflow ctf [start\|stop]` | List workflows, start one or review its saved results. See [compliance commands](tools/compliance.md#terminal-workflow). |

`assess` and `preview` prompt for a recorded `ip` or `domain` asset, a baseline
(or an existing profile project) and SSH settings, prefilled from SSH access
recorded in the ledger. `apply` re-issues a completed preview's exact plan, and
`reassess` repeats a run's assessment with its original asset and settings, so
neither asks again. During a run, tool calls outside the plan are refused and
the rest go through your approval mode; Esc or Ctrl-C stops it. Running a
workflow in a mode outside its supported roles only warns. Runs need the interactive CLI: `--message` auto-approves tool
calls and cannot answer the setup prompts.

Runs are stored in the engagement workspace, so the terminal and the
[web console](../guides/web-console.md) read the same history. `show` prints the
stage progress, readiness checks, a per-control before/after table, and evidence
paths. A run ID may be shortened to a unique prefix of at least 6 characters.

`/workflow ctf start` sets the capture-the-flag objective for the current
engagement, starting one if the conversation is empty. Every later turn carries
the objective (speed, flag formats, recording flags with `ledger`, and the
assumption that the named targets are intentional lab or competition systems)
until `/workflow ctf stop`, `/clear` or a `/mode` switch away from Red. The objective is saved with the
engagement, so `/resume` restores it. Bare `/workflow ctf` shows whether it is
active. CTF targets Red; starting it in another mode only warns. In the web
console, `/workflow ctf` and its CTF page do the same.

Start compliance from Conversation with `/assess` or **run compliance**.
Choose a [supported profile family](tools/compliance.md#openscap-community-profiles) under **Benchmark**. In a terminal,
select the OS profile or type `rhel 10 cis` at the benchmark menu to search
all profiles. In the browser, **Find matching profile** checks the host's
platform before you choose whether to scan.
Use `/assess restart` or **restart compliance** to select an earlier run.
Use `/assess review` or `/assess fix` to choose a saved assessment. Search by host or
benchmark, use ↑/↓ to move and press Enter to choose. Use Esc to cancel.
In the browser, use **Review checks** or **Automatic fixes** on the assessment.

## Tools

| Command | Syntax | What it does |
|---|---|---|
| `/zap` | `/zap [status\|stop]` | Inspect or stop Kerkov's managed ZAP scanner. |
| `/searxng` | `/searxng [setup\|start\|stop\|status]` | Install and run a local SearXNG instance for `web_search`. |
| `/mcp` | `/mcp [status\|list [server]\|prompts [server]\|prompt <server> <prompt> [name=value ...]\|connect [server]\|disconnect <server>\|key <server> [NAME]\|login <server>\|logout <server>\|add <server> ...\|remove <server>]` | Show, connect, add or remove [MCP servers](tools/mcp.md), or send one of their prompts. |
| `/browser` | `/browser [status\|local [chrome\|edge] [profile]\|off]` | Let Kerkov act in the [Chrome or Edge you already have open](tools/local-browser.md). |

## Auth

| Command | Aliases | Syntax | What it does |
|---|---|---|---|
| `/auth` | `/credentials` | `/auth [set <target> [--session] \| remove <target>]` | Show, enter, or remove API credentials. `<target>` is a provider, tool, or profile env var; `--session` keeps a secret in memory only. |
| `/logout` | `/signout` | `/logout [<target>]` | Remove a stored credential through a confirmed picker. Signing out of a ChatGPT plan (`/logout codex plan`) also revokes that sign-in at OpenAI. Other running sessions stop using a removed Codex sign-in at their next request. |

!!! tip "See it in the CLI"
    `/help` lists all of the above; `/help <command>` prints one command's full
    syntax, aliases, examples, and related commands.
