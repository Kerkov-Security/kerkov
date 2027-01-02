# `exec` and `process`

`exec` runs commands. `process` drives the ones that are still running.

Together they are Kerkov's whole command-execution surface — there is no separate
shell tool. A command that prints and quits is one `exec` call; a command you
keep talking to (an SSH shell, a REPL, `msfconsole`) is one `exec` call that
returns a session id, and then a conversation of `process` calls against it.

The mechanism behind both — PTY allocation, terminal emulation, buffering,
process-tree termination — is documented in
[Process management](../../concepts/process-management.md).

## `exec`

The tool description tells the model which host OS and shell commands run
under (`bash -c` on Linux and macOS; `cmd /c` on Windows unless
`WINDOWS_DEFAULT_SHELL` selects PowerShell), so it does not reach for POSIX
commands on a Windows host. The line is fixed per host, so it does not disturb
prompt caching.

### Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `command` | string | **required** | The command line to run. |
| `mode` | `one_shot` \| `session` \| `daemon` | **required** | What kind of work this is. See below. |
| `stdio` | `auto` \| `pty` \| `pipe` | `auto` | Terminal shape. `auto` gives every mode a PTY. `pipe` forces plain subprocess semantics; rejected with `mode=session`. |
| `workdir` | string | engagement workspace | Working directory for the command. |
| `timeout` | integer | `120` | Overall timeout in seconds, after which the process tree is killed. `one_shot` only; the other modes reject a non-default value. |
| `no_output_timeout` | integer | `60` | Kill the process after this many seconds with no output. `one_shot` only; `session` and `daemon` reject a non-default value. |

### Modes

`mode` is required because it is not inferable from the binary, and getting it
wrong is the difference between a useful session and a timeout.

| Mode | For | Returns | Timers |
|---|---|---|---|
| `one_shot` | Runs and exits on its own: `ls`, `curl`, `nmap`, a script that prints and quits. | The output, once it finishes. | Both `timeout` and `no_output_timeout` apply. |
| `session` | Anything you will send more input to: SSH and `su` shells, REPLs (`python3 -i`, `msfconsole`, `sqlite3`), and anything needing a terminal (`sudo` password prompts, `vim`, `less`). | A `session_id` after a short startup check (see Returns). | Neither. Interactive sessions pause between commands by design. |
| `daemon` | Long-lived processes you start and leave: `openvpn`, tunnels, listeners. | A `session_id` after a short startup check (see Returns). | Neither. A daemon going quiet after its handshake is normal. |

The rule of thumb: **if you will send a second command to the same target, you
want `session`, not a second `one_shot`.** Two `one_shot` calls are two
unrelated processes, so `cd /tmp` followed by `ls` lists your home directory.

Sessions and daemons last until they exit, are killed with `process`, or
Kerkov quits: every way out of the CLI and TUI (`/q`, `Ctrl-C`, end of input,
the end of a `--message` run) stops them, as does closing a web console tab.

### Approval

Prompts by default. `exec` is the one tool that offers **no broad rung at all**:
an approval here saves as that exact command or nothing.

This is deliberate. `argv[0]` is not a security boundary — `sudo *` and `bash *`
are blanket grants wearing a program name, and `curl *` exfiltrates. Widening
`exec` should be a considered edit to `approvals.yaml`, not a keystroke at a
prompt. `timeout` and `no_output_timeout` never reach a saved rule.

Three deny rules ship enabled, and a deny is refused without a prompt:

- `rm` with a recursive or force flag (`-r`, `-R`, `-f`, clusters such as `-rf`,
  `--recursive`, `--force`) where `rm` runs as a command. That means at the
  start, after a newline, `;`, `&`, `|`, `(`, `{`, a backtick or a quote, after
  a wrapper such as `xargs` or `env`, or as a path ending in `/rm`.
  `docker run --rm`, `docker rm -f` and words that merely contain `rm` do not
  match. See `config/approvals.yaml` for the exact regex.
- `sudo` anywhere as a word: `"exec({'command': 're:(^|[^a-z])sudo($|[^a-z])'})"`
- `mkfs` or `shred` anywhere: `"exec({'command': 're:.*(mkfs|shred).*'})"`

The `sudo` deny is the one operators most often relax; see
[Approvals](../../guides/approvals.md) for how to override packaged rules from
`~/.kerkov/approvals.yaml`. That deny rule is the only thing enforcing the sudo
boundary — `REQUIRE_SUDO_APPROVAL` is declared in the configuration but not read
by the runtime, so changing it has no effect.

Set [`EXECUTION_ENABLED=false`](../configuration.md#tool-execution) to leave
`exec` and `process` out of the model's tools. A call that reaches `exec` anyway
is refused with `metadata.policy = "execution_disabled"`.

### Returns

For `one_shot`, the command's output, with `metadata.status` of `completed` or
`failed` alongside `exit_code`, `duration_ms`, `cwd`, `mode`, `stdio`, and — on a
kill — `exit_signal`, `timed_out` and `no_output_timed_out`, so a timeout is
distinguishable from a non-zero exit.

For `session` and `daemon`, `exec` first waits up to 3 seconds for the process
to start: it returns as soon as the process exits, or once its first visible
output has been quiet for a second. Control-only terminal traffic, such as
ConPTY's startup negotiation, does not count as output. A process still running then gets a line naming the
session id plus whatever it printed while starting; that output is consumed, so
the next `poll` shows only what follows. Metadata carries `status: "running"`,
`session_id`, `pid`, `started_at`, `cwd`, `mode`, and `stdio`.

A process that exits during that window is reported instead of being called
running: its output, `Process exited during startup with code N.`, and
`metadata.status` of `completed` or `failed` with `exit_code` and `exit_signal`.
A non-zero exit is a failed call. This is what catches a missing binary or a
shell stub with nothing behind it, such as `bash` on Windows without WSL.

`stdio` in the metadata is what the process **actually got**, which can differ
from what was asked: `auto` requests a PTY, and a platform that cannot supply one
falls back to pipes with a logged warning. Check it before assuming interactive
behavior works.

### Examples

A one-shot scan:

```json
{ "command": "nmap -sV -p- 10.10.10.5", "mode": "one_shot", "timeout": 900 }
```

An interactive session, then driving it:

```json
{ "command": "sshpass -p 'hunter2' ssh -o StrictHostKeyChecking=no bob@10.10.10.5", "mode": "session" }
```

```json
{ "action": "run", "session_id": "4f2a9c1e", "text": "id; uname -a" }
```

A daemon left running for the rest of the engagement:

```json
{ "command": "openvpn --config /home/kali/htb.ovpn", "mode": "daemon" }
```

Machine-readable output, no terminal:

```json
{ "command": "kubectl get pods -o json", "mode": "one_shot", "stdio": "pipe" }
```

`pipe` is worth reaching for when a PTY would corrupt the output: it keeps
stderr separate, reports `isatty()` as false, and suppresses the escape
sequences a program emits when it thinks it is on a terminal.

## `process`

Manages the sessions `exec` started. Every action but `list` needs a
`session_id`.

### Actions

| Action | What it does | Default approval |
|---|---|---|
| `run` | Type text into a terminal session, press Enter and return the new output. | Prompts |
| `list` | Every session, running and finished. | Allowed |
| `poll` | New output since the last read, optionally waiting for more. | Allowed |
| `log` | Output history: the last 200 lines, or a window you page into. | Allowed |
| `paste` | Type text into a PTY session without pressing Enter. | Prompts |
| `submit` | Press Enter. | Prompts |
| `write` | Send raw bytes to stdin. Pipe sessions only. | Prompts |
| `send_keys` | Send control or special keys. | Prompts |
| `kill` | Terminate the session's process tree. | Prompts |

**Use `run` for commands in a terminal session.** It does what `paste`, `submit`
and `poll` do, in one call. Use `paste` and `submit` separately for a password
prompt or a full-screen program. If the text cannot be typed, `run` returns an error
and does not press Enter. `run` needs a session started with
`mode=session` that got a terminal; a finished session, a daemon or a pipe
session returns an error and nothing is sent.

`write` exists for `stdio=pipe` sessions, where there is no terminal to type into.
`send_keys` is only for keys that have no text form — `C-c`, `Up`, `Tab`,
`Escape`, `F1`–`F12` — never for typing.

### Parameters

| Parameter | Type | Default | Applies to |
|---|---|---|---|
| `action` | string | **required** | — |
| `session_id` | string | — | Every action except `list` |
| `text` | string | — | `run`, `paste` |
| `bracketed` | boolean | auto-detected | `run`, `paste`. Overrides the session's tracked bracketed-paste state. If a paste fails — a password prompt is the usual case — retry with `false`. |
| `data` | string | — | `write` |
| `eof` | boolean | `false` | `write`. Close stdin afterwards. |
| `keys` | array[string] | — | `send_keys`. Key tokens such as `["C-c"]`, `["Up"]`, `["S-Tab"]`. |
| `hex_bytes` | array[string] | — | `send_keys`. Raw bytes, e.g. `["0x04"]` for EOF. |
| `literal` | string | — | `send_keys`. A literal string, sent as-is. |
| `offset` | integer | `0` | `log`. Zero-based first line of the window. |
| `limit` | integer | — | `log`. Lines to return from `offset`. Omit both it and `offset` for the default tail. |
| `timeout` | integer | `run`: `10000`; `poll`: no wait | `run`, `poll`. The most milliseconds to wait for new output, clamped to 120000. |

### When a wait ends

`run`, and `poll` with a `timeout`, return as soon as one of these happens:

- The process exits.
- New output arrives, stays quiet for half a second and leaves the cursor after
  text on its line, as it is at `$ `, `>>> ` or `Name: `.
- The timeout passes.

A command that is still working normally leaves the cursor on an empty line below
its echo, so `sleep 4` is not reported early. This is a guess: a program that
prints `Working... ` and then pauses looks like a prompt. A wrong guess loses
nothing. The result says the process is still running and why the wait ended, and
the next `poll` returns the rest.

Wait for the first prompt before using `run`, for example with a `poll` while SSH
connects. Text sent earlier still runs once the shell is ready, but the first
`run` can return at the prompt, and its output then arrives with the next call.

If you stop `run` or `paste` while the terminal is still taking the text, some of it
can be left at the prompt without Enter. Input that was already waiting, and any sent
later, then returns an error until the text is cleared with a new `send_keys` `C-c`, on
its own, or sent with a new `submit`.

A shell that prints no prompt, such as a raw reverse shell behind `nc`, always
waits for the timeout, so give those a short one. So does `poll` on a daemon,
which has no emulated screen to check.

### Approval

An approval saved from a `process` prompt widens to **the action** — `kill` and
`log` are not the same grant. Typed input can be a password, so for a call that
carries any, this is the only rule offered and the input is never saved. Three
read-only actions ship auto-approved:

```yaml
- allow: "process({'action': 'list'})"
- allow: "process({'action': 'poll'})"
- allow: "process({'action': 'log'})"
```

`run` is its own grant: a saved approval for `paste`, `submit` or `poll` does not
cover it. Denials do carry over. A rule that denies `paste`, `submit` or `poll` also
denies a `run` it would match, so an existing deny keeps working.

`process` has no capability gate of its own. It drives sessions `exec` already
started, and making them unkillable by turning execution off mid-engagement
would be worse than the alternative.

### Returns

`list` returns a table of sessions with `running_count` and `finished_count` in
metadata. `run`, `poll` and `log` return output text with `status` and
`session_id`. When a process ends without reporting a code, its `status` is `failed`, and
`run` and `poll` say the exit status is unknown and leave `exit_code` empty.
`kill` reports `status: "killed"`.

`log` tails by default, and **only** by default: with `limit` unset and `offset`
unset or `0`, it returns the last 200 lines and notes the total when there were
more. Any `limit`, or a non-zero `offset`, switches it to a forward window —
`lines[offset : offset + limit]`, counted from the *start* of the buffer, running to
the end when only `offset` was given — so `limit=50` on its own returns the first 50
lines, not the last. Metadata always carries `total_lines`; read it from a default
`log`, then pass an explicit `offset` to page from a known point.

For a terminal-emulated session — which is what `mode=session` over a PTY gets —
`poll` returns newly rendered screen content and `log` returns the rendered
screen, rather than the raw byte stream with escape sequences stripped. The
distinction matters when a program redraws in place: `less` and `vim` produce a
screen, not a transcript.

### Examples

Interrupt a running command without killing the session:

```json
{ "action": "send_keys", "session_id": "4f2a9c1e", "keys": ["C-c"] }
```

Read the tail of a daemon's log — the last 200 lines, which is what `log` does
with no pagination:

```json
{ "action": "log", "session_id": "b70d3115" }
```

Page forward through a long log, 50 lines at a time from line 400:

```json
{ "action": "log", "session_id": "b70d3115", "offset": 400, "limit": 50 }
```

Send a password to a prompt that rejected a bracketed paste:

```json
{ "action": "paste", "session_id": "4f2a9c1e", "text": "hunter2", "bracketed": false }
```

## Related

- [Process management](../../concepts/process-management.md) — PTY adapters,
  buffer caps, session TTL, termination and the key encoder.
- [`container_lifecycle`](container.md) — prefer it over `exec docker compose up`;
  it polls readiness locally instead of filling context.
- [`sbom_generate`](sbom-vulnerability-scan.md), [`sast_scan`](sast.md),
  [`zap`](zap.md) — prefer these over driving Syft, Grype, OpenGrep or ZAP
  through `exec`; they bound their output and keep full reports as artifacts.
- [Approvals](../../guides/approvals.md) — modes, rules, and the deny list.
