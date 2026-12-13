# Terminal UI

Kerkov's terminal interface is a full-screen app built on
[Textual](https://textual.textualize.io/). It runs the same conversation
engine, approvals, agents, knowledge base and ledger as the web console.

```bash
uv run kerkov                  # start (asks tui or web on first launch)
uv run kerkov --continue       # resume the latest conversation
uv run kerkov --mode red       # pick the operational mode
```

On an interactive terminal, `--continue`, `--resume` and `--mode` select the
terminal UI even if you saved `web`. A saved `cli` preference changes to
`tui` on the next interactive launch without an explicit interface. Kerkov
prints a one-time notice when it makes the change.

Use `--interface cli` for the **legacy CLI**. Kerkov also uses it for
one-shot input (`--message` or piped text) and non-interactive terminals,
unless you explicitly start the web console. See the
[CLI reference](../reference/cli.md#running-as-root) for `--sudo`.

Resuming restores the conversation's approval mode. If that mode is
`yolo`, the terminal UI warns that tool approvals are disabled. If a requested
conversation is missing or cannot be restored, Kerkov prints the error and
exits with status 1. Use `/resume` from a running session to try another
conversation without leaving the current one on failure.

## Layout

- **Loading screen**: the Kerkov portrait draws in while the provider and MCP
  servers connect, with the current startup step underneath. It closes once
  startup finishes; typing, `esc` or a click skips it, and typed text stays in
  the prompt.
- **Home**: the portrait beside a briefing of the mode, provider and model,
  approval mode and, when `mcp.json` lists servers, how many are connected and
  the tools they expose, then your recent conversations. `↓` from the prompt
  moves into that list and `enter` resumes the highlighted one (`↑` from the
  top goes back). The circuit line in the active mode's colour is lit; the
  other two are dimmed. Below 100 columns or 30 rows the portrait is hidden;
  very short terminals also hide the recent list and the MCP line, and below 18
  rows or 50 columns the logo goes too. Startup warnings, such as a provider
  that could not be reached or an MCP server that failed, show under the
  prompt. They stay on home and do not open the new conversation's transcript.
- **Session**: the transcript on the left and the sidebar on the right. The
  sidebar shows the engagement, context use and cost, a ledger summary,
  services and the workspace. It appears from 110 columns; `ctrl+x b`
  toggles it, and the choice is saved.
- **Agent**: one delegated agent's output. Open it from the activity drawer
  (`ctrl+x a`), with `/agents <name>`, or by clicking a `delegate` row. `esc`
  goes back.

The prompt bar takes the colour of the mode (RED, PURPLE, BLUE). The line
under it shows the turn state on the left; on the right it shows running
agents and processes, context use, cost and `ctrl+p commands`.

## Keys

Every action has a key, and `ctrl+p` searches all of them, slash commands
included. `F1` lists every command with its keys and id.

| Key | Action |
| --- | --- |
| `ctrl+p` | Command palette |
| `ctrl+x` | Leader key; the next key picks a command |
| `enter` / `ctrl+j` | Send the prompt / start a new line in it |
| `esc` `esc` | Interrupt the running turn (the first press arms it) |
| `ctrl+c` | Copy selected text, else clear the prompt, else interrupt the running turn, else quit |
| `shift+tab` | Cycle approval mode: strict → normal → permissive |
| `ctrl+x n` / `ctrl+x r` | New conversation / resume picker |
| `ctrl+x a` | Activity drawer: agents and processes |
| `ctrl+x l` / `ctrl+x o` | Ledger browser / full tool output |
| `ctrl+x y` / `ctrl+x c` | Copy last response / copy tool output |
| `ctrl+x t` | Theme |
| `pageup` `pagedown` `end` | Scroll the transcript; jump to latest |

The prompt takes several lines: pasting a request, log or stack trace keeps
every line, and `ctrl+j` (or `shift+enter`, where the terminal sends it)
starts a new one. `ctrl+z` brings back a draft that `ctrl+c` cleared. While
a turn runs, the first `ctrl+c` on an empty prompt interrupts it and a second
one quits; quitting mid-turn still saves the reply streamed so far.

On a focused tool row, `enter` expands it, `o` opens its full output and `c`
copies it. Typing `/` in the prompt opens command completion: `tab`
completes, `↑`/`↓` move and `esc` closes.

Rebind keys with `TUI_KEYBINDINGS`; see the
[configuration reference](../reference/configuration.md#interface-selection).

## Approvals

When a tool call needs approval, the prompt is replaced in place by the
question, so the transcript that explains the call stays visible. The
choices are:

- allow once;
- allow and save a rule, one entry per scope the tool allows, each showing
  the rule it writes;
- deny;
- deny with a message to the model.

The call's arguments are listed one per line as JSON, so strings are quoted
(`"true"` is a string, `true` a boolean) and newlines and backslashes appear
escaped, exactly as they will be sent. Rule tiers and approval modes
work exactly as in the [approvals guide](approvals.md). Turning on yolo
always asks for confirmation first.

## Copying and the mouse

The TUI captures the mouse for scrolling and clicks. Dragging over the
transcript selects text, and `ctrl+c` copies the selection. To use the
terminal's own selection and right-click menu instead, hold `Shift` while
dragging (Windows Terminal and most others), or set `TUI_MOUSE=false`.

Copying uses the terminal clipboard (OSC 52) and, on Windows, the system
clipboard as well, so it also works in the classic console window. There,
`ctrl+v` in the prompt pastes from the system clipboard too.

## Windows

Kerkov targets PowerShell 5.1 and 7 in Windows Terminal and the classic
console window. Manual testing across all four combinations is still pending.

## Composing long messages

Use `ctrl+j` to insert a new line or `/prompt` to open an external editor.
Kerkov uses `$VISUAL` or `$EDITOR`, then looks for Vim or Nano and falls back
to Notepad on Windows or `vi` elsewhere. Running agents pause while the editor
is open. When you close it, Kerkov sends the text you saved.
`/prompt <path>` sends a file's contents instead.
