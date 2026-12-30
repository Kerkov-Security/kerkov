<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Kerkov-Security/kerkov/main/docs/assets/kerkov-readme-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/Kerkov-Security/kerkov/main/docs/assets/kerkov-readme-light.png">
    <img src="https://raw.githubusercontent.com/Kerkov-Security/kerkov/main/docs/assets/kerkov-readme-light.png" alt="Kerkov" width="480">
  </picture>
</p>

<h1 align="center">Kerkov</h1>

<p align="center">
  <strong>Open-source AI for penetration testing, security research, and CTFs.</strong>
</p>

<p align="center">
  Plan, execute, and document penetration tests from one conversational interface—with the model, tools, and level of human control you choose.
</p>

<p align="center">
  <a href="https://github.com/Kerkov-Security/kerkov/actions/workflows/unit-tests.yml"><img src="https://github.com/Kerkov-Security/kerkov/actions/workflows/unit-tests.yml/badge.svg" alt="Unit tests"></a>
  <img src="https://img.shields.io/badge/Python-3.11.5--3.14-3776AB?logo=python&logoColor=white" alt="Python 3.11.5 through 3.14">
  <a href="https://kerkov-security.github.io/kerkov/"><img src="https://img.shields.io/badge/docs-kerkov--security.github.io-0A7E8C" alt="Documentation"></a>
  <a href="https://github.com/Kerkov-Security/kerkov/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-D22128" alt="Apache License 2.0"></a>
  <img src="https://img.shields.io/badge/status-alpha-F97316" alt="Project status: alpha">
  <a href="https://github.com/Kerkov-Security/kerkov/stargazers"><img src="https://img.shields.io/github/stars/Kerkov-Security/kerkov?style=flat&logo=github" alt="GitHub stars"></a>
</p>

<p align="center">
  <a href="https://github.com/Kerkov-Security/kerkov#quick-start">Quick start</a> ·
  <a href="https://github.com/Kerkov-Security/kerkov#features">Features</a> ·
  <a href="https://github.com/Kerkov-Security/kerkov#providers-and-modes">Providers & modes</a> ·
  <a href="https://github.com/Kerkov-Security/kerkov#how-it-works">How it works</a> ·
  <a href="https://github.com/Kerkov-Security/kerkov#documentation">Documentation</a>
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/Kerkov-Security/kerkov/main/docs/assets/kerkov-demo.gif" alt="Kerkov demo: the operator picks a model, switches to Red mode, turns on YOLO mode and sends one prompt scoping three local training apps. Three agents run in parallel and report two findings and one blocker, including a command injection finding linked to its evidence." width="900">
</p>

Kerkov brings security tools, specialist agents, and engagement evidence into
one workspace. Choose the classic CLI, the experimental full-screen terminal
interface, or the local web console.

> [!IMPORTANT]
> Use only on systems you own or have explicit permission to test. Keep testing within the agreed scope. Kerkov is alpha software; interfaces, configuration, and stored data formats may change.

## Features

- **One engagement workspace.** Search and resume saved sessions, manage assets and
  targets, inspect resource profiles, and explore recorded relationships on an
  interactive network map.
- **Tools that do the work.** Run commands and supervised processes, edit files,
  make authenticated HTTP requests, automate browsers, and manage container labs.
- **Browser control from the console.** Preview pages, take control to navigate or
  sign in, then return control to Kerkov. Choose fresh sessions or persistent profiles.
- **Specialist agents.** Delegate work, inspect live output, send instructions,
  stop agents, and review reports. Optional model routing selects from configured
  tiers for delegated tasks.
- **Evidence that stays with the engagement.** Record findings in a shared ledger,
  recall saved tool output, and browse generated scripts and workspace files in
  the console.
- **Security integrations.** Use CVE intelligence, OWASP ZAP, OpenGrep SAST, Syft
  SBOMs, Grype vulnerability scans, and web search.
- **Automation and compliance.** Run reviewed Ansible playbooks and snapshot reusable
  engagement profiles. Assess SSH hosts with containerized Cinc Auditor and import
  Cinc/InSpec JSON reports with control-level evidence.
- **Operator control and usage visibility.** Choose strict, normal, permissive, or
  YOLO approvals independently of output verbosity. Inspect engagement and agent
  token usage with `/usage`; optional local pricing enables cost estimates.

## Quick start

You need [uv](https://docs.astral.sh/uv/) and access to a
[supported provider](https://github.com/Kerkov-Security/kerkov#providers-and-modes). On Intel Macs, install the
[native build prerequisites](https://kerkov-security.github.io/kerkov/get-started/install/#intel-macos-build-prerequisites)
first.

```bash
uv tool install --python 3.13 kerkov
kerkov
```

uv downloads Python 3.13 if you don't have it. On first launch, Kerkov asks which
interface to use and can remember your choice. The `--interface` flag selects one
for a single run. Upgrade later with `kerkov update`.

Choose a provider and follow setup. API keys use a masked prompt and are saved
through the OS keyring or a protected local-file fallback; Codex uses browser
sign-in. No `.env` file is required for ordinary interactive use.

Start with a scoped request:

```text
Review this local application for authentication and access-control flaws.
Do not test anything outside http://127.0.0.1:3000.
```

### Run from source

```bash
git clone https://github.com/Kerkov-Security/kerkov.git
cd kerkov
uv sync --locked
uv run kerkov
```

The rest of this page uses the installed command names. From a checkout, prefix
them with `uv run`.

### Try the full-screen terminal

Run `kerkov --interface tui` in an interactive terminal. The
[experimental terminal UI](https://kerkov-security.github.io/kerkov/guides/terminal-ui/)
is included in the base install. Press `F1` for keyboard shortcuts.

### Launch the web console

Add the `web` extra, then start the console:

```bash
uv tool install --python 3.13 "kerkov[web]"
kerkov --interface web
```

From a checkout, run `uv sync --locked --extra web` instead.

The console opens at `http://127.0.0.1:8764/`. Use its engagement, inventory,
network map, Browser, Scripts, and agent views alongside the conversation.
Browser automation also needs
[Chromium](https://kerkov-security.github.io/kerkov/get-started/install/#chromium).

> [!WARNING]
> The console has no user-account authentication and is loopback-only. Do not expose it through a LAN, tunnel, or reverse proxy.

Docker, scanner binaries, and Ansible are optional prerequisites for their
respective tools. See the [installation guide](https://kerkov-security.github.io/kerkov/get-started/install/),
[Ansible setup](https://kerkov-security.github.io/kerkov/reference/tools/ansible/#setup),
and [compliance guide](https://kerkov-security.github.io/kerkov/reference/tools/compliance/).
The compliance starter profile is an integration example, not a CIS/STIG benchmark.

### Continue an engagement

```bash
kerkov --continue                # resume the most recent engagement
kerkov --resume <engagement-id>   # resume a specific engagement
kerkov --mode blue               # start in defensive Blue mode
```

Use `/help` for commands, `/provider` and `/model` to switch models, and
`/usage` to inspect saved usage. For scripted runs, see
[non-interactive use](https://kerkov-security.github.io/kerkov/guides/non-interactive/).

> [!CAUTION]
> Non-interactive CLI runs auto-approve tool calls. Use an isolated environment and a tightly scoped prompt and target.

## Providers and modes

**Providers:** Anthropic, Google Gemini, NVIDIA NIM, OpenRouter, DeepSeek, Ollama,
Codex, and any OpenAI-compatible endpoint. Ollama supports a local endpoint; Codex uses browser-based sign-in.
See [provider setup](https://kerkov-security.github.io/kerkov/guides/providers/).

Modes are security-team roles:

| Mode | Focus |
| --- | --- |
| **Red** | Red-team objectives, exploitation chains, attack-path analysis, and evasion |
| **Purple** (default) | Methodical testing, controlled validation, evidence, and remediation guidance |
| **Blue** | Hardening, compliance, vulnerability management, detection, and fix-then-verify; no exploitation |

Start with `--mode red|purple|blue`; use `/mode` during a session to switch. The
old names (`recon`, `audit`, `offensive`, `ctf`) are no longer accepted.

Normal approvals are the default: configured allow/deny rules apply, and unmatched
calls ask first. Strict prompts for every non-denied call; permissive approves
every non-denied call. YOLO bypasses prompts and rules; enable it with `--yolo`,
`/yolo`, or the web console approval picker. See [approvals](https://kerkov-security.github.io/kerkov/guides/approvals/)
and [modes](https://kerkov-security.github.io/kerkov/guides/modes-and-autonomy/).

## How it works

The CLI, terminal UI, web console, and delegated agents all use
`ConversationEngine`. It sends the conversation to the model, checks approval
for each requested tool, and adds the result or denial to the conversation.
The next model call can then use that information.

[![Kerkov component map showing the shared conversation engine, provider, approval strategy, tools, output, and memory.](https://raw.githubusercontent.com/Kerkov-Security/kerkov/main/docs/assets/component-map.svg)](https://github.com/Kerkov-Security/kerkov/blob/main/docs/assets/component-map.svg)

Explore the [architecture diagrams](https://github.com/Kerkov-Security/kerkov/blob/main/docs/concepts/architecture-diagrams.md)
to follow a file read, see how agents report back, and trace how Kerkov
stores results and decides when to ask for approval.

## Documentation

- **[First engagement](https://kerkov-security.github.io/kerkov/get-started/first-engagement/)** — a walkthrough against your own machine.
- **[Web console](https://kerkov-security.github.io/kerkov/guides/web-console/)** — engagements, resources, browser controls, scripts, and agents.
- **[Tool reference](https://kerkov-security.github.io/kerkov/reference/tools/)** — tools, prerequisites, and execution boundaries.
- **[Agents and model routing](https://kerkov-security.github.io/kerkov/concepts/agent-subsystem/)** — delegation, routing setup, and usage accounting.
- **[Configuration](https://kerkov-security.github.io/kerkov/reference/configuration/)** — settings, credentials, and optional cost estimates.
- **[Architecture](https://kerkov-security.github.io/kerkov/concepts/architecture/)** — the shared runtime, persistence, and approval layer.

## Contributing

```bash
uv sync --locked --extra dev --extra test --extra web --extra automation
uv run python -m playwright install chromium
uv run python -m flake8 --select=E301,E302,E303,E305,E306 src tests
uv run python -m pytest tests
```

Issues and pull requests are welcome. See the
[development guide](https://kerkov-security.github.io/kerkov/contributing/development/)
for setup and contribution details.

Licensed under [Apache 2.0](https://github.com/Kerkov-Security/kerkov/blob/main/LICENSE). See [SECURITY.md](https://github.com/Kerkov-Security/kerkov/blob/main/SECURITY.md) to report a vulnerability.
