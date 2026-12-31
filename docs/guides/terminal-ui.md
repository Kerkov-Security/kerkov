# Terminal UI (experimental)

`kerkov --interface tui` starts a full-screen terminal interface built on
[Textual](https://textual.textualize.io/). It runs the same conversation
engine, approvals, agents, knowledge base and ledger as the CLI and the web
console. It is **experimental**: the classic CLI stays the default, and
`--interface cli` always returns to it.

```bash
uv run kerkov --interface tui              # start fresh
uv run kerkov --interface tui --continue   # resume the latest conversation
uv run kerkov --interface tui --mode red   # pick the operational mode
```

Save it as your default with the interface prompt, or set `INTERFACE` to
`tui` in `~/.kerkov/settings.json`. One-shot runs (`--message`, piped stdin)
and non-interactive terminals always use the CLI.

## Layout

Use `/feedback` to rate or correct the last direct answer. The
`/training review` dialog shows the proposed examples without adding them to
the model's conversation. See [Review local training examples](engagements.md#review-local-training-examples).

- **Loading screen**: the Kerkov portrait draws in while the provider and MCP
  servers connect, with the current startup step underneath. It closes when
  startup has finished and the screen has been visible for at least 0.9 seconds.
  Typing, `esc` or a click skips it. Typed text stays in the prompt.
- **Home**: the portrait beside a briefing of the mode, provider and model,
  approval mode and, when `mcp.json` lists servers, how many are connected and
  the tools they expose, then your recent conversations. Titles use up to
  30 terminal columns so the mode and age stay aligned. `↓` from the prompt
  moves into that list and `enter` resumes the highlighted one (`↑` from the
  top goes back). The circuit line in the active mode's colour is lit; the
  other two are dimmed. Below 100 columns or 30 rows the portrait is hidden;
  very short terminals also hide the recent list and the MCP line, and below 18
  rows or 50 columns the logo goes too. If resizing hides the list while
  you're using it, focus returns to the prompt. Home scrolls to keep the
  prompt visible as you type or open command suggestions. Startup warnings,
  such as a provider that could not be reached or an MCP server that failed,
  show under the prompt. They stay on home and do not open the new
  conversation's transcript.
- **Session**: the transcript on the left and the sidebar on the right. The
  sidebar shows the engagement, token usage and cost, a ledger summary,
  services and the workspace. The ledger summary and an open ledger browser
  update within about a second of a write, including writes by agents. By
  default the sidebar appears at 110 columns and hides when you resize the
  terminal below that width. Press `ctrl+x b` to save a fixed choice. To
  follow the terminal width again, set `TUI_SIDEBAR` to `auto` in
  `~/.kerkov/settings.json` and restart.
  New and resumed conversations start at the latest message. Scroll up to
  read earlier messages without losing your place when a reply arrives.
  If resizing brings the end into view, the transcript follows new replies again.
  `pageup` moves back one screen at a time as older messages load. Press
  `end` from an empty prompt to return to the latest reply. While editing a
  draft, `end` moves to the end of the line. Click **Jump to latest** below
  the transcript or choose it from the command palette to scroll without
  changing your draft or its selection.
  Finished tool calls fold into one row, such as `Ran 3 commands, read 1 file ·
  14s`, once the reply continues or the turn ends. During a long turn without
  any text, the three latest finished calls stay open. A row that is running,
  waiting for approval, failed, denied or interrupted never folds. Neither do
  scans, compliance tools, `ansible` and `delegate`. A command that ran but
  exited nonzero folds, and the group says so: `Ran 3 commands · 1 nonzero exit`.
  Resumed conversations are grouped the same way, without the time. An argument
  named like a credential, such as `api_key`, shows as `[redacted]` in its row.
- **Agent**: one delegated agent's output. Open it from the activity drawer
  (`ctrl+x a`), with `/agents <name>`, or by clicking a `delegate` row. `esc`
  goes back. Your draft in the main conversation keeps its selection,
  cursor position and undo history while you look at an agent.

On a narrow home screen, the footer hides whole shortcuts to keep Help
visible. In a short leader menu, use `pageup` and `pagedown` to scroll to
the other commands. A custom leader shortcut on either key takes precedence.

The prompt bar takes the colour of the mode (RED, PURPLE, BLUE). The line
under it shows the turn state on the left; on the right it shows running
agents and processes, context use, cost and `ctrl+p commands`. On a narrow
terminal, the status line drops items from the right to keep the interrupt
key or the end of the workspace path visible. The leader menu adjusts its
columns when you resize the terminal.

When several agents finish together, the main conversation handles their
reports in one turn. You can keep typing during the reply. Pressing `enter`
while the turn is running keeps your draft, selection and undo history.
Press `enter` again when the turn finishes to send it.

While a reply streams, fenced code stays in one block. For example, a
Markdown sample wrapped in four backticks can show a three-backtick fence
without turning the rest of the sample into formatted text.

## Finding a saved conversation

Press `ctrl+x r` or type `/resume` or `/engagements` to open the same picker.
Type part of the ID, summary, mode or model to search all saved conversations.
The picker shows 50 results per page. Literal matches come first, followed by
fuzzy matches, with the most recent first in each group.

Use `↑` and `↓` to move, or `pageup` and `pagedown` to move faster. Select
**Next page** or **Previous page** with `enter` to browse more results.
Changing the search takes you back to the first page. Press `enter` on a
conversation to resume it or `esc` to leave your current conversation unchanged.
The picker opens right away. If it shows **Loading…** while Kerkov reads a
long history, you can already type a search.

Starting a new conversation or resuming a different one resets the prompt's
undo and redo history. Any visible draft stays in the prompt for you to
review before sending. Canceling the picker or failing to load a conversation
keeps the edit history.

`/engagements agents` opens a separate picker. Search by run ID, profile,
parent ID or any part of the saved task description, including text beyond
the 60-character preview. Selecting a run opens its transcript read-only and
keeps the current conversation active.

## Token usage

**Context** shows the current conversation size in tokens and the percentage
of the model's context window it uses. **Session total (main only)** counts
input and output across calls, including repeated history and compaction.
This total carries over on resume and resets when you start a new
conversation. If usage is missing, the sidebar marks the known count as
**partial** or shows **unknown** when no count is available.

The activity drawer and each agent's header show that agent's own
**Session total**. Use `/usage` for the combined count. The sidebar's cost
estimate also includes agent calls when you configure `MODEL_PRICING_FILE`.

## Keys

Use `ctrl+p` to search the command palette, including slash commands.
`F1` lists every command with its keys and id. On narrow terminals
the shortcuts and id appear below each command name.
In help and command output dialogs, use `↑` and `↓` to scroll one line at
a time or `pageup` and `pagedown` to move by a screen. Press `esc` to close.
On short screens, output and selection dialogs use less padding to keep
scrollable content and the highlighted choice in view.
In confirmation and text prompts, `pageup` and `pagedown` scroll the
instructions while the buttons or input stay in view. Use `esc` to cancel.
Background notices still appear in the transcript while a command prepares
its dialog.

| Key | Action |
| --- | --- |
| `ctrl+p` | Command palette |
| `ctrl+x` | Leader key; the next key picks a command |
| `F1` / `ctrl+x h` | Keys and commands |
| `ctrl+x b` | Toggle sidebar |
| `ctrl+x q` | Quit |
| `enter` / `ctrl+j` | Send the prompt / start a new line in it |
| `esc` `esc` | Interrupt the running turn (the first press arms it) |
| `ctrl+x s` | [Send now](#sending-while-a-turn-runs): interrupt the turn for the draft or the first queued message |
| `ctrl+c` | Copy selected text, else clear the prompt, else interrupt the running turn, else quit |
| `ctrl+v` / right-click | Paste into the prompt or the focused field |
| `shift+tab` | Cycle approval mode: strict → normal → permissive |
| `ctrl+x n` / `ctrl+x r` | New conversation / resume picker |
| `ctrl+x a` | Activity drawer: agents and processes |
| `ctrl+x l` / `ctrl+x o` | Ledger browser / full tool output |
| `ctrl+x y` / `ctrl+x c` | Copy last response / copy tool output |
| `ctrl+x e` | Reasoning effort picker |
| `ctrl+x t` | Theme |
| `pageup` `pagedown` `end` | Scroll the transcript; jump to latest |

If you type or paste more text before the TUI processes `enter`, it keeps
the updated draft. Press `enter` again to send it.

Use `ctrl+j` (or `shift+enter`, where the terminal sends it) to start a
new line. For multiline pastes in the classic console, see [Windows](#windows).

Press `ctrl+z` to undo a slash completion or restore the
draft you had before clearing it with `ctrl+c` or filling in a command from
the palette. Each of these actions takes one undo step. While a turn runs,
the first `ctrl+c` on an empty prompt interrupts it and holds the queue, and a
second one quits.
Quitting mid-turn still saves the reply streamed so far.

Interrupting ends the turn, even while a tool runs or waits for approval:
Kerkov cancels the tool, skips the calls queued after it and waits for your
next message, unless one is [already queued](#sending-while-a-turn-runs). The
classic CLI only stops the tool and lets the model continue. Agents keep running. A report that is already waiting goes out with your next
message; opening a picker or an agent's view does not send it. An agent that
finishes later starts a new turn, which delivers every waiting report.

### Sending while a turn runs

Press `enter` once. Your follow-up appears immediately in the conversation
with **Waiting** beside it. The assistant reads it after the current step.
If the turn ends first, the message starts the next one. The label disappears
on delivery. Sending leaves pending approvals open.

`ctrl+x s` sends the draft now, or the first queued message if the prompt is
empty. This stops the reply or tool that is running, or withdraws a pending
approval without running the call. While typing, the hint under the prompt
names what will stop. With an empty prompt, press `↑` to see that hint for
a waiting message. `ctrl+enter` does the same as `ctrl+x s` in terminals
that report it separately from `enter`.

Press `↑` on the first line of the prompt to manage waiting messages.
Press `esc` to return to the conversation.

| Key | Action |
| --- | --- |
| `e` or `enter` | Edit: move the message back to the prompt, before any draft |
| `t` | Move to the top without interrupting |
| `s` | Send now |
| `x` | Remove |
| `esc`, or `↓` past the last message | Return to the prompt |

- **Commands** wait for the turn to end and run one at a time. Messages queued
  after a command wait for it unless you move them to the top.
- **`esc` `esc`** interrupts the turn, and the next queued message is sent.
- **`ctrl+c`** interrupts the turn and puts the queue on hold until you send
  something. A failed turn, one that reaches the iteration limit, or a reply that
  is empty or cut off by the output limit does the same. While the queue is on
  hold and nothing is running, commands run immediately, so you can switch
  provider before you send the rest.
- **Compliance runs** finish before queued messages are sent. A run that fails,
  is blocked or ends incomplete puts the queue on hold. Send now is unavailable
  during a run.
- **Changing conversations** drops what is still queued. The exception is
  what you queued behind `/clear` or `/resume`: it goes to the conversation that
  opens, or stays on hold if none does. While a `/clear` or `/resume` you ran
  directly is still finishing, `enter` leaves your draft in the prompt and Send
  now is unavailable.

Queued messages are saved to the conversation only when they are sent. Quitting
discards the rest.

On a focused tool row, `enter` expands it, `o` opens its full output and `c`
copies it. On a folded group, `enter` or a click shows its calls, each of which
expands by itself; `o` and `c` act on its latest call. Opening a group keeps its
first row in view, so you may stop following new output until you press `end`. A
call you have focused or expanded stays open until you leave it. Typing `/` in the prompt opens command completion. Use `tab` to
complete, `↑`/`↓` to move and `esc` to close. Complete names and aliases ignore
case, so `/Resume` and `/resume` both submit on the first `enter`. A space,
newline or pasted tab after the command name closes suggestions so `enter`
sends the full command and its arguments.

The table shows the default keys. To change them, set
[`TUI_KEYBINDINGS`](../reference/configuration.md#interface-selection)
and restart. The home screen, status line and help dialog show your
configured shortcuts. If you assign several keys to an action, hints show
the first one. Help lists all direct alternatives and shows chords with the
first leader key. Dialog controls such as `esc` to close stay the same.

Use one key after `<leader>`. For example, `{"help.show": "<leader> ?"}`
opens Help with `ctrl+x ?`. You can also write `question_mark` for `?`.
Both spellings refer to the same key. Use names such as `tab` for control
keys. Kerkov skips entries containing nonprinting characters and shows
a startup warning.

A custom leader shortcut takes precedence over a default. With
`{"help.show": "<leader> b"}`, `ctrl+x b` opens Help and the sidebar loses
its shortcut without a warning. You can still search for **Toggle sidebar**
with `ctrl+p`. To swap the shortcuts, also set `"sidebar.toggle": "<leader> h"`.

If two custom commands request the same shortcut after the leader, Kerkov
disables that shortcut and names both commands in a startup warning.
Their original shortcuts still work if available. The same fallback applies
if a global shortcut would run first. For example, with the default keys
`F1` always opens Help, so assigning `<leader> f1` to the sidebar gives a
warning and keeps `ctrl+x b`. The leader menu reserves `esc` for canceling.

## Approvals

When a tool call needs approval, the prompt is replaced in place by the
question, so the transcript that explains the call stays visible. The
choices are:

- allow once;
- allow and save a rule, one entry per scope the tool allows, each showing
  the rule it writes;
- deny;
- deny with a message to the model.

Use the arrow keys and press `enter` to confirm, or press `esc` to deny.
The first nine choices show their shortcuts. Press the matching ASCII digit
(`1` through `9`) to select a numbered choice directly. Other digit characters
leave the request pending.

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
clipboard as well, so it also works in the classic console window.

Paste with `ctrl+v` or a right-click. The text goes to the focused field, or
to the prompt when the transcript has focus. A right-click on another text
field pastes there. While an approval waits for an answer, a paste goes
nowhere unless you are typing the denial message. Single-line fields take the
first line only.

On Windows, both read the system clipboard and insert the text as one edit.
Elsewhere, Kerkov can read only text copied inside it, so use your terminal's
own paste shortcut for anything else. In the VS Code terminal, right-click
follows VS Code's `terminal.integrated.rightClickBehavior` setting.

## Windows

The TUI targets PowerShell 5.1 and 7 in both Windows Terminal and the
classic console window. Checking both hosts is part of leaving experimental
status; report anything that renders or responds wrongly in either.

When the classic console handles a paste itself (for example, on right-click
with `TUI_MOUSE=false`) without bracketed paste, it can send each line break
as an `enter` keypress and submit the first line early. If `ctrl+v` or the
right-click reaches Kerkov directly, the prompt inserts all lines together.
If you're unsure which handles the paste, use
[`/prompt`](#composing-long-messages) to paste into an editor or send a saved
file. When typing directly in the prompt, use `ctrl+j` between lines.

## Composing long messages

If your terminal supports bracketed paste, you can paste a multiline
message into the prompt, review it and press `enter` to send it.

To compose in an editor, enter `/prompt`. Kerkov uses `$VISUAL`, then
`$EDITOR`, then the first available editor from `vim` and `nano`. The last
fallback is `notepad` on Windows and `vi` elsewhere. Running agents pause
while the editor owns the terminal.

Saving and closing the editor sends the text. Kerkov ignores lines whose
first non-space character is `#`. Leave the draft blank or keep only the
comment lines to cancel.

To send an existing file, use `/prompt "notes for today.md"`. This keeps
`#` headings and works even when the terminal cannot open an editor.
Both files must be UTF-8 text. Kerkov ignores a leading UTF-8 byte order
mark (BOM) in either file. The 100 KiB limit includes the BOM and any
comment lines. If Kerkov cannot read the file, it shows the error and
sends nothing.
