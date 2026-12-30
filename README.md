<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/kerkov-readme-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/kerkov-readme-light.png">
    <img src="docs/assets/kerkov-readme-light.png" alt="Kerkov" width="480">
  </picture>
</p>

<h1 align="center">Kerkov</h1>

<p align="center">
  <strong>Open-source AI for penetration testing, compliance, security research, and CTFs.</strong>
</p>

<p align="center">
  Test applications, assess hosts, and verify fixes in one conversation.
  You choose the model, the tools, and which actions need approval.
</p>

<p align="center">
  <a href="https://github.com/Kerkov-Security/kerkov/actions/workflows/unit-tests.yml"><img src="https://github.com/Kerkov-Security/kerkov/actions/workflows/unit-tests.yml/badge.svg" alt="Unit tests"></a>
  <img src="https://img.shields.io/badge/Python-3.11.5--3.14-3776AB?logo=python&logoColor=white" alt="Python 3.11.5 through 3.14">
  <a href="https://kerkov-security.github.io/kerkov/"><img src="https://img.shields.io/badge/docs-kerkov--security.github.io-0A7E8C" alt="Documentation"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-D22128" alt="Apache License 2.0"></a>
  <img src="https://img.shields.io/badge/status-alpha-F97316" alt="Project status: alpha">
  <a href="https://github.com/Kerkov-Security/kerkov/stargazers"><img src="https://img.shields.io/github/stars/Kerkov-Security/kerkov?style=flat&logo=github" alt="GitHub stars"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#compliance-from-chat">Compliance</a> ·
  <a href="#features">Features</a> ·
  <a href="#providers-and-modes">Providers & modes</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#documentation">Documentation</a>
</p>

| Red team · Penetration testing | Blue team · Compliance |
| :---: | :---: |
| [![The operator selects Red mode and YOLO approvals, scopes one prompt to three local training apps, and opens the evidence for a finding.](docs/assets/kerkov-demo.gif)](docs/assets/kerkov-demo.gif) | [![The operator starts a compliance assessment in chat, previews and applies Ansible fixes, then compares six failed checks with six passes.](docs/assets/kerkov-cis-blue.gif)](docs/assets/kerkov-cis-blue.gif) |
| Three agents test three local apps in parallel. Review two findings and one blocker. | Type `run compliance` in chat. Fix cron permissions and see six CIS checks pass. |

> [!IMPORTANT]
> Use only on systems you own or have explicit permission to test. Keep testing within the agreed scope. Kerkov is alpha software. Interfaces, configuration, and stored data formats may change.

## Features

Use the CLI, experimental full-screen terminal (TUI), or local web console.
All three share engagement history and approval rules.

- **[Coordinate specialist agents](https://kerkov-security.github.io/kerkov/guides/agents/).**
  Split a test across agents, follow their output, redirect or stop work, and
  review reports. Route tasks to different models or use one throughout.
- **[Assess compliance and verify fixes](#compliance-from-chat).** Check hosts
  with Cinc Auditor or OpenSCAP. Import existing reports, inspect evidence for
  each control, and compare results before and after Ansible remediation.
- **Automate repeatable work.** Save host and playbook settings in an
  [Ansible profile](https://kerkov-security.github.io/kerkov/reference/tools/ansible/)
  and run reviewed playbooks across selected hosts.
- **Investigate applications.** Run commands, edit files, make authenticated
  HTTP requests, and review OWASP ZAP findings. Take control of the
  [browser](https://kerkov-security.github.io/kerkov/guides/web-console/#controlling-the-browser)
  to sign in, then hand it back to Kerkov.
- **Review code and dependencies.** Scan source with OpenGrep, generate a
  software bill of materials with Syft, and check it for vulnerabilities with
  Grype. Research CVEs with built-in lookups and web search.
- **Practice in labs.** Use [Proving Ground](https://kerkov-security.github.io/kerkov/guides/web-console/#proving-ground)
  to start local container labs or virtual machines and track CTF progress.
- **Keep the evidence.** Map assets and targets, record findings in a shared
  ledger, and recall tool output when you resume an engagement. Browse saved
  scripts and workspace files in the console.

## Quick start

You need [uv](https://docs.astral.sh/uv/), Python 3.11.5–3.14, and access to a
[supported provider](#providers-and-modes). On Intel Macs, install the
[native build prerequisites](https://kerkov-security.github.io/kerkov/get-started/install/#intel-macos-build-prerequisites)
first.

```bash
git clone https://github.com/Kerkov-Security/kerkov.git
cd kerkov
uv sync --locked
uv run kerkov --interface cli
```

Run `uv run kerkov` without an interface flag to use your saved choice.
If you haven't saved one, Kerkov asks which interface to use in an interactive
terminal. The `--interface` flag selects an interface for one run.

Choose a provider and follow setup. API keys use a masked prompt and are saved
through the OS keyring or a protected local-file fallback. Codex uses browser
sign-in. No `.env` file is required for ordinary interactive use.

For a first test, give Kerkov a specific target and scope.

```text
Review this local application for authentication and access-control flaws.
Do not test anything outside http://127.0.0.1:3000.
```

### Try the full-screen terminal

Run `uv run kerkov --interface tui` in an interactive terminal. The
[experimental terminal UI](https://kerkov-security.github.io/kerkov/guides/terminal-ui/)
is included in the base install. Press `F1` for keyboard shortcuts.

### Launch the web console

Run these commands from the same checkout.

```bash
uv sync --locked --extra web
uv run kerkov --interface web
```

The console opens at `http://127.0.0.1:8764/`. Use the sidebar to switch
between **Conversation**, **Compliance**, and the rest of your workspace.
Install Chromium if you want Kerkov to automate a browser.

```bash
uv run python -m playwright install chromium
```

> [!WARNING]
> The console has no user-account authentication and is loopback-only. Do not expose it through a LAN, tunnel, or reverse proxy.

### Compliance from chat

In **Blue** or **Purple** mode, type `run compliance` or `/assess` in the main
conversation. For Cinc Auditor scans, start Docker where Kerkov runs
(Linux, macOS, or WSL) and configure SSH access to the host. You also need
[Ansible](https://kerkov-security.github.io/kerkov/reference/tools/ansible/#setup)
to preview or apply fixes.

1. In the web console, check the host, SSH port, and profile on the conversation
   card. Choose **Review setup** to make changes or **Start assessment** to scan.
2. If checks fail and the profile has a paired playbook, choose **Preview fixes**
   in **Compliance**. Review the proposed tasks in chat. Ansible check mode
   can still make changes.
3. Choose **Apply fixes** in chat. Kerkov follows your approval rules, runs
   the playbook, and checks the same profile again. Open the report to compare
   each control's **Before** and **After** results.

Ask `Why did that fail?` in the same conversation, or type `restart compliance`
to repeat a saved assessment without applying fixes. See the
[web walkthrough](https://kerkov-security.github.io/kerkov/guides/web-console/#compliance)
or the [CLI and TUI workflow](https://kerkov-security.github.io/kerkov/reference/tools/compliance/#terminal-workflow).

The [Blue team demo](docs/assets/kerkov-cis-blue.gif) uses a scripted local
provider to coordinate real scans and fixes on a Debian 12 lab host. Its
custom InSpec profile covers six CIS Level 1 cron permission checks
(5.1.2–5.1.7). The bundled starter profile is a separate integration example.

### Continue an engagement

The examples below use installed command names. From a checkout, prefix them with
`uv run`.

```bash
kerkov --continue                # resume the most recent engagement
kerkov --resume <engagement-id>   # resume a specific engagement
kerkov --mode blue               # start in defensive Blue mode
```

Use `/help` to explore commands. Switch providers with `/provider` or change
models with `/model`. Check engagement and agent token usage with `/usage`.
Configure local pricing to include cost estimates. For scripted runs, see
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

[![Kerkov component map showing the shared conversation engine, provider, approval strategy, tools, output, and memory.](docs/assets/component-map.svg)](docs/assets/component-map.svg)

Explore the [architecture diagrams](docs/concepts/architecture-diagrams.md)
to follow a file read, see how agents report back, and trace how Kerkov
stores results and decides when to ask for approval.

## Documentation

- **[First engagement](https://kerkov-security.github.io/kerkov/get-started/first-engagement/)** — a walkthrough against your own machine.
- **[Web console](https://kerkov-security.github.io/kerkov/guides/web-console/)** — engagements, resources, browser controls, scripts, and agents.
- **[Compliance](https://kerkov-security.github.io/kerkov/reference/tools/compliance/)** — supported profiles, scanner setup, remediation, and evidence exports.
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

Licensed under [Apache 2.0](LICENSE). See [SECURITY.md](SECURITY.md) to report a vulnerability.
