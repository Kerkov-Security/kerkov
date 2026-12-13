# Command-Line Interface

Kerkov installs two console commands: `kerkov` (the interactive assistant) and
`kerkov-web` (the web console). This page lists every flag on both.

## `kerkov`

```
kerkov [--mode {red,purple,blue}] [--continue | --resume <id>]
       [--message <text> ...] [--no-welcome]
       [--verbosity {guided,standard,aggressive,silent}]
       [--approval {strict,normal,permissive,yolo}] [--yolo]
       [--interface {cli,tui,web}] [--sudo] [--version]
kerkov setup <component> [--timeout <seconds>]
```

On first launch in an interactive terminal, `kerkov` offers the full-screen
[terminal UI](../guides/terminal-ui.md) (default) and the web console. It can
remember your choice. New sessions start in **purple** mode by default.
Use [slash commands](slash-commands.md) to change the provider, model, mode,
autonomy or approval settings during a session.

### Options

| Flag | Argument | Default | Effect |
|---|---|---|---|
| `--mode` | `red`, `purple`, `blue` | `purple` | Operational mode (security-team role) at startup. The old names (`recon`, `audit`, `offensive`, `ctf`) are no longer accepted. Terminal only: it starts the terminal UI over a saved `web` preference, and is refused with `--interface web` (pick the mode in the console instead). |
| `--continue` | — | — | Resume the most recent conversation. If there are none, start a fresh session. |
| `--resume` | `<engagement-id>` | — | Resume a specific engagement. Agent sub-runs open read-only. A missing or incompatible conversation prints an error and exits with status 1. |
| `--message` | `<text>` | — | Run one message non-interactively, then exit. Repeatable; messages run in order. |
| `--no-welcome` | — | — | Suppress the welcome panel (for non-interactive or scripted runs). |
| `--sudo` | — | off | Run the entire interactive terminal agent and its tools as root on Unix or WSL. See [Running as root](#running-as-root). |
| `--verbosity` | `guided`, `standard`, `aggressive`, `silent` | preset | Pin narration verbosity, overriding `VERBOSITY` and the autonomy preset. |
| `--approval` | `strict`, `normal`, `permissive`, `yolo` | preset | Pin approval gating, overriding `APPROVAL_MODE` and the autonomy preset. |
| `--yolo` | — | — | Skip all tool-approval prompts for this run. Sugar for `--approval yolo`. |
| `--interface` | `tui`, `web`, `cli` | saved / prompt | Override the [saved interface](configuration.md#interface-selection) for one run. The terminal UI falls back to the legacy CLI for one-shot and non-TTY runs. An explicit `web` launches the console even without a TTY. It requires the `web` extra and honors `--approval`, `--verbosity` and `--yolo` for that server run. |
| `--version` | — | — | Print the installed version and exit. |

There is deliberately no `--autonomy` flag: autonomy is a preset over the two
independent axes above. Set the starting level with `AUTONOMY_LEVEL`, or change
it at runtime with [`/autonomy`](slash-commands.md#modes-and-autonomy).

### Running as root

From a trusted checkout, run `uv run kerkov --sudo`. Kerkov asks the system's
`sudo` to start the same Python environment as root. **The entire agent and
its tools have root privileges**, including code from the checkout and its
dependencies. Tool approval settings still apply.

The session starts in root's home directory and uses root's settings, credentials
and engagements. It skips the checkout's `.env` during startup.
Kerkov asks `sudo` to keep the exported `LLM_PROVIDER`, `DEFAULT_OLLAMA_MODEL`
and `OLLAMA_BASE` variables, subject to local policy. Files created during the
session can be owned by root.

The flag selects the legacy CLI even if you saved a web preference. Add
`--interface tui` to use the full-screen UI. Web, setup, `--message` and
piped input are excluded.

### Non-interactive use

`--message` runs one or more prompts and exits — the basis for scripted or CI
use. Pair it with `--no-welcome` for clean output:

```bash
kerkov --message "scan 10.0.0.1 for open services" --no-welcome
kerkov --message "enumerate" --message "then suggest next steps" --no-welcome
```

If stdin is not a TTY and no `--message` is given, Kerkov reads prompts from
stdin, one per non-empty line:

```bash
echo "summarize the findings ledger" | kerkov --no-welcome
```

Both non-interactive paths auto-approve tool calls, so they can list and show
saved workflow runs but refuse to start one (`/workflow compliance assess` and
the like); run those from the interactive CLI.

### `kerkov setup`

Installs or verifies an optional local tool. Kerkov never installs these
silently; this is the explicit path.

| Argument | Values | Effect |
|---|---|---|
| `component` | `opengrep` | The optional tool to install or verify. |
| `--timeout` | seconds (default `180`) | Maximum time the setup step may take. |

```bash
kerkov setup opengrep
```

## `kerkov-web`

The web console is a single-operator, loopback-only UI over the same runtime. It
requires the web extra:

```bash
uv sync --extra web        # or: pip install "kerkov[web]"
kerkov-web runserver       # serves on http://127.0.0.1:8764
```

`kerkov --interface web` starts the same server and opens a browser; the
startup prompt does the same when you pick **web**. `kerkov-web` is the direct
entry point and a thin wrapper over Django's management commands, so it accepts
the usual Django subcommands; `runserver` is the one you want. It loads the same
`.env` as the CLI.

| Behavior | Detail |
|---|---|
| Default bind | `127.0.0.1:8764` when no address is given. |
| Loopback only | Binding to a non-loopback host is refused — the console is unauthenticated by design. |
| Access token | Guarded by `KERKOV_WEB_ACCESS_TOKEN`; a fresh token is generated and printed at startup if unset. |

Pass an alternate loopback address the usual way:

```bash
kerkov-web runserver 127.0.0.1:9000
```

Configuration for both commands lives in [Configuration](configuration.md);
web-specific variables (`KERKOV_WEB_*`) are listed there under **Web console**.
