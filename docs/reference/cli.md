# Command-Line Interface

Kerkov installs two commands, `kerkov` and `kerkov-web`. This page lists the
`kerkov` options and explains how to start the web console.

## `kerkov`

```
kerkov [--mode {red,purple,blue}] [--continue | --resume <id>]
       [--message <text> ...] [--no-welcome]
       [--verbosity {quiet,normal,detailed}]
       [--approval {strict,normal,permissive,yolo}] [--yolo]
       [--interface {cli,tui,web}] [--sudo] [--version]
kerkov setup <component> [--timeout <seconds>]
kerkov update
```

In an interactive terminal, `kerkov` with no arguments asks you to choose
`cli`, `tui` or `web` unless you have a saved preference. The default mode is
**purple**. You can change the provider, model, mode, approvals and other settings
with [slash commands](slash-commands.md).

### Options

| Flag | Argument | Default | Effect |
|---|---|---|---|
| `-h`, `--help` | — | — | Print help and exit. Use `kerkov setup --help` for setup options. |
| `--mode` | `red`, `purple`, `blue` | `purple` | Select the starting [team role](../guides/modes-and-autonomy.md#modes) in the CLI or with an explicit `--interface tui`. In the web console use the **Role** button or `/mode`. |
| `--continue` | — | — | Resume the most recent engagement. |
| `--resume` | `<engagement-id>` | — | Resume a specific engagement. If the id is an agent sub-run, it opens read-only. |
| `--message` | `<text>` | — | Run one message non-interactively, then exit. Repeatable; messages run in order. |
| `--no-welcome` | — | — | Suppress the welcome panel (for non-interactive or scripted runs). |
| `--sudo` | — | off | Run the entire interactive terminal agent and its tools as root on Unix or WSL. See [Running as root](#running-as-root). |
| `--verbosity` | `quiet`, `normal`, `detailed` | `normal` | Set how much Kerkov explains, overriding `VERBOSITY`. The former names still work. |
| `--approval` | `strict`, `normal`, `permissive`, `yolo` | `normal` | Set which calls ask first, overriding `APPROVAL_MODE` and the approval mode of a conversation resumed at terminal startup. |
| `--yolo` | — | — | Skip all tool-approval prompts for this run. Sugar for `--approval yolo`. |
| `--interface` | `cli`, `tui`, `web` | saved / prompt | Start the terminal CLI, the experimental full-screen TUI, or the web console. Overrides the saved `INTERFACE` preference; `web` requires the `web` extra. `tui` falls back to the CLI for one-shot and non-TTY runs. The web console honors `--approval`, `--verbosity`, and `--yolo` for that server run. |
| `--version` | — | — | Print the installed version and exit. |

Choose either `--continue` or `--resume <id>`. Both support `--message`.
An empty or whitespace-only ID stops startup before any message is sent.
Without an explicit interface, `--continue`, `--resume`, `--mode`, `--message`
and piped prompts select the CLI even if you saved `tui` or `web`. An explicit
`--interface web` rejects these inputs. In an interactive terminal, use
`kerkov --interface tui --continue` or `kerkov --interface tui --resume <id>`
to resume in the [full-screen TUI](../guides/terminal-ui.md).

For example, `kerkov --continue --approval normal` opens the latest conversation
with normal approvals even if it was saved in YOLO mode. The CLI and TUI
show the difference on startup. Without an explicit `--approval` or `--yolo`,
the saved mode applies. To save a new preference for the conversation, use
`/approval normal`. Switching conversations with `/resume` loads the selected
conversation's saved mode. One-shot commands still follow the
[non-interactive rules](#non-interactive-use).

At either first-run interface prompt, Ctrl+D (end of input) exits without
saving a choice or launching an interface. If saving fails after you confirm,
Kerkov shows the error and uses your selection for this run.

There is no flag for [continuation](../guides/modes-and-autonomy.md#continuation).
Set `CONTINUATION`, or use
[`/continuation`](slash-commands.md#modes-and-behavior) at runtime.

### Running as root

From a trusted checkout, run `uv run kerkov --sudo`. Kerkov asks the system's
`sudo` to start the same Python environment as root. **The entire agent and
its tools have root privileges**, including code from the checkout and its
dependencies. Tool approval settings still apply.

The session starts in root's home directory and uses root's settings, credentials
and engagements. It skips the checkout's `.env` during startup.
Kerkov asks `sudo` to keep the exported `LLM_PROVIDER`, `DEFAULT_OLLAMA_MODEL`,
`OLLAMA_BASE`, `OLLAMA_NUM_CTX` and `UPDATE_CHECK` variables, subject to local
policy. Files created during the session can be owned by root.

The flag selects the CLI even if you saved a web preference. You can explicitly
choose `--interface tui`. Web, setup, `--message` and piped input are excluded.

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

The [exit status](../guides/non-interactive.md#exit-status) is `1` if any
requested turn fails to run or complete, even if a later turn succeeds. It is
`3` if the only failures are OpenAI cyber-policy refusals.

Both non-interactive paths auto-approve tool calls, so they can list and show
saved workflow runs but refuse to start one (`/workflow compliance assess` and
the like); run those from the interactive CLI.

### `kerkov setup`

Installs or verifies an optional local tool. Kerkov never installs these
silently; this is the explicit path.

| Argument | Values | Effect |
|---|---|---|
| `component` | `opengrep`, `ansible` | The OpenGrep setup can install the tool. The Ansible check only reports whether `ansible-playbook` is available. |
| `--timeout` | seconds (default `600`) | Time limit for OpenGrep setup. |

```bash
kerkov setup opengrep
```

### `kerkov update`

Updates an installed Kerkov. By default it checks for the latest stable
[release](https://github.com/Kerkov-Security/kerkov/releases). Your
`~/.kerkov/` data stays in place. If the release check times out, the command
reports the timeout and exits without starting an update.
If the recorded installation source is unreadable, the command stops before
checking releases. If it cannot read the uv receipt or identify the recorded
extras, it leaves the installation unchanged.

| Installed with | What the command does |
|---|---|
| `uv tool install kerkov` from PyPI | Upgrades to the latest release with `uv tool upgrade`, keeping the recorded extras, added packages and command directory. If you limited the Kerkov version, for example with `==0.3.0`, `<0.4`, a constraints file or an overrides file, it leaves the installation unchanged and explains how to upgrade. |
| `pipx install kerkov` | Changes nothing. Use `pipx upgrade kerkov`. |
| `pip install kerkov` | Runs `pip install --upgrade` with the latest PyPI release in the same Python environment. It requests `web` if the web dependencies are present. |
| One-line installer, or `uv tool install` with a release wheel | Installs the latest release wheel with uv, keeping the recorded extras and command directory. |
| `uv tool install git+https://…` | Runs `uv tool upgrade kerkov`, which follows that git source instead of releases. |
| `pip` with a release wheel | Runs `pip install --upgrade` with the latest release wheel in the same Python environment. It requests `web` if the web dependencies are present. For other extras such as `automation`, repeat your pip install with `--upgrade`, the original extras and the new wheel. |
| Source checkout | Changes nothing. Use `git pull`, then `uv sync`. |

For a uv release install with extra packages added through `--with`, repeat your
original install command with the new wheel URL shown by Kerkov. Keep the same
options, `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR`. For Git installs through uv,
`kerkov update` skips the release check and uses the existing tool configuration,
including `--with`.

On Windows the update continues in a new window, because Windows locks the
files of a running program. The window waits until every Kerkov session is
closed. On Linux and macOS, close other Kerkov sessions before you update.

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

If the operating system cannot start the server or check its readiness,
the launcher reports the error and exits with status 1 without opening a browser.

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
