# Terminal UI

Kerkov's terminal interface is a full-screen app built on
[Textual](https://textual.textualize.io/). It runs the same conversation
engine, approvals, agents, knowledge base and ledger as the web console.

```bash
uv run kerkov                  # start (asks tui or web on first launch)
uv run kerkov --continue       # resume the latest conversation
uv run kerkov --mode red       # pick the operational mode
```

`--continue`, `--resume` and `--mode` always open the terminal UI, even over
a saved `web` preference. One-shot runs (`--message`, piped stdin) and
non-interactive terminals use the **legacy CLI**, the earlier prompt-loop
interface; start it explicitly with `--interface cli`. A saved `cli`
preference from before the terminal UI now opens the terminal UI, with a
one-time notice.

## Layout

- **Home**: the prompt, with provider, model and mode underneath. Startup
  warnings, such as a provider that could not be reached, show here.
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
| `esc` `esc` | Interrupt the running turn (the first press arms it) |
| `ctrl+c` | Clear the prompt; quit when it is empty |
| `shift+tab` | Cycle approval mode: strict → normal → permissive |
| `ctrl+x n` / `ctrl+x r` | New conversation / resume picker |
| `ctrl+x a` | Activity drawer: agents and processes |
| `ctrl+x l` / `ctrl+x o` | Ledger browser / full tool output |
| `ctrl+x y` / `ctrl+x c` | Copy last response / copy tool output |
| `ctrl+x t` | Theme |
| `pageup` `pagedown` `end` | Scroll the transcript; jump to latest |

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

Rule tiers and approval modes work exactly as in the
[approvals guide](approvals.md). Turning on yolo always asks for
confirmation first.

## Copying and the mouse

The TUI captures the mouse for scrolling and clicks. To select text with the
terminal's own mouse handling, hold `Shift` while dragging (Windows Terminal
and most others), or set `TUI_MOUSE=false`. The copy commands use the
terminal clipboard (OSC 52) and, on Windows, the system clipboard as well,
so they also work in the classic console window.

## Windows

PowerShell 5.1 and 7 are supported in Windows Terminal and in the classic
console window. Copying uses the system clipboard there too (see above).

## Not in the TUI

`/prompt`, which opens an external editor, needs the legacy CLI
(`--interface cli`).
